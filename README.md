# secondhand-hunter

> 一个给 AI Agent 用的**只读**二手平台情报 Skill：在闲鱼搜索、对转转商品详情链接做单条分析，按预算与容量筛选、比价，并用规则清单识别骗局信号。

**它只负责"看"和"算"，不负责"聊"和"买"。**

---

## 核心特性

- **只读采集**：只打开搜索列表、滚动、读取公开字段（标题 / 价格 / 描述 / 链接），不点购买、不出价、不私聊。
- **有头 + 拟人节奏**：`patchright` 驱动本机真实 Chrome，持久化登录态；动作间隔随机 3-8 秒。
- **验证码即停**：检测到滑块、点选、短信验证、登录墙或 `punish` 页面，立即暂停自动化，等待人工接管（退出码 `3`）。
- **防骗过滤**：ID 锁、卡贴/黑解、监管机、组装/扩容、进水大修、引流微信、定金盲盒等关键词规则。
- **异常低价检测**：默认以样本中位数（≥5 条）为基准，低于 60% 自动标记 `SUSPICIOUS`；样本不足时退回预算基准，也可用 `--baseline budget|median` 强制。
- **结构化输出**：统一 JSON + Markdown 表格，结论可追溯到 `url` 与采集时间。
- **可离线测试**：`--mock` 生成样例数据，不访问真实平台也能验证完整链路。

---

## 目录结构

```
secondhand-hunter/
├── SKILL.md                        # Agent 核心指令（YAML frontmatter + 工作流）
├── README.md
├── LICENSE
├── requirements.txt
├── .gitignore
├── references/
│   ├── platform-rules.md           # 平台风控特征与操作红线
│   └── anti-fraud-checklist.md     # 骗局信号清单与决策矩阵
└── scripts/
    ├── search.py                   # patchright 只读采集器
    └── filter.py                   # 纯 Python 过滤 / 比价 / 打分
```

> 运行时还会生成 `.venv/`（依赖）与 `data/`（JSON 报告、调试截图），已在 `.gitignore` 中忽略。

---

## 安装

### 1. 作为 OpenCode Skill 安装

OpenCode 会从以下位置发现 Skill：

| 范围 | 路径 |
|------|------|
| 全局（推荐） | `~/.config/opencode/skills/<name>/SKILL.md` |
| 项目级 | `<project>/.opencode/skills/<name>/SKILL.md` |
| Claude Code 兼容 | `~/.claude/skills/<name>/SKILL.md` |

macOS / Linux：

```bash
mkdir -p ~/.config/opencode/skills
git clone https://github.com/<your-name>/secondhand-hunter.git \
  ~/.config/opencode/skills/secondhand-hunter
```

Windows PowerShell：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.config\opencode\skills" | Out-Null
git clone https://github.com/<your-name>/secondhand-hunter.git `
  "$env:USERPROFILE\.config\opencode\skills\secondhand-hunter"
```

> 也可以直接把本目录复制进去；目录名建议保持 `secondhand-hunter`，与 `SKILL.md` 的 `name` 一致。

### 2. 安装 Python 依赖

建议 Python 3.10 - 3.13（3.14 需要较新的 `greenlet` wheel，若安装失败请降级）。

```bash
cd secondhand-hunter
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

`requirements.txt` 只包含 `patchright`；`filter.py` 仅使用标准库。

### 3. 准备浏览器

脚本默认使用本机已安装的 **Google Chrome**（`channel="chrome"`）。没装 Chrome 时会回退到 patchright 自带 Chromium，此时先安装：

```bash
patchright install chromium
```

> 本项目实测环境：patchright 1.64.4 + Chromium 156（Chrome for Testing），Python 3.11。

### 4. 首次登录（由人完成）

```bash
python scripts/search.py "iPhone 14 Pro" --platform xianyu --limit 5
```

- 弹出的 Chrome 窗口是**有头**的，首次**必须**手动扫码登录闲鱼（搜索接口要求登录）。
- 登录态保存在 `--profile-dir`（默认见下方），下次复用。
- **Agent 不会输入账号密码，也不会代收验证码。**

默认 profile 位置：

- Windows：`%LOCALAPPDATA%\secondhand-hunter\chrome-profile`
- macOS / Linux：`~/.cache/secondhand-hunter/chrome-profile`

---

