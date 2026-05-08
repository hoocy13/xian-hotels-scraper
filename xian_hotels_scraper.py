"""
西安高星级酒店数据爬虫 - 携程数据采集
目标: 抓取西安市5钻/星|豪华酒店，输出 CSV（UTF-8 BOM）。

流程:
  阶段1 — 默认 Playwright：监听含 hotelList 的接口 + 滚动；用户目录 ctrip_combined_profile（与阶段2 共用），
          settle 后可 reload 补首屏；Chrome 路径与阶段2 一致（CTRIP_CHROME_PATH）。
          USE_PLAYWRIGHT_NETWORK_PHASE1=False 时改为 DrissionPage 列表 .hotel-card + 翻页（同一浏览器接着跑阶段2）。
  阶段2 — DrissionPage 共用 ctrip_combined_profile；监听 getHotelRoomListInland 等补会员价；正文解析地址/开业等。
          「所属酒店集团」不由本阶段规则写入。
  阶段2.5 — 可选：HOTEL_API_KEY + DeepSeek（hotel_llm_annotate）补全 brand / operation；缓存 ai_cache.json。
  阶段3 — hotel_to_phase3_csv_row 写出西安高星级酒店数据.csv。

仅重做详情: SKIP_PHASE1=True，读取 hotel_ids.json；须已是登录态。

依赖: pip install -r requirements.txt；Playwright 阶段需 playwright install chromium；详情阶段推荐本机 Chrome。
"""

import csv
import json
import socket
import time
import re
import os
import sys
from datetime import datetime
from urllib.parse import urlparse, parse_qsl, urlencode, unquote

try:
    from DrissionPage import ChromiumPage, ChromiumOptions
except ImportError:
    print('请先安装 DrissionPage: pip install DrissionPage')
    sys.exit(1)

try:
    from playwright_list_collect import collect_hotel_ids_playwright_network
except ImportError:
    collect_hotel_ids_playwright_network = None

from room_list_pricing import (
    extract_base_room_price_from_room_list,
    room_list_from_inland_api_payload,
)


# ============================================================
# 配置
# ============================================================
# 与浏览器地址栏一致（含 5 钻/星、豪华等 listFilters，勿随意删减）
TARGET_URL = (
    'https://hotels.ctrip.com/hotels/list?flexType=1&fixedDate=0&cityId=10&provinceId=12'
    '&countryId=1&cityName=%E8%A5%BF%E5%AE%89&destName=%E8%A5%BF%E5%AE%89&searchType=CT'
    '&checkin=2026-05-14&checkout=2026-05-15&crn=1'
    '&listFilters=29~1*29*1~1*2%2C16~5*16*5%2C17~1*17*1%2C75~TAG_495*75*495%2C80~2*80*2'
    '&curr=CNY&locale=zh-CN&old=1&v2_mod=32&v2_version=E&v2_mod=32&v2_version=E'
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(SCRIPT_DIR, '.env'))
except ImportError:
    pass

OUTPUT_CSV = os.path.join(SCRIPT_DIR, '西安高星级酒店数据.csv')
HOTEL_IDS_FILE = os.path.join(SCRIPT_DIR, 'hotel_ids.json')
SCREENSHOT_DIR = os.path.join(SCRIPT_DIR, 'screenshots')
# Playwright（阶段1）与 DrissionPage（阶段2）共用同一 Chromium 用户数据目录，登录态互通
CTRIP_COMBINED_PROFILE = os.path.join(SCRIPT_DIR, 'ctrip_combined_profile')
BROWSER_USER_DATA = CTRIP_COMBINED_PROFILE


