# 西安高星级酒店数据爬虫（携程）

从携程采集西安 5 钻/星豪华酒店数据，结合列表接口、详情页和可选的 LLM 标注，导出结构化 CSV。

## 快速开始

```bash
pip install -r requirements.txt
playwright install chromium          # 阶段 1 Playwright 方案需要
python xian_hotels_scraper.py
```

运行后会弹出 Chrome 窗口，在列表页**扫码登录携程**即可自动采集。结束后查看 `西安高星级酒店数据.csv`。

## 采集流程

| 阶段 | 工具 | 作用 |
|------|------|------|
| 1 | Playwright / DrissionPage | 监听列表接口或解析 DOM，滚动/翻页累积酒店 ID 和基础价格；共用 `ctrip_combined_profile` 用户目录完成登录 |
| 2 | DrissionPage | 访问详情页，监听 `getHotelRoomListInland` 等接口，补充地址、开业时间、房间数等字段 |
| 2.5 | DeepSeek API（可选） | 根据酒店名称和简介补全「所属酒店集团」「运营模式」，结果缓存至 `ai_cache.json` |
| 3 | — | 写出 `西安高星级酒店数据.csv`，维护 `hotel_ids.json` |

## 环境要求

- Python 3.10+
- 本机 Google Chrome（推荐）：阶段 1/2 共用同一 Chrome 用户目录时登录 Cookie 才能延续
- 网络可访问 `hotels.ctrip.com`；阶段 2.5 需可访问 DeepSeek API

## 配置

### 环境变量（`.env`）

复制 `.env.example` 为 `.env` 后按需填写：

| 变量 | 说明 |
|------|------|
| `CTRIP_CHROME_PATH` | `chrome.exe` 绝对路径，确保阶段 1/2 使用同一内核 |
| `HOTEL_API_KEY` | DeepSeek 等 API 密钥；不配则跳过阶段 2.5 |
| `DISABLE_HOTEL_LLM` | 设为 `1` 关闭大模型标注 |
| `HOTEL_API_BACKEND` | `anthropic` 或 `openai`，对应不同的 API 兼容模式 |
| `HOTEL_MODEL` | LLM 模型名，默认 `deepseek-v4-flash` |
| `CTRIP_PHONE` / `CTRIP_PASSWORD` | 账密登录（一般扫码即可） |

请勿将含真实密钥的 `.env` 提交到版本库。

### 脚本内常量（`xian_hotels_scraper.py` 顶部）

| 常量 | 说明 |
|------|------|
| `TARGET_URL` | 列表页完整 URL（含筛选条件，勿随意删减） |
| `MAX_HOTELS` | 最多采集酒店数量，`None` 表示不限 |
| `SKIP_PHASE1` | `True` 时跳过列表采集，直接读 `hotel_ids.json` 做详情 |
| `USE_PLAYWRIGHT_NETWORK_PHASE1` | `True` 用 Playwright 监听接口；`False` 用 DrissionPage DOM 方案 |
| `DETAIL_VISIT` | 是否访问详情页补充数据 |
| `ENABLE_HOTEL_LLM_ANNOTATE` | 是否启用 LLM 标注（可被 `DISABLE_HOTEL_LLM` 环境变量覆盖） |

## 输出字段

CSV 包含以下列：序号、酒店名称、所在区域/详细地址、开业时间、装修时间、房间数（间）、房间数数据来源、所属酒店集团、基础房型价格（元）、运营模式。具体列名以脚本写入表头为准。

## 生成的文件

| 文件 | 说明 |
|------|------|
| `西安高星级酒店数据.csv` | 最终数据表 |
| `hotel_ids.json` | 阶段 1 结果缓存，供跳过列表时复用 |
| `ctrip_combined_profile/` | Chrome 用户数据（含登录态），勿同时被多实例占用 |
| `screenshots/` | 调试截图 |
| `ai_cache.json` | LLM 标注缓存 |

## 辅助工具

- `csv_llm_annotate.py` — 对已有 CSV 做 LLM 标注（不启动浏览器）
- `csv_address_to_district.py` — 将地址列规整为行政区划

```bash
python csv_llm_annotate.py 西安高星级酒店数据.csv -o 西安高星级酒店数据_ai.csv
python csv_address_to_district.py 西安高星级酒店数据.csv -o 西安高星级酒店数据_区.csv
```

## 仅重跑详情

将 `SKIP_PHASE1 = True`，保证 `hotel_ids.json` 存在且 `ctrip_combined_profile` 内已是登录态，然后运行：

```bash
python xian_hotels_scraper.py
```

## 注意事项

- 页面和接口结构变更时，选择器或监听 URL 可能需要更新
- 控制并发与访问频率，降低触发风控的概率
- `ctrip_combined_profile` 体积会随使用增长，提交 Git 时建议排除

## 免责声明

本工具仅供学习与研究使用。请遵守携程用户协议与 robots 相关政策，勿用于商业用途或高频抓取。
