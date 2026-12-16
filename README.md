# daily-digest

把"每天刷社交媒体"换成"每天收一份简报"。

用 GitHub Actions 定时抓取 RSS，经 LLM 筛选摘要后，以**交互卡片**推送到飞书 / 钉钉 / 企业微信群。每周日额外推送一份**本周回顾**。全程零服务器、零成本（LLM 可用免费额度）。

## 效果

**每日简报（飞书卡片）**

```
📰 每日简报 · 2026-12-16
共 6 条 · 08:02
────────────────────────
1. 某某发布新模型，推理成本降低一半
   机器之心｜这条会影响你做本地部署的成本判断
────────────────────────
2. ...
```

**每周回顾**：每周日多一张「🗓 本周回顾」，从一周推送过的内容里挑出主线，帮你复盘。

## 快速开始

### 1. 建仓库

把本项目推到你的 GitHub 仓库（public 或 private 都可以，public 的 Actions 分钟数不限）。

```bash
git init
git add .
git commit -m "init daily-digest"
git branch -M main
git remote add origin git@github.com:<你的用户名>/daily-digest.git
git push -u origin main
```

> 仓库需要允许 Actions 写回 `seen.json` / `history.json`。工作流已声明 `permissions: contents: write`；如果推送失败，到 **Settings → Actions → General → Workflow permissions** 勾选 **Read and write permissions**。

### 2. 配置 4 个 Secrets

**Settings → Secrets and variables → Actions → New repository secret**

| Secret | 必填 | 说明 |
|---|---|---|
| `WEBHOOK_URL` | ✅ | 群机器人 Webhook 地址（见下） |
| `LLM_BASE_URL` | ✅ | OpenAI 兼容接口地址 |
| `LLM_API_KEY` | ✅ | 对应 API Key |
| `LLM_MODEL` | ✅ | 模型名 |
| `DINGTALK_SECRET` | 可选 | 钉钉「加签」密钥 |

### 3. 拿到 Webhook

**飞书**：群 → 右上角设置 → 群机器人 → 添加机器人 → 自定义机器人 → 复制 Webhook。
安全设置选「自定义关键词」，填 `简报`（标题里已包含）。

**钉钉**：群 → 群设置 → 智能群助手 → 添加机器人 → 自定义 → 安全设置选「加签」，把密钥填到 `DINGTALK_SECRET`，Webhook 填到 `WEBHOOK_URL`。

**企业微信**：群 → 右上角 → 群机器人 → 添加 → 复制 Webhook。

### 4. 选一个 LLM

任意 OpenAI 兼容接口都行：

| 服务 | `LLM_BASE_URL` | `LLM_MODEL` | 备注 |
|---|---|---|---|
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` | 有免费额度，中文好 |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` | 极便宜 |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | 国内直连 |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` | 需要外网 |

### 5. 先手动测一次

**Actions → daily-digest → Run workflow**，勾选 `dry_run` 先看输出；确认无误后取消勾选再跑一次，群里应该能收到卡片。

## 配置信息源

编辑 `feeds.yaml`：

```yaml
feeds:
  - name: Hacker News
    url: https://hnrss.org/frontpage
  - name: 某B站UP主
    url: https://rsshub.app/bilibili/user/video/123456
    limit: 5          # 可选，该源最多取几条
```

**关于 RSSHub**：公众号、微博、知乎、B站等没有原生 RSS，需要 RSSHub 路由。公共实例 `rsshub.app` 经常限流/超时，稳定做法是：

- 免费部署一份到 Vercel / Railway / Render，然后把 URL 里的 `rsshub.app` 换成你的域名；
- 或公众号改用 [WeWe RSS](https://github.com/cooderl/wewe-rss) 自建。

## 可调参数

都通过环境变量（在 workflow 的 `env:` 里加）覆盖：

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ_OFFSET` | `8` | 时区偏移，用于判断"周日"和显示日期 |
| `MAX_PER_FEED` | `8` | 每个源最多取几条 |
| `MAX_AGE_HOURS` | `48` | 只保留多少小时内发布的条目 |
| `DAILY_LIMIT` | `8` | 每日简报最多几条 |
| `WEEKLY_LIMIT` | `10` | 周报最多几条 |
| `KEEP_DAYS` | `30` | 去重/历史记录保留天数 |
| `PUSH_EMPTY` | 未设置 | 设为 `1` 时，没内容也推一条"今日无更新" |
| `FORCE_WEEKLY` | 未设置 | 设为 `1` 时，本次额外生成周报 |

> **想更克制**：把 `DAILY_LIMIT` 调到 5，`MAX_PER_FEED` 调到 5。简报越短，你越可能真的看完。

## 本地调试

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 只打印，不推送（不需要 WEBHOOK_URL）
python main.py --dry-run

# 只测周报
python main.py --weekly --dry-run

# 强制每日+周报
python main.py --force-weekly --dry-run
```

`--dry-run` 时即使没配 LLM 也能跑，会直接取前 N 条。

## 工作方式

```
GitHub Actions（cron: 每天 UTC 00:00）
  └─ main.py
       ├─ 读 feeds.yaml
       ├─ 抓 RSS（requests + feedparser）
       ├─ seen.json 去重
       ├─ LLM 挑 8 条 + 写"为什么值得看"
       ├─ 推送飞书卡片 / 钉钉 / 企微 markdown
       ├─ 追加到 history.json
       └─ 回写 seen.json / history.json（同时让仓库保持活跃）
```

## 常见问题

**Q：为什么没收到推送？**
先看 Actions 日志。常见原因：Webhook 安全设置不匹配（关键词/加签）、LLM Key 无效、RSS 源被墙或限流。

**Q：定时不准？**
GitHub 的 cron 是 UTC，且高峰期可能延迟 5~15 分钟。要精确到分钟建议改用其他调度器。

**Q：仓库 60 天没动，定时任务停了？**
GitHub 会暂停长期无活动的仓库的 schedule。本项目每天回写状态文件，天然保持活跃。

**Q：飞书卡片没样式？**
确认机器人是「自定义机器人」，且使用的是 `interactive` 消息类型（代码已内置）。部分旧版客户端可能降级显示。

**Q：会不会又变成信息焦虑？**
建议：固定早上推送一次、限制条数、只订阅高信号源、关掉其他 App 的推送通知。这个项目的目标是**替代**信息流，而不是增加一个信息流。

## License

MIT
