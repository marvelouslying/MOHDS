#!/usr/bin/env python3
"""下载一篇已获授权的 JSTOR 论文，默认文章编号为 2232669。

    python -m pip install "playwright>=1.51"
    python -m playwright install chromium
    python jstor_pdf.py
    python jstor_pdf.py https://www.jstor.org/stable/2232669 -o paper.pdf
    python jstor_pdf.py --inspect "粘贴的文本 (1)(1).txt"

请在允许自动化下载的范围内使用。登录和条款确认由你在浏览器中完成。
离线检查仅解析 HTML，不执行其中的脚本，也不需要安装 Playwright。
"""

import argparse
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit


DEFAULT_ID = "2232669"
DOWNLOAD_TEXT = re.compile(r"^\s*Download(?:\s+PDF)?\s*$", re.I)


def article_id(value):
    """只接受数字型 JSTOR stable 编号或相应的官方网址。"""
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return value
    url = urlsplit(value)
    if url.scheme == "https" and url.netloc.lower() in ("www.jstor.org", "jstor.org"):
        match = re.fullmatch(r"/stable/(?:10\.2307/)?([0-9]+)/?", url.path)
        if match:
            return match[1]
    raise ValueError("请提供数字编号或 https://www.jstor.org/stable/数字编号 形式的网址。")


class Snapshot(HTMLParser):
    """只读取文章标识和下载提示，忽略页面中的登录信息。"""

    def __init__(self):
        super().__init__()
        self.canonical = ""
        self.subscription = False
        self.buttons = set()

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "link" and data.get("rel") == "canonical":
            self.canonical = data.get("href") or ""
        if data.get("data-qa") == "download-pdf" and data.get("data-doi"):
            self.buttons.add(data["data-doi"].split("/")[-1])

    def handle_data(self, data):
        if " ".join(data.lower().split()) == "subscribe to download":
            self.subscription = True


def inspect_file(path):
    snapshot = Snapshot()
    snapshot.feed(path.read_text(encoding="utf-8-sig", errors="replace"))
    snapshot.close()
    if not snapshot.canonical:
        raise ValueError("没有找到文章的 canonical 链接，请检查网页源码是否完整。")
    target = article_id(snapshot.canonical)
    print(f"文章链接 https://www.jstor.org/stable/{target}")
    if target in snapshot.buttons:
        print("发现与本文编号匹配的下载按钮。实际权限取决于当前登录状态。")
    elif snapshot.subscription:
        print("网页显示 Subscribe to download。此快照未提供本文的下载按钮。")
    else:
        print("没有发现带有本文编号的下载按钮。可在浏览器中检查实时页面。")
    other = snapshot.buttons - {target}
    if other:
        print("忽略其他文章的下载按钮", ", ".join(sorted(other)))


def is_target_page(page, target):
    """登录跳转或切换标签页后，重新核对网址和页面声明的文章编号。"""
    try:
        if article_id(page.url) != target:
            return False
        canonical = page.locator('head link[rel="canonical"]')
        if canonical.count():
            return article_id(canonical.first.get_attribute("href") or "") == target
        return True
    except ValueError:
        return False


def find_download(page, target):
    # 源码中的推荐文章也有 data-qa="download-pdf"，不能直接取全页第一个。
    exact = page.locator(
        f'[data-qa="download-pdf"][data-doi="{target}"], '
        f'[data-qa="download-pdf"][data-doi="10.2307/{target}"]'
    ).filter(visible=True)
    if exact.count():
        return exact.first

    # 仅在正文的下载区查找未标注 DOI 的按钮。完整匹配可排除 Subscribe to download。
    area = page.locator(".download-wrapper")
    for group in (
        area.locator('[data-qa="download-pdf"]'),
        area.get_by_role("button", name=DOWNLOAD_TEXT),
        area.get_by_role("link", name=DOWNLOAD_TEXT),
    ):
        for item in group.filter(visible=True).all():
            # 自定义按钮的 data-doi 可能在 Shadow DOM 外层。
            doi = item.evaluate("""el => {
                while (el) {
                    if (el.hasAttribute('data-doi')) return el.getAttribute('data-doi');
                    el = el.parentElement || el.getRootNode().host;
                }
                return null;
            }""")
            if doi in (None, target, f"10.2307/{target}"):
                return item
    return None


