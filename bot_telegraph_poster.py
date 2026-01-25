# bot_telegraph_poster.py
import logging
import os
import re
from datetime import datetime
from typing import Optional

import markdown  # Markdown -> HTML
from dotenv import load_dotenv
from html.parser import HTMLParser

import requests
from readability import Document
import html2text

from html_telegraph_poster import TelegraphPoster
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
    Defaults,
)

# --------- 基础初始化 ---------
load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAPH_ACCESS_TOKEN = os.getenv("TELEGRAPH_ACCESS_TOKEN")

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("请在 .env 中配置 TELEGRAM_BOT_TOKEN")

if not TELEGRAPH_ACCESS_TOKEN:
    raise RuntimeError("请在 .env 中配置 TELEGRAPH_ACCESS_TOKEN")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Telegraph 支持的标签（简单白名单）
ALLOWED_TAGS = {
    "a",
    "blockquote",
    "br",
    "em",
    "figure",
    "h3",
    "h4",
    "img",
    "p",
    "strong",
    "ul",
    "ol",
    "li",
    "code",
    "pre",
}

# 简单 URL 正则（只判断是不是 URL，不追求完美）
URL_PATTERN = re.compile(
    r"^(https?://[^\s]+)$",
    re.IGNORECASE,
)


class TelegraphHTMLSanitizer(HTMLParser):
    """
    简单 HTML 清洗器：
    - 只保留 ALLOWED_TAGS 里的标签
    - 其他标签的内容直接保留（当成纯文本）
    """

    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._tag_stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ALLOWED_TAGS:
            self._tag_stack.append(tag)
            attrs_str_list = []
            for k, v in attrs:
                # 只保留少数字段，防止奇怪的属性
                if tag == "a" and k in ("href",):
                    attrs_str_list.append(f'{k}="{v}"')
                elif tag == "img" and k in ("src", "alt", "title"):
                    attrs_str_list.append(f'{k}="{v}"')
            attrs_str = ""
            if attrs_str_list:
                attrs_str = " " + " ".join(attrs_str_list)
            self._parts.append(f"<{tag}{attrs_str}>")

    def handle_endtag(self, tag):
        if self._tag_stack and self._tag_stack[-1] == tag and tag in ALLOWED_TAGS:
            self._tag_stack.pop()
            self._parts.append(f"</{tag}>")

    def handle_data(self, data):
        self._parts.append(data)

    def get_html(self) -> str:
        # 简单收尾：确保没有没闭合的标签
        while self._tag_stack:
            tag = self._tag_stack.pop()
            self._parts.append(f"</{tag}>")
        return "".join(self._parts)


def sanitize_html(html: str) -> str:
    parser = TelegraphHTMLSanitizer()
    parser.feed(html)
    return parser.get_html()


# 创建 TelegraphPoster 实例（用 API 模式，可编辑历史文章）
telegraph_poster = TelegraphPoster(
    use_api=True,
    access_token=TELEGRAPH_ACCESS_TOKEN,
    # 想用 graph.org 就改这里：
    # telegraph_api_url="https://api.graph.org",
)


# --------- 工具函数：标题、文本/Markdown 转 HTML ---------
def build_title_from_text(text: str, max_len: int = 64) -> str:
    """
    从文本生成标题：取第一行，超长截断
    """
    if not text:
        return "Untitled"

    first_line = text.strip().splitlines()[0].strip()
    if not first_line:
        return "Untitled"

    if len(first_line) > max_len:
        return first_line[: max_len - 1] + "…"
    return first_line


def plain_text_to_html(text: str) -> str:
    """
    纯文本 -> HTML：按行分段
    """
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return "<p>(empty)</p>"

    html_parts = [f"<p>{line}</p>" for line in lines]
    return "\n".join(html_parts)


def markdown_to_html(md_text: str) -> str:
    """
    Markdown -> HTML -> 简单清洗
    """
    raw_html = markdown.markdown(
        md_text,
        extensions=[
            "fenced_code",
            "codehilite",
            "tables",
            "sane_lists",
        ],
        output_format="html5",
    )
    clean_html = sanitize_html(raw_html)
    return clean_html


# --------- 工具函数：URL 检测和网页内容提取 ---------
def is_single_url(text: str) -> Optional[str]:
    """
    如果消息内容是“仅含一个 URL”，返回这个 URL，否则返回 None。
    """
    stripped = text.strip()
    if URL_PATTERN.match(stripped):
        return stripped
    return None


