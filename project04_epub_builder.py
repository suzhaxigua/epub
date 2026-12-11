"""实战项目 4（Step 2 实验版）：多章节公开网页 → 标准 EPUB 电子书生成器（零第三方依赖）

特点：
- 仅使用 Python 标准库（urllib / html.parser / zipfile / xml），零安装即可直接运行；
- 自动识别 UTF-8 与常见中文旧站编码（GBK / GB18030）；
- 双深度栈自动机精准截取目录区（--toc-id / --toc-class）与正文区（--content-id / --content-class）；
- 生成符合 EPUB 3.0 + EPUB 2 NCX 兼容规范的 .epub 文件，可直接双击用 Mac「图书 / Apple Books」打开。

使用规范：
- 仅适用于公开可访问、无登录/付费墙/DRM 加密/验证码限制的网页或本地沙盒文件；
- 抓取远程多章节时默认礼貌限速（--delay 0.8 秒），请先用 --limit 5 做小规模实验。

运行示例：
  1) 零参数运行本地 3 章节沙盒实验（生成 web_sandbox/output/demo_book.epub）：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/project04_epub_builder.py

  2) 先探测某个公开目录页抓到了哪些章节链接（不下载正文）：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/project04_epub_builder.py \\
       --url "https://example.org/book/index.html" --inspect

  3) 抓取公开多章节网页并打包为 EPUB（先试抓前 5 章）：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/project04_epub_builder.py \\
       --url "https://example.org/book/index.html" \\
       --title "我的电子书" --author "作者名" \\
       --toc-id "chapter-list" --content-id "content" \\
       --limit 5 --out /Users/liang/Documents/python-lab/04_project_url_saver/web_sandbox/output/test.epub
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
from html import escape as html_escape
from html.parser import HTMLParser
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.request import Request, urlopen
import uuid
import xml.etree.ElementTree as ET
import zipfile

SANDBOX_BOOK_DIR = Path(__file__).parent / "web_sandbox" / "demo_book"
DEFAULT_OUT_DIR = Path(__file__).parent / "web_sandbox" / "output"

IGNORED_TAGS = {"head", "script", "style", "nav", "footer", "noscript", "iframe", "aside"}
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
BLOCK_BREAK_TAGS = {"p", "div", "br", "h1", "h2", "h3", "h4", "li", "blockquote", "section", "article"}


@dataclass
class Chapter:
    title: str
    url: str
    paragraphs: list[str]


def _normalize_charset(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip().strip("\"'").lower()
    if cleaned in {"gb2312", "gbk", "gb_2312", "x-gbk"}:
        return "gb18030"
    return cleaned


def decode_html_bytes(raw: bytes, header_charset: str | None = None) -> str:
    """智能解码网页字节流：优先响应头，再探测 HTML <meta charset>，兼容 UTF-8 与中文 GB18030。"""
    candidates: list[str] = []
    norm_header = _normalize_charset(header_charset)
    if norm_header and norm_header != "iso-8859-1":
        candidates.append(norm_header)

    head_ascii = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"charset\s*=\s*['\"]?\s*([a-zA-Z0-9._-]+)", head_ascii, flags=re.IGNORECASE)
    if m:
        meta_cs = _normalize_charset(m.group(1))
        if meta_cs and meta_cs not in candidates:
            candidates.append(meta_cs)

    for fallback in ("utf-8", "gb18030"):
        if fallback not in candidates:
            candidates.append(fallback)

    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode(candidates[0], errors="replace")


def fetch_html(url: str, timeout: float = 15.0) -> str:
    """抓取公开网页或本地 file:// URL 的 HTML（自动处理 gzip 与编码）。"""
    req = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "PythonLab-EPUBArchiver/0.2"
            ),
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            header_cs = resp.headers.get_content_charset()
            return decode_html_bytes(raw, header_charset=header_cs)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"抓取失败 ({url}): {exc}") from exc


def _matches_selector(
    attrs_dict: dict[str, str | None],
    target_id: str | None,
    target_class: str | None,
) -> bool:
    if target_id and attrs_dict.get("id") != target_id:
        return False
    if target_class:
        classes = (attrs_dict.get("class") or "").split()
        if target_class not in classes:
            return False
    return bool(target_id or target_class)


