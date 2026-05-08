"""
单独测试酒店 AI 标注 API 是否打通（不跑爬虫）。
用法（在项目目录下）:
  python test_hotel_llm.py
"""
from __future__ import annotations

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv(os.path.join(SCRIPT_DIR, '.env'))
    except ImportError:
        pass

    from hotel_llm_annotate import annotate_hotel_info

    name = '西安丽思卡尔顿酒店'
    desc = '西安高新区五星豪华酒店，万豪旗下高端品牌，配备泳池与行政酒廊。'

    print('请求标注（名称 + 简介）…')
    print(f'  名称: {name}')
    try:
        out = annotate_hotel_info(name, desc)
    except Exception as e:
        print(f'失败: {e}')
        if 'check_hostname' in str(e).lower() or 'server_hostname' in str(e).lower():
            print(
                '提示: 多为环境变量里的 HTTP(S)_PROXY 配置异常。脚本已对 DeepSeek 请求默认关闭 trust_env（不走这些代理）。'
                '若仍报错请在本终端执行: Remove-Item Env:HTTP_PROXY,HTTPS_PROXY -ErrorAction SilentlyContinue 后重试。'
                '若必须走公司代理，请在 .env 设 HOTEL_HTTP_TRUST_ENV=1 并修正系统代理地址。'
            )
        return 1

    print('成功，解析结果:')
    print(f'  group（→CSV 所属酒店集团）: {out.get("group")}')
    print(f'  mode （→CSV 运营模式）:     {out.get("mode")}')
    if (out.get('group') or '').strip() == '--' and (out.get('mode') or '').strip() == '--':
        print('提示: 两项均为 -- 多为模型保守输出或解析异常，若接口已成功请检查返回 JSON。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
