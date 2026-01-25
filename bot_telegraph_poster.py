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
    # 如果想用 graph.org，就改这里：
    # telegraph_api_url="https://api.graph.org",
)


# --------- 工具函数 ---------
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


async def post_to_telegraph(
    *,
    raw_text: str,
    user,
    is_markdown: bool,
    processing_message,
) -> None:
    """
    通用发文逻辑：
    - is_markdown=True：按 Markdown 处理
    - is_markdown=False：按纯文本处理
    """
    title = build_title_from_text(raw_text)

    if is_markdown:
        html_content = markdown_to_html(raw_text)
    else:
        html_content = plain_text_to
