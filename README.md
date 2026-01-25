# Telegram → Telegraph Bot

一个把 Telegram 文本 / Markdown / 网页链接 一键发布到 [telegra.ph](https://telegra.ph) 的小 Bot。

## 功能

- 纯文本消息：
  - 直接发给 Bot，按「纯文本模式」处理
  - 每一行会变成一个 `<p>` 段落
- Markdown 模式：
  - 使用 `/md` 命令，后面跟 Markdown 内容
  - 支持 `# 标题`、`**粗体**`、`*斜体*`、列表、代码块等
- 网页 URL：
  - 直接发一条只包含 URL 的消息：
    - Bot 用 `readability-lxml` 抓取网页正文
    - 用 `html2text` 转成 Markdown，再转换为 Telegraph 支持的 HTML
    - 用网页标题作为 Telegraph 标题
- 自动生成标题：
  - 默认取第一行作为标题，超长会截断

## 准备工作

### 1. 创建 Telegram Bot

在 Telegram 中找到 `@BotFather`：

- 发送 `/newbot`，按提示创建 Bot
- 拿到 `BOT_TOKEN`，稍后写入 `.env`

### 2. 创建 Telegraph 账号并获取 Access Token

安装依赖包：

```bash
pip install html-telegraph-poster
