"""
独立工具：读取 CSV，按「酒店名称」列调用 LLM，补全「所属酒店集团」「运营模式」，写出新 CSV。

环境与主爬虫一致：HOTEL_API_KEY、HOTEL_API_URL / HOTEL_ANTHROPIC_BASE、HOTEL_MODEL 等（见 .env.example）。
默认不信任系统代理（HOTEL_HTTP_TRUST_ENV=1 时可开启）。

用法:
  python csv_llm_annotate.py 西安高星级酒店数据.csv -o 西安高星级酒店数据_ai.csv
  python csv_llm_annotate.py data.csv -o out.csv --name-column 酒店名称 --workers 3
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(SCRIPT_DIR, '.env'))
except ImportError:
    pass

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None

from hotel_llm_annotate import (
    AnnotationCache,
    DEFAULT_MODEL,
    annotate_hotel_info,
    _norm_cache_key,
)

GROUP_COL = '所属酒店集团'
MODE_COL = '运营模式（委托运营/加盟/特许经营）'
NAME_CANDIDATES = ('酒店名称', '名称', '酒店名', 'name', 'hotel_name')


def _read_text(path: str) -> str:
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'utf-8', 'gbk', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def _detect_name_column(fieldnames: list[str] | None) -> str:
    if not fieldnames:
        raise SystemExit('CSV 无表头或为空')
    names = [str(c).strip() for c in fieldnames]
    for cand in NAME_CANDIDATES:
        if cand in names:
            return cand
    # 去掉 BOM 残留
    for i, h in enumerate(names):
        if h.startswith('\ufeff'):
            names[i] = h.lstrip('\ufeff')
    for cand in NAME_CANDIDATES:
        if cand in names:
            return cand
    return names[0]


def _output_fieldnames(original: list[str]) -> list[str]:
    base = [c for c in original if c not in (GROUP_COL, MODE_COL)]
    return base + [GROUP_COL, MODE_COL]


def run(
    input_path: str,
    output_path: str,
    name_column: str | None,
    cache_path: str,
    workers: int,
) -> None:
    import io

    text = _read_text(input_path)
    f = io.StringIO(text)
    reader = csv.DictReader(f)
    if not reader.fieldnames:
        raise SystemExit('CSV 无表头')
    fieldnames_in = list(reader.fieldnames)
    rows = list(reader)

    col = (name_column or '').strip() or _detect_name_column(fieldnames_in)
    if col not in fieldnames_in:
        raise SystemExit(f'找不到列 {col!r}，当前表头: {fieldnames_in[:12]}...')

    api_key = os.getenv('HOTEL_API_KEY', '').strip()
    if not api_key:
        raise SystemExit('请设置环境变量 HOTEL_API_KEY（或在 .env 中配置）')

    workers = max(1, min(int(workers), 32))
    cache = AnnotationCache(cache_path)

    order_keys: list[str] = []
    seen: set[str] = set()
    for row in rows:
        key = _norm_cache_key(str(row.get(col) or ''))
        if not key or key in seen:
            continue
        seen.add(key)
        order_keys.append(key)

    total = len(order_keys)
    if total == 0:
        raise SystemExit('没有可用的酒店名称（所选列为空）')

    desc_only_name = '（无简介，仅根据酒店名称推断）'
    results: dict[str, dict[str, str]] = {}
    counter_lock = threading.Lock()
    completed = [0]

    print(
        f'输入: {input_path}\n'
        f'名称列: {col}\n'
        f'去重后请求数: {total}\n'
        f'并发: {workers}\n'
        f'缓存: {cache_path}\n'
        f'模型: {os.getenv("HOTEL_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL}'
    )

    def task(cache_key: str) -> tuple[str, dict[str, str]]:
        cached = cache.get(cache_key)
        if cached is not None:
            with counter_lock:
                completed[0] += 1
                n = completed[0]
            print(f'  [{n}/{total}]（缓存） {cache_key[:56]}')
            return cache_key, cached
        ann = annotate_hotel_info(cache_key, desc_only_name, api_key=api_key)
        cache.set(cache_key, ann)
        with counter_lock:
            completed[0] += 1
            n = completed[0]
        print(f'  [{n}/{total}] {cache_key[:56]}')
        return cache_key, ann

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(task, k) for k in order_keys]
        it = as_completed(futures)
        if tqdm is not None:
            it = tqdm(it, total=len(futures), desc='LLM', unit='家')
        for fut in it:
            k, ann = fut.result()
            results[k] = ann

    out_fields = _output_fieldnames(fieldnames_in)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or '.', exist_ok=True)
    with open(output_path, 'w', newline='', encoding='utf-8-sig') as out_f:
        w = csv.DictWriter(out_f, fieldnames=out_fields, extrasaction='ignore')
        w.writeheader()
        for row in rows:
            key = _norm_cache_key(str(row.get(col) or ''))
            ann = results.get(key) or (cache.get(key) if key else None)
            line = {k: row.get(k, '') for k in out_fields}
            if ann:
                g = ann.get('group') or '--'
                m = ann.get('mode') or '--'
                line[GROUP_COL] = g
                line[MODE_COL] = m
            else:
                line.setdefault(GROUP_COL, '')
                line.setdefault(MODE_COL, '')
            w.writerow(line)

    print(f'已写入: {output_path}（共 {len(rows)} 行）')


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description='CSV 酒店名称 → LLM 补全集团 / 运营模式')
    p.add_argument('input_csv', help='输入 CSV 路径')
    p.add_argument(
        '-o',
        '--output',
        required=True,
        help='输出 CSV 路径',
    )
    p.add_argument(
        '--name-column',
        default='',
        help='酒店名称所在列名（默认自动识别：酒店名称、名称等，否则取第一列）',
    )
    p.add_argument(
        '--cache',
        default=os.path.join(SCRIPT_DIR, 'csv_ai_cache.json'),
        help='标注缓存 JSON（默认脚本目录 csv_ai_cache.json）',
    )
    p.add_argument(
        '--workers',
        type=int,
        default=int(os.getenv('HOTEL_LLM_WORKERS', '5')),
        help='并发数（默认 HOTEL_LLM_WORKERS 或 5）',
    )
    args = p.parse_args(argv)

    if not os.path.isfile(args.input_csv):
        print(f'[ERROR] 文件不存在: {args.input_csv}', file=sys.stderr)
        sys.exit(1)

    try:
        run(
            args.input_csv,
            args.output,
            args.name_column or None,
            args.cache,
            args.workers,
        )
    except SystemExit:
        raise
    except Exception as e:
        print(f'[ERROR] {e}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
