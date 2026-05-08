"""
酒店集团 / 运营模式：调用 DeepSeek（Anthropic 兼容或 OpenAI 兼容）批量补全。
密钥：环境变量 HOTEL_API_KEY（可由 .env 加载）。

默认使用 OpenAI 兼容接口（DeepSeek）：HOTEL_API_URL=https://api.deepseek.com/v1/chat/completions
可选 HOTEL_API_BACKEND=anthropic 与 HOTEL_ANTHROPIC_BASE=https://api.deepseek.com/anthropic
（Anthropic 兼容路径使用 x-api-key 鉴权，见 api-docs.deepseek.com/guides/anthropic_api）
"""

from __future__ import annotations

import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    requests = None

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None

DEFAULT_ANTHROPIC_BASE = 'https://api.deepseek.com/anthropic'
DEFAULT_OPENAI_URL = 'https://api.deepseek.com/v1/chat/completions'
# DeepSeek 文档常见：deepseek-chat / deepseek-v4-flash；密钥面板若提示模型名以控制台为准
DEFAULT_MODEL = 'deepseek-chat'
CACHE_FILENAME = 'ai_cache.json'


def _hotel_api_session():
    """默认不信任环境变量代理，避免 Windows 上畸形 HTTP_PROXY 导致 check_hostname requires server_hostname。"""
    assert requests is not None
    s = requests.Session()
    if os.getenv('HOTEL_HTTP_TRUST_ENV', '').strip().lower() not in ('1', 'true', 'yes'):
        s.trust_env = False
    return s


def _assert_request_url(url: str, hint: str = 'API') -> None:
    u = (url or '').strip()
    p = urlparse(u)
    if p.scheme not in ('http', 'https') or not p.hostname:
        raise ValueError(f'{hint} URL 无效（缺少协议或主机名）: {url!r}')


SYSTEM_PROMPT = """你是一个酒店行业资深分析师。请根据酒店名称和简介，严格判断其「所属酒店集团」和「运营模式」。
运营模式必须从下列四类中选一类（输出中文全称）：
- 委托运营（对应 Management）
- 特许经营（对应 Franchise）
- 加盟（对应 Manachised）
- 独立经营（对应 Independent）

逻辑提示：国际高端品牌（如万豪、希尔顿、洲际旗下的豪华线）在西安多为「委托运营」；中端连锁（如欢朋、万怡、全季）多为「特许经营」或「加盟」。
若信息不足请合理推断；仍无法判断时 group 或 mode 填 "--"。

必须仅输出一个 JSON 对象，不要 Markdown，不要其它解释。格式严格为：
{"group": "酒店集团名称或--", "mode": "上述四类之一或--"}"""


def _norm_cache_key(name: str) -> str:
    s = re.sub(r'\s+', ' ', (name or '').strip())
    return s[:240] if s else ''


def _fallback_result() -> dict[str, str]:
    return {'group': '--', 'mode': '--'}


def _normalize_mode(mode: str) -> str:
    m = (mode or '').strip()
    if not m or m == '--':
        return '--'
    low = m.lower()
    if '委托' in m or 'management' in low:
        return '委托运营'
    if '特许' in m or 'franchise' in low:
        return '特许经营'
    if '加盟' in m or 'manachised' in low or 'managed' == low:
        return '加盟'
    if '独立' in m or 'independent' in low:
        return '独立经营'
    return m


def _parse_llm_json_text(text: str) -> dict[str, Any]:
    raw = (text or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*', '', raw, flags=re.I)
        raw = re.sub(r'\s*```$', '', raw)
    return json.loads(raw)


def _call_openai_compatible(
    api_key: str, url: str, model: str, user_content: str, *, json_object_mode: bool = True
) -> dict[str, str]:
    payload: dict[str, Any] = {
        'model': model,
        'temperature': 0.2,
        'messages': [
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': user_content},
        ],
    }
    if json_object_mode:
        payload['response_format'] = {'type': 'json_object'}
    _assert_request_url(url, 'OpenAI 兼容')
    sess = _hotel_api_session()
    r = sess.post(
        url,
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        },
        json=payload,
        timeout=120,
    )
    if r.status_code == 400 and json_object_mode:
        body = (r.text or '')[:300]
        if 'response_format' in body.lower() or 'json' in body.lower():
            return _call_openai_compatible(
                api_key, url, model, user_content, json_object_mode=False
            )
    r.raise_for_status()
    data = r.json()
    content = data['choices'][0]['message']['content']
    try:
        if isinstance(content, dict):
            parsed = content
        else:
            parsed = _parse_llm_json_text(str(content))
    except Exception:
        return _fallback_result()
    return _validate_annotation(parsed)


