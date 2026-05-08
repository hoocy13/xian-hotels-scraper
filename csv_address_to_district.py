"""
将 CSV 中的地址列规整为行政区划片段（如「雁塔区」「蓝田县」「曲江新区」）。

默认列名与主爬虫导出一致：「所在区域/详细地址」。匹配不到的格子输出为空。

用法:
  python csv_address_to_district.py 西安高星级酒店数据1.csv -o 西安高星级酒店数据1_区.csv
  python csv_address_to_district.py in.csv -o out.csv --column 所在区域/详细地址
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sys

# 与 xian_hotels_scraper 详情页区域提取一致；较长词条优先（如曲江新区）
_XIAN_DISTRICTS = (
    '曲江新区',
    '高新区',
    '经开区',
    '新城区',
    '碑林区',
    '莲湖区',
    '灞桥区',
    '未央区',
    '雁塔区',
    '阎良区',
    '临潼区',
    '长安区',
    '高陵区',
    '鄠邑区',
    '蓝田县',
    '周至县',
)

_DISTRICT_RE = re.compile(
    '(' + '|'.join(re.escape(x) for x in sorted(_XIAN_DISTRICTS, key=len, reverse=True)) + ')'
)

# 未命中上方词典时的兜底：任意「中文+区/县」（慎用异地地址）
_GENERIC_DISTRICT_RE = re.compile(r'([\u4e00-\u9fff]{2,6}(?:区|县))')


def _sanitize_address_cell(raw: str) -> str:
    s = (raw or '').strip()
    if not s:
        return ''
    noise_whole = frozenset({'显示地图', '查看地图', '点击查看地图', '地图'})
    if s in noise_whole:
        return ''
    s = re.sub(r'(?:显示地图|查看地图|点击查看地图)\s*$', '', s)
    s = re.sub(r'^\s*(?:显示地图|查看地图)\s*', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return '' if s in noise_whole else s


def address_to_district(text: str, *, generic_fallback: bool = False) -> str:
    """从一整段地址文案中提取区县片段；无匹配返回空字符串。"""
    s = _sanitize_address_cell(text)
    if not s:
        return ''
    m = _DISTRICT_RE.search(s)
    if m:
        return m.group(1)
    if generic_fallback:
        g = _GENERIC_DISTRICT_RE.search(s)
        if g:
            return g.group(1)
    return ''


def _read_text(path: str) -> str:
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'utf-8', 'gbk', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def run(
    input_path: str,
    output_path: str,
    column: str,
    *,
    generic_fallback: bool,
) -> None:
    text = _read_text(input_path)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise SystemExit('CSV 无表头或为空')
    fields = list(reader.fieldnames)
    if column not in fields:
        raise SystemExit(f'找不到列 {column!r}，当前表头: {fields}')

    rows = list(reader)
    n_hit = 0
    n_miss = 0
    for row in rows:
        raw = row.get(column, '')
        out = address_to_district(str(raw), generic_fallback=generic_fallback)
        row[column] = out
        if out:
            n_hit += 1
        elif str(raw).strip():
            n_miss += 1

    out_dir = os.path.dirname(os.path.abspath(output_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(output_path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        for row in rows:
            w.writerow(row)

    print(
        f'输入: {input_path}\n'
        f'列: {column}\n'
        f'行数: {len(rows)}（有原文且抽出区县: {n_hit}，有原文未抽出: {n_miss}）\n'
        f'输出: {output_path}'
    )


def main(argv: list[str] | None = None) -> None:
    default_col = '所在区域/详细地址'
    p = argparse.ArgumentParser(description='CSV 地址列 → 仅保留区县名（XX区/县/新区）')
    p.add_argument('input_csv', help='输入 CSV')
    p.add_argument('-o', '--output', required=True, help='输出 CSV')
    p.add_argument(
        '--column',
        default=default_col,
        help=f'地址列名（默认「{default_col}」）',
    )
    p.add_argument(
        '--generic-fallback',
        action='store_true',
        help='西安词典未命中时，尝试匹配任意「中文+区/县」子串（异地数据可能误匹配）',
    )
    args = p.parse_args(argv)

    if not os.path.isfile(args.input_csv):
        print(f'[ERROR] 文件不存在: {args.input_csv}', file=sys.stderr)
        sys.exit(1)

    try:
        run(
            args.input_csv,
            args.output,
            args.column.strip(),
            generic_fallback=args.generic_fallback,
        )
    except SystemExit:
        raise
    except Exception as e:
        print(f'[ERROR] {e}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