# ============================================================
# 1. 目录页章节链接提取器（支持指定容器 id/class + 正则过滤）
# ============================================================
class _TocParser(HTMLParser):
    def __init__(self, toc_id: str | None = None, toc_class: str | None = None) -> None:
        super().__init__()
        self.toc_id = toc_id
        self.toc_class = toc_class
        self.use_container = bool(toc_id or toc_class)

        self.target_depth = 0
        self.ignore_depth = 0
        self.in_anchor = False
        self.current_href: str | None = None
        self.current_text: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.page_title: list[str] = []
        self._in_title = False

    def _active(self) -> bool:
        if self.ignore_depth > 0:
            return False
        return (not self.use_container) or (self.target_depth > 0)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag == "title":
            self._in_title = True

        if self.use_container:
            if self.target_depth > 0:
                if tag not in VOID_TAGS:
                    self.target_depth += 1
            elif _matches_selector(attrs_dict, self.toc_id, self.toc_class):
                self.target_depth = 1

        if tag in IGNORED_TAGS and not (self.use_container and self.target_depth == 1):
            self.ignore_depth += 1
            return

        if self._active() and tag == "a":
            href = attrs_dict.get("href")
            if href:
                self.in_anchor = True
                self.current_href = href.strip()
                self.current_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

        if tag == "a" and self.in_anchor:
            title = re.sub(r"\s+", " ", "".join(self.current_text)).strip()
            if self.current_href and title:
                self.links.append((title, self.current_href))
            self.in_anchor = False
            self.current_href = None
            self.current_text = []

        if tag in IGNORED_TAGS and self.ignore_depth > 0:
            self.ignore_depth = max(0, self.ignore_depth - 1)

        if self.use_container and self.target_depth > 0 and tag not in VOID_TAGS:
            self.target_depth = max(0, self.target_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.page_title.append(data)
        if self.in_anchor and self._active():
            self.current_text.append(data)


def extract_toc_chapters(
    toc_html: str,
    base_url: str,
    toc_id: str | None = None,
    toc_class: str | None = None,
    link_regex: str | None = None,
    allowed_schemes: tuple[str, ...] = ("http", "https", "file"),
) -> tuple[str, list[tuple[str, str]]]:
    """从目录页提取 (页面标题, [(章节标题, 绝对URL), ...])，自动商掉锚点并保序去重。"""
    parser = _TocParser(toc_id=toc_id, toc_class=toc_class)
    parser.feed(toc_html)
    parser.close()

    pattern = re.compile(link_regex) if link_regex else None
    seen: set[str] = set()
    chapters: list[tuple[str, str]] = []
    base_clean, _ = urldefrag(base_url)

    for title, href in parser.links:
        abs_url = urljoin(base_url, href)
        clean_url, _ = urldefrag(abs_url)
        scheme = urlparse(clean_url).scheme
        if scheme not in allowed_schemes:
            continue
        if clean_url == base_clean or clean_url in seen:
            continue
        if pattern and not pattern.search(clean_url):
            continue
        seen.add(clean_url)
        chapters.append((title, clean_url))

    guessed_title = re.sub(r"\s+", " ", "".join(parser.page_title)).strip() or "未命名电子书"
    return guessed_title, chapters


# ============================================================
# 2. 单章正文段落提取器（双深度栈自动机，同时兼容 <p> 和 <br><br> 排版）
# ============================================================
class _SubtreeParagraphParser(HTMLParser):
    def __init__(self, content_id: str | None = None, content_class: str | None = None) -> None:
        super().__init__()
        self.content_id = content_id
        self.content_class = content_class
        self.use_container = bool(content_id or content_class)

        self.target_depth = 0
        self.ignore_depth = 0
        self._buf: list[str] = []
        self.paragraphs: list[str] = []

    def _active(self) -> bool:
        if self.ignore_depth > 0:
            return False
        return (not self.use_container) or (self.target_depth > 0)

    def _flush(self) -> None:
        if not self._buf:
            return
        text = re.sub(r"[ \t\r\n\u3000]+", " ", "".join(self._buf)).strip()
        self._buf = []
        if text:
            self.paragraphs.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if self.use_container:
            if self.target_depth > 0:
                if tag not in VOID_TAGS:
                    self.target_depth += 1
            elif _matches_selector(attrs_dict, self.content_id, self.content_class):
                self.target_depth = 1
                return

        if tag in IGNORED_TAGS:
            self.ignore_depth += 1
            return

        if self._active() and tag in BLOCK_BREAK_TAGS:
            self._flush()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._active() and tag == "br":
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in IGNORED_TAGS and self.ignore_depth > 0:
            self.ignore_depth = max(0, self.ignore_depth - 1)
            return

        if self._active() and tag in BLOCK_BREAK_TAGS:
            self._flush()

        if self.use_container and self.target_depth > 0 and tag not in VOID_TAGS:
            self.target_depth = max(0, self.target_depth - 1)
            if self.target_depth == 0:
                self._flush()

    def handle_data(self, data: str) -> None:
        if self._active():
            self._buf.append(data)

    def finalize(self) -> list[str]:
        self._flush()
        return self.paragraphs


def extract_chapter_paragraphs(
    html_text: str,
    content_id: str | None = None,
    content_class: str | None = None,
) -> list[str]:
    """提取单章干净正文段落；若指定容器未命中则自动降级为整页正文提取。"""
    parser = _SubtreeParagraphParser(content_id=content_id, content_class=content_class)
    parser.feed(html_text)
    parser.close()
    paragraphs = parser.finalize()
    if paragraphs or not (content_id or content_class):
        return paragraphs

    # 容器未命中时降级到整页提取，避免空章
    fallback = _SubtreeParagraphParser()
    fallback.feed(html_text)
    fallback.close()
    return fallback.finalize()


# ============================================================
# 3. 零依赖 EPUB 3.0（+ NCX 兼容）打包引擎
# ============================================================
STYLE_CSS = """body {
  font-family: "PingFang SC", "Songti SC", "Noto Serif CJK SC", Georgia, serif;
  line-height: 1.8;
  margin: 1.2em;
}
h1 {
  font-size: 1.35em;
  margin-bottom: 1em;
  border-bottom: 1px solid #ddd;
  padding-bottom: 0.3em;
}
p {
  text-indent: 2em;
  margin: 0.65em 0;
}
"""


def _render_chapter_xhtml(chapter: Chapter) -> str:
    title_esc = html_escape(chapter.title)
    body_parts = [f"  <h1>{title_esc}</h1>"]
    for para in chapter.paragraphs:
        body_parts.append(f"  <p>{html_escape(para)}</p>")
    body_html = "\n".join(body_parts)
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN" lang="zh-CN">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{title_esc}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )
    # 严格校验生成的每一章都是合法 XML，防止电子书阅读器解析失败
    ET.fromstring(xhtml.encode("utf-8"))
    return xhtml


def build_epub(
    title: str,
    author: str,
    chapters: list[Chapter],
    output_path: Path,
    language: str = "zh-CN",
) -> Path:
    """将章节列表打包为符合 EPUB 3.0 (+ NCX 兼容) 标准的 .epub 文件。"""
    if not chapters:
        raise ValueError("章节列表为空，无法生成 EPUB。")

    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    title_esc = html_escape(title)
    author_esc = html_escape(author)

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    manifest_items = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine_items: list[str] = []
    nav_lis: list[str] = []
    ncx_points: list[str] = []
    chapter_files: list[tuple[str, str]] = []

    for idx, chap in enumerate(chapters, start=1):
        cid = f"chap_{idx:04d}"
        fname = f"{cid}.xhtml"
        xhtml = _render_chapter_xhtml(chap)
        chapter_files.append((f"OEBPS/{fname}", xhtml))

        chap_title_esc = html_escape(chap.title)
        manifest_items.append(
            f'    <item id="{cid}" href="{fname}" media-type="application/xhtml+xml"/>'
        )
        spine_items.append(f'    <itemref idref="{cid}"/>')
        nav_lis.append(f'      <li><a href="{fname}">{chap_title_esc}</a></li>')
        ncx_points.append(
            f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
            f"      <navLabel><text>{chap_title_esc}</text></navLabel>\n"
            f'      <content src="{fname}"/>\n'
            "    </navPoint>"
        )

    nav_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{title_esc} — 目录</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        f"    <h1>{title_esc}</h1>\n"
        "    <ol>\n"
        + "\n".join(nav_lis)
        + "\n    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    )

    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{book_uuid}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{title_esc}</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(ncx_points)
        + "\n  </navMap>\n"
        "</ncx>\n"
    )

    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="bookid">{book_uuid}</dc:identifier>\n'
        f"    <dc:title>{title_esc}</dc:title>\n"
        f"    <dc:creator>{author_esc}</dc:creator>\n"
        f"    <dc:language>{language}</dc:language>\n"
        f'    <meta property="dcterms:modified">{modified}</meta>\n'
        "  </metadata>\n"
        "  <manifest>\n"
        + "\n".join(manifest_items)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n'
        + "\n".join(spine_items)
        + "\n  </spine>\n"
        "</package>\n"
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # EPUB 规范硬性要求：mimetype 必须是压缩包内第一个文件，且必须无压缩（ZIP_STORED）
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"))
        zf.writestr("OEBPS/style.css", STYLE_CSS.encode("utf-8"))
        zf.writestr("OEBPS/content.opf", content_opf.encode("utf-8"))
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"))
        zf.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"))
        for arcname, xhtml in chapter_files:
            zf.writestr(arcname, xhtml.encode("utf-8"))

    return output_path