def _call_anthropic_compatible(api_key: str, base: str, model: str, user_content: str) -> dict[str, str]:
    """
    DeepSeek Anthropic 兼容端：https://api.deepseek.com/anthropic/v1/messages
    文档要求鉴权用 x-api-key（非 Bearer）；消息体与官方 SDK 一致时最稳。
    """
    url = base.rstrip('/') + '/v1/messages'
    _assert_request_url(url, 'Anthropic 兼容')
    payload = {
        'model': model,
        'max_tokens': 1024,
        'temperature': 0.2,
        'system': SYSTEM_PROMPT,
        'messages': [
            {
                'role': 'user',
                'content': [{'type': 'text', 'text': user_content}],
            }
        ],
    }
    headers = {
        'x-api-key': api_key,
        'anthropic-version': '2023-06-01',
        'Content-Type': 'application/json',
    }
    sess = _hotel_api_session()
    r = sess.post(url, headers=headers, json=payload, timeout=120)
    if not r.ok:
        snippet = (r.text or '')[:900].replace('\n', ' ')
        raise RuntimeError(f'HTTP {r.status_code} {r.reason}: {snippet}')
    data = r.json()
    if isinstance(data.get('content'), str):
        try:
            parsed = _parse_llm_json_text(data['content'])
        except Exception:
            return _fallback_result()
        return _validate_annotation(parsed)
    blocks = data.get('content') or []
    text = ''
    for b in blocks:
        if isinstance(b, dict) and b.get('type') == 'text':
            text += b.get('text', '')
    if not text and blocks and isinstance(blocks[0], dict):
        text = blocks[0].get('text', '') or ''
    try:
        parsed = _parse_llm_json_text(text)
    except Exception:
        return _fallback_result()
    return _validate_annotation(parsed)


def _validate_annotation(parsed: dict) -> dict[str, str]:
    out = _fallback_result()
    if not isinstance(parsed, dict):
        return out
    g = parsed.get('group')
    m = parsed.get('mode')
    if isinstance(g, str) and g.strip() and g.strip() != '--':
        out['group'] = g.strip()
    if isinstance(m, str) and m.strip() and m.strip() != '--':
        out['mode'] = _normalize_mode(m.strip())
    return out


def annotate_hotel_info(hotel_name: str, description: str, api_key: str | None = None) -> dict[str, str]:
    """
    单次标注（不含缓存）。网络/HTTP/解析失败时抛出异常，由上层决定是否缓存。
    调用方请勿静默吞掉异常，否则无法区分「真不确定(--)」与「请求失败」。
    """
    api_key = api_key or os.getenv('HOTEL_API_KEY', '').strip()
    if not api_key or requests is None:
        raise RuntimeError('缺少 HOTEL_API_KEY 或未安装 requests')

    name = (hotel_name or '').strip() or '未知酒店'
    desc = (description or '').strip() or '（无简介）'
    user_content = f'酒店名称：{name}\n\n酒店简介与已知线索：\n{desc[:12000]}'

    backend = os.getenv('HOTEL_API_BACKEND', 'openai').strip().lower()
    model = os.getenv('HOTEL_MODEL', DEFAULT_MODEL).strip() or DEFAULT_MODEL

    openai_url = os.getenv('HOTEL_API_URL', DEFAULT_OPENAI_URL).strip()
    anthropic_base_cfg = os.getenv('HOTEL_ANTHROPIC_BASE', '').strip()

    def _url_is_anthropic_base(u: str) -> bool:
        if not u:
            return False
        ul = u.lower().split('?')[0].rstrip('/')
        return ul.endswith('/anthropic')

    # 常见误配：把 Anthropic 基址写在 HOTEL_API_URL，却仍默认 openai → 会把 /anthropic 当 Chat Completions 打挂
    use_anthropic = backend == 'anthropic' or _url_is_anthropic_base(openai_url)
    if use_anthropic:
        base = anthropic_base_cfg or (
            openai_url.rstrip('/') if _url_is_anthropic_base(openai_url) else ''
        ) or DEFAULT_ANTHROPIC_BASE
        return _call_anthropic_compatible(api_key, base, model, user_content)

    return _call_openai_compatible(api_key, openai_url, model, user_content)