## 使用示例

### 1. 离线跑通（不访问平台）

```bash
python scripts/search.py --mock "iPhone 14 Pro" --max-price 4500 --min-storage 256 \
  --out data/mock.json
python scripts/filter.py data/mock.json --budget 4500 --out data/mock-report.json
```

### 2. 真实只读搜索

```bash
python scripts/search.py "iPhone 14 Pro" \
  --max-price 4500 \
  --min-storage 256 \
  --platform xianyu \
  --limit 20 \
  --out data/iphone14pro.json
```

**平台现状（2026-12 实测）：**

- **闲鱼**：搜索接口要求登录，首次运行会弹出扫码框，需用户用闲鱼 App 扫码；登录态保存在本地 profile，后续复用。
- **转转**：网页版无公开搜索入口（`/search?keyword=` 返回 404），且 `robots.txt` 为 `Disallow: /*?*`。脚本会跳过转转搜索；仅对用户提供的 `detail.html?infoId=` 链接做单条分析。平台恢复后可用 `--search-url "https://...?keyword={q}"` 覆盖。

常用参数：

| 参数 | 说明 |
|------|------|
| `--max-price` | 价格上限（元） |
| `--min-storage` | 最低容量（GB），无法识别的商品会保留并标注 `storage_match: unknown` |
| `--platform` | `xianyu` / `zhuanzhuan` / `both` |
| `--limit` | 每平台保留条数（默认 20） |
| `--scrolls` | 滚动屏数（默认 3，越大越慢） |
| `--human-timeout` | 等待人工处理验证码的秒数（默认 300） |
| `--no-wait` | 遇验证码立即退出，不等待 |
| `--mock` | 离线样例模式 |

### 3. 过滤与比价

```bash
python scripts/filter.py data/iphone14pro.json --budget 4500 \
  --out data/report.json
```

> 默认 `--baseline auto`：样本 ≥5 条时用样本中位数作基准（预算只是上限）；样本不足时用 `--budget`。需要严格按预算判断可加 `--baseline budget`。

参数速查：`--budget` 预算上限；`--baseline auto|median|budget` 基准策略；`--max-ratio 0.6` 异常低价阈值；`--format table|json|both` 输出格式。

输出示例：

```
## 筛选结论

- 基准价：¥4,199（median）；样本中位数：¥4,199
- 判定分布：OK 3 / CAUTION 2 / SUSPICIOUS 1 / REJECT 4

| # | 判定 | 价格 | 平台 | 标题 | 关键信号 |
|---|------|------|------|------|----------|
| 1 | REJECT | ¥1,999 | 闲鱼 | iPhone 14 Pro 256G 朋友代出… | 引流站外; 定金 / 押金 / 留货 |
| 2 | SUSPICIOUS | ¥3,100 | 闲鱼 | iPhone 14 Pro 256G… | 异常低价 |
| 3 | OK | ¥4,299 | 闲鱼 | iPhone 14 Pro 256G 国行… | 无 |
```

判定含义：

| 判定 | 含义 | 建议 |
|------|------|------|
| `OK` | 未发现已知红旗 | 可联系，但仍需验机（不等于安全） |
| `CAUTION` | 弱信号（官换、换屏、来源故事等） | 补充证据 / 压价 / 谨慎 |
| `SUSPICIOUS` | 异常低价或价格缺失 | 默认不建议交易 |
| `REJECT` | 命中高危红线 | 直接放弃 |

### 4. 在对话中触发 Skill

安装后直接对 Agent 说：

- "帮我在闲鱼和转转找 4500 以内、256G 以上的 iPhone 14 Pro，排除有锁和维修机。"
- "这条闲鱼链接靠谱吗？帮我按防骗清单过一遍。"
- "这个价格在行情里算贵还是便宜？"

Agent 应输出：结论 → 行情区间 → 候选表 → 风险项 → 需要人工完成的下一步。

---

## JSON 输出结构（search.py）

