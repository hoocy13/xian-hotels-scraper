# CLAUDE.md

## 项目概述

西安高星级酒店数据采集工具，从携程抓取 5 钻/星豪华酒店信息，输出 UTF-8 BOM CSV。

## 技术栈

- Python 3.10+
- DrissionPage（核心浏览器自动化）
- Playwright（阶段 1 网络监听方案，可选）
- DeepSeek API（阶段 2.5 LLM 标注，可选）

## 项目结构

```
xian_hotels_scraper.py          # 主入口：阶段 1 列表采集 + 阶段 2 详情采集 + 阶段 3 输出 CSV
playwright_list_collect.py      # 阶段 1 可选方案：Playwright 监听 hotelList 接口 + 滚动加载
room_list_pricing.py            # 房价解析：从列表/inland 接口提取基础房型价格
hotel_llm_annotate.py           # 阶段 2.5：调用 DeepSeek 补全酒店集团/运营模式
csv_llm_annotate.py             # 独立工具：对已有 CSV 做 LLM 标注（不走浏览器）
csv_address_to_district.py      # 独立工具：地址列规整为行政区划
test_hotel_llm.py               # LLM 标注测试
```

## 采集流程

1. **阶段 1** — 列表采集：Playwright 监听 `hotelList` 接口 + 滚动，或 DrissionPage DOM + 翻页。共用 `ctrip_combined_profile` 用户目录，需扫码登录。
2. **阶段 2** — 详情采集：DrissionPage 访问详情页，监听 `getHotelRoomListInland` 等接口，解析 DOM 补充地址、开业时间、房间数等。
3. **阶段 2.5**（可选）— LLM 标注：DeepSeek API 补全「所属酒店集团」「运营模式」，缓存至 `ai_cache.json`。
4. **阶段 3** — 输出 CSV。

## 关键配置

- 环境变量通过 `.env` 加载（`python-dotenv`）
- 脚本顶部常量控制采集行为：`TARGET_URL`、`MAX_HOTELS`、`SKIP_PHASE1`、`USE_PLAYWRIGHT_NETWORK_PHASE1` 等
- `CTRIP_CHROME_PATH` 环境变量指定本机 Chrome 路径，确保阶段 1/2 内核一致、登录态互通

## 编码注意事项

- 输出 CSV 使用 UTF-8 BOM 编码（`utf-8-sig`）
- 阶段 1 和阶段 2 必须共用同一 Chrome 用户数据目录（`ctrip_combined_profile`），否则登录态不互通
- 页面和接口结构可能变化，选择器/监听 URL 需要适时更新
- 控制访问频率，降低风控概率
- `ctrip_combined_profile/` 和 `playwright_ctrip_profile/` 是运行时生成的浏览器数据，不应提交到版本库
