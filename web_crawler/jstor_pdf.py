#!/usr/bin/env python3
"""抓取一篇已有在线阅读权限的 JSTOR 论文的全部页面图片，并合成 PDF。

    python -m pip install "playwright>=1.51"
    python -m playwright install chromium
    python jstor_pdf.py
    python jstor_pdf.py https://www.jstor.org/stable/2232669 -o paper.pdf
    python jstor_pdf.py --total 20             # 自动识别总页数失败时手动指定
    python jstor_pdf.py --inspect "粘贴的文本 (1)(1).txt"

第一次运行时，请在弹出的浏览器窗口里完成两步验证：
    1. 人机验证（验证码）；
    2. 点击 Log in through your school or library，用微软账号登录。
之后页面会进入在线阅读器，脚本自动逐页抓取页面图片并尝试合成 PDF。
登录状态保存在本机配置目录中，下次运行无需重复登录。
"""

import argparse
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import urlsplit


DEFAULT_ID = "2232669"
# 持久化浏览器配置目录：登录状态保存在本机，下次运行无需重新登录。
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "jstor-playwright-profile"

# 阅读器中承载页面图片的元素候选（按优先级）。用户实测页面图片是 span 对象。
SCAN_HINTS = (
    'span[style*="page-scan"], div[style*="page-scan"], span[style*="get-page-scan"], div[style*="get-page-scan"]',
    'img[src*="page-scan-delivery"], img[src*="get-page-scan"]',
    '[data-testid="content-display-window__container"] img',
    '[data-testid="content-display-window__container"]',
    ".content-display-window__container",
)

READ_ONLINE_SELECTOR = '[data-qa="turnaway-read-online"]'

IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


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


def find_scan(page):
    """按优先级返回阅读器中可见的页面图片元素。"""
    for selector in SCAN_HINTS:
        loc = page.locator(selector)
        for i in range(loc.count()):
            item = loc.nth(i)
            if item.is_visible():
                return item
    return None


def page_status(page, target):
    """返回当前页面的状态描述，用于等待期间的提示。"""
    if not is_target_page(page, target):
        try:
            other = article_id(page.url)
        except ValueError:
            other = None
        if other:
            return (f"当前页面是另一篇文章（编号 {other}），与脚本目标（{target}）不一致。"
                    f"请用正确的编号运行，例如 python jstor_pdf.py {other}。")
        return "当前页面不在文章页，可能停留在验证码或登录跳转页，请先完成页面上的验证。"
    if page.locator('[data-qa="turnaway-preview-window"]').count():
        return ("当前页面显示为无权限预览（未登录）。"
                "请在弹出的这个浏览器窗口里点击 Log in through your school or library 完成机构登录"
                "（登录状态会保留，下次运行无需重复登录）。")
    return ""


def click_read_online(page, target):
    """只在目标文章页上点击本文的 Read online 入口，避免误点推荐文章。"""
    if not is_target_page(page, target):
        return False
    selectors = (
        READ_ONLINE_SELECTOR,
        f'[data-qa*="read-online"][data-doi="{target}"], [data-qa*="read-online"][data-doi="10.2307/{target}"]',
        f'[data-doi="{target}"] [data-qa*="read-online"], [data-doi="10.2307/{target}"] [data-qa*="read-online"]',
    )
    for selector in selectors:
        loc = page.locator(selector)
        for i in range(loc.count()):
            item = loc.nth(i)
            if item.is_visible():
                try:
                    item.click(timeout=5000)
                    return True
                except Exception:
                    continue
    return False


def wait_for_reader(context, target, seconds=900):
    """等待在线阅读器出现（用户完成验证码与登录后自动检测）。"""
    deadline = monotonic() + seconds
    next_notice = monotonic() + 30
    last_click = 0.0
    while context.pages:
        for page in reversed(context.pages):
            if is_target_page(page, target) and not page.locator('[data-qa="turnaway-preview-window"]:visible').count():
                scan = find_scan(page)
                if scan is not None:
                    return page, scan
        now = monotonic()
        if now >= deadline:
            break
        if now - last_click >= 15:
            for page in reversed(context.pages):
                if click_read_online(page, target):
                    last_click = now
                    break
        if now >= next_notice:
            hint = ""
            for page in reversed(context.pages):
                hint = page_status(page, target)
                if hint:
                    break
            print(hint or "仍在等待在线阅读器出现，请在浏览器中完成验证与登录。")
            next_notice = now + 30
        context.pages[0].wait_for_timeout(1000)
    return None