```json
{
  "meta": {
    "tool": "secondhand-hunter/search",
    "version": "0.1.0",
    "generated_at": "2026-12-10T14:32:00+08:00",
    "keyword": "iPhone 14 Pro",
    "max_price": 4500,
    "min_storage_gb": 256,
    "count": 18,
    "read_only": true,
    "headless": false,
    "delay_range_sec": [3, 8]
  },
  "items": [
    {
      "id": "123456789",
      "platform": "xianyu",
      "platform_label": "闲鱼",
      "title": "iPhone 14 Pro 256G 国行 电池92%",
      "price": 4299,
      "description": "自用一手机，箱说全，支持验机…",
      "url": "https://www.goofish.com/item?id=123456789",
      "storage_gb": 256,
      "storage_match": "ok",
      "collected_at": "2026-12-10T14:32:10+08:00",
      "source": "web-list"
    }
  ]
}
```

`filter.py` 会在每个 item 上追加 `verdict`、`risk_score`、`flags`、`price_vs_baseline`。

---

## 实测记录（2026-12-10）

| 项目 | 结果 |
|------|------|
| 语法编译 | `python -m py_compile scripts/search.py scripts/filter.py` PASS |
| 离线链路 | 8 条样例，判定 `OK 2 / CAUTION 2 / SUSPICIOUS 1 / REJECT 3` |
| 闲鱼搜索 | 搜索接口要求登录，页面弹出 `passport.goofish.com` 扫码框；登录后成功采集 15 条真实在售商品（预算 ≤¥4,500、容量 ≥256G） |
| 闲鱼报告 | `OK 5 / CAUTION 5 / SUSPICIOUS 1 / REJECT 4`，基准价取样本中位数 ¥2,166；产物见 `data/xianyu-real.json`、`data/report-real.json` |
| 转转搜索 | `/search?keyword=` 返回 404；`robots.txt` 为 `Disallow: /*?*`，脚本跳过搜索 |
| 运行环境 | Windows + Python 3.11.18 + patchright 1.64.4 + Chromium 156 |

---

## 常见问题

**Q：遇到滑块/验证码怎么办？**

脚本会暂停并打印提示，请在弹出窗口里手动完成，然后回到终端按 Enter。若使用非交互终端，脚本每 5 秒轮询一次，超过 `--human-timeout` 自动退出（退出码 `3`）。**不要尝试自动破解。**

**Q：搜索结果为 0 条？**

先确认登录是否完成（闲鱼搜索需要登录）。若是平台 DOM 改版或风控降级，先手动打开页面确认；可让用户提供 3-5 条商品文本/链接，用 `filter.py` 做离线分析。不要用无头浏览器硬抓。

**Q：为什么转转搜不出来？**

转转网页版目前没有公开搜索页（`/search` 返回 404），其 `robots.txt` 也禁止带查询参数的路径。脚本按合规要求跳过搜索，只支持用户提供 `detail.html?infoId=` 详情链接做单条分析。

**Q：会不会导致账号被封？**

本项目采用保守节奏与只读操作，但**不保证**不被风控。账号风险由使用者自行承担。建议使用小号或降低频率（每天 ≤ 3 次）。

**Q：为什么判定 `OK` 也不代表安全？**

规则只能识别已知话术，无法验证商品真伪、卖家信誉与赃物风险。最终必须人工验机、平台内交易。

**Q：能帮我下单/砍价/私聊吗？**

不能。这是项目刻意设置的边界。Agent 只输出信息与建议，交易动作由人完成。

---

## ⚠️ 风险与边界

> **请在使用前完整阅读本节。**

1. **仅供学习与研究**：本项目用于演示 Agent Skill 的结构、只读采集与规则过滤，不构成任何购买建议或安全保证。
2. **不执行交易**：不购买、不出价、不付定金、不私聊卖家、不代下单、不代付款。
3. **不保证绕过风控**：项目不提供、也不鼓励无头浏览器、代理池、指纹伪造、验证码破解等规避手段。平台规则随时变化，"能跑通"不代表"合规"。
4. **验证码一律转人工**：出现滑块、点选、短信、人脸或登录墙时，脚本必须暂停，由用户本人在浏览器中处理。
5. **数据可能失真**：列表页价格/库存随时变化，解析依赖页面结构，改版后可能失效或误读；请以平台页面为准。
6. **合规责任**：请遵守平台用户协议、《个人信息保护法》等法律法规；不得抓取或传播卖家个人信息，不得将数据用于骚扰、诈骗或商业转售。
7. **风险自担**：因使用本项目导致的账号受限、财产损失或法律纠纷，作者与贡献者不承担责任。

---

## License

[MIT](LICENSE)
