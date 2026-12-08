# Telegram → Telegraph Bot

一个把 Telegram 文本 / Markdown / 网页链接 一键发布到 [telegra.ph](https://telegra.ph) 的小 Bot。

## 功能特性

- **纯文本模式**
  - 直接发送文本消息给 Bot
  - 每一行自动转换为一个 `<p>` 段落
  - 自动提取第一行作为标题

- **Markdown 模式**
  - 使用 `/md` 命令 + Markdown 内容
  - 支持标题、粗体、斜体、列表、代码块等
  - 自动转换为 Telegraph 支持的 HTML 格式

- **网页抓取模式**
  - 直接发送 URL 链接
  - 自动使用 `readability-lxml` 提取网页正文
  - 使用 `html2text` 转换为 Markdown
  - 保留网页原标题

- **智能标题生成**
  - 自动提取第一行作为标题
  - 超长标题自动截断（最多 64 字符）

## 快速开始

### 环境要求

- Python 3.10+（已测试 Python 3.14）
- pip 或 pip3
- 稳定的网络连接

### 1. 克隆项目

```bash
git clone https://github.com/Vitowong00/telegram-telegraph-bot.git
cd telegram-telegraph-bot
```

### 2. 创建虚拟环境

```bash
python3 -m venv venv
source venv/bin/activate  # macOS/Linux
# 或
venv\Scripts\activate  # Windows
```

### 3. 安装依赖

```bash
pip install -r requirements.txt
```

**依赖说明：**
- `python-telegram-bot>=22.6`（已验证 22.8 + Python 3.14）
- `html-telegraph-poster==0.5.0`
- `python-dotenv==1.0.1`
- `markdown==3.6`
- `readability-lxml==0.8.1`
- `html2text==2024.2.26`
- `requests==2.32.3`
- `lxml_html_clean`（已写入 requirements.txt）

### 4. 创建 Telegram Bot

1. 在 Telegram 中找到 [@BotFather](https://t.me/BotFather)
2. 发送 `/newbot` 命令
3. 按提示设置 Bot 名称和用户名
4. 获取 Bot Token（格式：`<数字>:<字母数字串>`）

### 5. 获取 Telegraph Access Token

在虚拟环境中运行以下命令：

```bash
python3 -c "from html_telegraph_poster import TelegraphPoster; t = TelegraphPoster(use_api=True); t.create_api_token('My Bot', 'bot'); print('Token:', t.access_token)"
```

复制输出的 Token。

### 6. 配置环境变量

创建 `.env` 文件：

```bash
touch .env
```

编辑 `.env` 文件，填入以下内容：

```env
TELEGRAM_BOT_TOKEN=你的_Telegram_Bot_Token
TELEGRAPH_ACCESS_TOKEN=你的_Telegraph_Access_Token
```

**示例：**
```env
TELEGRAM_BOT_TOKEN=YOUR_TELEGRAM_BOT_TOKEN
TELEGRAPH_ACCESS_TOKEN=YOUR_TELEGRAPH_ACCESS_TOKEN
FREEIMAGE_API_KEY=YOUR_FREEIMAGE_API_KEY
```

`FREEIMAGE_API_KEY` 用于图片转存；请自行配置，仓库不包含真实密钥。

### 7. 启动 Bot

**前台运行（测试用）：**
```bash
source venv/bin/activate
python3 bot_telegraph_poster.py
```

**后台运行（推荐）：**
```bash
source venv/bin/activate
nohup python3 bot_telegraph_poster.py > bot.log 2>&1 &
```

**查看日志：**
```bash
tail -f bot.log
```

**停止 Bot：**
```bash
pkill -f bot_telegraph_poster.py
```

## 使用方法

### 基础命令

- `/start` - 查看 Bot 介绍
- `/help` - 查看帮助信息
- `/md <内容>` - 使用 Markdown 模式发布

### 使用示例

**1. 纯文本发布**

直接发送文本消息：
```
这是标题
这是第一段内容
这是第二段内容
```

**2. Markdown 发布**

使用 `/md` 命令：
```
/md # 我的文章标题

这是一段**粗体**文字和*斜体*文字。

## 二级标题

- 列表项 1
- 列表项 2

代码示例：
​```python
print("Hello, Telegraph!")
​```
```

**3. 网页抓取**

直接发送 URL：
```
https://example.com/article
```

Bot 会自动抓取网页正文并发布到 Telegraph。

## 常见问题

### Q1: 安装依赖时出现 SSL 证书错误

**错误信息：**
```
SSL: CERTIFICATE_VERIFY_FAILED
```

**解决方案：**
使用虚拟环境安装依赖：
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Q2: 运行时提示 `lxml.html.clean` 模块错误

**错误信息：**
```
ImportError: lxml.html.clean module is now a separate project
```

**解决方案：**
```bash
pip install lxml_html_clean
```

### Q3: Python 3.14 兼容性问题

**错误信息：**
```
RuntimeError: Cannot close a running event loop
```

**解决方案：**
使用 `requirements.txt` 中的 `python-telegram-bot>=22.6`（推荐 22.8+）：
```bash
pip install -U "python-telegram-bot>=22.6"
```

如果 venv 是从旧路径迁移过来的，建议直接重建：
```bash
rm -rf venv
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Q4: 网页抓取失败

**可能原因：**
- 网站有反爬虫机制
- 网站需要登录
- 网站使用 JavaScript 动态加载内容

**解决方案：**
手动复制网页内容，使用纯文本或 Markdown 模式发布。

### Q5: Bot 停止后如何重启？

**重启命令：**
```bash
cd /Users/god/telegram-telegraph-bot
source venv/bin/activate
python3 bot_telegraph_poster.py
```

或使用后台运行：
```bash
nohup python3 bot_telegraph_poster.py > bot.log 2>&1 &
```

## 长期运行方案

如果需要 Bot 24/7 不间断运行，推荐以下方案：

### 方案 1：nohup 后台运行（本地）
适合临时使用，电脑关机后会停止。

### 方案 2：macOS launchd 服务（本地，推荐本机用）
适合 Mac 长期运行：登录自启，进程挂了会自动拉起。

```bash
# 安装并启动
./scripts/launchd.sh install

# 常用命令
./scripts/launchd.sh status
./scripts/launchd.sh restart
./scripts/launchd.sh stop
./scripts/launchd.sh logs
./scripts/launchd.sh uninstall
```

服务名：`com.vitoluck.telegram-telegraph-bot`
plist：`~/Library/LaunchAgents/com.vitoluck.telegram-telegraph-bot.plist`
日志：项目目录下 `bot.log`

> 注意：这是“登录用户级”自启。电脑关机 / 没登录时不会跑；Mac 睡眠时网络也可能断一会儿。

### 方案 3：云服务器部署（推荐）
适合生产环境，24小时不间断运行。

详细部署方案请参考项目文档或联系开发者。

## 技术栈

- **Telegram Bot API**: python-telegram-bot 22.8+（兼容 Python 3.14）
- **Telegraph API**: html-telegraph-poster 0.5.0
- **网页解析**: readability-lxml, html2text, lxml_html_clean
- **Markdown 转换**: markdown 3.6
- **HTTP 请求**: requests 2.32.3

## 项目结构

```
telegram-telegraph-bot/
├── bot_telegraph_poster.py  # 主程序
├── requirements.txt         # 依赖列表
├── .env                     # 环境变量配置（需自行创建）
├── .gitignore              # Git 忽略文件
├── README.md               # 项目说明
└── venv/                   # 虚拟环境（需自行创建）
```

## 注意事项

1. **安全性**
   - 不要将 `.env` 文件提交到 Git 仓库
   - 不要公开分享你的 Bot Token 和 Telegraph Token
   - 定期更换 Token 以确保安全

2. **使用限制**
   - Telegraph 单篇文章最大 64KB
   - 部分网站可能无法抓取（反爬虫、需登录等）
   - Bot 需要保持运行才能接收消息

3. **性能优化**
   - 使用虚拟环境隔离依赖
   - 定期清理日志文件
   - 考虑使用云服务器部署以获得更好的稳定性

## 贡献

欢迎提交 Issue 和 Pull Request！

## 许可证

MIT License

## 联系方式

- GitHub: [Vitowong00/telegram-telegraph-bot](https://github.com/Vitowong00/telegram-telegraph-bot)
- 问题反馈: [GitHub Issues](https://github.com/Vitowong00/telegram-telegraph-bot/issues)

---

**Enjoy using Telegram Telegraph Bot! 🚀**