def prepend_dedication(chapters: list[Chapter], dedication: str | None) -> list[Chapter]:
    """若提供了非空扉页寄语，则构造「扉页」章节插在列表最前面（不修改原列表）。"""
    if not dedication or not dedication.strip():
        return list(chapters)
    paras = [line.strip() for line in dedication.splitlines() if line.strip()]
    if not paras:
        return list(chapters)
    return [Chapter(title="扉页", url="", paragraphs=paras), *chapters]


def single_page_to_epub(
    url: str,
    output_path: Path,
    title: str | None = None,
    author: str = "公开网页归档",
    content_id: str | None = None,
    content_class: str | None = None,
    dedication: str | None = None,
) -> tuple[Path, list[Chapter]]:
    """抓取单篇公开网页文章并打包为标准 .epub 电子书。"""
    html_text = fetch_html(url)
    guessed_title, _ = extract_toc_chapters(html_text, base_url=url)
    book_title = title or guessed_title
    paragraphs = extract_chapter_paragraphs(
        html_text,
        content_id=content_id,
        content_class=content_class,
    )
    if not paragraphs:
        raise RuntimeError("未能从该页面提取到正文段落，请检查页面是否需要登录或调整正文容器参数。")
    chapters = prepend_dedication(
        [Chapter(title=book_title, url=url, paragraphs=paragraphs)],
        dedication=dedication,
    )
    saved = build_epub(
        title=book_title,
        author=author,
        chapters=chapters,
        output_path=output_path,
    )
    return saved, chapters


