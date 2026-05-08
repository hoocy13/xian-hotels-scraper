"""
阶段1（可选）：Playwright 监听列表 XHR/Fetch 响应中的 hotelList JSON，
通过滚动触发加载，避免依赖分页按钮。

user_data_dir 默认与主脚本 DrissionPage 共用 ctrip_combined_profile（登录态互通）。

首次使用请执行: pip install playwright；阶段1/2 共用登录目录时请使用本机 Google Chrome（与 playwright install chromium 内置内核不同）。
"""

from __future__ import annotations

import os
import random
import time

from room_list_pricing import (
    extract_base_room_price_from_room_list,
    hotel_display_name_from_list_item,
    hotel_star_from_list_item,
    room_list_from_hotel_item,
)


def _deep_collect_hotel_lists(node, depth: int = 0, out=None):
    """在任意嵌套 JSON 中收集名为 hotelList 的列表（首屏接口有时不在 data.hotelList）。"""
    if out is None:
        out = []
    if depth > 14:
        return out
    if isinstance(node, dict):
        hl = node.get('hotelList')
        if isinstance(hl, list) and hl:
            out.append(hl)
        for v in node.values():
            _deep_collect_hotel_lists(v, depth + 1, out)
    elif isinstance(node, list):
        for item in node[:80]:
            _deep_collect_hotel_lists(item, depth + 1, out)
    return out


def _release_profile_singleton_lock(user_data: str) -> None:
    """Playwright 退出后可能残留 SingletonLock；短暂等待后删除，便于 DrissionPage 打开同一目录。"""
    time.sleep(2.5)
    lock = os.path.join(user_data, 'SingletonLock')
    try:
        if os.path.lexists(lock):
            os.remove(lock)
    except OSError:
        pass


# 与 xian_hotels_scraper discover_hotels_from_hotel_cards 对齐，在浏览器内执行（补 XHR 漏掉的首批懒渲染卡片）
_PLAYWRIGHT_HOTEL_CARD_DOM_JS = """
(requireFive) => {
    const skip = new Set(['查看详情','详情','预订','立即预订','了解更多','登录以查看']);
    const sel = '.hotel-card, [data-testid="hotel-card"]';
    const cards = Array.from(document.querySelectorAll(sel));
    const out = [];
    for (const card of cards) {
        let hid = card.id;
        if (!hid || !/^\\d+$/.test(String(hid))) {
            const rc = card.querySelector('.right-card');
            hid = rc && rc.getAttribute('data-offline-hotelid');
        }
        if (!hid || !/^\\d+$/.test(String(hid))) continue;
        const nameEl = card.querySelector('.hotelName');
        let name = nameEl ? (nameEl.innerText || '').trim() : '';
        if (name.length < 4 || skip.has(name)) continue;
        const diamonds = card.querySelectorAll('.hotelStar i.ic_diamond');
        const nD = diamonds.length;
        let star = '';
        if (nD > 0) star = nD + '钻';
        if (requireFive) {
            if (nD < 5) continue;
        }
        let price = null;
        const pe = card.querySelector('.room-price .sale') || card.querySelector('.sale');
        if (pe) {
            const m = (pe.innerText || '').replace(/[,¥￥\\s]/g, '').match(/(\\d{2,5})/);
            if (m) price = m[1];
        }
        out.push({ hotel_id: String(hid), name, price, star });
    }
    return out;
}
"""