class AnnotationCache:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding='utf-8') as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                self.data = {}
            else:
                loaded = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
                # 旧版失败时会把 {"group":"--","mode":"--"} 写入缓存，导致永久跳过合并
                self.data = {
                    k: v
                    for k, v in loaded.items()
                    if not (
                        (v.get('group') or '').strip() == '--'
                        and (v.get('mode') or '').strip() == '--'
                    )
                }
                if len(self.data) < len(loaded):
                    self._save_unlocked()
        except Exception:
            self.data = {}

    def _save_unlocked(self) -> None:
        try:
            with open(self.path, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def get(self, key: str) -> dict[str, str] | None:
        if not key:
            return None
        with self.lock:
            v = self.data.get(key)
            if isinstance(v, dict) and 'group' in v and 'mode' in v:
                return dict(v)
            return None

    def set(self, key: str, value: dict[str, str]) -> None:
        if not key:
            return
        with self.lock:
            self.data[key] = {'group': value.get('group', '--'), 'mode': value.get('mode', '--')}
            self._save_unlocked()


def descriptions_for_key(cache_key: str, all_hotels: list[dict]) -> str:
    """同名酒店合并多条简介线索（不同 hotelId 可能文案略有差异）。"""
    chunks: list[str] = []
    for h in all_hotels:
        if _norm_cache_key((h.get('name') or '').strip()) != cache_key:
            continue
        chunks.append(build_hotel_description(h))
    seen: set[str] = set()
    uniq: list[str] = []
    for c in chunks:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    body = '\n---\n'.join(uniq)
    return body[:12000] if body.strip() else '（无简介）'


def build_hotel_description(hotel: dict) -> str:
    """拼装送入模型的简介文本。"""
    snip = (hotel.get('description_snippet') or '').strip()
    if len(snip) >= 80:
        return snip[:12000]
    parts = []
    for label, key in (
        ('地址', 'address'),
        ('区域', 'area'),
        ('页面识别集团', 'brand'),
        ('页面识别运营', 'operation'),
        ('开业', 'open_year'),
        ('开业', 'opening_year'),
        ('装修', 'renov_year'),
        ('客房数', 'rooms'),
        ('客房数', 'room_count'),
        ('基础房型', 'base_room_name'),
    ):
        v = hotel.get(key)
        if v:
            parts.append(f'{label}：{v}')
    return '\n'.join(parts) if parts else '（无额外线索，仅根据酒店名称推断）'


def apply_llm_annotations_to_hotels(
    hotels: list[dict],
    *,
    script_dir: str,
    max_workers: int | None = None,
) -> None:
    """
    按酒店名称去重后并发调用 API，结果写回每家酒店的 brand / operation（LLM 非 -- 时覆盖）。
    """
    api_key = os.getenv('HOTEL_API_KEY', '').strip()
    if not api_key:
        print('  [AI标注] 未设置 HOTEL_API_KEY，跳过集团/运营模式补全')
        return
    if requests is None:
        print('  [AI标注] 未安装 requests，请 pip install requests')
        return

    workers = max_workers if max_workers is not None else int(os.getenv('HOTEL_LLM_WORKERS', '5'))
    workers = max(1, min(workers, 32))

    cache_path = os.path.join(script_dir, CACHE_FILENAME)
    cache = AnnotationCache(cache_path)

    # 按名称去重：同一名称只请求一次
    order_keys: list[str] = []
    seen = set()
    for h in hotels:
        key = _norm_cache_key((h.get('name') or '').strip())
        if not key or key in seen:
            continue
        seen.add(key)
        order_keys.append(key)

    total = len(order_keys)
    if total == 0:
        return

    _model = os.getenv('HOTEL_MODEL', DEFAULT_MODEL).strip() or DEFAULT_MODEL
    _ou = os.getenv('HOTEL_API_URL', '').strip()
    _ab = os.getenv('HOTEL_ANTHROPIC_BASE', '').strip()
    _be = os.getenv('HOTEL_API_BACKEND', 'openai').strip().lower()
    _resolved = 'anthropic' if (
        _be == 'anthropic'
        or (_ou and _ou.lower().split('?')[0].rstrip('/').endswith('/anthropic'))
    ) else 'openai'
    print(
        f'\n[AI标注] 去重后共 {total} 个酒店名称，并发={workers}，协议={_resolved}，模型={_model}'
        f'\n  缓存: {cache_path}'
    )

    results: dict[str, dict[str, str]] = {}
    counter_lock = threading.Lock()
    completed = [0]

    def task(cache_key: str) -> tuple[str, dict[str, str]]:
        cached = cache.get(cache_key)
        if cached is not None:
            with counter_lock:
                completed[0] += 1
                n = completed[0]
            print(f'  [AI标注] 第 {n}/{total} 家（缓存）: {cache_key[:50]}...')
            return cache_key, cached

        desc = descriptions_for_key(cache_key, hotels)
        try:
            ann = annotate_hotel_info(cache_key, desc, api_key=api_key)
        except Exception as e:
            raise RuntimeError(f'«{cache_key[:48]}» {e}') from e
        cache.set(cache_key, ann)
        with counter_lock:
            completed[0] += 1
            n = completed[0]
        print(f'  [AI标注] 第 {n}/{total} 家: {cache_key[:50]}...')
        return cache_key, ann

    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_list = [ex.submit(task, k) for k in order_keys]
        iterator = as_completed(fut_list)
        if tqdm is not None:
            iterator = tqdm(iterator, total=len(fut_list), desc='AI标注', unit='家')
        for fut in iterator:
            try:
                k, ann = fut.result()
                results[k] = ann
            except Exception as e:
                print(f'  [AI标注] 失败: {e}')

    # 合并回列表中所有同名酒店
    for h in hotels:
        name = (h.get('name') or '').strip()
        key = _norm_cache_key(name)
        ann = results.get(key) or cache.get(key)
        if not ann:
            continue
        if ann.get('group') and ann['group'] != '--':
            h['brand'] = ann['group']
        if ann.get('mode') and ann['mode'] != '--':
            h['operation'] = ann['mode']

    print(f'  [AI标注] 完成，已合并至 brand / operation 字段')
