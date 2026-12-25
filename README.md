# X 选题雷达站

基于 FxTwitter (FxEmbed) 公开 API / RSS，免 X 登录、免 X API Key；内置可选 **OpenAI 兼容 LLM 中文翻译与选题转写**、**实体雷达站 Space 面板**、**定时任务与多平台 Webhook 推送**。

> 详细图文步骤与界面截图请直接阅读 [操作手册.md](操作手册.md)。

## 接口实测结论
- `GET https://api.fxtwitter.com/2/profile/{handle}` ✅ 主页与粉丝数（用于逐个验证账号池并过滤停更号/异常号）
- `GET /2/profile/{handle}/statuses?count=30` ✅ 时间线（主通道，含浏览/收藏/点赞）
- `GET /2/profile/{handle}/media?count=30` ✅ 带媒体帖（兜底通道，纯文字帖会漏）
- `GET https://fxtwitter.com/{handle}/feed.xml?count=30` ✅ RSS（无浏览/收藏指标）
- `GET /2/search?q=...` ❌ 实测 503 不可用 —— 不承诺全网搜帖，只覆盖 100 个已验证账号
- 必须带浏览器式 User-Agent，脚本统一调用 `curl` / `curl.exe`；CORS 允许浏览器直连实时扫描

## 核心特性
- **100 个逐个验证的账号池**：大公司官方 20 / 研究员·创始人 20 / 海外独立开发者 20 / 羊毛号 15 / 技术号 25（已剔除停更号 `@JustinSaaS` 并由备胎补齐）。
- **稳健抓取与诚实汇报**：低并发 4 + 跨类别抽样熔断 + 重试 + RSS + media 兜底；0 成功时不覆盖原有快照，绝不拿旧数据冒充新数据。
- **高信噪比清洗与排序**：过滤回复、广告（含灰产收号推广）、重复、无媒体极短口水帖；均衡浏览/收藏/浏览粉丝比综合分；单账号每区限 2 条防霸榜；垂直四区跨区去重；严格上下文截止时间提取。
- **LLM 中文翻译与爆款转写**：复制 `config.example.json` 为 `config.json` 填入任意 OpenAI 兼容接口（OpenAI / DeepSeek / OpenRouter 等），自动将英文帖翻译为中文、生成要点摘要、精准五分类并撰写定制化「为什么爆」与「改版选题」；无 Key 或鉴权失败时自动降级本地规则。
- **实体雷达站 Space**：深色控制台 + Canvas 扫描盘 + 机械翻牌数字 + 热点滚动带 + 100 账号灯墙 + 浏览器端 LLM 配置抽屉；后端 `run`/`sync` 自动同步最新快照。
- **定时任务与多平台推送**：内置 Windows 任务计划脚本（`scripts/setup_windows_tasks.ps1`）、Linux/macOS `scripts/crontab.example`、GitHub Actions（`.github/workflows/radar.yml`）以及飞书/企微/钉钉/Telegram 推送。

## 快速开始
```bash
# 1. 可选：配置 LLM 中文翻译与推送 Webhook
cp config.example.json config.json   # Windows PowerShell: Copy-Item config.example.json config.json
python radar.py test-llm

# 2. 抓取过去 24 小时生成中文简报并自动同步 Space
python radar.py run 24

# 3. 每小时巡检 40 个官方与研究员账号（有重大新发布才推送，无则静默）
python radar.py patrol

# 4. 启动本地服务打开实体雷达站
python radar.py serve 8765
# 浏览器访问 http://127.0.0.1:8765/space/index.html
```
