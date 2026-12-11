"""实战项目 4（合二为一桌面版）：EPUB 工坊（本地 TXT + 公开网页 → 精装 EPUB 电子书）

统一管线：
    输入源（本地 .txt 文件  ⊔  公开单页/多章节 URL）
        → 抽取统一中间表示 list[Chapter]
        → 可选插入专属扉页寄语
        → 零依赖编译为标准 EPUB 3.0 (+ NCX 兼容) 电子书

运行方式：
  1) 启动图形界面：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/app_epub_studio.py

  2) 无界面自动化冒烟测试（验证 TXT / 单页 URL / 多章节 URL 三条路径全部通过）：
     uv run --directory /Users/liang/Documents/python-lab python 04_project_url_saver/app_epub_studio.py --smoke-test
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import zipfile

from project04_epub_builder import (
    DEFAULT_OUT_DIR,
    SANDBOX_BOOK_DIR,
    crawl_book_to_epub,
    extract_toc_chapters,
    fetch_html,
    single_page_to_epub,
)
from project04_txt_to_epub import (
    DEFAULT_CHAPTER_PATTERN,
    SAMPLE_TXT,
    read_text_auto,
    split_txt_into_chapters,
    txt_file_to_epub,
)


def open_file(path: Path) -> None:
    """跨平台用默认阅读器打开文件（macOS 会自动用「图书 / Apple Books」打开 .epub）。"""
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def reveal_in_file_manager(path: Path) -> None:
    """在访达 / 文件管理器中定位高亮该文件。"""
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(path)], check=False)
    elif sys.platform == "win32":
        subprocess.run(["explorer", "/select,", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path.parent)], check=False)


class EpubStudioApp:
    """合二为一的 EPUB 工坊桌面应用：同时支持本地 TXT 编译与公开网页抓取。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("EPUB 工坊 — 本地 TXT & 公开网页电子书生成器")
        self.root.geometry("760x680")
        self.root.minsize(680, 600)

        self.last_output: Path | None = None
        self.is_busy: bool = False

        # 公共元数据变量
        self.title_var = tk.StringVar()
        self.author_var = tk.StringVar(value="个人整理")

        # Tab 1: 本地 TXT 变量
        self.txt_path_var = tk.StringVar()
        self.chapter_regex_var = tk.StringVar(value=DEFAULT_CHAPTER_PATTERN.pattern)

        # Tab 2: 公开网页 URL 变量
        self.url_var = tk.StringVar()
        self.url_mode_var = tk.StringVar(value="toc")  # "toc" 或 "single"
        self.toc_id_var = tk.StringVar()
        self.toc_class_var = tk.StringVar()
        self.content_id_var = tk.StringVar()
        self.content_class_var = tk.StringVar()
        self.link_regex_var = tk.StringVar()
        self.limit_var = tk.StringVar(value="20")
        self.delay_var = tk.StringVar(value="0.8")

        self._build_ui()

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        # 顶部公共元数据区
        meta_frame = ttk.LabelFrame(outer, text="电子书信息（TXT 与网页模式共用）", padding=10)
        meta_frame.pack(fill=tk.X, pady=(0, 10))
        meta_frame.columnconfigure(1, weight=1)
        meta_frame.columnconfigure(3, weight=1)

        ttk.Label(meta_frame, text="书名（可留空自动识别）：").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        ttk.Entry(meta_frame, textvariable=self.title_var).grid(row=0, column=1, sticky=tk.EW, padx=(0, 14))

        ttk.Label(meta_frame, text="作者：").grid(row=0, column=2, sticky=tk.W, padx=(0, 6))
        ttk.Entry(meta_frame, textvariable=self.author_var).grid(row=0, column=3, sticky=tk.EW)

        ttk.Label(meta_frame, text="专属扉页寄语（可选，多行）：").grid(
            row=1, column=0, sticky=tk.NW, pady=(8, 0), padx=(0, 6)
        )
        self.dedication_text = tk.Text(meta_frame, height=3, wrap=tk.WORD)
        self.dedication_text.grid(row=1, column=1, columnspan=3, sticky=tk.EW, pady=(8, 0))

        # 中间双标签页
        notebook = ttk.Notebook(outer)
        notebook.pack(fill=tk.X, pady=(0, 10))

        self._build_txt_tab(notebook)
        self._build_url_tab(notebook)

        # 底部进度条 + 日志 + 快捷打开按钮
        status_frame = ttk.LabelFrame(outer, text="运行日志与结果", padding=8)
        status_frame.pack(fill=tk.BOTH, expand=True)

        bar_row = ttk.Frame(status_frame)
        bar_row.pack(fill=tk.X, pady=(0, 6))

        self.progress = ttk.Progressbar(bar_row, mode="determinate", maximum=100)
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self.open_btn = ttk.Button(bar_row, text="用图书打开 EPUB", command=self._on_open_last, state=tk.DISABLED)
        self.open_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.reveal_btn = ttk.Button(bar_row, text="在访达中显示", command=self._on_reveal_last, state=tk.DISABLED)
        self.reveal_btn.pack(side=tk.LEFT)

        log_wrap = ttk.Frame(status_frame)
        log_wrap.pack(fill=tk.BOTH, expand=True)

        self.log_box = tk.Text(log_wrap, height=11, wrap=tk.WORD, state=tk.DISABLED)
        scroll = ttk.Scrollbar(log_wrap, orient=tk.VERTICAL, command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=scroll.set)
        self.log_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self._log("欢迎使用 EPUB 工坊！请在上方切换「本地 TXT 转 EPUB」或「公开网页转 EPUB」。")

    def _build_txt_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=12)
        notebook.add(tab, text="  本地 TXT → EPUB  ")
        tab.columnconfigure(1, weight=1)

        ttk.Label(tab, text="选择 .txt 文件：").grid(row=0, column=0, sticky=tk.W, padx=(0, 8))
        ttk.Entry(tab, textvariable=self.txt_path_var).grid(row=0, column=1, sticky=tk.EW, padx=(0, 8))
        ttk.Button(tab, text="浏览...", command=self._on_pick_txt).grid(row=0, column=2)

        ttk.Label(tab, text="章节标题正则：").grid(row=1, column=0, sticky=tk.W, pady=(10, 0), padx=(0, 8))
        ttk.Entry(tab, textvariable=self.chapter_regex_var).grid(
            row=1, column=1, columnspan=2, sticky=tk.EW, pady=(10, 0)
        )

        btn_row = ttk.Frame(tab)
        btn_row.grid(row=2, column=0, columnspan=3, sticky=tk.W, pady=(12, 0))
        ttk.Button(btn_row, text="预览分章结果", command=self._on_preview_txt).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn_row, text="一键编译为 EPUB...", command=self._on_export_txt).pack(side=tk.LEFT)

    def _build_url_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=12)
        notebook.add(tab, text="  公开网页 URL → EPUB  ")
        tab.columnconfigure(1, weight=1)
        tab.columnconfigure(3, weight=1)

        ttk.Label(tab, text="公开网页 URL：").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        ttk.Entry(tab, textvariable=self.url_var).grid(row=0, column=1, columnspan=3, sticky=tk.EW)

        mode_row = ttk.Frame(tab)
        mode_row.grid(row=1, column=0, columnspan=4, sticky=tk.W, pady=(8, 4))
        ttk.Label(mode_row, text="网页类型：").pack(side=tk.LEFT, padx=(0, 8))
        ttk.Radiobutton(mode_row, text="多章节目录页", variable=self.url_mode_var, value="toc").pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Radiobutton(mode_row, text="单页公开文章", variable=self.url_mode_var, value="single").pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Label(mode_row, text="（仅支持公开可访问、无登录/付费墙/验证码页面）").pack(side=tk.LEFT)

        ttk.Label(tab, text="目录容器 id：").grid(row=2, column=0, sticky=tk.W, pady=(4, 0), padx=(0, 6))
        ttk.Entry(tab, textvariable=self.toc_id_var).grid(row=2, column=1, sticky=tk.EW, pady=(4, 0), padx=(0, 12))
        ttk.Label(tab, text="目录容器 class：").grid(row=2, column=2, sticky=tk.W, pady=(4, 0), padx=(0, 6))
        ttk.Entry(tab, textvariable=self.toc_class_var).grid(row=2, column=3, sticky=tk.EW, pady=(4, 0))

        ttk.Label(tab, text="正文容器 id：").grid(row=3, column=0, sticky=tk.W, pady=(6, 0), padx=(0, 6))
        ttk.Entry(tab, textvariable=self.content_id_var).grid(row=3, column=1, sticky=tk.EW, pady=(6, 0), padx=(0, 12))
        ttk.Label(tab, text="正文容器 class：").grid(row=3, column=2, sticky=tk.W, pady=(6, 0), padx=(0, 6))
        ttk.Entry(tab, textvariable=self.content_class_var).grid(row=3, column=3, sticky=tk.EW, pady=(6, 0))

        ttk.Label(tab, text="链接正则（可选）：").grid(row=4, column=0, sticky=tk.W, pady=(6, 0), padx=(0, 6))
        ttk.Entry(tab, textvariable=self.link_regex_var).grid(row=4, column=1, sticky=tk.EW, pady=(6, 0), padx=(0, 12))

        opt_right = ttk.Frame(tab)
        opt_right.grid(row=4, column=2, columnspan=2, sticky=tk.EW, pady=(6, 0))
        ttk.Label(opt_right, text="最多章数：").pack(side=tk.LEFT)
        ttk.Entry(opt_right, textvariable=self.limit_var, width=6).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(opt_right, text="间隔(秒)：").pack(side=tk.LEFT)
        ttk.Entry(opt_right, textvariable=self.delay_var, width=6).pack(side=tk.LEFT, padx=(4, 0))

        btn_row = ttk.Frame(tab)
        btn_row.grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(10, 0))
        ttk.Button(btn_row, text="先探测目录链接", command=self._on_inspect_url).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn_row, text="抓取并生成 EPUB...", command=self._on_export_url).pack(side=tk.LEFT)

    # ---- 辅助方法（全部线程安全） ----
    def _log(self, text: str) -> None:
        def append() -> None:
            self.log_box.configure(state=tk.NORMAL)
            self.log_box.insert(tk.END, text + "\n")
            self.log_box.see(tk.END)
            self.log_box.configure(state=tk.DISABLED)

        self.root.after(0, append)

    def _set_progress(self, value: float) -> None:
        self.root.after(0, lambda: self.progress.configure(value=value))

    def _set_last_output(self, path: Path) -> None:
        def update() -> None:
            self.last_output = path
            self.open_btn.configure(state=tk.NORMAL)
            self.reveal_btn.configure(state=tk.NORMAL)

        self.root.after(0, update)

    def _get_dedication(self) -> str | None:
        text = self.dedication_text.get("1.0", tk.END).strip()
        return text or None

    def _run_in_worker(self, task_name: str, fn) -> None:
        if self.is_busy:
            messagebox.showinfo("提示", "当前有任务正在执行，请稍候完成。")
            return
        self.is_busy = True
        self._set_progress(0)

        def runner() -> None:
            try:
                fn()
                self._set_progress(100)
            except Exception as exc:  # noqa: BLE001
                self._log(f"[错误] {task_name}失败：{exc}")
                self.root.after(0, lambda err=str(exc): messagebox.showerror(f"{task_name}失败", err))
            finally:
                self.is_busy = False

        threading.Thread(target=runner, daemon=True).start()

    # ---- Tab 1 事件：本地 TXT ----
    def _on_pick_txt(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择要编译的本地 .txt 文件",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if chosen:
            self.txt_path_var.set(chosen)
            if not self.title_var.get().strip():
                self.title_var.set(Path(chosen).stem)

    def _compile_chapter_regex(self) -> re.Pattern[str]:
        pattern_str = self.chapter_regex_var.get().strip() or DEFAULT_CHAPTER_PATTERN.pattern
        return re.compile(pattern_str, flags=re.IGNORECASE)

    def _on_preview_txt(self) -> None:
        raw_path = self.txt_path_var.get().strip()
        if not raw_path:
            messagebox.showwarning("提示", "请先选择一个本地 .txt 文件。")
            return
        txt_path = Path(raw_path)
        if not txt_path.is_file():
            messagebox.showerror("错误", f"文件不存在：{txt_path}")
            return
        try:
            pat = self._compile_chapter_regex()
            content = read_text_auto(txt_path)
            chapters = split_txt_into_chapters(content, chapter_pattern=pat)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("预览失败", str(exc))
            return

        self._log(f"\n--- 分章预览：{txt_path.name}（共识别 {len(chapters)} 节）---")
        for idx, ch in enumerate(chapters[:30], start=1):
            self._log(f"  {idx:3d}. {ch.title}（{len(ch.paragraphs)} 段）")
        if len(chapters) > 30:
            self._log(f"  ...（其余 {len(chapters) - 30} 节已省略）")

    def _on_export_txt(self) -> None:
        raw_path = self.txt_path_var.get().strip()
        if not raw_path:
            messagebox.showwarning("提示", "请先选择一个本地 .txt 文件。")
            return
        txt_path = Path(raw_path)
        if not txt_path.is_file():
            messagebox.showerror("错误", f"文件不存在：{txt_path}")
            return

        default_name = (self.title_var.get().strip() or txt_path.stem) + ".epub"
        save_str = filedialog.asksaveasfilename(
            title="保存 EPUB 电子书",
            initialdir=str(txt_path.parent),
            initialfile=default_name,
            defaultextension=".epub",
            filetypes=[("EPUB 电子书", "*.epub")],
        )
        if not save_str:
            return

        out_path = Path(save_str)
        title = self.title_var.get().strip() or None
        author = self.author_var.get().strip() or "个人整理"
        dedication = self._get_dedication()
        pat = self._compile_chapter_regex()

        def work() -> None:
            self._log(f"\n开始编译本地 TXT：{txt_path.name} ...")
            self._set_progress(35)
            saved, chapters = txt_file_to_epub(
                txt_path=txt_path,
                output_path=out_path,
                title=title,
                author=author,
                dedication=dedication,
                chapter_pattern=pat,
            )
            self._set_last_output(saved)
            self._log(f"编译完成！输出：{saved}（共 {len(chapters)} 节，{saved.stat().st_size} 字节）")
            self.root.after(
                0,
                lambda: messagebox.showinfo("生成成功", f"已生成 EPUB：\n{saved}\n共 {len(chapters)} 节"),
            )

        self._run_in_worker("TXT 编译", work)

    # ---- Tab 2 事件：公开网页 URL ----
    def _on_inspect_url(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("提示", "请先输入公开网页 URL。")
            return
        toc_id = self.toc_id_var.get().strip() or None
        toc_class = self.toc_class_var.get().strip() or None
        link_regex = self.link_regex_var.get().strip() or None

        def work() -> None:
            self._log(f"\n正在探测目录页：{url}")
            self._set_progress(30)
            html = fetch_html(url)
            guessed_title, chapters = extract_toc_chapters(
                html,
                base_url=url,
                toc_id=toc_id,
                toc_class=toc_class,
                link_regex=link_regex,
            )
            if not self.title_var.get().strip():
                self.root.after(0, lambda t=guessed_title: self.title_var.set(t))
            self._log(f"页面标题：{guessed_title}｜共匹配到 {len(chapters)} 条章节链接（显示前 20 条）：")
            for idx, (ctitle, curl) in enumerate(chapters[:20], start=1):
                self._log(f"  {idx:2d}. {ctitle}  -->  {curl}")

        self._run_in_worker("探测目录", work)

    def _on_export_url(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("提示", "请先输入公开网页 URL。")
            return

        default_name = (self.title_var.get().strip() or "web_book") + ".epub"
        save_str = filedialog.asksaveasfilename(
            title="保存 EPUB 电子书",
            initialfile=default_name,
            defaultextension=".epub",
            filetypes=[("EPUB 电子书", "*.epub")],
        )
        if not save_str:
            return

        out_path = Path(save_str)
        mode = self.url_mode_var.get()
        title = self.title_var.get().strip() or None
        author = self.author_var.get().strip() or "公开网页归档"
        dedication = self._get_dedication()
        toc_id = self.toc_id_var.get().strip() or None
        toc_class = self.toc_class_var.get().strip() or None
        content_id = self.content_id_var.get().strip() or None
        content_class = self.content_class_var.get().strip() or None
        link_regex = self.link_regex_var.get().strip() or None

        limit_raw = self.limit_var.get().strip()
        limit = int(limit_raw) if limit_raw else None
        delay_raw = self.delay_var.get().strip()
        delay = float(delay_raw) if delay_raw else 0.8

        def work() -> None:
            if mode == "single":
                self._log(f"\n正在抓取单页公开文章：{url}")
                self._set_progress(40)
                saved, chapters = single_page_to_epub(
                    url=url,
                    output_path=out_path,
                    title=title,
                    author=author,
                    content_id=content_id,
                    content_class=content_class,
                    dedication=dedication,
                )
                self._set_last_output(saved)
                self._log(f"单页归档完成！输出：{saved}（共 {len(chapters)} 节，{saved.stat().st_size} 字节）")
            else:
                self._log(f"\n开始抓取多章节公开网页：{url}")

                def on_progress(idx: int, total: int, msg: str) -> None:
                    self._log("  " + msg)
                    self._set_progress(round(idx / max(total, 1) * 95, 1))

                saved = crawl_book_to_epub(
                    toc_url=url,
                    output_path=out_path,
                    title=title,
                    author=author,
                    toc_id=toc_id,
                    toc_class=toc_class,
                    content_id=content_id,
                    content_class=content_class,
                    link_regex=link_regex,
                    limit=limit,
                    delay=delay,
                    dedication=dedication,
                    progress_callback=on_progress,
                )
                self._set_last_output(saved)
                self._log(f"多章节打包完成！输出：{saved}（{saved.stat().st_size} 字节）")

            self.root.after(0, lambda p=saved: messagebox.showinfo("生成成功", f"已生成 EPUB：\n{p}"))

        self._run_in_worker("网页抓取", work)

    def _on_open_last(self) -> None:
        if self.last_output and self.last_output.exists():
            open_file(self.last_output)

    def _on_reveal_last(self) -> None:
        if self.last_output and self.last_output.exists():
            reveal_in_file_manager(self.last_output)


def run_smoke_test() -> None:
    """无界面冒烟测试：同时验证 TXT、单页网页、多章节网页三条统一路径。"""
    out_txt = DEFAULT_OUT_DIR / "studio_from_txt.epub"
    saved1, ch1 = txt_file_to_epub(
        txt_path=SAMPLE_TXT,
        output_path=out_txt,
        title="工坊测试-TXT",
        author="PythonLab",
        dedication="来自 EPUB 工坊的测试扉页",
    )
    assert len(ch1) == 5 and saved1.exists()

    single_url = (SANDBOX_BOOK_DIR / "ch01.html").as_uri()
    out_single = DEFAULT_OUT_DIR / "studio_from_single_url.epub"
    saved2, ch2 = single_page_to_epub(
        url=single_url,
        output_path=out_single,
        title="工坊测试-单页文章",
        content_id="content",
        dedication="单页扉页测试",
    )
    assert len(ch2) == 2 and saved2.exists()

    toc_url = (SANDBOX_BOOK_DIR / "index.html").as_uri()
    out_toc = DEFAULT_OUT_DIR / "studio_from_toc_url.epub"
    saved3 = crawl_book_to_epub(
        toc_url=toc_url,
        output_path=out_toc,
        title="工坊测试-多章节网页",
        toc_id="chapter-list",
        content_id="content",
        dedication="多章节扉页测试",
    )
    with zipfile.ZipFile(saved3, "r") as zf:
        assert zf.namelist()[0] == "mimetype"
        assert "多章节扉页测试" in zf.read("OEBPS/chap_0001.xhtml").decode("utf-8")
        assert "OEBPS/chap_0004.xhtml" in zf.namelist()

    print("EPUB 工坊三条统一路径冒烟测试全部通过！")
    print(f"  1) TXT → EPUB:    {saved1}")
    print(f"  2) 单页 URL → EPUB: {saved2}")
    print(f"  3) 多章 URL → EPUB: {saved3}")


def main() -> None:
    parser = argparse.ArgumentParser(description="EPUB 工坊（本地 TXT + 公开网页合二为一桌面应用）")
    parser.add_argument("--smoke-test", action="store_true", help="运行无界面三条路径冒烟测试")
    args = parser.parse_args()

    if args.smoke_test:
        run_smoke_test()
        return

    root = tk.Tk()
    EpubStudioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
