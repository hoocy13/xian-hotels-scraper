"""
从携程列表接口 roomList 中解析「基础房型」展示价。

优先级：isMinPriceRoom / isStartPriceRoom → 底价偏好（无早餐+取消政策）→ 合法价最小值。
"""

from __future__ import annotations


def _truthy_flag(val) -> bool:
    return val is True or val == 'true' or val == 1 or val == '1'


def _normalize_price(price) -> int | None:
    if price is None:
        return None
    try:
        v = float(price)
        if v <= 0:
            return None
        return int(round(v))
    except (TypeError, ValueError):
        return None


def _price_from_price_info(pi: dict, *, member_price_first: bool = False) -> int | None:
    """
    从 priceInfo 取展示价。member_price_first=True 时优先会员/优惠后常见字段（详情 getHotelRoomListInland）。
    """
    if not isinstance(pi, dict):
        return None
    if member_price_first:
        keys = (
            'customerPrice', 'salePrice', 'ctripPrice', 'vipPrice',
            'afterCouponPrice', 'priceAfterCoupon', 'couponSalePrice',
            'displayPrice', 'price',
        )
    else:
        keys = ('price', 'salePrice', 'customerPrice', 'displayPrice', 'ctripPrice')
    for key in keys:
        v = _normalize_price(pi.get(key))
        if v is not None:
            return v
    return None


def _price_from_room(room: dict, *, member_price_first: bool = False) -> int | None:
    pi = room.get('priceInfo')
    return _price_from_price_info(pi, member_price_first=member_price_first)


def _room_display_name(room: dict) -> str:
    return (room.get('roomName') or room.get('roomTitle') or '').strip()


def _is_preferred_floor_room(room: dict) -> bool:
    """无早餐 + 不可取消/限时取消，更接近列表底价房型。"""
    mt = room.get('mealType') or room.get('breakfastType') or ''
    cp = room.get('cancelPolicyType') or room.get('cancelPolicy') or ''
    mt_s = mt if isinstance(mt, str) else str(mt or '')
    cp_s = cp if isinstance(cp, str) else str(cp or '')
    if '无早餐' not in mt_s:
        return False
    return '不可取消' in cp_s or '限时取消' in cp_s


def room_list_from_hotel_item(hotel: dict) -> list | None:
    """hotelList 单项上可能出现的 roomList 路径。"""
    if not isinstance(hotel, dict):
        return None
    rl = hotel.get('roomList')
    if isinstance(rl, list):
        return rl
    hi = hotel.get('hotelInfo')
    if isinstance(hi, dict):
        rl = hi.get('roomList')
        if isinstance(rl, list):
            return rl
    return None


def extract_base_room_price_from_room_list(
    room_list,
    *,
    member_price_first: bool = False,
) -> tuple[str | None, str | None]:
    """
    从 roomList 提取基础房型价与房型名。
    返回 (base_price 字符串, base_room_name)，无法解析时为 (None, None)。
    member_price_first：详情接口等场景下优先解析会员/优惠券后价格字段。
    """
    if not isinstance(room_list, list) or not room_list:
        return None, None

    # 1) 标志位优先：命中即取价并结束
    for room in room_list:
        if not isinstance(room, dict):
            continue
        if _truthy_flag(room.get('isMinPriceRoom')) or _truthy_flag(room.get('isStartPriceRoom')):
            pr = _price_from_room(room, member_price_first=member_price_first)
            if pr is not None:
                return str(pr), _room_display_name(room) or None

    # 2) 收集合法价格
    candidates: list[tuple[int, str, bool]] = []
    for room in room_list:
        if not isinstance(room, dict):
            continue
        pr = _price_from_room(room, member_price_first=member_price_first)
        if pr is None:
            continue
        candidates.append((pr, _room_display_name(room), _is_preferred_floor_room(room)))

    if not candidates:
        return None, None

    preferred = [c for c in candidates if c[2]]
    pool = preferred if preferred else candidates
    best = min(pool, key=lambda x: x[0])
    return str(best[0]), (best[1] or None)