def fetch_article_from_url(url: str, timeout: int = 10) -> tuple[str, str]:
    """
    从 URL 抓取网页内容并提取正文。
    返回 (title, markdown_body)
    - title: 文章标题（如果提取不到就用 URL）
    - markdown_body: 提取出来的正文（Markdown 格式）
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; TelegramTelegraphBot/1.0)",
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()

    html = resp.text

    # 用 readability 提取正文
    doc = Document(html)
    readable_title = doc.short_title() or url
    readable_html = doc.summary(html_partial=True)  # 只要正文部分

    # html -> markdown（方便后续再用 markdown_to_html 转回 HTML）
    h = html2text.HTML2Text()
    h.ignore_links = False  # 保留链接
    h.ignore_images = True  # 默认先不保留图片，需要的话可以改成 False
    h.body_width = 0        # 不自动换行
    markdown_body = h.handle(readable_html)

    return readable_title, markdown_body


async def post_to_telegraph(
    *,
    raw_text: str,
    user,
    is_markdown: bool,
    processing_message,
    explicit_title: Optional[str] = None,
) -> None:
    """
    通用发文逻辑：
    - is_markdown=True：按 Markdown 处理
    - is_markdown=False：按 纯文本 处理
    - explicit_title: 如果传了，就用这个做标题（比如来自网页）
    """
    if explicit_title:
        title = explicit_title
    else:
        title = build_title_from_text(raw_text)

    if is_markdown:
        html_content = markdown_to_html(raw_text)
    else:
        html_content = plain_text_to_html(raw_text)

    try:
        author_name = user.full_name if user else "Telegram User"
        author_url: Optional[str] = None
        if user and user.username:
            author_url = f"https://t.me/{user.username}"

        response = telegraph_poster.post(
            title=title,
            author=author_name,
            text=html_content,
            author_url=author_url,
        )

        url = response.get("url")
        path = response.get("path")

        logger.info(
            "Created Telegraph page for user %s (markdown=%s): %s (%s)",
            user.id if user else "unknown",
            is_markdown,
            url,
            path,
        )

        mode = "Markdown 模式" if is_markdown else "纯文本模式"
        reply_text = (
            f"✅ 发布成功！（{mode}）\n\n"
            f"标题：{title}\n"
            f"链接：{url}\n\n"
            f"创建时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        await processing_message.edit_text(reply_text)

    except Exception as e:
        logger.exception("Error while posting to Telegraph: %s", e)
        await processing_message.edit_text(
            "⚠ 发布失败了，可能是 Telegraph 服务暂时不可用，或者内容格式有问题。\n"
            "请稍后再试，或简化一下内容重新发一次。"
        )


# --------- 命令处理 ---------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "你好，我是 Telegraph Bot。\n\n"
        "我可以帮你把文本 / Markdown / 网页 一键发到 telegra.ph。\n\n"
        "用法：\n"
        "1. 直接发文本：按『纯文本模式』，每行一个段落\n"
        "2. 使用 /md 命令：按『Markdown 模式』解析\n"
        "3. 直接发一个 URL：我会自动抓取网页正文并发布\n\n"
        "示例：\n"
        "- 纯文本：直接发几行文字\n"
        "- Markdown：`/md # 标题\\n\\n这是 **粗体**`\n"
        "- 网页：`https://example.com/some-article`\n"
    )
    await update.message.reply_text(text)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "/start - 查看介绍\n"
        "/help - 查看帮助\n"
        "/md - 按 Markdown 模式发布（命令后面直接跟内容）\n\n"
        "额外：\n"
        "- 直接发一个 URL，我会自动抓正文并发布为 Telegraph 文章。\n"
        "- 注意：部分网站会有反爬 / 登录限制，可能抓不到正文。"
    )
    await update.message.reply_text(text)


# /md 命令：Markdown 模式
async def md_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    user = update.effective_user

    full_text = message.text or ""
    parts = full_text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("请在 /md 后面加上你的 Markdown 内容哦。")
        return

    md_text = parts[1].strip()
    processing_msg = await message.reply_text("正在按 Markdown 模式发布到 telegra.ph，请稍等…")

    await post_to_telegraph(
        raw_text=md_text,
        user=user,
        is_markdown=True,
        processing_message=processing_msg,
    )


# --------- 文本消息：自动识别 URL / 纯文本 ---------
async def handle_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if not message or not message.text:
        return

    user = update.effective_user
    raw_text = message.text.strip()

    # 1. 如果消息内容是一个 URL，走“抓网页正文”流程
    url = is_single_url(raw_text)
    if url:
        processing_msg = await message.reply_text(
            "检测到是一个 URL，正在抓取网页正文并发布到 telegra.ph，请稍等…"
        )
        try:
            readable_title, markdown_body = fetch_article_from_url(url)
            # 把 markdown_body 当成 Markdown，再走统一的 post_to_telegraph
            await post_to_telegraph(
                raw_text=markdown_body,
                user=user,
                is_markdown=True,
                processing_message=processing_msg,
                explicit_title=readable_title,
            )
        except Exception as e:
            logger.exception("Error while fetching article from URL: %s", e)
            await processing_msg.edit_text(
                "⚠️ 抓取网页正文失败，可能是该网站不允许抓取或需要登录。\n"
                "你可以尝试手动复制正文内容再发给我。"
            )
        return

    # 2. 否则，按照“纯文本模式”发 Telegraph
    processing_msg = await message.reply_text("正在发布到 telegra.ph（纯文本模式），请稍等…")

    await post_to_telegraph(
        raw_text=raw_text,
        user=user,
        is_markdown=False,
        processing_message=processing_msg,
    )


async def handle_unsupported_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.message.reply_text(
        "目前只支持文本消息。\n"
        "- 直接发文本：纯文本模式\n"
        "- /md + 内容：Markdown 模式\n"
        "- 直接发 URL：自动抓取网页正文并发布"
    )


# --------- 主入口 ---------
def main() -> None:
    defaults = Defaults(parse_mode=ParseMode.HTML)
    application = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .defaults(defaults)
        .build()
    )

    # 命令
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("md", md_command))

    # 文本消息（非命令）：自动识别 URL / 纯文本
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )

    # 其他类型消息
    application.add_handler(
        MessageHandler(~filters.TEXT & ~filters.COMMAND, handle_unsupported_message)
    )

    logger.info("Bot started. Listening for updates...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