def crawl_book_to_epub(
    toc_url: str,
    output_path: Path,
    title: str | None = None,
    author: str = "Unknown",
    toc_id: str | None = None,
    toc_class: str | None = None,
    content_id: str | None = None,
    content_class: str | None = None,
    link_regex: str | None = None,
    limit: int | None = None,
    delay: float = 0.8,
    dedication: str | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> Path:
    """从目录页抓取多章节正文并生成标准 .epub 电子书。"""
    print(f"1) 读取目录页：{toc_url}")
    toc_html = fetch_html(toc_url)
    guessed_title, toc_entries = extract_toc_chapters(
        toc_html,
        base_url=toc_url,
        toc_id=toc_id,
        toc_class=toc_class,
        link_regex=link_regex,
    )
    book_title = title or guessed_title
    if limit is not None:
        toc_entries = toc_entries[:limit]

    print(f"   书名：{book_title}｜计划抓取 {len(toc_entries)} 章")
    if not toc_entries:
        raise RuntimeError("目录页未匹配到任何章节链接，请先用 --inspect 检查链接与容器参数。")

    chapters: list[Chapter] = []
    is_remote = not toc_url.startswith("file://")
    total = len(toc_entries)
    for idx, (chap_title, chap_url) in enumerate(toc_entries, start=1):
        msg = f"[{idx}/{total}] 抓取：{chap_title}"
        print(f"   {msg} -> {chap_url}")
        if progress_callback:
            progress_callback(idx, total, msg)
        chap_html = fetch_html(chap_url)
        paragraphs = extract_chapter_paragraphs(
            chap_html,
            content_id=content_id,
            content_class=content_class,
        )
        chapters.append(Chapter(title=chap_title, url=chap_url, paragraphs=paragraphs))
        if is_remote and idx < total and delay > 0:
            time.sleep(delay)

    final_chapters = prepend_dedication(chapters, dedication=dedication)
    saved = build_epub(
        title=book_title,
        author=author,
        chapters=final_chapters,
        output_path=output_path,
    )
    print(f"\n完成！已生成 EPUB：{saved}（共 {len(final_chapters)} 节，{saved.stat().st_size} 字节）")
    return saved


def main() -> None:
    parser = argparse.ArgumentParser(description="多章节公开网页 → EPUB 电子书生成器（零依赖版）")
    parser.add_argument("--url", help="目录页 URL（省略则运行本地 3 章节沙盒实验）")
    parser.add_argument("--title", help="电子书书名（省略则自动取目录页 <title>）")
    parser.add_argument("--author", default="公开网页归档", help="作者名")
    parser.add_argument("--out", help="输出 .epub 文件路径")
    parser.add_argument("--toc-id", help="目录列表所在容器的 HTML id（例如 chapter-list）")
    parser.add_argument("--toc-class", help="目录列表所在容器的 HTML class")
    parser.add_argument("--content-id", help="章节正文所在容器的 HTML id（例如 content）")
    parser.add_argument("--content-class", help="章节正文所在容器的 HTML class")
    parser.add_argument("--link-regex", help="只保留匹配该正则的章节链接")
    parser.add_argument("--limit", type=int, help="最多抓取前 N 章（建议实验时先设 3~5）")
    parser.add_argument("--delay", type=float, default=0.8, help="远程每章之间的礼貌间隔秒数")
    parser.add_argument("--inspect", action="store_true", help="仅探测目录页抓取到的链接，不下载正文")
    args = parser.parse_args()

    if not args.url:
        # 默认本地 3 章节沙盒实验
        demo_toc = (SANDBOX_BOOK_DIR / "index.html").as_uri()
        out_path = DEFAULT_OUT_DIR / "demo_book.epub"
        saved = crawl_book_to_epub(
            toc_url=demo_toc,
            output_path=out_path,
            title="素数漫游记（沙盒实验）",
            author="Euler 沙盒测试",
            toc_id="chapter-list",
            content_id="content",
        )
        # 快速校验 EPUB 压缩包不变量
        with zipfile.ZipFile(saved, "r") as zf:
            names = zf.namelist()
            assert names[0] == "mimetype", "EPUB 第一个条目必须是 mimetype"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED, "mimetype 必须无压缩"
            assert "OEBPS/chap_0001.xhtml" in names and "OEBPS/chap_0003.xhtml" in names
            ch1 = zf.read("OEBPS/chap_0001.xhtml").decode("utf-8")
            ch2 = zf.read("OEBPS/chap_0002.xhtml").decode("utf-8")
            assert "AD_NOISE_SHOULD_NOT_APPEAR" not in ch1, "script 广告噪声未被过滤"
            assert "页脚广告" not in ch1, "footer 广告未被过滤"
            assert "1 &lt; 2 &amp; 3 &gt; 2" in ch2, "XML 特殊符号未正确转义"
        print("沙盒 EPUB 结构与内容断言全部通过！可在 Finder 中双击该 .epub 用 Mac「图书」直接打开预览。")
        return

    if args.inspect:
        toc_html = fetch_html(args.url)
        guessed_title, chapters = extract_toc_chapters(
            toc_html,
            base_url=args.url,
            toc_id=args.toc_id,
            toc_class=args.toc_class,
            link_regex=args.link_regex,
        )
        print(f"页面标题：{guessed_title}")
        print(f"共匹配到 {len(chapters)} 条候选章节链接（展示前 15 条）：")
        for idx, (ctitle, curl) in enumerate(chapters[:15], start=1):
            print(f"  {idx:2d}. {ctitle}  -->  {curl}")
        return

    out_path = Path(args.out) if args.out else (DEFAULT_OUT_DIR / "output_book.epub")
    crawl_book_to_epub(
        toc_url=args.url,
        output_path=out_path,
        title=args.title,
        author=args.author,
        toc_id=args.toc_id,
        toc_class=args.toc_class,
        content_id=args.content_id,
        content_class=args.content_class,
        link_regex=args.link_regex,
        limit=args.limit,
        delay=args.delay,
    )


if __name__ == "__main__":
    main()