def scan_url(scan):
    """从页面图片元素中提取图片直链；提取不到返回 None。"""
    try:
        return scan.evaluate(
            """el => {
                const img = el.tagName === 'IMG' ? el : el.querySelector('img');
                if (img && img.src) return img.src;
                const bg = getComputedStyle(el).backgroundImage;
                if (bg && bg.startsWith('url("')) return bg.slice(5, -2);
                const m = (el.getAttribute('style') || '').match(/url\\(["']?([^"')]+)["']?\\)/);
                if (m) return m[1];
                return null;
            }"""
        )
    except Exception:
        return None


def scan_url_template(scan):
    """把图片直链归一成 .../get-page-scan/{编号}/{页码} 模板，用于批量抓取。"""
    url = scan_url(scan)
    if not url:
        return None
    match = re.match(r"^(.*/get-page-scan/[^/]+/)(\d+)(\?.*)?$", url)
    if match:
        return match[1] + "{}" + (match[3] or "")
    return None


def detect_total(page):
    """尝试从阅读器界面读取总页数（如 "1 of 20 pages"）。"""
    for item in page.locator("[data-pagename]").all():
        text = item.get_attribute("data-pagename") or ""
        match = re.search(r"of\s+(\d+)", text, re.I)
        if match:
            return int(match[1])
    try:
        text = page.locator("body").inner_text(timeout=10000)
    except Exception:
        text = ""
    match = re.search(r"Page\s+\d+\s+of\s+(\d+)", text, re.I)
    if match:
        return int(match[1])
    match = re.search(r"(\d+)\s+of\s+(\d+)\s+pages?", text, re.I)
    if match:
        return int(match[2])
    return None


def page_done(pages_dir, number):
    return any(pages_dir.glob(f"page_{number:04d}.*"))


def fetch_page_images(context, target, total, pages_dir, template):
    """用登录会话直连 page-scan 接口抓图。全部成功返回 True，中途失败返回 False。"""
    if not template:
        template = f"https://www.jstor.org/page-scan-delivery/get-page-scan/{target}/{{}}"
    article_url = f"https://www.jstor.org/stable/{target}"
    pages_dir.mkdir(parents=True, exist_ok=True)
    done = 0
    for i in range(total):
        number = i + 1
        if page_done(pages_dir, number):
            done += 1
            continue
        try:
            resp = context.request.get(template.format(i), headers={"referer": article_url}, timeout=60000)
        except Exception as exc:
            print(f"第 {number} 页请求失败：{str(exc).splitlines()[0]}，改用截图模式。")
            return False
        if not resp.ok:
            print(f"第 {number} 页 HTTP {resp.status}，改用截图模式。")
            return False
        body = resp.body()
        if not body or body[:1] == b"<":
            print(f"第 {number} 页返回的不是图片（可能是登录页），改用截图模式。")
            return False
        content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        ext = IMAGE_EXT.get(content_type, "png")
        (pages_dir / f"page_{number:04d}.{ext}").write_bytes(body)
        done += 1
        if number % 10 == 0:
            print(f"已抓取 {number}/{total} 页")
    print(f"直连抓取完成，共 {done}/{total} 页。")
    return True


def scrape_by_screenshot(page, target, total, pages_dir):
    """退回方案：浏览器逐页翻页并截图页面图片元素。"""
    url = f"https://www.jstor.org/stable/{target}"
    pages_dir.mkdir(parents=True, exist_ok=True)
    for number in range(1, total + 1):
        if page_done(pages_dir, number):
            continue
        out = pages_dir / f"page_{number:04d}.png"
        ok = False
        for attempt in range(2):
            try:
                if attempt == 0:
                    page.goto(f"{url}?seq={number}", wait_until="domcontentloaded", timeout=60000)
                    if f"seq={number}" not in page.url:
                        continue
                else:
                    page.keyboard.press("ArrowRight")
                scan = None
                deadline = monotonic() + 30
                while monotonic() < deadline and scan is None:
                    scan = find_scan(page)
                    if scan is None:
                        page.wait_for_timeout(500)
                if scan is None:
                    continue
                scan.screenshot(path=str(out))
                ok = True
                break
            except Exception as exc:
                print(f"  第 {number} 页第 {attempt + 1} 次尝试失败：{str(exc).splitlines()[0]}")
        print(f"第 {number}/{total} 页 {'完成' if ok else '失败'}")


