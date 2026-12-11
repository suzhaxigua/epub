"""实战项目 4（Step 2）：本地 TXT → 精装 EPUB 电子书编译器（正则自动分章 + 扉页寄语）

运行方式（在终端执行）：
  1) 零参数运行沙盒测试（验证练习 1 & 2）：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/project04_txt_to_epub.py

  2) 完成后，可直接编译任意本地 .txt 文件为 .epub：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/project04_txt_to_epub.py \\
       --txt /path/to/book.txt --title "书名" --author "作者" --dedication "送给你的一本小书"
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import zipfile

# 直接复用昨天写好的零依赖 EPUB 3.0 打包引擎！
from project04_epub_builder import Chapter, build_epub

SANDBOX_DIR = Path(__file__).parent / "web_sandbox"
SAMPLE_TXT = SANDBOX_DIR / "sample_novel.txt"
OUTPUT_DIR = SANDBOX_DIR / "output"

# 常见中英文章节标题正则表达式（可按需要自定义扩展）
DEFAULT_CHAPTER_PATTERN = re.compile(
    r"^\s*(第[0-9一二三四五六七八九十百千万零〇两]+[章节回卷部集].*|Chapter\s+\d+.*)$",
    flags=re.IGNORECASE,
)


# ============================================================
# 练习 1：编码自适应读取 & 正则自动分章（按边界标记做集合划分）
# ============================================================
def read_text_auto(txt_path: Path) -> str:
    """读取本地 .txt 文件，自动兼容 UTF-8（含 BOM）与中文 Windows 常见的 GB18030 编码。"""
    raw = txt_path.read_bytes()
    # TODO 1: 依次尝试用 ("utf-8-sig", "gb18030") 解码 raw：
    #   for enc in ("utf-8-sig", "gb18030"):
    #       try:
    #           return raw.decode(enc)
    #       except UnicodeDecodeError:
    #           continue
    #   如果都失败，最后兜底返回 raw.decode("utf-8", errors="replace")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def split_txt_into_chapters(
    raw_text: str,
    chapter_pattern: re.Pattern[str] = DEFAULT_CHAPTER_PATTERN,
) -> list[Chapter]:
    """用正则表达式识别章节边界，将纯文本切分为有序的 Chapter 列表。

    数学直觉：
        设行序列为 (L_1, L_2, ..., L_n)，满足 chapter_pattern.match(L_i) 的行
        构成区间划分的端点，将整本书切分为若干个互不相交的连续片段：
        [前言(若非空), 第一章, 第二章, ...]。
    """
    # TODO 2: 遍历 raw_text.splitlines()，完成按章节边界切分：
    #   提示：
    #   1) 维护当前章节标题 current_title: str | None = None
    #      和当前段落缓冲 current_paras: list[str] = []，以及总结果 chapters: list[Chapter] = []
    #   2) 对每一行 line：
    #      - 先清理首尾空白与中文全角空格：cleaned = line.strip(" \t\r\n\u3000")
    #      - 如果 cleaned 为空，跳过（continue）
    #      - 如果 chapter_pattern.match(cleaned) 命中：
    #          a) 若 current_title is not None 或 current_paras 非空：
    #             把上一章封装为 Chapter(title=current_title or "前言", url="", paragraphs=current_paras)
    #             追加到 chapters
    #          b) 开启新章：current_title = cleaned，current_paras = []
    #      - 否则：把 cleaned 追加到 current_paras
    #   3) 循环结束后，别忘了收尾！若 current_title is not None 或 current_paras 非空：
    #      把最后一章（若整本书都没匹配到章标题，标题可用 "正文"）追加到 chapters
    #   4) 返回 chapters
    current_title: str | None = None
    current_paras: list[str] = []
    chapters: list[Chapter] = []
    for line in raw_text.splitlines():
        cleaned = line.strip(" \t\r\n\u3000")
        if not cleaned:
            continue
        if chapter_pattern.match(cleaned):
            if current_title is not None or current_paras:
                chapters.append(Chapter(title=current_title or "前言", url="", paragraphs=current_paras))
            current_title = cleaned
            current_paras = []
        else:
            current_paras.append(cleaned)
    if current_title is not None or current_paras:
        chapters.append(Chapter(title=current_title or "正文", url="", paragraphs=current_paras))
    return chapters


# ============================================================
# 练习 2：加入专属扉页寄语并编译为标准 .epub 电子书
# ============================================================
def txt_file_to_epub(
    txt_path: Path,
    output_path: Path,
    title: str | None = None,
    author: str = "本地整理",
    dedication: str | None = None,
    chapter_pattern: re.Pattern[str] = DEFAULT_CHAPTER_PATTERN,
) -> tuple[Path, list[Chapter]]:
    """读取本地 .txt 文件，自动分章，可选插入扉页寄语，打包为 .epub。"""
    # TODO 3: 串联读取与分章：
    #   1) raw_text = read_text_auto(txt_path)
    #   2) chapters = split_txt_into_chapters(raw_text, chapter_pattern=chapter_pattern)
    #   3) 如果 dedication 非空且 dedication.strip() 非空：
    #      把扉页拆成非空行列表，构造 Chapter(title="扉页", url="", paragraphs=...)，
    #      用 chapters.insert(0, ...) 插到最前面！
    raw_text = read_text_auto(txt_path)
    chapters = split_txt_into_chapters(raw_text, chapter_pattern=chapter_pattern)
    if dedication and dedication.strip():
        dedication_paras = [line.strip() for line in dedication.splitlines() if line.strip()]
        chapters.insert(0, Chapter(title="扉页", url="", paragraphs=dedication_paras))

    # TODO 4: 调用昨天模块里的 build_epub(...) 完成编译并返回 (saved_path, chapters)：
    #   book_title = title or txt_path.stem
    #   saved_path = build_epub(title=book_title, author=author, chapters=chapters, output_path=output_path)
    #   return saved_path, chapters
    book_title = title or txt_path.stem
    saved_path = build_epub(title=book_title, author=author, chapters=chapters, output_path=output_path)
    return saved_path, chapters


# ============================================================
# 沙盒验证 & 命令行入口
# ============================================================
def _run_sandbox_check() -> None:
    print(f"读取沙盒测试文本：{SAMPLE_TXT.name}")

    # 验证练习 1
    try:
        text = read_text_auto(SAMPLE_TXT)
        chapters = split_txt_into_chapters(text)
        print(f"\n[练习 1 通过] 成功切分为 {len(chapters)} 个部分：")
        for idx, ch in enumerate(chapters, start=1):
            print(f"  {idx}. {ch.title}（{len(ch.paragraphs)} 段）")
        assert len(chapters) == 4, f"期望 4 部分（前言 + 3 章），实际得到 {len(chapters)}"
        assert chapters[0].title == "前言", f"第一部分应为「前言」，实际是 {chapters[0].title}"
        assert chapters[1].title.startswith("第一章"), "第二部分应为第一章"
        assert chapters[2].title.startswith("第2章"), "第三部分应为第2章"
        assert chapters[3].title.startswith("Chapter 3"), "第四部分应为 Chapter 3"
        assert all(not p.startswith("\u3000") for ch in chapters for p in ch.paragraphs), "段落首部仍残留全角空格"
    except NotImplementedError as e:
        print(f"\n[练习 1 待完成] {e}")

    # 验证练习 2
    out_epub = OUTPUT_DIR / "sample_novel.epub"
    try:
        saved, final_chapters = txt_file_to_epub(
            txt_path=SAMPLE_TXT,
            output_path=out_epub,
            title="咖啡馆里的素数猜想",
            author="PythonLab",
            dedication="愿穆穆的每一页都有好心情",
        )
        print(f"\n[练习 2 通过] 已编译 EPUB：{saved}（共 {len(final_chapters)} 节，{saved.stat().st_size} 字节）")
        assert len(final_chapters) == 5, f"加上扉页应为 5 节，实际 {len(final_chapters)}"
        assert final_chapters[0].title == "扉页", "第一节应为「扉页」"
        with zipfile.ZipFile(saved, "r") as zf:
            first_ch = zf.read("OEBPS/chap_0001.xhtml").decode("utf-8")
            assert "愿穆穆的每一页都有好心情" in first_ch, "扉页寄语未写入 EPUB"
        print("全部断言检查通过！现在就能在 Finder 里双击该 .epub 用 Mac「图书」预览！")
    except NotImplementedError as e:
        print(f"\n[练习 2 待完成] {e}")


def main() -> None:
    parser = argparse.ArgumentParser(description="本地 TXT → 精装 EPUB 电子书编译器")
    parser.add_argument("--txt", help="本地 .txt 文件路径（省略则运行沙盒自测）")
    parser.add_argument("--title", help="书名（省略则用文件名）")
    parser.add_argument("--author", default="本地整理", help="作者名")
    parser.add_argument("--dedication", help="可选：自定义扉页寄语（支持 \\n 换行）")
    parser.add_argument("--out", help="输出 .epub 路径（省略则保存在 .txt 同目录）")
    args = parser.parse_args()

    if not args.txt:
        _run_sandbox_check()
        return

    txt_path = Path(args.txt).expanduser().resolve()
    out_path = Path(args.out).expanduser().resolve() if args.out else txt_path.with_suffix(".epub")
    dedication = args.dedication.replace("\\n", "\n") if args.dedication else None
    saved, chapters = txt_file_to_epub(
        txt_path=txt_path,
        output_path=out_path,
        title=args.title,
        author=args.author,
        dedication=dedication,
    )
    print(f"编译完成：{saved}（共 {len(chapters)} 节）")


if __name__ == "__main__":
    main()
