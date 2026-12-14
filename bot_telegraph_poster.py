# bot_telegraph_poster.py
import asyncio
import json
import logging
import os
import re
import threading
import warnings
from datetime import datetime
from functools import wraps
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from typing import Optional
from urllib.parse import urljoin, urlsplit

import markdown  # Markdown -> HTML
from dotenv import load_dotenv
from html.parser import HTMLParser

import requests
from readability import Document
import html2text

from html_telegraph_poster.converter import convert_html_to_telegraph_format, OutputFormat
from html_telegraph_poster.errors import TelegraphError
from network_security import (
    MAX_HTML_BYTES, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE,
    PublicRateLimiter, bounded_request, bounded_json_request,
    install_log_redaction, public_url, network_budget,
)
from PIL import Image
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

# Telegraph 单页内容上限约 64KB（按 UTF-8 字节计）
TELEGRAPH_MAX_CONTENT_BYTES = 64 * 1024
# 单篇文章最多转存这么多张图，避免抓取过慢 / 超体积
MAX_ARTICLE_IMAGES = 30

DEFAULT_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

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

install_log_redaction((TELEGRAM_BOT_TOKEN, TELEGRAPH_ACCESS_TOKEN))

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
            if tag not in ("br", "img"):
                self._tag_stack.append(tag)
            attrs_str_list = []
            for k, v in attrs:
                if v is None:
                    continue
                if (tag == "a" and k == "href") or (tag == "img" and k == "src"):
                    try:
                        scheme = urlsplit(v.strip()).scheme.lower()
                    except ValueError:
                        continue
                    if scheme not in ("", "http", "https"):
                        continue
                    attrs_str_list.append(f'{k}="{escape(v, quote=True)}"')
                elif tag == "img" and k in ("alt", "title"):
                    attrs_str_list.append(f'{k}="{escape(v, quote=True)}"')
            attrs_str = ""
            if attrs_str_list:
                attrs_str = " " + " ".join(attrs_str_list)
            self._parts.append(f"<{tag}{attrs_str}>")

    def handle_endtag(self, tag):
        if self._tag_stack and self._tag_stack[-1] == tag and tag in ALLOWED_TAGS:
            self._tag_stack.pop()
            self._parts.append(f"</{tag}>")

    def handle_data(self, data):
        self._parts.append(escape(data, quote=False))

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


def create_telegraph_page(*, title, author, text, author_url):
    """Avoid the dependency's unbounded requests.post when publishing."""
    content = convert_html_to_telegraph_format(text, True, output_format=OutputFormat.PYTHON_LIST)
    serialized_content = json.dumps(content, ensure_ascii=False)
    if len(serialized_content.encode("utf-8")) > TELEGRAPH_MAX_CONTENT_BYTES:
        raise TelegraphError("CONTENT_TOO_BIG")
    payload = bounded_json_request(
        "https://api.telegra.ph/createPage", method="POST",
        json_body={"access_token": TELEGRAPH_ACCESS_TOKEN, "title": title[:256],
                   "author_name": author[:128], "author_url": (author_url or "")[:512],
                   "content": serialized_content},
    )
    if payload.get("ok") is not True:
        raise TelegraphError(str(payload.get("error", "API_ERROR")))
    result = payload.get("result")
    if not isinstance(result, dict) or not result.get("url"):
        raise ValueError("Telegraph 返回格式无效")
    return result


public_limiter = PublicRateLimiter()


def public_access_limited(handler):
    @wraps(handler)
    async def wrapped(update, context):
        user = update.effective_user
        message = update.effective_message
        if not message:
            return
        chat = update.effective_chat
        identity = ("user", user.id) if user else ("chat", chat.id if chat else None)
        if not public_limiter.allow(identity):
            # Drop excess updates silently; do not amplify floods with replies.
            return
        return await handler(update, context)
    return wrapped


# --------- 工具函数：标题、文本/Markdown 转 HTML ---------
def build_title_from_text(text: str, max_len: int = 64) -> str:
    """
    从文本生成标题：取第一行，超长截断
    """
    if not text or not text.strip():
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

    html_parts = [f"<p>{escape(line)}</p>" for line in lines]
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


def is_wechat_url(url: str) -> bool:
    return urlsplit(url).hostname == "mp.weixin.qq.com"


def html_to_markdown(html_fragment: str, *, ignore_images: bool = False) -> str:
    """HTML 片段 -> Markdown，供后续统一走 markdown_to_html。"""
    h = html2text.HTML2Text()
    h.ignore_links = False
    h.ignore_images = ignore_images
    h.body_width = 0
    return h.handle(html_fragment).strip()


