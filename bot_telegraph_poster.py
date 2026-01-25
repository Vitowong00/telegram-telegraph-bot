# bot_telegraph_poster.py
import logging
import os
from datetime import datetime
from typing import Optional

from dotenv import load_dotenv
from html_telegraph_poster import TelegraphPoster
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

import markdown  # 用来把 Markdown 转成 HTML
from html.parser import HTMLParser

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


class TelegraphHTMLSanitizer(HTMLParser):
    """
    简单 HTML 清洗器：
    - 只保留 ALLOWED_TAGS 里的标签
    - 其他标签的内容直接保留（当成纯文本）
    这是为了避免 markdown 生成一些 Telegraph 不支持的复杂标签。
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


# --------- 工具函数 ---------
def build_title_from_text(text: str, max_len: int = 64) -> str:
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
    # 用 markdown 库转 HTML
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
    # 再做一次白名单过滤
    clean_html = sanitize_html(raw_html)
    return clean_html


async def post_to_telegraph(
    *,
    raw_text: str,
    user,
    is_markdown: bool,
    processing_message,
) -> None:
    """
    通用的发文逻辑：
    - is_markdown=True：按 Markdown 处理
    - is_markdown=False：按纯文本处理
    """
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
        "我可以帮你把文本发到 telegra.ph。\n\n"
        "用法：\n"
        "1. 直接发文本：按『纯文本』模式，每行一个段落\n"
        "2. 用 /md 命令：按『Markdown 模式』解析\n\n"
        "示例：\n"
        "/md # 我的标题\\n\\n这是 **粗体** 文本\n"
    )
    await update.message.reply_text(text)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "/start - 查看介绍\n"
        "/help - 查看帮助\n"
        "/md - 按 Markdown 模式发布（在命令后面直接跟内容）\n\n"
        "说明：\n"
        "- 纯文本模式：适合随手记，每行变成一个 <p>\n"
        "- Markdown 模式：支持 # 标题、**粗体**、*斜体*、列表、代码块等\n"
        "- 注意 Telegraph 支持的 HTML 有限制，所以特别复杂的 Markdown 可能会被简化。"
    )
    await update.message.reply_text(text)


# /md 命令：Markdown 模式
async def md_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    user = update.effective_user

    # /md 后面的文本在 message.text 里
    full_text = message.text or ""
    # 去掉命令本身，只取后面的内容
    # /md 后可能有一个空格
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


# --------- 主要逻辑：处理「非命令」文本消息（默认纯文本模式） ---------
async def handle_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if not message or not message.text:
        return

    # 已经有 /md 命令的消息会被命令处理器截走，这里只处理普通文本
    user = update.effective_user
    raw_text = message.text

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
    await update.message.reply_text("目前只支持文本消息。\n如需 Markdown，请使用 /md 命令。")


# --------- 主入口 ---------
def main() -> None:
    application = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .parse_mode(ParseMode.HTML)  # 用于回复消息时显示简单格式（不影响我们发给 Telegraph 的 HTML）
        .build()
    )

    # 命令
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("md", md_command))

    # 文本消息（非命令），默认按纯文本模式处理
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