def _is_room_list_candidate(rl) -> bool:
    if not isinstance(rl, list) or not rl:
        return False
    if not isinstance(rl[0], dict):
        return False
    row = rl[0]
    return bool(
        'priceInfo' in row or 'roomName' in row or 'physicalRoomId' in row or 'roomId' in row
    )


def _find_room_list_deep(obj, max_depth: int = 7, depth: int = 0):
    if depth > max_depth:
        return None
    if isinstance(obj, dict):
        rl = obj.get('roomList')
        if _is_room_list_candidate(rl):
            return rl
        for v in obj.values():
            found = _find_room_list_deep(v, max_depth, depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for it in obj[:25]:
            found = _find_room_list_deep(it, max_depth, depth + 1)
            if found is not None:
                return found
    return None


def room_list_from_inland_api_payload(data: dict) -> list | None:
    """
    解析 getHotelRoomListInland 等详情房型接口 JSON，定位 roomList。
    """
    if not isinstance(data, dict):
        return None
    inner = data.get('data')
    if isinstance(inner, dict):
        for key in (
            'roomList', 'rooms', 'hotelRoomList', 'saleRoomList',
            'physicalRoomList', 'roomInfoList',
        ):
            rl = inner.get(key)
            if _is_room_list_candidate(rl):
                return rl
    for key in ('roomList', 'hotelRoomList'):
        rl = data.get(key)
        if _is_room_list_candidate(rl):
            return rl
    return _find_room_list_deep(data)


def hotel_display_name_from_list_item(hotel: dict) -> str:
    hi = hotel.get('hotelInfo')
    if isinstance(hi, dict):
        sm = hi.get('summary')
        if isinstance(sm, dict):
            for key in ('hotelName', 'chnName', 'hotelChineseName'):
                n = sm.get(key)
                if n:
                    return str(n).strip()
    n = hotel.get('hotelName')
    return str(n).strip() if n else ''


def _norm_star_text(val) -> str:
    if val is None:
        return ''
    if isinstance(val, str):
        return val.strip()
    return str(val).strip()


def hotel_star_from_list_item(hotel: dict) -> str:
    """从列表 hotelList 单项解析星级/钻级（阶段1 写入 star_rating / CSV「酒店星级」）。"""
    if not isinstance(hotel, dict):
        return ''

    hi = hotel.get('hotelInfo')
    if isinstance(hi, dict):
        sm = hi.get('summary')
        if isinstance(sm, dict):
            for key in (
                'starLicenseTypeName', 'hotelStarType', 'starTypeName', 'starDesc',
                'hotelStarDescription', 'starInfo', 'starRatingDesc',
                'starRatingComment',
            ):
                t = _norm_star_text(sm.get(key))
                if len(t) >= 2:
                    return t
            for key in ('diamondCount', 'diamondLevel', 'hotelDiamond', 'diamond'):
                v = sm.get(key)
                if v is not None:
                    try:
                        n = int(float(v))
                        if 1 <= n <= 7:
                            return f'{n}钻'
                    except (TypeError, ValueError):
                        pass
            for key in ('star', 'hotelStar', 'starLevel', 'starRating'):
                v = sm.get(key)
                if v is None:
                    continue
                if isinstance(v, (int, float)):
                    try:
                        n = int(v)
                        if 1 <= n <= 7:
                            return f'{n}星级'
                    except (TypeError, ValueError):
                        pass
                t = _norm_star_text(v)
                if t:
                    return t
        for key in ('hotelStar', 'star', 'starLevel'):
            t = _norm_star_text(hi.get(key))
            if t:
                return t

    for key in ('hotelStar', 'star', 'starLevel', 'starRating'):
        v = hotel.get(key)
        if v is None:
            continue
        if isinstance(v, (int, float)):
            try:
                n = int(v)
                if 1 <= n <= 7:
                    return f'{n}星级'
            except (TypeError, ValueError):
                pass
        t = _norm_star_text(v)
        if t:
            return t
    return ''