def _download_image_bytes(url: str, *, referer: Optional[str] = None) -> tuple[bytes, str]:
    headers = dict(DEFAULT_HTTP_HEADERS)
    if referer:
        headers["Referer"] = referer
    content, content_type = bounded_request(url, headers=headers, max_bytes=MAX_IMAGE_BYTES)
    if len(content) < 100:
        raise ValueError("图片内容过小")
    return content, content_type


def _rehost_image_to_freeimage(content: bytes, content_type: str) -> str:
    """Decode only a bounded first frame, resize both transparent and RGB images."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(content)) as source:
            width, height = source.size
            if (width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS
                    or max(width, height) > MAX_IMAGE_SIDE):
                raise ValueError("图片像素或边长超过限制")
            source.seek(0)
            source.thumbnail((1600, 1600))
            transparent = source.mode in ("RGBA", "LA") or "transparency" in source.info
            with source.convert("RGBA" if transparent else "RGB") as img:
                with BytesIO() as buf:
                    img.save(buf, format="PNG" if transparent else "JPEG",
                             **({"optimize": True} if transparent else {"quality": 85, "optimize": True}))
                    data = buf.getvalue()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("转换后的图片超过大小限制")
    ext = "png" if transparent else "jpg"
    mime = "image/png" if transparent else "image/jpeg"
    payload = bounded_json_request(
        "https://freeimage.host/api/1/upload", method="POST",
        data={
            "key": os.getenv("FREEIMAGE_API_KEY", ""),
            "action": "upload",
            "format": "json",
        },
        files={"source": (f"image.{ext}", data, mime)},
        headers={"User-Agent": DEFAULT_HTTP_HEADERS["User-Agent"]},
    )
    image_obj = payload.get("image")
    image_obj = image_obj if isinstance(image_obj, dict) else {}
    image_url = image_obj.get("url") or image_obj.get("display_url") or payload.get("url")
    if not isinstance(image_url, str) or not image_url:
        raise ValueError("图床未返回图片地址")
    return public_url(image_url)


def rehost_image_url(url: str, *, referer: Optional[str] = None) -> Optional[str]:
    """Every image download, including known hosts, uses the restricted transport."""
    if not url:
        return None
    try:
        url = public_url(urljoin(referer or "", url))
        content, content_type = _download_image_bytes(url, referer=referer)
        new_url = _rehost_image_to_freeimage(content, content_type)
        logger.info("Rehosted image successfully")
        return new_url
    except Exception as exc:
        logger.warning("Image rehost failed (%s)", type(exc).__name__)
        return None


def _collect_img_srcs(el) -> list[str]:
    srcs: list[str] = []
    for img in el.xpath(".//img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original")
        if not src:
            continue
        # 过滤表情/1px 之类
        if any(x in src for x in ("emoji", "icon", "spacer", "loading")):
            continue
        srcs.append(src)
    return srcs


def _clean_wechat_element(el, *, image_map: Optional[dict[str, str]] = None) -> None:
    """原地清洗微信节点：去 script/style、修图片、去隐藏样式。"""
    for bad in el.xpath(".//script|.//style"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)

    for img in el.xpath(".//img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original")
        if image_map and src in image_map:
            src = image_map[src]
        if src:
            img.set("src", src)
        else:
            # 无效图直接丢掉
            parent = img.getparent()
            if parent is not None:
                parent.remove(img)
            continue
        for attr in list(img.attrib):
            if attr not in ("src", "alt", "title"):
                del img.attrib[attr]

    for node in el.xpath(".//*[@style]"):
        style = (node.get("style") or "").lower()
        if "visibility" in style or "opacity" in style:
            del node.attrib["style"]


def _element_to_markdown_paragraph(
    el, *, ignore_images: bool = False, image_map: Optional[dict[str, str]] = None
) -> str:
    """
    把一个块级节点转成 Markdown 段落。
    微信正文常用 section 当段落，html2text 整页转换会丢掉换行，
    所以必须按块拆开后再拼。
    """
    from lxml import html as lhtml

    _clean_wechat_element(el, image_map=image_map)
    raw = lhtml.tostring(el, encoding="unicode", method="html")
    md = html_to_markdown(raw, ignore_images=ignore_images)

    # 图片 markdown 需要单独成段，不能被压成一行空格
    # 先把 ![](...) 抽出来保护
    images = re.findall(r"!\[[^\]]*\]\([^)]+\)", md)
    for i, im in enumerate(images):
        md = md.replace(im, f"@@IMG{i}@@", 1)

    md = re.sub(r"\s*\n\s*", " ", md)
    md = re.sub(r"[ \t]{2,}", " ", md).strip()

    parts: list[str] = []
    if md and not re.fullmatch(r"(?:@@IMG\d+@@\s*)+", md):
        # 去掉残留图片占位后的正文
        text_only = re.sub(r"@@IMG\d+@@", "", md).strip(" -\t")
        if text_only:
            parts.append(text_only)
    for i, im in enumerate(images):
        # 只保留成功映射过的图；失败的原链接也保留试试
        parts.append(im)

    # 若只有占位残留
    if not parts and images:
        parts = images
    return "\n\n".join(parts).strip()


def extract_wechat_article(
    html: str, fallback_title: str, *, keep_images: bool = True
) -> tuple[str, str]:
    """
    专门解析微信公众号文章。
    正文在 #js_content，标题在 #activity-name；
    段落通常是顶层 section/p/div，不是标准 <p>。
    """
    from lxml import html as lhtml

    doc = lhtml.fromstring(html)

    title = ""
    title_nodes = doc.xpath('//*[@id="activity-name"]')
    if title_nodes:
        title = title_nodes[0].text_content().strip()
    if not title:
        m = re.search(
            r"var\s+msg_title\s*=\s*(?:htmlDecode\()?['\"](.*?)['\"]\)?",
            html,
        )
        if m:
            title = (
                m.group(1)
                .encode("utf-8")
                .decode("unicode_escape", errors="ignore")
                .strip()
            )
    if not title:
        title = fallback_title

    content_nodes = doc.xpath('//*[@id="js_content"]')
    if not content_nodes:
        raise ValueError("未找到微信正文节点 #js_content")

    content_el = content_nodes[0]
    text_preview = re.sub(r"\s+", "", content_el.text_content() or "")
    # 纯图文也可能几乎没字，放宽一点
    has_images = bool(content_el.xpath(".//img[@data-src or @src or @data-original]"))
    if len(text_preview) < 20 and not has_images:
        raise ValueError("微信正文过短，可能被反爬拦截或需要在微信内打开")

    # 先收集并转存图片
    image_map: dict[str, str] = {}
    if keep_images:
        all_srcs: list[str] = []
        for src in _collect_img_srcs(content_el):
            if src not in all_srcs:
                all_srcs.append(src)
        for src in all_srcs[:MAX_ARTICLE_IMAGES]:
            new_url = rehost_image_url(src, referer="https://mp.weixin.qq.com/")
            if new_url:
                image_map[src] = new_url
            else:
                # 转存失败时，微信原链也尝试保留（有些环境可显示）
                image_map[src] = src

    paragraphs: list[str] = []
    block_tags = {"section", "p", "div", "blockquote", "li", "h1", "h2", "h3", "h4"}

    for child in list(content_el):
        if not isinstance(child.tag, str):
            continue
        if child.tag.lower() in {"script", "style"}:
            continue

        plain = re.sub(r"\s+", "", child.text_content() or "")
        imgs = _collect_img_srcs(child) if keep_images else []
        if not plain and not imgs:
            continue

        # 纯图片块：直接输出 markdown 图片，顺序更稳
        if keep_images and not plain and imgs:
            for src in imgs:
                mapped = image_map.get(src, src)
                paragraphs.append(f"![]({mapped})")
            continue

        para = _element_to_markdown_paragraph(
            child,
            ignore_images=not keep_images,
            image_map=image_map if keep_images else None,
        )
        if para:
            paragraphs.append(para)

    # 兜底：没有顶层块时，整页转一次
    if not paragraphs:
        _clean_wechat_element(content_el, image_map=image_map if keep_images else None)
        content_html = lhtml.tostring(content_el, encoding="unicode", method="html")
        fallback_md = html_to_markdown(content_html, ignore_images=not keep_images)
        fallback_md = re.sub(r"([。！？；])\s*", r"\1\n\n", fallback_md)
        paragraphs = [p.strip() for p in fallback_md.split("\n\n") if p.strip()]

    markdown_body = "\n\n".join(paragraphs).strip()
    if not markdown_body or (
        len(re.sub(r"\s+", "", re.sub(r"!\[[^\]]*\]\([^)]+\)", "", markdown_body))) < 5
        and "![" not in markdown_body
    ):
        raise ValueError("微信正文转换为空")

    return title, markdown_body


@network_budget(seconds=90.0)
def fetch_article_from_url(url: str, timeout: int = 15) -> tuple[str, str]:
    """
    从 URL 抓取网页内容并提取正文。
    返回 (title, markdown_body)
    请求前做协议/端口/公网 IP 校验，并限制重定向与下载体积。
    """
    headers = dict(DEFAULT_HTTP_HEADERS)
    headers["Cache-Control"] = "no-cache"
    headers["Pragma"] = "no-cache"
    if is_wechat_url(url):
        headers["Referer"] = "https://mp.weixin.qq.com/"

    url = public_url(url)
    body, content_type = bounded_request(
        url, headers=headers, max_bytes=MAX_HTML_BYTES, timeout=timeout,
    )
    resp = requests.Response()
    resp.encoding = requests.utils.get_encoding_from_headers({"content-type": content_type})

    # 流式读取后 resp.text 不可用，这里自己定编码
    # 微信有时不带 charset，优先响应头，再从 <meta charset> 嗅探，最后 utf-8
    encoding = resp.encoding
    if not encoding or encoding.lower() in ("iso-8859-1", "ascii"):
        head = body[:4096].decode("ascii", "ignore")
        m = re.search(
            r"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", head, re.I
        )
        encoding = m.group(1) if m else "utf-8"
    try:
        html = body.decode(encoding, errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")

    if is_wechat_url(url):
        title, markdown_body = extract_wechat_article(
            html, fallback_title=url, keep_images=True
        )
        markdown_body = f"{markdown_body}\n\n---\n原文：{url}"
        return title, markdown_body

    # 通用站点：readability
    doc = Document(html)
    readable_title = (doc.short_title() or "").strip() or url
    readable_html = doc.summary(html_partial=True)

    # 尽量带图：把 img src 转存后再转 markdown
    try:
        from lxml import html as lhtml

        frag = lhtml.fromstring(readable_html)
        image_map: dict[str, str] = {}
        srcs = _collect_img_srcs(frag)
        for src in srcs[:MAX_ARTICLE_IMAGES]:
            new_url = rehost_image_url(src, referer=url)
            image_map[src] = new_url or src
        for img in frag.xpath(".//img"):
            src = img.get("src") or img.get("data-src") or img.get("data-original")
            if src and src in image_map:
                img.set("src", image_map[src])
        readable_html = lhtml.tostring(frag, encoding="unicode", method="html")
    except Exception as e:
        logger.warning("Generic image rewrite failed: %s", e)

    markdown_body = html_to_markdown(readable_html, ignore_images=False)
    if not markdown_body or len(markdown_body.strip()) < 20:
        raise ValueError("未能提取到有效正文")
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

    content_bytes = len(html_content.encode("utf-8"))
    if content_bytes > TELEGRAPH_MAX_CONTENT_BYTES:
        logger.warning(
            "Content too large before post: %s bytes (limit %s)",
            content_bytes,
            TELEGRAPH_MAX_CONTENT_BYTES,
        )
        await processing_message.edit_text(
            "⚠ 内容太长了，Telegraph 单篇文章大约只能放 64KB。\n"
            f"当前约 {content_bytes // 1024}KB。\n\n"
            "请缩短内容，或拆成多条消息分开发布。"
        )
        return

    try:
        author_name = user.full_name if user else "Telegram User"
        author_url: Optional[str] = None
        if user and user.username:
            author_url = f"https://t.me/{user.username}"

        response = await asyncio.to_thread(
            create_telegraph_page,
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
        try:
            await processing_message.edit_text(reply_text, parse_mode=None)
        except Exception as notification_error:
            # The page already exists. Never report this as a publishing failure.
            logger.warning("Page created, but notification failed (%s)",
                           type(notification_error).__name__)
            try:
                await processing_message.reply_text(
                    f"✅ 页面已发布：{url}\n原提示更新失败，请勿重复发布。",
                    parse_mode=None,
                )
            except Exception:
                logger.warning("Could not deliver the created page URL", exc_info=True)

    except TelegraphError as e:
        err = str(e)
        logger.exception("Telegraph API error: %s", e)
        if "CONTENT_TOO_BIG" in err:
            await processing_message.edit_text(
                "⚠ 内容太长了，Telegraph 单篇文章大约只能放 64KB。\n"
                "请缩短内容，或拆成多条消息分开发布。"
            )
        elif "TITLE_TOO_LONG" in err:
            await processing_message.edit_text(
                "⚠ 标题太长了（Telegraph 标题最多 256 字符，建议更短）。\n"
                "请把第一行缩短后再发。"
            )
        else:
            await processing_message.edit_text(
                "⚠ Telegraph 拒绝了这次发布。\n"
                "可以试试缩短内容，或换一种格式再发。"
            )
    except Exception as e:
        logger.exception("Error while posting to Telegraph: %s", e)
        await processing_message.edit_text(
            "⚠ 发布失败了，可能是网络问题，或者内容格式有问题。\n"
            "请稍后再试，或简化一下内容重新发一次。"
        )


# --------- 命令处理 ---------
@public_access_limited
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
    await update.effective_message.reply_text(text)


@public_access_limited
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "/start - 查看介绍\n"
        "/help - 查看帮助\n"
        "/md - 按 Markdown 模式发布（命令后面直接跟内容）\n\n"
        "额外：\n"
        "- 直接发一个 URL，我会自动抓正文并发布为 Telegraph 文章。\n"
        "- 注意：部分网站会有反爬 / 登录限制，可能抓不到正文。"
    )
    await update.effective_message.reply_text(text)


# /md 命令：Markdown 模式
@public_access_limited
async def md_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user

    full_text = message.text or ""
    parts = full_text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("请在 /md 后面加上你的 Markdown 内容哦。")
        return

    md_text = parts[1].strip()
    processing_msg = await safe_reply_text(
        message, "正在按 Markdown 模式发布到 telegra.ph，请稍等…"
    )

    await post_to_telegraph(
        raw_text=md_text,
        user=user,
        is_markdown=True,
        processing_message=processing_msg,
    )


# --------- 文本消息：自动识别 URL / 纯文本 ---------
@public_access_limited
async def handle_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    if not message or not message.text:
        return

    user = update.effective_user
    raw_text = message.text.strip()

    # 1. 如果消息内容是一个 URL，走“抓网页正文”流程
    url = is_single_url(raw_text)
    if url:
        processing_msg = await safe_reply_text(
            message,
            "检测到是一个 URL，正在抓取正文/图片并发布到 telegra.ph，请稍等…\n"
            "（如果有多张图，可能会多等一会儿）",
        )
        try:
            readable_title, markdown_body = await asyncio.to_thread(fetch_article_from_url, url)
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
            hint = (
                "⚠️ 抓取网页正文失败。\n"
                "目标可能受安全策略、大小限制或网络限制影响。\n\n"
                "常见情况：网站反爬、需要登录、正文在 JS 里动态加载。\n"
                "你可以手动复制正文内容再发给我；"
                "如果是微信链接，也可以再试一次。"
            )
            await processing_msg.edit_text(hint)
        return

    # 2. 否则，按照“纯文本模式”发 Telegraph
    processing_msg = await safe_reply_text(
        message, "正在发布到 telegra.ph（纯文本模式），请稍等…"
    )

    await post_to_telegraph(
        raw_text=raw_text,
        user=user,
        is_markdown=False,
        processing_message=processing_msg,
    )


@public_access_limited
async def handle_unsupported_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text(
        "目前只支持文本消息。\n"
        "- 直接发文本：纯文本模式\n"
        "- /md + 内容：Markdown 模式\n"
        "- 直接发 URL：自动抓取网页正文并发布"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """全局错误处理：超时/网络抖动时尽量补一句，避免用户感觉“没反应”。"""
    err = context.error
    logger.exception("Unhandled bot error: %s", err)

    # 尝试通知用户（失败就吞掉，别二次炸）
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "⚠ 刚才处理时网络超时了一下。\n"
                "Bot 还在，请再发一次；如果是长链接，可能要多等一会儿。"
            )
    except Exception:
        logger.warning("Failed to send error notice to user", exc_info=True)


async def safe_reply_text(message, text: str, *, retries: int = 3, **kwargs):
    """发送消息，遇 TimedOut/网络错误自动重试。"""
    import asyncio

    from telegram.error import NetworkError, TimedOut

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return await message.reply_text(text, **kwargs)
        except (TimedOut, NetworkError) as e:
            last_err = e
            logger.warning(
                "reply_text failed (%s/%s): %s", attempt, retries, e
            )
            await asyncio.sleep(1.5 * attempt)
    raise last_err  # type: ignore[misc]


# --------- Render 健康检查 HTTP 服务 ---------
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.rstrip("/") != "/health":
            self.send_error(404)
            return
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        logger.info("Health check: %s", format % args)


def start_health_server() -> ThreadingHTTPServer:
    port = int(os.getenv("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        name="health-http-server",
        daemon=True,
    )
    thread.start()
    logger.info("Health check server listening on 0.0.0.0:%s", port)
    return server


# --------- 主入口 ---------
def main() -> None:
    start_health_server()
    defaults = Defaults(parse_mode=ParseMode.HTML)
    application = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .defaults(defaults)
        .concurrent_updates(False)
        # 国内访问 Telegram API 偶尔慢，默认超时偏紧，容易“收到但不回”
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(30.0)
        .get_updates_connect_timeout(30.0)
        .get_updates_read_timeout(30.0)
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

    application.add_error_handler(on_error)

    logger.info("Bot started. Listening for updates...")
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