def resolve_ctrip_chrome_executable():
    """
    统一阶段1/2 的浏览器内核。若阶段1 用了 Playwright 内置 Chromium、阶段2 用系统 Chrome，
    共用同一 user_data 时 Cookie 往往无法继承。优先使用本机 Google Chrome。
    可通过环境变量 CTRIP_CHROME_PATH 指定 chrome.exe 绝对路径。
    """
    p = os.getenv('CTRIP_CHROME_PATH', '').strip().strip('"')
    if p and os.path.isfile(p):
        return p
    for c in (
        os.path.expandvars(r'%ProgramFiles%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(r'%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe'),
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    ):
        if c and os.path.isfile(c):
            return c
    return None


def pick_free_listen_port():
    """为本机 Chrome 调试端口绑定随机可用端口（DrissionPage 连接用）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


MAX_PAGES = 30          # DrissionPage 列表方案时最大翻页数（Playwright 方案主要靠滚动）
# 列表页搜索约 101 家，但接口/DOM 可能混入额外 hotelId；设上限 150 防止无限膨胀；仅需精确 101 可事后按页面核对删行
MAX_HOTELS = 150
SCROLL_TIMES = 3        # 每页滚动次数（开启 LIST_RELOAD_AFTER_SCROLL 时宜小，更多酒店靠翻页）
SCROLL_INTERVAL = 1.5   # 滚动间隔秒数
DETAIL_VISIT = True     # 是否逐个访问详情页补充数据
# True：跳过列表，直接读 HOTEL_IDS_FILE 做阶段2（适合阶段1已跑完）
SKIP_PHASE1 = False
# True：阶段1 用 Playwright 监听 hotelList 接口 + 滚动（不点击分页）；False 用 DrissionPage DOM 方案
USE_PLAYWRIGHT_NETWORK_PHASE1 = True
# Playwright 阶段1：滚动参数（无新增 ID 连续若干轮则停止；上限 MAX_HOTELS 时需略放宽）
PLAYWRIGHT_MAX_SCROLL_ROUNDS = 220
PLAYWRIGHT_NO_GROWTH_BREAK = 16
PLAYWRIGHT_SCROLL_PIXELS = 800
PLAYWRIGHT_SETTLE_SECONDS = 12.0
# True：settle（扫码登录）结束后 page.reload()，强制列表接口重放，避免首屏漏抓；False 关闭
PLAYWRIGHT_RELOAD_AFTER_SETTLE = True
# reload 后再等待秒数；None 表示自动（约 max(4, settle×0.45)，上限 10）
PLAYWRIGHT_RELOAD_SETTLE_SECONDS = None
# 携程列表滚到底常会改内部筛选（只剩「酒店」）。True：滚动后强制用 TARGET 参数刷新列表以恢复 5 钻/豪华（会抵消懒加载，请把 SCROLL_TIMES 调小并多用翻页）
LIST_RELOAD_AFTER_SCROLL = True
# 仅采集列表卡片 DOM 上可见「5 颗钻」的酒店（对齐「5钻/星」筛选，避免混入全季/美居等）
LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD = True
# 阶段3 前是否用大模型补全「所属酒店集团」「运营模式」（需 HOTEL_API_KEY；DISABLE_HOTEL_LLM=1 关闭）
ENABLE_HOTEL_LLM_ANNOTATE = os.getenv('DISABLE_HOTEL_LLM', '').strip().lower() not in ('1', 'true', 'yes')

# ---------- 阶段2 详情页耗时（调小加快跑批，过大触发风控概率上升；字段缺失时可适当加大）----------
# getHotelRoomListInland：整页最长等待（秒）
DETAIL_INLAND_TIMEOUT_SEC = 26
# 每条监听包最长等待；略短可更快进入下一轮滚动触发
DETAIL_INLAND_PACKET_WAIT_SEC = 2.2
# True：解析到首个有效会员基础价即停止监听（更快；若需「多响应取最低价」改为 False）
DETAIL_INLAND_STOP_AFTER_FIRST_PRICE = True
# 打开详情后 doc_loaded 超时
DETAIL_DOC_LOAD_TIMEOUT_SEC = 14
# 拿到接口价之后：等待正文渲染 / 关弹窗 / 滚动懒加载
DETAIL_POST_CAPTURE_SLEEP_SEC = 0.65
DETAIL_SCROLL_ROUNDS = 2
DETAIL_SCROLL_PAUSE_SEC = 0.18
DETAIL_AFTER_SCROLL_TOP_SLEEP_SEC = 0.4
# 两家酒店之间的间隔；每 N 家再多歇 DETAIL_REST_SECONDS（抗风控）；N=0 表示不要周期性长休
DETAIL_INTER_HOTEL_SLEEP_SEC = 0.75
DETAIL_REST_EVERY_N_HOTELS = 18
DETAIL_REST_SECONDS = 2.0

# Excel（中文版）双击打开时通常按逗号分列；Tab 易被当成单列
CSV_DELIMITER = ','
CSV_QUOTING = csv.QUOTE_MINIMAL

# 阶段3 表头（与 writerow 列顺序一致；KeyboardInterrupt 分支共用，避免未赋值变量）
CSV_HEADERS = [
    '序号', '酒店名称', '酒店星级', '所在区域/详细地址', '开业时间', '装修时间',
    '房间数（间）', '房间数数据来源', '所属酒店集团',
    '基础房型价格（元）', '运营模式（委托运营/加盟/特许经营）',
]


def sanitize_address_field(raw: str) -> str:
    """去掉「显示地图」等地图入口误捕获文案，供 CSV「所在区域/详细地址」列使用。"""
    s = (raw or '').strip()
    if not s:
        return ''
    noise_whole = frozenset({'显示地图', '查看地图', '点击查看地图', '地图'})
    if s in noise_whole:
        return ''
    s = re.sub(r'(?:显示地图|查看地图|点击查看地图)\s*$', '', s)
    s = re.sub(r'^\s*(?:显示地图|查看地图)\s*', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    if s in noise_whole:
        return ''
    return s


def hotel_to_phase3_csv_row(idx: int, hotel: dict) -> list:
    """阶段3 单行：与 CSV_HEADERS 顺序一致。"""
    addr = sanitize_address_field(str(hotel.get('address', '') or ''))
    area = sanitize_address_field(str(hotel.get('area', '') or ''))
    address = addr if addr else area
    return [
        idx,
        hotel.get('name', ''),
        str(hotel.get('star_rating') or hotel.get('hotel_star') or '').strip(),
        address,
        hotel.get('open_year') or hotel.get('opening_year', ''),
        hotel.get('renov_year') or hotel.get('renovation_year', ''),
        hotel.get('rooms') or hotel.get('room_count', ''),
        '携程',
        hotel.get('brand', ''),
        hotel.get('base_price') or hotel.get('price', ''),
        hotel.get('operation', ''),
    ]


TEXT_FALLBACK_DENY = frozenset({
    '上榜酒店', '酒店公寓', '豪华酒店', '高档酒店', '精品酒店', '度假酒店',
    '查看详情', '详情', '预订', '立即预订',
})

LINK_SKIP_NAMES = frozenset({'查看详情', '详情', '预订', '了解更多', '立即预订', '登录以查看'})

# 列表区域根节点（你提供的 XPath）：在其下查找 div.hotel-card，比全局搜 class 更不易误匹配页脚等
# 建议后续改版式时优先贴「外层 HTML」或 stable class（如 hotel-card、hotelName），完整 XPath 易随层级失效
LIST_HOTEL_CARDS_ROOT_XPATH = (
    '/html/body/div[3]/div[2]/div[2]/div[2]/div[3]/div[1]/div[1]/div'
)

# 兜底：旧版列表行 XPath（若 .hotel-card 未命中时再尝试按行拆价格）
LIST_CARD_ROWS_PARENT_XPATH = (
    '/html/body/div[3]/div[2]/div[2]/div[2]/div[3]/div[1]/div[1]/div/div[2]/div[2]/div[2]'
)


def detail_url_for_hotel_id(hotel_id):
    return f'https://hotels.ctrip.com/hotels/{hotel_id}.html'


def save_phase1_hotel_ids(items):
    """阶段1结果：仅列表卡片得到的 hotelId（及可选列表页名称），供阶段2或人工核对"""
    payload = {
        'collected_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'target_url': TARGET_URL,
        'items': items,
    }
    with open(HOTEL_IDS_FILE, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f'  已写入酒店 ID 列表: {HOTEL_IDS_FILE}（共 {len(items)} 条）')


def load_phase1_hotel_ids():
    """读取阶段1保存的 JSON，返回 [{'hotel_id','name'}, ...]"""
    if not os.path.isfile(HOTEL_IDS_FILE):
        print(f'[ERROR] 未找到 {HOTEL_IDS_FILE}，请先运行阶段1（SKIP_PHASE1=False）')
        return []
    with open(HOTEL_IDS_FILE, encoding='utf-8') as f:
        data = json.load(f)
    items = data.get('items')
    if isinstance(items, list) and items:
        out = []
        for it in items:
            if isinstance(it, dict) and it.get('hotel_id'):
                bp = (it.get('base_price') or '').strip()
                pr = (it.get('price') or bp).strip()
                out.append({
                    'hotel_id': str(it['hotel_id']),
                    'name': (it.get('name') or '').strip(),
                    'star_rating': (it.get('star_rating') or '').strip(),
                    'base_price': bp,
                    'base_room_name': (it.get('base_room_name') or '').strip(),
                    'price': pr,
                })
        return out
    ids = data.get('hotel_ids')
    if isinstance(ids, list):
        return [{'hotel_id': str(x), 'name': ''} for x in ids if str(x).isdigit()]
    return []


# ============================================================
# 浏览器初始化
# ============================================================
def create_browser():
    """启动 DrissionPage：user_data_path 与阶段1 Playwright 共用 ctrip_combined_profile。
    必须与阶段1 使用同一 Chrome 可执行文件，登录 Cookie 才能继承。

    注意：DrissionPage 在 is_auto_port 为 True 时会用临时目录覆盖 user_data_path，
    导致永远无法读到 ctrip_combined_profile。此处关闭 auto_port，改用固定空闲端口。"""
    co = ChromiumOptions()
    # 关闭 ini 里可能开启的 auto_port，否则会替换掉下面的用户数据目录
    co.auto_port(False)
    os.makedirs(BROWSER_USER_DATA, exist_ok=True)
    co.set_user_data_path(BROWSER_USER_DATA)
    co.set_user('Default')
    chrome_exe = resolve_ctrip_chrome_executable()
    if chrome_exe:
        try:
            co.set_browser_path(chrome_exe)
            print(f'  [DrissionPage] 使用 Chrome: {chrome_exe}')
        except Exception as e:
            print(f'  [WARN] set_browser_path 失败，使用默认浏览器: {e}')
    else:
        print(
            '  [WARN] 未找到 Google Chrome（可设置 CTRIP_CHROME_PATH）。'
            '若阶段1 使用 Playwright 内置 Chromium，阶段2 可能显示未登录。'
        )
    co.set_local_port(pick_free_listen_port())
    print(f'  [DrissionPage] 用户数据目录: {BROWSER_USER_DATA}')
    co.set_argument('--start-maximized')
    co.set_argument('--disable-blink-features=AutomationControlled')
    co.set_argument('--disable-infobars')
    co.set_argument('--no-first-run')
    co.set_argument('--no-default-browser-check')
    co.set_user_agent(
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/131.0.0.0 Safari/537.36'
    )
    return ChromiumPage(co)


# ============================================================
# 辅助函数
# ============================================================
def safe_text(el):
    """安全获取元素文本"""
    try:
        return el.text.strip() if el else ''
    except:
        return ''


def safe_attr(el, attr):
    """安全获取元素属性"""
    try:
        return el.attr(attr) if el else ''
    except:
        return ''


def page_plain_text(page):
    """获取页面可见文本（ChromiumPage 无 page.text 属性）"""
    try:
        t = page.run_js('return document.body ? document.body.innerText : ""')
        if t is not None and str(t).strip():
            return str(t)
    except Exception:
        pass
    try:
        html = page.html
        if html:
            return re.sub(r'<[^>]+>', ' ', html)
    except Exception:
        pass
    return ''


def detail_page_merged_text(page):
    """详情页合并多路文本（SPA/懒加载时单一路径常为空）"""
    chunks = []
    try:
        t = page.run_js('return document.body ? document.body.innerText : ""')
        if t and len(str(t).strip()) > 40:
            chunks.append(str(t))
    except Exception:
        pass
    for sel in (
        'css:main',
        'css:[class*="HotelDetail"]',
        'css:[class*="hotel-detail"]',
        'css:[class*="detail_main"]',
        'css:[class*="baseInfo"]',
        'css:[class*="introduction"]',
        'css:[class*="hotelAddress"]',
        'css:[class*="basic"]',
    ):
        try:
            el = page.ele(sel, timeout=0.25)
            if el:
                tx = safe_text(el)
                if len(tx) > 60:
                    chunks.append(tx)
        except Exception:
            pass
    try:
        html = page.html or ''
        if len(html) > 600:
            plain = re.sub(r'<script[^>]*>[\s\S]*?</script>', ' ', html, flags=re.I)
            plain = re.sub(r'<style[^>]*>[\s\S]*?</style>', ' ', plain, flags=re.I)
            plain = re.sub(r'<[^>]+>', ' ', plain)
            plain = re.sub(r'\s+', ' ', plain)
            if len(plain) > 150:
                chunks.append(plain)
    except Exception:
        pass
    return '\n'.join(chunks)


def scroll_page(page, times=SCROLL_TIMES, interval=SCROLL_INTERVAL):
    """逐步滚动页面，触发懒加载"""
    last_height = 0
    for i in range(times):
        page.scroll.to_bottom()
        time.sleep(interval)
        # 检测是否到达底部
        try:
            curr_height = page.run_js('return document.documentElement.scrollHeight')
            if curr_height == last_height:
                break
            last_height = curr_height
        except:
            pass
    print(f'    页面滚动完成')


def element_has_layout(page, el):
    """元素是否在视口内有宽高（过滤占位/隐藏节点，避免误点）"""
    if not el:
        return False
    try:
        return bool(page.run_js(
            'var e=arguments[0]; if(!e) return false; var r=e.getBoundingClientRect(); '
            'return r.width>=2 && r.height>=2;',
            el
        ))
    except Exception:
        return True


def safe_click_element(page, el, desc=''):
    """scrollIntoView + 普通 click，失败则用 JS 触发点击（解决「该元素没有位置及大小」）"""
    if not el:
        return False
    try:
        page.run_js(
            'try{arguments[0].scrollIntoView({block:"center",inline:"nearest"});}catch(e){}',
            el,
        )
    except Exception:
        pass
    time.sleep(0.35)
    try:
        el.click()
        return True
    except Exception as e1:
        try:
            page.run_js(
                'var n=arguments[0]; if(n){ n.dispatchEvent('
                'new MouseEvent("click",{bubbles:true,cancelable:true,view:window})); }',
                el,
            )
            return True
        except Exception:
            print(f'  [WARN] {desc} 点击失败: {e1}')
            return False


def find_clickable_next_page(page):
    """分页「下一页」：不用笼统的 [class*="next"]，避免点到无尺寸元素"""
    selectors = [
        'xpath://a[contains(normalize-space(.),"下一页")]',
        'xpath://*[contains(@class,"pagination") or contains(@class,"Pagination")]'
        '//a[contains(.,"下一页")]',
        'xpath://li[contains(@class,"next") and not(contains(@class,"disabled"))]//a',
        'css:.next-page',
        'css:.pagination .next-page',
        'css:.pagination-next',
        'css:.page-next',
        'css:li.next-page a',
        'css:.hotel-pagination a.next',
        'css:.htl-pagination .next-page',
    ]
    for sel in selectors:
        try:
            el = page.ele(sel, timeout=0.5)
        except Exception:
            el = None
        if not el:
            continue
        cls = (safe_attr(el, 'class') or '').lower()
        if 'disable' in cls:
            continue
        try:
            par_cls = (safe_attr(el.parent(), 'class') or '').lower()
            if 'disable' in par_cls:
                continue
        except Exception:
            pass
        if element_has_layout(page, el):
            return el
    try:
        for el in page.eles('xpath://a[contains(.,"下一页")]'):
            cls = (safe_attr(el, 'class') or '').lower()
            if 'disable' in cls:
                continue
            if element_has_layout(page, el):
                return el
    except Exception:
        pass
    return None


def save_screenshot(page, name='screenshot'):
    """保存截图"""
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    path = os.path.join(SCREENSHOT_DIR, f'{name}_{int(time.time())}.png')
    try:
        page.get_screenshot(path=path, full_page=True)
        print(f'    截图已保存: {path}')
    except Exception as e:
        print(f'    截图失败: {e}')


def dismiss_popups(page):
    """关闭页面弹窗"""
    popup_selectors = [
        'css:.close-btn', 'css:.modal-close', 'css:[class*="close"]',
        'css:.dialog-close', 'css:.popup-close',
    ]
    for sel in popup_selectors:
        try:
            btn = page.ele(sel, timeout=0.5)
            if btn and btn.states.is_displayed:
                btn.click()
                time.sleep(0.5)
        except:
            pass


def capture_getHotelRoomListInland_prices(page, url, timeout_sec=None):
    """
    DrissionPage 监听 getHotelRoomListInland 响应，解析 roomList 得会员侧基础房型价。
    始终会发起一次 page.get(url) 打开详情页。
    """
    if timeout_sec is None:
        timeout_sec = DETAIL_INLAND_TIMEOUT_SEC
    listened = False
    try:
        if getattr(page.listen, 'listening', False):
            page.listen.pause(clear=True)
    except Exception:
        pass
    try:
        page.listen.start('getHotelRoomListInland')
        listened = True
    except Exception as e:
        print(f'    [WARN] getHotelRoomListInland 监听未启用: {e}')

    best_val = None
    best_name = None
    deadline = time.time() + timeout_sec
    pkt_wait = float(DETAIL_INLAND_PACKET_WAIT_SEC)
    try:
        page.get(url)
        try:
            page.wait.doc_loaded(timeout=max(8, int(DETAIL_DOC_LOAD_TIMEOUT_SEC)))
        except Exception:
            pass

        if not listened:
            return None, None

        while time.time() < deadline:
            pkt = page.listen.wait(timeout=pkt_wait, raise_err=False)
            if pkt is False:
                try:
                    page.scroll.down(450)
                    time.sleep(0.22)
                except Exception:
                    pass
                continue
            try:
                body = pkt.response.body
            except Exception:
                continue

            data = None
            if isinstance(body, dict):
                data = body
            elif isinstance(body, str):
                try:
                    data = json.loads(body)
                except Exception:
                    continue
            elif isinstance(body, (bytes, bytearray)):
                try:
                    data = json.loads(body.decode('utf-8', errors='ignore'))
                except Exception:
                    continue
            if not isinstance(data, dict):
                continue

            rl = room_list_from_inland_api_payload(data)
            if not rl:
                continue
            bp, brn = extract_base_room_price_from_room_list(rl, member_price_first=True)
            if not bp:
                continue
            try:
                vi = int(bp)
            except ValueError:
                continue
            if best_val is None or vi < best_val:
                best_val = vi
                best_name = brn
            if DETAIL_INLAND_STOP_AFTER_FIRST_PRICE and best_val is not None:
                break
    finally:
        if listened:
            try:
                page.listen.pause(clear=True)
            except Exception:
                pass

    if best_val is None:
        return None, None
    return str(best_val), (best_name or None)


def try_ctrip_login(page):
    """账号密码登录（凭据来自环境变量 CTRIP_PHONE / CTRIP_PASSWORD 或 .env，勿写入代码仓库）。"""
    phone = os.getenv('CTRIP_PHONE', '').strip()
    password = os.getenv('CTRIP_PASSWORD', '').strip()
    if not phone or not password:
        print('  [登录] 未配置 CTRIP_PHONE / CTRIP_PASSWORD，跳过自动登录（可复制 .env.example 为 .env）')
        return False
    print('  [登录] 尝试自动登录（账号密码）...')
    try:
        opened = False
        for sel in (
            'xpath://a[contains(.,"登录")][not(contains(.,"注册"))]',
            'xpath://span[contains(.,"登录")]',
            'text:登录',
        ):
            try:
                btn = page.ele(sel, timeout=1.2)
                if btn:
                    btn.click()
                    opened = True
                    time.sleep(1.5)
                    break
            except Exception:
                continue
        if not opened:
            print('  [登录] 未点开登录入口（可能已登录或页面结构变化）')
            return False

        for tab_txt in ('密码登录', '账号密码登录', '账号登录'):
            try:
                tab = page.ele(f'text:{tab_txt}', timeout=1)
                if tab:
                    tab.click()
                    time.sleep(0.6)
                    break
            except Exception:
                pass

        inp_phone = page.ele('css:input[type="tel"]', timeout=2)
        if not inp_phone:
            inp_phone = page.ele('css:input[name*="phone"]', timeout=1)
        if not inp_phone:
            inp_phone = page.ele('css:input[placeholder*="手机"]', timeout=1)
        inp_pwd = page.ele('css:input[type="password"]', timeout=2)

        if inp_phone:
            try:
                inp_phone.clear()
            except Exception:
                pass
            inp_phone.input(phone)
        if inp_pwd:
            try:
                inp_pwd.clear()
            except Exception:
                pass
            inp_pwd.input(password)

        sub = page.ele('css:button[type="submit"]', timeout=1.5)
        if not sub:
            sub = page.ele('xpath://button[contains(.,"登录")]', timeout=1)
        if sub:
            sub.click()
        time.sleep(5)
        dismiss_popups(page)
        print('  [登录] 已提交登录表单（若遇验证码需手动完成）')
        return True
    except Exception as e:
        print(f'  [登录] 自动登录异常: {e}')
        return False


def _target_query_dict():
    return dict(parse_qsl(urlparse(TARGET_URL).query, keep_blank_values=True))


def _decoded_list_filters(qdict):
    return unquote((qdict.get('listFilters') or ''))


def _target_list_filter_fragments():
    """TARGET_URL 里 listFilters 按逗号拆开，用于校验当前页是否丢条件"""
    lf = _decoded_list_filters(_target_query_dict())
    if not lf:
        return []
    return [p.strip() for p in lf.split(',') if len(p.strip()) > 4]


def _list_filters_match_target(cur_lf, tgt_lf):
    """当前 URL 的 listFilters 是否包含 TARGET 中每一段（顺序可不同）"""
    if not tgt_lf:
        return True
    if not cur_lf:
        return False
    if cur_lf == tgt_lf:
        return True
    for frag in _target_list_filter_fragments():
        if frag not in cur_lf:
            return False
    return True


def _current_browser_url(page):
    try:
        return page.url or ''
    except Exception:
        return ''


def merge_target_list_query_into_url(page):
    """将 TARGET_URL 中的查询键合并进当前列表 URL，保留分页等仅出现在当前 URL 的参数。"""
    cur = _current_browser_url(page)
    pc = urlparse(cur)
    tgt_q = _target_query_dict()
    cur_q = dict(parse_qsl(pc.query, keep_blank_values=True))
    for k, v in tgt_q.items():
        cur_q[k] = v
    new_query = urlencode(cur_q, safe='=+-*/.,~:_*%')
    return pc._replace(query=new_query).geturl()


def settle_list_page(page, seconds=None):
    """列表导航后等待脚本与筛选渲染（合并 URL 可能改写 query，完整 TARGET_URL 更可靠）"""
    try:
        page.wait.doc_loaded(timeout=25)
    except Exception:
        pass
    if seconds is None:
        seconds = 10 if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD else 5
    time.sleep(seconds)
    dismiss_popups(page)


def ensure_list_filters(page, current_page_num=1):
    """携程列表 SPA 翻页/滚动后常丢掉 listFilters；第 1 页用完整 TARGET_URL 避免合并编码损坏筛选参数"""
    cur = _current_browser_url(page)
    if not cur or 'hotels.ctrip.com' not in cur or '/hotels/list' not in cur:
        return
    tgt_lf = _decoded_list_filters(_target_query_dict())
    if not tgt_lf:
        return
    cur_q = dict(parse_qsl(urlparse(cur).query, keep_blank_values=True))
    cur_lf = _decoded_list_filters(cur_q)
    if _list_filters_match_target(cur_lf, tgt_lf):
        return
    print('  [筛选] 检测到 listFilters 与目标不一致，刷新列表以恢复 5 钻/豪华等条件')
    if current_page_num <= 1:
        page.get(TARGET_URL)
    else:
        page.get(merge_target_list_query_into_url(page))
    settle_list_page(page)


def reload_list_after_scroll(page, current_page_num=1):
    """第 1 页滚动后用完整 TARGET_URL 刷新，避免 merge 破坏 listFilters；翻页后用合并 URL 保留页码"""
    cur = _current_browser_url(page)
    if not cur or '/hotels/list' not in cur:
        return
    if current_page_num <= 1:
        print('  [筛选] 滚动结束：使用完整 TARGET_URL 刷新列表（恢复 5 钻/豪华）')
        page.get(TARGET_URL)
    else:
        print('  [筛选] 滚动结束：合并 TARGET 查询参数刷新（保留翻页）；若筛选仍异常请暂时只用第 1 页采集')
        page.get(merge_target_list_query_into_url(page))
    settle_list_page(page)


# ============================================================
# 列表页解析
# ============================================================
def normalize_ctrip_hotel_url(href):
    if not href or href.startswith('javascript') or href.strip() == '#':
        return ''
    href = href.strip()
    if href.startswith('//'):
        return 'https:' + href
    if href.startswith('/'):
        return 'https://hotels.ctrip.com' + href
    if href.startswith('http'):
        return href
    return ''


def extract_hotel_id_from_url(url):
    if not url:
        return None
    m = re.search(r'[?&]hotelId=(\d+)', url, re.I)
    if m:
        return m.group(1)
    m = re.search(r'/hotels/(\d+)\.html', url, re.I)
    if m:
        return m.group(1)
    m = re.search(r'/hotel/(\d+)', url, re.I)
    if m:
        return m.group(1)
    m = re.search(r'/hotels/detail[^"\']*[?&]hotelid=(\d+)', url, re.I)
    if m:
        return m.group(1)
    return None


def anchor_resolve_hotel_link(a):
    """从 <a> 或其父节点解析 hotelId 与详情 URL（兼容 react/jump 链接）"""
    href = safe_attr(a, 'href') or ''
    full = normalize_ctrip_hotel_url(href)
    hid = extract_hotel_id_from_url(full)
    if hid:
        return hid, full.split('#')[0]
    for attr in ('data-hotelid', 'data-hotel-id', 'data-hotel_id', 'data-product-id'):
        v = safe_attr(a, attr)
        if v and str(v).isdigit():
            hid = str(v)
            return hid, f'https://hotels.ctrip.com/hotels/{hid}.html'
    for lev in range(1, 9):
        try:
            p = a.parent(lev)
            if not p:
                continue
            for attr in ('data-hotelid', 'data-hotel-id', 'data-hotel_id'):
                v = safe_attr(p, attr)
                if v and str(v).isdigit():
                    hid = str(v)
                    return hid, f'https://hotels.ctrip.com/hotels/{hid}.html'
        except Exception:
            break

    oc = (safe_attr(a, 'onclick') or '') + (safe_attr(a, 'data-href') or '')
    m = re.search(r'hotelId[=\'\":\s]+(\d{5,12})', oc, re.I)
    if m:
        hid = m.group(1)
        return hid, f'https://hotels.ctrip.com/hotels/{hid}.html'

    return None, ''


def resolve_detail_url(hotel):
    """列表页缺 href 时用语义 URL 补全，避免阶段2整批跳过"""
    u = (hotel.get('detail_url') or '').strip()
    if u:
        if not u.startswith('http'):
            u = normalize_ctrip_hotel_url(u)
        return u.split('#')[0] if u else ''
    hid = hotel.get('hotel_id')
    if hid:
        return f'https://hotels.ctrip.com/hotels/{hid}.html'
    return ''


def discover_hotels_from_links(page):
    """通过详情页链接解析列表（适配新版携程 SPA，不依赖卡片 class）"""
    by_id = {}
    try:
        anchors = page.eles('tag:a')
    except Exception:
        anchors = []

    for a in anchors:
        hid, detail_url = anchor_resolve_hotel_link(a)
        if not hid:
            continue

        name = safe_text(a).strip()
        if len(name) < 4 or name in LINK_SKIP_NAMES:
            name = (safe_attr(a, 'title') or safe_attr(a, 'aria-label') or '').strip()
        if len(name) < 4 or name in LINK_SKIP_NAMES:
            continue
        if '登录' in name and '查看' in name:
            continue

        card_text = ''
        for lev in range(2, 12):
            try:
                root = a.parent(lev)
                if root:
                    card_text = safe_text(root)
                    if len(card_text) >= len(name) + 12:
                        break
            except Exception:
                break

        hotel = {
            'name': name,
            'detail_url': detail_url,
            'hotel_id': hid,
        }
        if card_text:
            for line in card_text.replace('\r', '\n').split('\n'):
                line = line.strip()
                if line.startswith('近') and 4 <= len(line) <= 120:
                    hotel['address'] = re.split(r'查看地图|\s*地图\s*$', line)[0].strip()
                    break
            if not hotel.get('address'):
                am = re.search(
                    r'(近[^\n]{2,55}|(?:新城区|碑林区|莲湖区|灞桥区|未央区|雁塔区|阎良区|临潼区|长安区|高陵区|鄠邑区|蓝田县|周至县|曲江新区|高新区)[^\n]{0,42})',
                    card_text,
                )
                if am:
                    hotel['address'] = am.group(1).strip().split('查看')[0].strip()

            pm = re.search(r'(?:¥|￥)\s*(\d+)', card_text)
            if not pm:
                pm = re.search(r'(?:起步价|低至|均价)[^\d]{0,8}(\d{3,5})', card_text)
            if not pm:
                pm = re.search(r'(\d{2,4})\s*起', card_text)
            if pm:
                hotel['price'] = pm.group(1)

        by_id[hid] = hotel

    return list(by_id.values())


def scrape_hotels_from_html_payload(html):
    """从列表页 HTML/内嵌 JSON 中解析 hotelId + 名称（链接不可用时仍能进详情）"""
    out = {}
    if not html or len(html) < 800:
        return out
    patterns = (
        r'"hotelId"\s*:\s*(\d{5,12})\s*,\s*"hotelName"\s*:\s*"([^"\\]+)"',
        r'"hotelID"\s*:\s*(\d{5,12})\s*,\s*"hotelName"\s*:\s*"([^"\\]+)"',
        r'"hotelName"\s*:\s*"([^"\\]+)"\s*,\s*"hotelId"\s*:\s*(\d{5,12})',
        r'"hotelName"\s*:\s*"([^"\\]+)"\s*,\s*"hotelID"\s*:\s*(\d{5,12})',
    )
    for rx in patterns:
        for m in re.finditer(rx, html, re.I):
            g1, g2 = m.group(1), m.group(2)
            if g1.isdigit():
                hid, name = g1, g2
            elif g2.isdigit():
                hid, name = g2, g1
            else:
                continue
            name = name.strip()
            if len(name) < 4 or name in LINK_SKIP_NAMES:
                continue
            if hid not in out:
                out[hid] = {
                    'name': name,
                    'hotel_id': hid,
                    'detail_url': f'https://hotels.ctrip.com/hotels/{hid}.html',
                }
    return out


def scrape_hotels_from_window_state(page):
    """部分页面把列表写在 window.__NEXT_DATA__ / __INITIAL_STATE__ 里"""
    try:
        raw = page.run_js(r'''
            try {
                var w = window;
                var bags = [w.__NEXT_DATA__, w.__INITIAL_STATE__, w.__NUXT__];
                for (var i = 0; i < bags.length; i++) {
                    var b = bags[i];
                    if (!b) continue;
                    if (typeof b === 'string') return b.slice(0, 800000);
                    return JSON.stringify(b).slice(0, 800000);
                }
                return '';
            } catch (e) { return ''; }
        ''')
        if raw and len(str(raw)) > 200:
            return scrape_hotels_from_html_payload(str(raw))
    except Exception:
        pass
    return {}


def _card_diamond_count(card):
    """当前列表卡片上展示的钻级数量（.hotelStar 内 .ic_diamond）"""
    try:
        box = card.ele('css:.hotelStar', timeout=0.25)
        if box:
            n = len(box.eles('css:i.ic_diamond'))
            if n:
                return n
    except Exception:
        pass
    try:
        return len(card.eles('css:.hotelStar i.ic_diamond'))
    except Exception:
        return 0


def discover_hotels_from_hotel_cards(page):
    """携程 PC 列表 div.hotel-card：id=masterhotelid，内含 .hotelName / .position-desc / .sale"""
    cards = []
    root_xp = (LIST_HOTEL_CARDS_ROOT_XPATH or '').strip()
    try:
        if root_xp:
            root = page.ele(f'xpath:{root_xp}', timeout=5)
            if root:
                cards = root.eles('css:.hotel-card')
        if not cards:
            cards = page.eles('css:.hotel-card')
    except Exception:
        try:
            cards = page.eles('css:.hotel-card')
        except Exception:
            cards = []

    out = []
    for card in cards:
        hid = safe_attr(card, 'id')
        if not hid or not str(hid).isdigit():
            rc = card.ele('css:.right-card', timeout=0.2)
            if rc:
                hid = safe_attr(rc, 'data-offline-hotelid')
        if not hid or not str(hid).isdigit():
            continue
        hid = str(hid)

        name_el = card.ele('css:.hotelName', timeout=0.35)
        name = safe_text(name_el).strip()
        if len(name) < 4 or name in LINK_SKIP_NAMES:
            continue

        dcnt = _card_diamond_count(card)
        if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD and dcnt < 5:
            continue

        hotel = {
            'hotel_id': hid,
            'name': name,
            'detail_url': f'https://hotels.ctrip.com/hotels/{hid}.html',
        }
        pos_el = card.ele('css:.position-desc', timeout=0.25)
        if pos_el:
            tx = safe_text(pos_el).strip()
            if tx:
                hotel['address'] = tx

        if dcnt:
            hotel['star_rating'] = f'{dcnt}钻'

        price_el = card.ele('css:.room-price .sale', timeout=0.25)
        if not price_el:
            price_el = card.ele('css:.sale', timeout=0.2)
        if price_el:
            pt = safe_text(price_el)
            m = re.search(r'(\d{2,5})', pt.replace(',', '').replace('¥', '').replace('￥', ''))
            if m:
                hotel['price'] = m.group(1)

        out.append(hotel)

    if out:
        print(f'  [DOM] .hotel-card 解析 {len(out)} 条（hotelId / 名称 / 价格 / 位置' +
              ('，已要求 5 钻' if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD else '') + '）')
    elif LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD and cards:
        print('  [DOM] 有 .hotel-card 但无 5 钻项：可能筛选未生效或页面未加载完，已提高等待/请检查 TARGET_URL')
    return out


def discover_hotels_all_sources(page):
    """优先 hotel-card DOM，再合并链接与内嵌 JSON"""
    by_id = {}
    for h in discover_hotels_from_hotel_cards(page):
        by_id[h['hotel_id']] = h

    for h in discover_hotels_from_links(page):
        hid = h['hotel_id']
        if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD and hid not in by_id:
            continue
        if hid not in by_id:
            by_id[hid] = h
        else:
            old = by_id[hid]
            for k in ('name', 'detail_url', 'price', 'address', 'star_rating'):
                if h.get(k) and not old.get(k):
                    old[k] = h[k]
            ns = (h.get('star_rating') or '').strip()
            if ns:
                os_ = (old.get('star_rating') or '').strip()
                if not os_ or len(ns) > len(os_):
                    old['star_rating'] = ns
    try:
        html = page.html or ''
    except Exception:
        html = ''
    for hid, h in scrape_hotels_from_html_payload(html).items():
        if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD and hid not in by_id:
            continue
        if hid not in by_id:
            by_id[hid] = h
        else:
            old = by_id[hid]
            if len(h['name']) > len(old.get('name') or ''):
                old['name'] = h['name']
            if not old.get('detail_url'):
                old['detail_url'] = h['detail_url']
            ns = (h.get('star_rating') or '').strip()
            if ns:
                os_ = (old.get('star_rating') or '').strip()
                if not os_ or len(ns) > len(os_):
                    old['star_rating'] = ns
    for hid, h in scrape_hotels_from_window_state(page).items():
        if LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD and hid not in by_id:
            continue
        if hid not in by_id:
            by_id[hid] = h
        else:
            old = by_id[hid]
            if len(h['name']) > len(old.get('name') or ''):
                old['name'] = h['name']
            if not old.get('detail_url'):
                old['detail_url'] = h['detail_url']
            ns = (h.get('star_rating') or '').strip()
            if ns:
                os_ = (old.get('star_rating') or '').strip()
                if not os_ or len(ns) > len(os_):
                    old['star_rating'] = ns
    merged = list(by_id.values())
    if not LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD:
        enrich_hotels_from_list_dom_xpath(page, merged)
    return merged


def _norm_name_key(name):
    return re.sub(r'[\s·・．\-\u3000]+', '', name or '')


def extract_list_rows_from_xpath(page):
    """按 F12 提供的列表 DOM 结构，逐行取酒店名 + 基础价（及可选「近xxx」）"""
    result = []
    xp_parent = (LIST_CARD_ROWS_PARENT_XPATH or '').strip()
    if not xp_parent:
        return result
    try:
        parent = page.ele(f'xpath:{xp_parent}', timeout=4)
    except Exception:
        parent = None
    if not parent:
        print('  [XPath] 未命中 LIST_CARD_ROWS_PARENT_XPATH，可在脚本里改成你当前页面复制路径的父级')
        return result
    try:
        row_els = parent.eles('xpath:./div')
    except Exception:
        row_els = []
    for row in row_els:
        try:
            price_el = row.ele('xpath:./div[2]', timeout=0.2)
            price_txt = safe_text(price_el) if price_el else ''
            m = re.search(r'(\d{2,5})', price_txt.replace(',', '').replace('¥', '').replace('￥', ''))
            price = m.group(1) if m else ''

            name = ''
            link = row.ele('xpath:.//a', timeout=0.25)
            if link:
                name = safe_text(link).strip()
            if len(name) < 4:
                left = row.ele('xpath:./div[1]', timeout=0.2)
                if left:
                    name = safe_text(left).strip()[:120]
            if len(name) < 4 or name in LINK_SKIP_NAMES:
                continue
            if '登录' in name and '查看' in name:
                continue

            addr = ''
            rowtxt = safe_text(row)
            am = re.search(r'(近[^\s\n]{2,45})', rowtxt)
            if am:
                addr = am.group(1).split('查看')[0].strip()

            result.append({'name': name, 'price': price, 'address': addr})
        except Exception:
            continue
    if result:
        print(f'  [XPath] 列表行解析 {len(result)} 条（名称/基础价）')
    return result


def enrich_hotels_from_list_dom_xpath(page, hotels):
    """用列表页 XPath 补全 price、address（按酒店名称对齐）"""
    if not hotels:
        return
    rows = extract_list_rows_from_xpath(page)
    if not rows:
        return
    by_key = {_norm_name_key(r['name']): r for r in rows if _norm_name_key(r['name'])}
    for h in hotels:
        nk = _norm_name_key(h.get('name'))
        if not nk:
            continue
        r = by_key.get(nk)
        if not r:
            for kn, rv in by_key.items():
                if len(kn) >= 6 and (kn in nk or nk in kn):
                    r = rv
                    break
        if not r:
            continue
        if r.get('price') and not h.get('price'):
            h['price'] = r['price']
        if r.get('address') and not h.get('address'):
            h['address'] = r['address']


def find_hotel_cards(page):
    """定位页面中的酒店卡片元素"""
    # 携程列表页的酒店卡片 - 多种可能的选择器
    selectors = [
        'css:.hotel-card',
        'css:.hotel_item',
        'css:.list_item',
        'css:.HotelItem',
        'css:.hotel-list_li',
        'css:[data-testid="hotel-card"]',
        'css:.htl_item',
        'css:.hotel_info',
    ]
    for sel in selectors:
        items = page.eles(sel)
        if items:
            return items

    # 兜底：查找所有包含酒店名和价格的区块
    return []


def extract_from_list_item(item):
    """从列表卡片中提取酒店信息"""
    hotel = {}

    hid = safe_attr(item, 'id')
    if hid and str(hid).isdigit():
        hotel['hotel_id'] = str(hid)
        hotel['detail_url'] = f'https://hotels.ctrip.com/hotels/{hid}.html'

    # --- 酒店名称 ---
    for sel in [
        'css:.hotelName',
        'css:.hotel_name a', 'css:.hotel-name', 'css:[class*="name"] a',
        'css:.hotel_name', 'css:a.name', 'css:.htl_name',
    ]:
        el = item.ele(sel, timeout=0.3)
        if el and safe_text(el):
            hotel['name'] = safe_text(el)
            href = safe_attr(el, 'href') or safe_attr(item.ele('css:a', timeout=0.3), 'href')
            if href and '/hotel/' in href:
                hotel['detail_url'] = href if href.startswith('http') else 'https://hotels.ctrip.com' + href
            break

    # --- 价格 ---
    for sel in [
        'css:.room-price .sale',
        'css:.sale',
        'css:.hotel_price .price', 'css:.real-price', 'css:[class*="price"]',
        'css:.hotel_price', 'css:.price',
    ]:
        el = item.ele(sel, timeout=0.3)
        if el:
            txt = safe_text(el)
            m = re.search(r'[\d,]+', txt.replace(',', ''))
            if m:
                hotel['price'] = m.group()
                break

    # --- 地址/区域 ---
    for sel in [
        'css:.position-desc',
        'css:.hotel_area', 'css:.hotel-address', 'css:[class*="address"]',
        'css:[class*="area"]', 'css:.position',
    ]:
        el = item.ele(sel, timeout=0.3)
        if el and safe_text(el):
            hotel['address'] = safe_text(el)
            break

    # --- 星级/钻级 ---
    for sel in ['css:.hotel_diamond', 'css:[class*="diamond"]', 'css:[class*="star"]']:
        el = item.ele(sel, timeout=0.3)
        if el:
            hotel['star_info'] = safe_text(el)
            break

    return hotel if hotel.get('name') else None


def parse_page_text_for_hotels(page_text):
    """从整页文本中提取酒店信息（兜底方案，仅无链接时使用）"""
    hotels = []
    patterns = [
        r'([一-鿿]{2,25}(?:酒店|大酒店|宾馆|饭店|度假酒店|精品酒店|公寓|寓))',
    ]
    for pat in patterns:
        matches = re.findall(pat, page_text)
        for name in matches:
            if len(name) < 6 or name in TEXT_FALLBACK_DENY:
                continue
            hotels.append({'name': name})
    return hotels


# ============================================================
# 详情页解析
# ============================================================
def apply_hotel_overview_label_ul(page, detail):
    """
    携程详情「酒店简介」侧：ul[data-test-id='hotelOverview-label'] 下 li（class 含 hotelOverview-label_item）。
    解析开业 / 装修 / 客房数；写入 opening_year、renovation_year、room_count，
    并与既有 CSV 字段 open_year、renov_year、rooms 对齐。
    """
    try:
        ul = page.ele('css:ul[data-test-id="hotelOverview-label"]', timeout=2)
        if not ul:
            ul = page.ele('xpath://ul[@data-test-id="hotelOverview-label"]', timeout=0.5)
        if not ul:
            return
        try:
            ul.scroll.to_see()
            time.sleep(0.35)
        except Exception:
            pass
        items = ul.eles('css:li[class*="hotelOverview-label_item"]')
        if not items:
            items = ul.eles('tag:li')
        for li in items:
            try:
                raw = safe_text(li).strip()
            except Exception:
                continue
            if not raw:
                continue
            # 统一中英文冒号取「标签后」片段
            tail = raw
            for sep in ('：', ':'):
                if sep in raw:
                    tail = raw.split(sep)[-1].strip()
                    break

            if '开业' in raw:
                ym = re.search(r'(\d{4})', tail)
                if ym:
                    y = ym.group(1)
                    detail['opening_year'] = f'{y}年'
                    detail['open_year'] = f'{y}年'
            elif '装修' in raw:
                ym = re.search(r'(\d{4})', tail)
                if ym:
                    y = ym.group(1)
                    detail['renovation_year'] = f'{y}年'
                    detail['renov_year'] = f'{y}年'
            elif '客房数' in raw:
                nm = re.search(r'(\d+)', tail.replace(',', ''))
                if nm:
                    n = int(nm.group(1))
                    if 1 <= n <= 20000:
                        detail['room_count'] = str(n)
                        detail['rooms'] = str(n)
    except Exception:
        pass


def scrape_detail_page(page, url, existing_data=None):
    """访问酒店详情页：监听 getHotelRoomListInland 取会员基础价，并补充简介/集团等。"""
    detail = dict(existing_data) if existing_data else {}
    try:
        inland_bp, inland_brn = capture_getHotelRoomListInland_prices(page, url)
        if inland_bp:
            detail['base_price'] = inland_bp
            detail['price'] = inland_bp
        if inland_brn:
            detail['base_room_name'] = inland_brn

        try:
            page.wait.doc_loaded(timeout=max(8, int(DETAIL_DOC_LOAD_TIMEOUT_SEC)))
        except Exception:
            pass
        time.sleep(DETAIL_POST_CAPTURE_SLEEP_SEC)
        dismiss_popups(page)
        for _ in range(max(1, int(DETAIL_SCROLL_ROUNDS))):
            page.scroll.down(400)
            time.sleep(DETAIL_SCROLL_PAUSE_SEC)
        page.scroll.to_top()
        time.sleep(DETAIL_AFTER_SCROLL_TOP_SLEEP_SEC)

        page_text = detail_page_merged_text(page)
        if len(page_text.strip()) < 80:
            page_text = page_plain_text(page)
        if len(page_text.strip()) >= 40:
            detail['description_snippet'] = page_text.strip()[:4000]

        # 阶段1若只存了 hotelId，从详情页补名称
        if not (detail.get('name') or '').strip():
            for sel in [
                'css:.hotel-name', 'css:h1.hotel-name', 'css:.detail-head h1',
                'css:.detail-head .name', 'css:h1', 'css:[class*="hotelName"]',
            ]:
                el = page.ele(sel, timeout=0.4)
                t = safe_text(el).strip() if el else ''
                if len(t) >= 4 and t not in LINK_SKIP_NAMES:
                    detail['name'] = t
                    break
            if not detail.get('name'):
                try:
                    title = page.run_js('return document.title || ""') or ''
                except Exception:
                    title = ''
                tm = re.match(r'^(.{4,90}?)(?:\s*[-_|]\s*携程|\s*-\s*Ctrip)', title)
                if tm:
                    detail['name'] = tm.group(1).strip()

        # 所在区域/详细地址
        for sel in [
            'css:.address', 'css:[class*="address"]', 'css:.hotel-address',
            'css:.detail-address', 'css:.htl_address',
            'css:[class*="hotelAddress"]', 'css:[class*="position"]',
            'css:[class*="mapAddress"]',
        ]:
            el = page.ele(sel, timeout=0.45)
            if el and safe_text(el):
                detail['address'] = safe_text(el)
                break

        # 如果地址仍为空，从文本中提取
        if not detail.get('address'):
            addr_match = re.search(
                r'(?:酒店地址|酒店位置|地址|位置)[：:\s]*(.{6,120}?)(?:\n|电话|邮编|交通|开业|客房|$)',
                page_text,
            )
            if addr_match:
                detail['address'] = addr_match.group(1).strip()
        if not detail.get('address'):
            addr_match = re.search(
                r'(近[^\n]{4,60})',
                page_text[:6000],
            )
            if addr_match:
                detail['address'] = addr_match.group(1).strip()

        # 提取区域名（如"雁塔区"、"碑林区"等）
        if detail.get('address'):
            area_match = re.search(
                r'(新城区|碑林区|莲湖区|灞桥区|未央区|雁塔区|阎良区|临潼区|长安区|高陵区|鄠邑区|蓝田县|周至县|曲江新区|高新区|经开区)',
                detail['address']
            )
            if area_match:
                detail['area'] = area_match.group(1)

        # 优先：简介标签 ul[data-test-id=hotelOverview-label]（结构与截图一致）
        apply_hotel_overview_label_ul(page, detail)

        # 开业时间（DOM 未命中时由正文兜底）
        if not detail.get('open_year') and not detail.get('opening_year'):
            open_match = None
            for pat in (
                r'(\d{4})年(?:\d{1,2}月)?开业',
                r'开业(?:时间)?[：:\s]*(\d{4})',
                r'于(\d{4})年(?:正式)?开业',
            ):
                open_match = re.search(pat, page_text)
                if open_match:
                    y = open_match.group(1) + '年'
                    detail['open_year'] = y
                    detail['opening_year'] = y
                    break

        # 装修时间
        if not detail.get('renov_year') and not detail.get('renovation_year'):
            renov_match = None
            for pat in (
                r'(\d{4})年(?:\d{1,2}月)?装修',
                r'装修(?:时间)?[：:\s]*(\d{4})',
                r'(?:重装|翻新)(?:于)?(\d{4})年',
            ):
                renov_match = re.search(pat, page_text)
                if renov_match:
                    y = renov_match.group(1) + '年'
                    detail['renov_year'] = y
                    detail['renovation_year'] = y
                    break

        # 房间数
        if not detail.get('rooms') and not detail.get('room_count'):
            room_match = None
            for pat in (
                r'客房(?:总数)?[：:\s]*(\d+)',
                r'共\s*(\d+)\s*间(?:客房)?',
                r'(\d+)\s*间\s*客房',
                r'(\d+)\s*[间間](?:客)?房',
                r'客房\s*(\d+)\s*间',
            ):
                room_match = re.search(pat, page_text)
                if room_match:
                    n = int(room_match.group(1))
                    if 10 <= n <= 20000:
                        s = str(n)
                        detail['rooms'] = s
                        detail['room_count'] = s
                    break

        # 酒店简介区：开业时间字段之后的「客房数」（与开业在同一块文案里）
        if not detail.get('rooms') and not detail.get('room_count'):
            intro_room_patterns = (
                r'(?:开业时间|开业)[\s\n　]*\d{4}年[\s\S]{0,220}?客房(?:数|总数)?[：:\s]*(\d+)\s*间',
                r'\d{4}年(?:\d{1,2}月)?开业[\s\S]{0,220}?客房(?:数|总数)?[：:\s]*(\d+)\s*间',
                r'开业时间[\s\S]{0,160}?装修时间[\s\S]{0,160}?客房数[（(]间[）)]?[：:\s]*(\d+)',
                r'开业时间[\s\S]{0,200}?客房数[：:\s]*(\d+)',
            )
            for pat in intro_room_patterns:
                im = re.search(pat, page_text, re.DOTALL)
                if im:
                    n = int(im.group(1))
                    if 10 <= n <= 20000:
                        s = str(n)
                        detail['rooms'] = s
                        detail['room_count'] = s
                    break

        # 所属酒店集团：不由详情页规则/DOM 写入，仅由阶段 2.5 LLM 写入 brand

        # 运营模式
        op_match = re.search(
            r'(委托[^。\n]{0,16}管理|特许经营|加盟|独立运营|自营|委托管理|第三方管理|.*?集团运营管理)',
            page_text[:8000],
        )
        if op_match:
            detail['operation'] = op_match.group(1).strip()
        elif '独立' in page_text[:4000]:
            detail['operation'] = '独立运营'

        # 详情页可见价（列表未抓到会员价时兜底）
        if not detail.get('price'):
            pm = re.search(r'(?:¥|￥)\s*(\d{2,5})', page_text[:4000])
            if pm:
                detail['price'] = pm.group(1)

    except Exception as e:
        print(f'    详情页异常: {e}')

    return detail


# ============================================================
# 主流程
# ============================================================
def _format_elapsed(td):
    """耗时展示：秒 / 分秒 / 时分秒"""
    secs = int(td.total_seconds())
    if secs < 60:
        return f'{secs} 秒'
    m, s = divmod(secs, 60)
    if secs < 3600:
        return f'{m} 分 {s} 秒'
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f'{h} 小时 {m} 分 {s} 秒'


def run():
    """爬虫主流程"""
    task_started_at = datetime.now()
    print('=' * 60)
    print('  西安高星级酒店数据爬虫 - 携程数据采集')
    print(f'  [任务开始] {task_started_at.strftime("%Y-%m-%d %H:%M:%S")}')
    if MAX_HOTELS is not None:
        print(f'  本次上限: 仅采集前 {MAX_HOTELS} 家酒店（MAX_HOTELS）')
    if not USE_PLAYWRIGHT_NETWORK_PHASE1 and LIST_RELOAD_AFTER_SCROLL and SCROLL_TIMES > 2:
        print('  [提示] 已开启 LIST_RELOAD_AFTER_SCROLL，长滚动会被末尾刷新抵消；建议 SCROLL_TIMES<=2 并翻页拉全量')
    if SKIP_PHASE1:
        print('  [配置] SKIP_PHASE1=True：跳过列表，hotelId 来自 hotel_ids.json')
    if USE_PLAYWRIGHT_NETWORK_PHASE1 and not SKIP_PHASE1:
        print('  [配置] 阶段1=Playwright：监听 hotelList 接口 + 滚动加载（不点击分页）')
    print(f'  [配置] DETAIL_VISIT={DETAIL_VISIT}；LLM标注={ENABLE_HOTEL_LLM_ANNOTATE}；CSV={os.path.basename(OUTPUT_CSV)}')
    if ENABLE_HOTEL_LLM_ANNOTATE and not os.getenv('HOTEL_API_KEY', '').strip():
        print('  [提示] 未检测到 HOTEL_API_KEY，阶段2.5 将跳过（.env 或环境变量中配置）')
    print('=' * 60)

    page = None  # DrissionPage：Playwright 跑完阶段1 后再创建（阶段2 详情）
    all_hotels = []
    phase1_items = []   # [{'hotel_id','name'}, ...] 顺序去重，阶段1结束写入 JSON
    seen_ids = set()
    current_page = 1

    try:
        # ---- 阶段1：收集 hotelId 写入 hotel_ids.json ----
        if SKIP_PHASE1:
            print(f'\n[阶段1] 跳过，读取 {HOTEL_IDS_FILE} ...')
            phase1_items = load_phase1_hotel_ids()
            if not phase1_items:
                return []
            if MAX_HOTELS is not None:
                phase1_items = phase1_items[:MAX_HOTELS]
        elif USE_PLAYWRIGHT_NETWORK_PHASE1:
            if collect_hotel_ids_playwright_network is None:
                print('[ERROR] 未安装 Playwright 或未找到 playwright_list_collect.py')
                print('        请执行: pip install playwright && playwright install chromium')
                return []
            phase1_items = collect_hotel_ids_playwright_network(
                TARGET_URL,
                script_dir=SCRIPT_DIR,
                target_unique_ids=MAX_HOTELS,
                user_data_dir=CTRIP_COMBINED_PROFILE,
                chrome_executable=resolve_ctrip_chrome_executable(),
                max_scroll_rounds=PLAYWRIGHT_MAX_SCROLL_ROUNDS,
                no_growth_break=PLAYWRIGHT_NO_GROWTH_BREAK,
                scroll_pixels=PLAYWRIGHT_SCROLL_PIXELS,
                settle_seconds=PLAYWRIGHT_SETTLE_SECONDS,
                reload_after_settle=PLAYWRIGHT_RELOAD_AFTER_SETTLE,
                reload_settle_seconds=PLAYWRIGHT_RELOAD_SETTLE_SECONDS,
                list_require_five_diamonds_on_card=LIST_REQUIRE_FIVE_DIAMONDS_ON_CARD,
            )
            if not phase1_items:
                print('  [WARN] Playwright 未解析到任何 hotelId；可用浏览器 DevTools Network 确认列表接口 URL')
            save_phase1_hotel_ids(phase1_items)
        else:
            page = create_browser()
            print('  请在打开的浏览器中扫码登录携程（如需）；列表与详情页均使用本窗口。')
            print(f'\n[阶段1] 列表页滚动、翻页，仅从 .hotel-card 收集 hotelId（不写 CSV）...')
            page.get(TARGET_URL)
            settle_list_page(page)
            ensure_list_filters(page, 1)
            save_screenshot(page, '01_首页')

            while current_page <= MAX_PAGES:
                print(f'\n--- 第 {current_page}/{MAX_PAGES} 页 ---')
                ensure_list_filters(page, current_page)

                scroll_page(page)
                time.sleep(1)
                if LIST_RELOAD_AFTER_SCROLL:
                    reload_list_after_scroll(page, current_page)
                ensure_list_filters(page, current_page)
                # 整页刷新后列表常只渲染首屏，需再滚一轮才能拿到整页 .hotel-card
                if LIST_RELOAD_AFTER_SCROLL:
                    scroll_page(page)
                    time.sleep(1)

                entries = discover_hotels_from_hotel_cards(page)
                print(f'  本页 .hotel-card: {len(entries)} 条')

                for info in entries:
                    hid = info.get('hotel_id')
                    if not hid or hid in seen_ids:
                        continue
                    seen_ids.add(hid)
                    phase1_items.append({
                        'hotel_id': hid,
                        'name': (info.get('name') or '').strip(),
                        'star_rating': (info.get('star_rating') or '').strip(),
                        'base_price': (info.get('price') or info.get('base_price') or '').strip(),
                        'base_room_name': (info.get('base_room_name') or '').strip(),
                        'price': (info.get('price') or '').strip(),
                    })

                print(f'  累计去重 hotelId: {len(phase1_items)}')

                if MAX_HOTELS is not None and len(phase1_items) >= MAX_HOTELS:
                    phase1_items = phase1_items[:MAX_HOTELS]
                    print(f'  已达上限 MAX_HOTELS={MAX_HOTELS}，停止翻页')
                    break

                try:
                    next_btn = find_clickable_next_page(page)
                    if next_btn:
                        cls = safe_attr(next_btn, 'class')
                        aria_disabled = safe_attr(next_btn, 'aria-disabled')
                        if 'disable' in (cls or '').lower() or aria_disabled == 'true':
                            print('  已到最后一页')
                            break
                        if not safe_click_element(page, next_btn, desc='下一页'):
                            print('  [WARN] 下一页点击未成功，尝试页码...')
                            next_btn = None

                    if next_btn:
                        time.sleep(4)
                        dismiss_popups(page)
                        ensure_list_filters(page, current_page + 1)
                        current_page += 1
                    else:
                        print('  未找到可用「下一页」，尝试点击页码...')
                        page_link = page.ele(f'css:.page-item-{current_page + 1}', timeout=0.8)
                        if page_link and element_has_layout(page, page_link):
                            if safe_click_element(page, page_link, desc=f'页码{current_page + 1}'):
                                time.sleep(4)
                                dismiss_popups(page)
                                ensure_list_filters(page, current_page + 1)
                                current_page += 1
                            else:
                                print('  结束翻页')
                                break
                        else:
                            print('  结束翻页')
                            break
                except Exception as e:
                    print(f'  翻页异常: {e}')
                    break

            if not phase1_items:
                save_screenshot(page, 'phase1_no_cards')
                print('  [WARN] 阶段1 未得到任何 hotelId，请检查 TARGET_URL、筛选与截图 phase1_no_cards')

            save_phase1_hotel_ids(phase1_items)

        all_hotels = []
        for it in phase1_items:
            hid = it['hotel_id']
            bp = (it.get('base_price') or '').strip()
            pr = (it.get('price') or bp).strip()
            all_hotels.append({
                'hotel_id': hid,
                'name': it.get('name') or '',
                'star_rating': (it.get('star_rating') or '').strip(),
                'detail_url': detail_url_for_hotel_id(hid),
                'base_price': bp,
                'base_room_name': (it.get('base_room_name') or '').strip(),
                'price': pr,
            })

        print(f'\n[阶段1完成] 将爬取详情共 {len(all_hotels)} 家（hotelId 已就绪）')

        # ---- 阶段2：访问详情页补充数据 ----
        if DETAIL_VISIT and all_hotels:
            if page is None:
                page = create_browser()
                print('  [DrissionPage] 已启动详情抓取（共用阶段1 用户目录）；若仍提示登录再扫码。')
            print(f'\n[阶段2] 逐个访问详情页补充数据...')
            print(
                f'  节奏: 店间 {DETAIL_INTER_HOTEL_SLEEP_SEC}s'
                f'；inland 监听最长 {DETAIL_INLAND_TIMEOUT_SEC}s'
                f'；{"首包有价即停" if DETAIL_INLAND_STOP_AFTER_FIRST_PRICE else "多包取最低价"}'
            )
            detail_count = 0

            for idx, hotel in enumerate(all_hotels):
                hid = hotel.get('hotel_id') or ''
                label = (hotel.get('name') or '').strip() or f'hotelId={hid}'
                detail_url = resolve_detail_url(hotel)

                if not detail_url:
                    print(f'  [{idx + 1}/{len(all_hotels)}] 跳过（无 hotelId）: {label}')
                    continue

                print(f'  [{idx + 1}/{len(all_hotels)}] {label} -> {detail_url}')

                try:
                    detail_info = scrape_detail_page(page, detail_url, hotel)
                    detail_info.pop('brand', None)
                    hotel.pop('brand', None)
                    hotel.update({k: v for k, v in detail_info.items() if v})
                    detail_count += 1

                    n_rest = int(DETAIL_REST_EVERY_N_HOTELS)
                    if n_rest > 0 and detail_count % n_rest == 0:
                        rs = float(DETAIL_REST_SECONDS)
                        print(f'    已处理 {detail_count} 个，休息 {rs:.1f} 秒...')
                        time.sleep(rs)
                    else:
                        time.sleep(max(0.0, float(DETAIL_INTER_HOTEL_SLEEP_SEC)))

                except Exception as e:
                    print(f'    跳过: {e}')
                    continue

            print(f'\n[阶段2完成] 详情页补充 {detail_count} 家')

        # 清除旧 JSON/历史里的 brand，「所属酒店集团」仅由 LLM 写入（未开 LLM 则该列为空）
        for h in all_hotels:
            h.pop('brand', None)

        # ---- 阶段2.5：LLM 补全集团 / 运营模式（写入 brand、operation）----
        if ENABLE_HOTEL_LLM_ANNOTATE and all_hotels:
            try:
                from hotel_llm_annotate import apply_llm_annotations_to_hotels

                apply_llm_annotations_to_hotels(all_hotels, script_dir=SCRIPT_DIR)
            except Exception as e:
                print(f'  [AI标注] 异常已忽略，继续导出 CSV: {e}')

        # ---- 阶段3：输出CSV ----
        print(f'\n[阶段3] 生成CSV文件...')
        if len(CSV_HEADERS) != len(hotel_to_phase3_csv_row(1, {})):
            raise RuntimeError('CSV_HEADERS 与 hotel_to_phase3_csv_row 列数不一致')

        with open(OUTPUT_CSV, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f, delimiter=CSV_DELIMITER, quoting=CSV_QUOTING)
            writer.writerow(CSV_HEADERS)
            for idx, hotel in enumerate(all_hotels, 1):
                writer.writerow(hotel_to_phase3_csv_row(idx, hotel))

        print(f'\n{"=" * 60}')
        print(f'  采集完成!')
        print(f'  酒店总数: {len(all_hotels)} 家')
        print(f'  CSV 文件: {OUTPUT_CSV}')
        print(f'{"=" * 60}')

    except KeyboardInterrupt:
        print('\n\n用户中断，保存已采集数据...')
        if phase1_items:
            try:
                save_phase1_hotel_ids(phase1_items)
                print('  已刷新 hotel_ids.json（当前阶段1进度）')
            except Exception:
                pass
        # 中断时也保存已有数据
        if all_hotels:
            with open(OUTPUT_CSV, 'w', newline='', encoding='utf-8-sig') as f:
                writer = csv.writer(f, delimiter=CSV_DELIMITER, quoting=CSV_QUOTING)
                writer.writerow(CSV_HEADERS)
                for idx, hotel in enumerate(all_hotels, 1):
                    writer.writerow(hotel_to_phase3_csv_row(idx, hotel))
            print(f'  已保存 {len(all_hotels)} 家至: {OUTPUT_CSV}')

    except Exception as e:
        print(f'\n[ERROR] 爬取异常: {e}')
        import traceback
        traceback.print_exc()
        if page is not None:
            save_screenshot(page, 'error')

    finally:
        task_ended_at = datetime.now()
        elapsed = task_ended_at - task_started_at
        print(
            f'\n  [任务结束] {task_ended_at.strftime("%Y-%m-%d %H:%M:%S")} '
            f'（耗时 {_format_elapsed(elapsed)}）'
        )
        print('浏览器保持打开，可手动检查。关闭浏览器窗口结束进程。')

    return all_hotels


if __name__ == '__main__':
    hotels = run()