def build_pdf(pages_dir, pdf_path):
    images = sorted(p for p in pages_dir.iterdir() if p.suffix.lower() in (".png", ".jpg", ".gif", ".webp"))
    if not images:
        print("没有抓取到任何页面图片。")
        return
    try:
        from PIL import Image
    except ImportError:
        print("未安装 Pillow，跳过 PDF 合成。图片已保存在", pages_dir.resolve())
        print("可用 python -m pip install pillow 后重跑本脚本合成 PDF。")
        return
    if pdf_path.exists():
        raise FileExistsError(f"{pdf_path} 已存在，请用 -o 指定其他文件名。")
    frames = [Image.open(p).convert("RGB") for p in images]
    frames[0].save(pdf_path, save_all=True, append_images=frames[1:])
    print(f"已合成 {pdf_path.resolve()}（{len(frames)} 页，{pdf_path.stat().st_size:,} 字节）")


def run_scrape(target, output, total):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise RuntimeError('请先运行 python -m pip install "playwright>=1.51" 和 python -m playwright install chromium。') from None

    pages_dir = output.parent / f"{output.stem}_pages"
    url = f"https://www.jstor.org/stable/{target}"
    try:
        with sync_playwright() as pw, pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR), headless=False, accept_downloads=True, device_scale_factor=2
        ) as context:
            page = context.pages[0] if context.pages else context.new_page()
            print(f"正在打开 {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            print("请在浏览器中完成人机验证，并按提示用微软账号登录；脚本会自动检测在线阅读器。")
            result = wait_for_reader(context, target)
            if not result:
                for dump_page in reversed(context.pages):
                    if is_target_page(dump_page, target):
                        dump = Path(f"{target}_debug.html")
                        dump.write_text(dump_page.content(), encoding="utf-8")
                        print(f"已把当前页面源码保存到 {dump.resolve()}，可据此排查。")
                        break
                raise RuntimeError("等待在线阅读器超时。请确认已在这台浏览器的这个窗口里完成验证码与微软账号登录。")
            reader_page, scan = result
            print("已检测到在线阅读器。")
            if total is None:
                total = detect_total(reader_page)
            if total is None:
                raise RuntimeError("未能自动识别总页数，请用 --total 20 指定。")
            print(f"总页数：{total}，页面图片保存到 {pages_dir.resolve()}")
            template = scan_url_template(scan)
            direct = fetch_page_images(context, target, total, pages_dir, template)
            if not direct:
                scrape_by_screenshot(reader_page, target, total, pages_dir)
            build_pdf(pages_dir, output)
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            raise RuntimeError("请先运行 python -m playwright install chromium。") from None
        raise RuntimeError(f"浏览器操作失败，{str(exc).splitlines()[0]}") from None


def main():
    parser = argparse.ArgumentParser(description="抓取一篇已有在线阅读权限的 JSTOR 论文的全部页面图片并合成 PDF。")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("article", nargs="?", help=f"文章网址或数字编号，默认 {DEFAULT_ID}")
    source.add_argument("--inspect", type=Path, metavar="HTML", help="离线检查本地 HTML 或 TXT 源码，不抓取")
    parser.add_argument("-o", "--output", type=Path, help="合成 PDF 的路径，默认为 当前目录/文章编号.pdf")
    parser.add_argument("--total", type=int, help="总页数；默认自动从阅读器界面识别")
    args = parser.parse_args()
    try:
        if args.inspect:
            inspect_file(args.inspect)
        else:
            target = article_id(args.article or DEFAULT_ID)
            output = (args.output or Path(f"{target}.pdf")).expanduser()
            run_scrape(target, output, args.total)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\n操作已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