def wait_for_button(context, target, seconds=10):
    deadline = monotonic() + seconds
    while context.pages:
        for page in reversed(context.pages):
            if is_target_page(page, target):
                button = find_download(page, target)
                if button is not None:
                    return page, button
        if monotonic() >= deadline:
            break
        context.pages[0].wait_for_timeout(400)
    return None


def save_pdf(download, output, target):
    # 如下载网址包含 JSTOR 编号，再核对一次，避免把其他论文存为本文。
    match = re.search(r"/stable/pdf/(?:10\.2307/)?([0-9]+)\.pdf$", urlsplit(download.url).path, re.I)
    if match and match[1] != target:
        raise ValueError("下载网址的论文编号不匹配，文件未保存。")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        part = Path(tmp) / "article.part"
        download.save_as(str(part))
        with part.open("rb") as f:
            if f.read(5) != b"%PDF-":
                raise ValueError("收到的文件没有 PDF 文件头，可能是登录页或错误页。")
            f.seek(max(0, part.stat().st_size - 4096))
            if b"%%EOF" not in f.read():
                raise ValueError("未找到 PDF 结束标记，下载可能不完整。")
        if output.exists():
            raise FileExistsError(f"{output} 已存在，请用 -o 指定其他文件名。")
        part.replace(output)
    print(f"已保存 {output.resolve()}（{output.stat().st_size:,} 字节）")


def run_browser(target, output):
    try:
        from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright
    except ImportError:
        raise RuntimeError('请先运行 python -m pip install "playwright>=1.51" 和 python -m playwright install chromium。') from None

    url = f"https://www.jstor.org/stable/{target}"
    try:
        with sync_playwright() as pw, pw.chromium.launch(headless=False) as browser:
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            print(f"正在打开 {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            found = wait_for_button(context, target)
            if not found:
                if not context.pages:
                    raise RuntimeError("浏览器已关闭。")
                print("暂未找到本文的下载按钮。请在弹出的浏览器中登录有下载权限的账号或机构。")
                print(f"登录后请在该浏览器中打开 {url}，等正文旁出现 Download PDF。")
                input("回到终端按回车重新检查，或按 Ctrl+C 退出。")
                found = wait_for_button(context, target)
            if not found:
                raise RuntimeError(
                    "仍未找到本文的下载按钮。若页面显示 Subscribe to download，"
                    "当前访问方式不提供 PDF 下载。"
                )

            page, button = found
            if not is_target_page(page, target):
                raise RuntimeError("当前页面已改变，已取消下载。")
            print("正在请求下载。若网站弹出条款或下载选项，请在浏览器中自行确认。")
            try:
                with page.expect_download(timeout=120000) as pending:
                    button.click(timeout=15000)
                save_pdf(pending.value, output, target)
            except PlaywrightTimeout:
                print("未收到浏览器下载事件。如果 PDF 已在新标签页中打开，可直接从该标签页保存。")
                input("按回车关闭浏览器。")
                raise RuntimeError("脚本未保存 PDF。") from None
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            raise RuntimeError("请先运行 python -m playwright install chromium。") from None
        raise RuntimeError(f"浏览器操作失败，{str(exc).splitlines()[0]}") from None


def main():
    parser = argparse.ArgumentParser(description="使用 JSTOR 文章页提供的下载按钮保存一篇 PDF。")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("article", nargs="?", help=f"文章网址或数字编号，默认 {DEFAULT_ID}")
    source.add_argument("--inspect", type=Path, metavar="HTML", help="离线检查本地 HTML 或 TXT 源码，不下载")
    parser.add_argument("-o", "--output", type=Path, help="保存路径，默认为 当前目录/文章编号.pdf")
    args = parser.parse_args()
    try:
        if args.inspect:
            inspect_file(args.inspect)
        else:
            target = article_id(args.article or DEFAULT_ID)
            output = (args.output or Path(f"{target}.pdf")).expanduser()
            if output.exists():
                raise FileExistsError(f"{output} 已存在，请用 -o 指定其他文件名。")
            run_browser(target, output)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\n操作已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