def collect_hotel_ids_playwright_network(
    target_url: str,
    *,
    script_dir: str,
    target_unique_ids: int | None,
    user_data_dir: str | None = None,
    chrome_executable: str | None = None,
    max_scroll_rounds: int = 120,
    no_growth_break: int = 10,
    scroll_pixels: int = 800,
    settle_seconds: float = 12.0,
    reload_after_settle: bool = True,
    reload_settle_seconds: float | None = None,
    list_require_five_diamonds_on_card: bool = False,
) -> list[dict]:
    """
    返回 [{'hotel_id': str, 'name': ''}, ...]（顺序为首次出现顺序）。
    target_unique_ids 为 None 时表示尽量多抓，由「无增长」轮数终止。
    user_data_dir：Chromium 用户数据目录；未传时使用 script_dir/ctrip_combined_profile。
    chrome_executable：本机 chrome.exe 路径；与阶段2 DrissionPage 一致才能共用登录 Cookie。
    reload_after_settle：首屏 hotelList 常在登录前发出或监听器就绪前错过；settle 结束后再 reload 可强制重放接口。
    reload_settle_seconds：reload 后再等待秒数；默认按 settle_seconds 推算（约 4～10 秒）。
    list_require_five_diamonds_on_card：为 True 时仅保留卡片上可见 5 颗钻（与 DrissionPage 阶段1 一致）。
    """
    from playwright.sync_api import sync_playwright

    user_data = user_data_dir or os.path.join(script_dir, 'ctrip_combined_profile')
    os.makedirs(user_data, exist_ok=True)

    state: dict = {'ids': set(), 'order': [], 'by_id': {}}

    def add_hotel_id(raw) -> None:
        if raw is None:
            return
        hid = str(raw).strip()
        if not hid.isdigit():
            return
        if hid not in state['ids']:
            state['ids'].add(hid)
            state['order'].append(hid)

    def merge_hotel_record(
        hid: str,
        name: str,
        base_price,
        base_room_name: str,
        star: str | None = None,
    ) -> None:
        """同一酒店多次响应：保留更低 base_price；名称取长文本；星级取长文案。"""
        if not hid or not hid.isdigit():
            return
        by_id = state['by_id']
        e = by_id.setdefault(hid, {})
        if name and len(name) > len((e.get('name') or '')):
            e['name'] = name
        if star:
            s = star.strip()
            old_s = (e.get('star_rating') or '').strip()
            if s and (len(s) > len(old_s) or not old_s):
                e['star_rating'] = s
        if base_price is None:
            return
        try:
            new_i = int(str(base_price))
        except ValueError:
            return
        if new_i <= 0:
            return
        old = e.get('base_price')
        brn = (base_room_name or '').strip()
        if old is None:
            e['base_price'] = str(new_i)
            e['base_room_name'] = brn
            e['price'] = str(new_i)
            return
        try:
            if int(old) > new_i:
                e['base_price'] = str(new_i)
                e['base_room_name'] = brn
                e['price'] = str(new_i)
        except ValueError:
            pass

    def _apply_hotel_list_batch(hotels: list) -> int:
        """处理单个 hotelList 数组，返回本批新增的唯一 id 数。"""
        before = len(state['ids'])
        for hotel in hotels:
            if not isinstance(hotel, dict):
                continue
            hid = None
            hi = hotel.get('hotelInfo')
            if isinstance(hi, dict):
                sm = hi.get('summary')
                if isinstance(sm, dict):
                    hid = sm.get('hotelId')
            if hid is None:
                hid = hotel.get('hotelId') or hotel.get('masterHotelId')
            hid_str = str(hid).strip() if hid is not None else ''
            room_list = room_list_from_hotel_item(hotel)
            bp, brn = (
                extract_base_room_price_from_room_list(room_list)
                if room_list
                else (None, None)
            )
            nm = hotel_display_name_from_list_item(hotel)
            st = hotel_star_from_list_item(hotel)
            add_hotel_id(hid)
            if hid_str.isdigit():
                merge_hotel_record(hid_str, nm, bp, brn or '', st or None)
        return len(state['ids']) - before

    def extract_hotels_from_payload(data: dict) -> None:
        batches: list[list] = []
        inner = data.get('data')
        if isinstance(inner, dict):
            hl = inner.get('hotelList')
            if isinstance(hl, list) and hl:
                batches.append(hl)
        hl = data.get('hotelList')
        if isinstance(hl, list) and hl and hl not in batches:
            batches.append(hl)
        if not batches:
            for lst in _deep_collect_hotel_lists(data):
                if lst and lst not in batches:
                    batches.append(lst)
        if not batches:
            return
        before = len(state['ids'])
        for hotels in batches:
            _apply_hotel_list_batch(hotels)
        if len(state['ids']) > before:
            print(f'  [Playwright] 本响应解析批次后，唯一 hotelId: {len(state["ids"])}')

    def merge_from_dom_cards(page, label: str) -> int:
        """从列表 DOM 合并 hotelId（补监听漏掉的首批/懒加载卡片）。返回本次新增唯一 id 数。"""
        try:
            rows = page.evaluate(_PLAYWRIGHT_HOTEL_CARD_DOM_JS, list_require_five_diamonds_on_card)
        except Exception:
            return 0
        if not isinstance(rows, list):
            return 0
        before = len(state['ids'])
        # 首屏 DOM 应排在前面；reload/滚动后出现的新卡片追加在后，避免顺序变成「先监听到的后排 hotel」
        prepend_mode = label.startswith('首屏')
        new_dom_order: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            hid = (row.get('hotel_id') or '').strip()
            if not hid.isdigit():
                continue
            name = (row.get('name') or '').strip()
            pr = row.get('price')
            bp = None
            if pr is not None and str(pr).strip().isdigit():
                bp = str(int(str(pr).strip()))
            st = (row.get('star') or row.get('star_rating') or '').strip() or None
            is_new = hid not in state['ids']
            if is_new:
                state['ids'].add(hid)
                new_dom_order.append(hid)
            merge_hotel_record(hid, name, bp, '', st)
        if new_dom_order:
            nd_set = set(new_dom_order)
            if prepend_mode:
                state['order'] = new_dom_order + [x for x in state['order'] if x not in nd_set]
            else:
                for hid in new_dom_order:
                    if hid not in state['order']:
                        state['order'].append(hid)
        added = len(state['ids']) - before
        if added:
            print(f'  [Playwright] DOM({label}) 新增 {added} 个 hotelId，累计唯一 {len(state["ids"])}')
        return added

    def handle_response(response) -> None:
        try:
            if response.status != 200:
                return
            url = response.url or ''
            if 'ctrip.com' not in url.lower():
                return
            ul = url.lower().replace('_', '')
            url_signal = (
                'hotellist' in ul
                or 'hotelshopping' in ul
                or 'hotel/list' in ul
                or 'gethotel' in ul
                or 'domestichotel' in ul
                or 'hotelproduct' in ul
                or 'hotelshop' in ul
                or 'restapi' in ul
            )
            ct = (response.headers.get('content-type') or '').lower()
            looks_html = 'text/html' in ct and 'json' not in ct
            if looks_html:
                return
            try:
                data = response.json()
            except Exception:
                return
            if not isinstance(data, dict):
                return
            inner_d = data.get('data') if isinstance(data.get('data'), dict) else {}
            has_hotel_list = (
                isinstance(inner_d.get('hotelList'), list)
                or isinstance(data.get('hotelList'), list)
                or bool(_deep_collect_hotel_lists(data))
            )
            # URL 像列表接口则尝试解析（偶有嵌套字段不在顶层）；否则须有 hotelList 线索避免误扫无关 JSON
            if not has_hotel_list and not url_signal:
                return
            extract_hotels_from_payload(data)
        except Exception:
            pass

    goal = target_unique_ids if target_unique_ids is not None else 99999

    print('\n[阶段1/Playwright] XHR 监听 + 列表 DOM(.hotel-card) 双通道（补首批约几十家常监听不到的情况）')
    print(f'  用户数据目录: {user_data}（列表页如需登录请在本窗口完成）')
    print(f'  目标唯一 hotelId 数量: {goal}（MAX_HOTELS）；最多滚动 {max_scroll_rounds} 轮')

    base_kw = dict(
        user_data_dir=user_data,
        headless=False,
        viewport={'width': 1440, 'height': 900},
        args=[
            '--disable-blink-features=AutomationControlled',
            # 避免磁盘缓存命中导致部分 XHR 不经网络层、监听时序与首屏列表错位
            '--disable-http-cache',
        ],
    )

    with sync_playwright() as p:
        context = None
        exe = (chrome_executable or '').strip().strip('"')
        if exe and os.path.isfile(exe):
            try:
                context = p.chromium.launch_persistent_context(
                    executable_path=exe,
                    **base_kw,
                )
                print(f'  [Playwright] 使用 Chrome (executable_path): {exe}')
            except Exception as e:
                print(f'  [Playwright] executable_path 启动失败，尝试 channel=chrome: {e}')
        if context is None:
            try:
                context = p.chromium.launch_persistent_context(channel='chrome', **base_kw)
                print('  [Playwright] 使用 channel=chrome')
            except Exception as e:
                print(f'  [WARN] channel=chrome 失败: {e}')
        if context is None:
            print(
                '  [WARN] 使用 Playwright 内置 Chromium；与 DrissionPage 共用 ctrip_combined_profile 时，'
                '阶段2 通常无法继承登录。请安装 Google Chrome 或设置 CTRIP_CHROME_PATH。'
            )
            context = p.chromium.launch_persistent_context(**base_kw)

        # 挂在 Context 上，避免仅 page 级遗漏 iframe / 子帧 / 多 Tab 的列表接口
        context.on('response', handle_response)

        page = context.pages[0] if context.pages else context.new_page()

        page.goto(target_url, wait_until='domcontentloaded', timeout=90000)
        time.sleep(settle_seconds)
        merge_from_dom_cards(page, '首屏 settle 后')

        if reload_after_settle:
            print('  [Playwright] 登录等待结束，刷新列表页以补抓首屏 hotelList 接口…')
            try:
                page.reload(wait_until='domcontentloaded', timeout=90000)
            except Exception as e:
                print(f'  [Playwright] reload 失败，继续滚动: {e}')
            if reload_settle_seconds is not None:
                rs = float(reload_settle_seconds)
            else:
                rs = min(10.0, max(4.0, float(settle_seconds) * 0.45))
            time.sleep(rs)
            try:
                page.evaluate('window.scrollTo(0, 0)')
                time.sleep(0.35)
                page.evaluate(f'window.scrollBy(0, {min(480, int(scroll_pixels))})')
                time.sleep(0.9)
            except Exception:
                pass
            merge_from_dom_cards(page, 'reload 后')

        stagnant = 0
        last_count = 0
        for rnd in range(max_scroll_rounds):
            if len(state['ids']) >= goal:
                print(f'  [Playwright] 已达目标数量，停止滚动（轮次 {rnd}）')
                break
            try:
                page.evaluate(f'window.scrollBy(0, {int(scroll_pixels)})')
            except Exception as e:
                print(f'  [Playwright] 滚动异常，结束: {e}')
                break

            time.sleep(random.uniform(2.0, 3.0))

            merge_from_dom_cards(page, f'滚动第 {rnd + 1} 轮')

            if len(state['ids']) <= last_count:
                stagnant += 1
                if stagnant >= no_growth_break:
                    print(f'  [Playwright] 连续 {no_growth_break} 轮无新增 ID，停止滚动')
                    break
            else:
                stagnant = 0
                last_count = len(state['ids'])

        try:
            context.close()
        except Exception:
            pass
        _release_profile_singleton_lock(user_data)

    items = []
    for hid in state['order']:
        m = state['by_id'].get(hid, {})
        bp = (m.get('base_price') or '').strip()
        items.append({
            'hotel_id': hid,
            'name': (m.get('name') or '').strip(),
            'star_rating': (m.get('star_rating') or '').strip(),
            'base_price': bp,
            'base_room_name': (m.get('base_room_name') or '').strip(),
            'price': (m.get('price') or bp).strip(),
        })
    if target_unique_ids is not None:
        items = items[:target_unique_ids]
    print(f'  [Playwright] 阶段1 结束，唯一 hotelId 共 {len(items)} 个')
    return items
