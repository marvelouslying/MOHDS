#!/usr/bin/env python3
"""爬取 JSTOR 在线阅读器中的全部页面图片，并合成 PDF。

    python jstor_reader.py "https://www.jstor.org/stable/a1228a83-cfb4-31a6-9ddf-b2bdac88422f?googleloggedin=true&seq=1#page_scan_tab_contents"
    python jstor_reader.py "网址" -o "Regret Theory.pdf"
    python jstor_reader.py "网址" --total 20

说明：
- 复用持久化浏览器配置（%LOCALAPPDATA%\\jstor-playwright-profile）。
- 新版阅读器三种抓取策略，按优先级自动选择：
  1) 拦截页面 fetch()，直接截获阅读器拉取的原始高清图片字节（无损）；
  2) 嗅探高清大图接口，用登录会话直连批量下载；
  3) 大视口（1100×1700）下逐页 ?seq=N 打开，等 canvas 绘制稳定后截图。
- 旧版阅读器（/page-scan-delivery/ 图片）仍按直连模板抓图或 ?seq=N 截图。
- 支持断点续传：已抓取的页面会自动跳过。
"""

import argparse
import base64
import os
import re
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit


# 持久化浏览器配置目录：登录状态保存在本机，下次运行无需重新登录。
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "jstor-playwright-profile"

# 大视口：让整页都在可视区内，避免阅读器懒绘制导致画面缺失。
VIEWPORT = {"width": 1100, "height": 1700}

# 旧版阅读器中承载页面图片的元素候选（按优先级）。
SCAN_HINTS = (
    'span[style*="page-scan"], div[style*="page-scan"], span[style*="get-page-scan"], div[style*="get-page-scan"]',
    'img[src*="page-scan-delivery"], img[src*="get-page-scan"]',
    '[data-testid="content-display-window__container"] img',
    '[data-testid="content-display-window__container"]',
    ".content-display-window__container",
)

IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}

# canvas 非空白检测：透明像素视为未绘制；被跨域内容污染时视为已绘制。
NONBLANK_JS = """el => {
    try {
        const ctx = el.getContext('2d');
        if (!ctx) return false;
        const d = ctx.getImageData(0, 0, el.width, el.height).data;
        let drawn = 0;
        for (let i = 0; i < d.length; i += 4000) {
            if (d[i + 3] > 0 && (d[i] < 250 || d[i + 1] < 250 || d[i + 2] < 250)) drawn++;
        }
        return drawn > 5;
    } catch (e) {
        return true;
    }
}"""

# canvas 像素采样哈希，用于判断画面是否还在变化；被污染时返回 null。
PIXEL_HASH_JS = """el => {
    try {
        const ctx = el.getContext('2d');
        if (!ctx) return null;
        const d = ctx.getImageData(0, 0, el.width, el.height).data;
        let h = 0;
        for (let i = 0; i < d.length; i += 4000) {
            h = (h * 31 + d[i] + d[i + 1] * 7 + d[i + 2] * 13 + d[i + 3] * 3) >>> 0;
        }
        return h;
    } catch (e) {
        return null;
    }
}"""

# 拦截页面 fetch()，把阅读器拉取的图片原始字节截获成 data URL。
CAPTURE_INIT_JS = """
(() => {
    if (window.__imgCapture) return;
    window.__imgCapture = { blobs: [] };
    const origFetch = window.fetch;
    window.fetch = async function (...args) {
        const resp = await origFetch.apply(this, args);
        try {
            const clone = resp.clone();
            const blob = await clone.blob();
            if (blob && blob.size >= 10000) {
                const entry = { type: blob.type, size: blob.size, url: String((args[0] && args[0].url) || args[0]) };
                const fr = new FileReader();
                fr.readAsDataURL(blob);
                fr.onload = () => window.__imgCapture.blobs.push({ type: entry.type, size: entry.size, url: entry.url, data: fr.result });
            }
        } catch (e) {}
        return resp;
    };
})();
"""


def parse_article(url):
    """从阅读器网址中取出 stable 编号（数字或 UUID），仅校验域名。"""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.netloc.lower() not in ("www.jstor.org", "jstor.org"):
        raise ValueError("仅支持 https://www.jstor.org/stable/... 形式的网址。")
    match = re.match(r"/stable/([^/?#]+)", parts.path)
    if not match:
        raise ValueError("网址中未找到 /stable/ 编号。")
    return match[1]


def is_reader_page(page, article):
    """判断页面是否属于目标文章（对比 stable 编号，兼容 UUID）。"""
    try:
        match = re.match(r"/stable/([^/?#]+)", urlsplit(page.url).path)
        return bool(match) and match[1] == article
    except Exception:
        return False


def thumbnails_locator(page):
    return page.locator("img.thumbnail-image")


def find_scan(page):
    """旧版阅读器：按优先级返回可见的页面图片元素。"""
    for selector in SCAN_HINTS:
        loc = page.locator(selector)
        for i in range(loc.count()):
            item = loc.nth(i)
            if item.is_visible():
                return item
    return None


def wait_for_reader(context, article, seconds=900):
    """等待在线阅读器出现。返回 (page, mode, scan)；mode 为 thumbnails 或 scan。"""
    deadline = monotonic() + seconds
    next_notice = monotonic() + 30
    while context.pages:
        for page in reversed(context.pages):
            if is_reader_page(page, article):
                if thumbnails_locator(page).count() > 0:
                    return page, "thumbnails", None
                scan = find_scan(page)
                if scan is not None:
                    return page, "scan", scan
        now = monotonic()
        if now >= deadline:
            break
        if now >= next_notice:
            hint = ""
            for page in reversed(context.pages):
                if is_reader_page(page, article) and page.locator('[data-qa="turnaway-preview-window"]').count():
                    hint = ("当前页面显示为无权限预览（未登录）。请在弹出的这个浏览器窗口里完成机构登录；"
                            "登录状态会保留，下次运行无需重复登录。")
                    break
            print(hint or "仍在等待在线阅读器出现，请在浏览器中完成验证与登录。")
            next_notice = now + 30
        context.pages[0].wait_for_timeout(1000)
    return None


def reader_url_with_seq(original, seq):
    """把原网址中的 seq 参数替换成指定页码，保留其他参数与锚点。"""
    parts = urlsplit(original)
    query = parts.query
    if re.search(r"(^|&)seq=\d+", query):
        query = re.sub(r"(^|&)seq=\d+", lambda m: f"{m.group(1)}seq={seq}", query)
    else:
        query = (query + "&" if query else "") + f"seq={seq}"
    return parts._replace(query=query, fragment="page_scan_tab_contents").geturl()


def scan_url(scan):
    """旧版阅读器：从页面图片元素中提取图片直链。"""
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
    """旧版阅读器：把图片直链归一成 .../get-page-scan/{编号}/{页码} 模板。"""
    url = scan_url(scan)
    if not url:
        return None
    match = re.match(r"^(.*/get-page-scan/[^/]+/)(\d+)(\?.*)?$", url)
    if match:
        return match[1] + "{}" + (match[3] or "")
    return None


def clear_capture(page):
    try:
        page.evaluate("window.__imgCapture && (window.__imgCapture.blobs.length = 0)")
    except Exception:
        pass


IIIF_MANIFEST_PATTERNS = (
    "https://iiif.juncture-digital.org/jstor:{}/manifest.json",
)


def parse_iiif_services(data):
    """从 IIIF v2/v3 Manifest 中提取图像服务基地址。"""
    services = []
    for item in data.get("items", []):  # v3
        try:
            body = item["items"][0]["items"][0]["body"]
            service = body.get("service")
            if isinstance(service, list):
                services.append(service[0].get("id") or service[0].get("@id"))
            elif isinstance(service, dict):
                services.append(service.get("id") or service.get("@id"))
        except Exception:
            pass
    for canvas in data.get("sequences", [{}])[0].get("canvases", []):  # v2
        try:
            services.append(canvas["images"][0]["resource"]["service"]["@id"])
        except Exception:
            pass
    return [s for s in services if s]


# 在页面上下文内用 Range 分块请求拼装 pdf-signing-service 的完整 PDF 流。
PDF_STREAM_JS = """
async (url) => {
    const CHUNK = 262144;
    const parts = [];
    let offset = 0;
    let total = null;
    for (let attempt = 0; attempt < 8; attempt++) {
        const headers = {};
        if (offset > 0) headers['Range'] = 'bytes=' + offset + '-';
        const resp = await fetch(url, { headers });
        if (!resp.ok) {
            return { error: 'HTTP ' + resp.status + ': ' + (await resp.text()).slice(0, 120) };
        }
        const buf = new Uint8Array(await resp.arrayBuffer());
        if (buf.length === 0) break;
        const cr = resp.headers.get('content-range');
        if (cr) {
            const m = cr.match(/bytes (\\d+)-(\\d+)\\/(\\d+)/);
            if (m) total = parseInt(m[3], 10);
        } else {
            total = buf.length;
        }
        parts.push(buf);
        offset += buf.length;
        if (total !== null && offset >= total) break;
        if (buf.length < CHUNK) break;
    }
    if (total !== null && offset < total) {
        return { error: 'incomplete: got ' + offset + ' of ' + total };
    }
    const blob = new Blob(parts);
    return await new Promise(resolve => {
        const fr = new FileReader();
        fr.onload = () => resolve({ size: blob.size, data: fr.result });
        fr.readAsDataURL(blob);
    });
}
"""


def download_pdf_stream(page, article, output):
    """从阅读器内部直接下载 JSTOR 原始 PDF 流。成功返回 True。"""
    endpoint = f"https://www.jstor.org/pdf-signing-service/api/v1/pdf-stream/{article}"
    try:
        result = page.evaluate(PDF_STREAM_JS, endpoint)
    except Exception as exc:
        print(f"PDF 流下载失败：{str(exc).splitlines()[0]}")
        return False
    if not result or "error" in result:
        print(f"PDF 流不可用：{(result or {}).get('error', '未知错误')}")
        return False
    try:
        body = base64.b64decode(result["data"].split(",", 1)[1])
    except Exception:
        print("PDF 流数据解码失败，改用其他方式。")
        return False
    if body[:5] != b"%PDF-" or b"%%EOF" not in body[-2048:]:
        print("PDF 流校验失败，改用其他方式。")
        return False
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(body)
    print(f"已直接下载 JSTOR 原始 PDF：{output.resolve()}（{len(body):,} 字节）")
    return True


def probe_iiif(context, article, total, pages_dir, referer):
    """按技术文档探测 IIIF；可用则直接下载全分辨率原图。返回是否成功。"""
    for pattern in IIIF_MANIFEST_PATTERNS:
        url = pattern.format(article)
        try:
            resp = context.request.get(url, headers={"referer": referer}, timeout=30000)
        except Exception as exc:
            print(f"IIIF 探测失败：{str(exc).splitlines()[0]}")
            continue
        if resp.status in (401, 403):
            print(f"IIIF Manifest 需要认证（HTTP {resp.status}），跳过。")
            continue
        if not resp.ok:
            print(f"IIIF Manifest 不可用（HTTP {resp.status}）：{url}")
            continue
        try:
            data = resp.json()
        except Exception:
            print("IIIF Manifest 不是有效 JSON，跳过。")
            continue
        services = parse_iiif_services(data)
        if not services:
            print("IIIF Manifest 为空壳（无图像服务），JSTOR 未对本内容开放 IIIF。")
            continue
        print(f"IIIF 可用：共 {len(services)} 页，开始下载全分辨率原图。")
        return download_iiif_pages(context, services, total, pages_dir, referer)
    return False


def download_iiif_pages(context, services, total, pages_dir, referer):
    pages_dir.mkdir(parents=True, exist_ok=True)
    ok = 0
    for number, service in enumerate(services[:total], start=1):
        if page_done(pages_dir, number):
            ok += 1
            continue
        for candidate in (f"{service}/full/max/0/default.jpg", f"{service}/full/full/0/default.jpg"):
            try:
                resp = context.request.get(candidate, headers={"referer": referer}, timeout=60000)
            except Exception:
                continue
            if resp.ok and resp.body() and resp.body()[:1] != b"<":
                content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                ext = IMAGE_EXT.get(content_type, "jpg")
                (pages_dir / f"page_{number:04d}.{ext}").write_bytes(resp.body())
                ok += 1
                break
        if number % 10 == 0:
            print(f"IIIF 已下载 {number}/{min(total, len(services))} 页")
    print(f"IIIF 下载完成，共 {ok} 页。")
    return ok > 0


def collect_captured(page, min_size=20000):
    """返回本次导航被 fetch 拦截捕获的图片列表 (type, size, data)。"""
    result = None
    for _ in range(10):
        try:
            result = page.evaluate(
                "() => { const c = window.__imgCapture; if (!c) return null;"
                " return c.blobs.map(b => ({type: b.type, size: b.size, data: b.data || null})); }")
        except Exception:
            return []
        if result is None:
            return []
        if all(item["data"] for item in result):
            break
        page.wait_for_timeout(500)
    return [item for item in (result or []) if item.get("data") and item["size"] >= min_size]


def probe_capture(context, page, original):
    """跳到 seq=2 探测图片来源。返回 (mode, payload)。mode 为 blob/template/None。"""
    responses = []

    def on_response(resp):
        try:
            ctype = resp.headers.get("content-type", "")
            if ctype.startswith("image/"):
                clen = resp.headers.get("content-length")
                responses.append((resp.url, ctype, int(clen) if clen and clen.isdigit() else 0))
        except Exception:
            pass

    context.on("response", on_response)
    try:
        clear_capture(page)
        page.goto(reader_url_with_seq(original, 2), wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        blobs = collect_captured(page)
    finally:
        try:
            context.remove_listener("response", on_response)
        except Exception:
            pass

    if blobs:
        blobs = [b for b in blobs if b["type"].startswith("image/") or b["size"] >= 80000]
    if blobs:
        biggest = max(blobs, key=lambda b: b["size"])
        print(f"已截获 fetch 拉取的图片（本次 {len(blobs)} 张，最大 {biggest['size']:,} 字节），将尝试保存原图。")
        return "blob", None

    candidates = [
        (u, c, s) for u, c, s in responses
        if "/thumbnails/" not in u and re.search(r"/\d+(\?.*)?$", u)
    ]
    candidates.sort(key=lambda t: t[2], reverse=True)
    if candidates:
        url, _, size = candidates[0]
        match = re.match(r"^(.*/)(\d+)(\?.*)?$", url)
        if match:
            print(f"探测到高清大图接口：{url}（{size:,} 字节），将直连批量下载。")
            return "template", (match[1] + "{}" + (match[3] or ""), int(match[2]) - 1)
    print("未探测到图片直链，改用大视口画布截图。页面中出现的图片响应：")
    for u, c, s in responses[:10]:
        print("  ", u, c, s)
    return None, None


def detect_total(page, mode):
    """识别总页数：新版阅读器数缩略图，旧版解析界面文本。"""
    if mode == "thumbnails":
        count = thumbnails_locator(page).count()
        if count:
            return count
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


def image_ext_from_bytes(body):
    """按魔数判断图片格式，不是图片返回 None。"""
    if body[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if body[:3] == b"\xff\xd8\xff":
        return "jpg"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    return None


def find_large_img(page):
    """从页面 DOM 中找自然尺寸较大的 img（可能是阅读器挂载的原图）。"""
    try:
        return page.evaluate(
            """() => {
                let best = null;
                for (const img of document.images) {
                    if (!img.naturalWidth || img.naturalWidth < 600) continue;
                    const area = img.naturalWidth * img.naturalHeight;
                    if (!best || area > best.area) best = { area, src: img.src, width: img.naturalWidth, height: img.naturalHeight };
                }
                return best ? { src: best.src, width: best.width, height: best.height } : null;
            }"""
        )
    except Exception:
        return None


def save_img_from_page(context, page, number, pages_dir):
    """从 DOM 大图 img 保存页面：http(s) 直连、blob/data 转存。"""
    info = find_large_img(page)
    if not info:
        return False
    src = info["src"]
    try:
        if src.startswith(("blob:", "data:")):
            data = page.evaluate(
                """async (src) => {
                    const resp = await fetch(src);
                    const blob = await resp.blob();
                    return await new Promise((resolve) => {
                        const fr = new FileReader();
                        fr.onload = () => resolve({ data: fr.result, size: blob.size, type: blob.type });
                        fr.onerror = () => resolve(null);
                        fr.readAsDataURL(blob);
                    });
                }""", src)
            if not data or not data.get("data") or "," not in data["data"]:
                return False
            body = base64.b64decode(data["data"].split(",", 1)[1])
        elif src.startswith("http"):
            resp = context.request.get(src, timeout=60000)
            if not resp.ok or not resp.body() or resp.body()[:1] == b"<":
                return False
            body = resp.body()
        else:
            return False
        ext = image_ext_from_bytes(body)
        if ext is None:
            return False
        (pages_dir / f"page_{number:04d}.{ext}").write_bytes(body)
        print(f"第 {number} 页 完成（DOM 大图 {info['width']}x{info['height']}，{len(body):,} 字节）")
        return True
    except Exception:
        return False


def fetch_page_images(context, article, total, pages_dir, template, referer, offset=0):
    """旧版阅读器：用登录会话直连图片接口抓图。"""
    if not template:
        template = f"https://www.jstor.org/page-scan-delivery/get-page-scan/{article}/{{}}"
    pages_dir.mkdir(parents=True, exist_ok=True)
    done = 0
    for i in range(total):
        number = i + 1
        if page_done(pages_dir, number):
            done += 1
            continue
        try:
            resp = context.request.get(template.format(i + offset), headers={"referer": referer}, timeout=60000)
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


def painted_canvases(page):
    """返回所有已绘制内容的可见画布 (canvas, box) 列表。"""
    result = []
    canvases = page.locator('canvas[role="presentation"]')
    for i in range(canvases.count()):
        item = canvases.nth(i)
        try:
            if not item.is_visible():
                continue
            box = item.bounding_box()
            if not box or box["width"] < 100 or box["height"] < 100:
                continue
            if not item.evaluate(NONBLANK_JS):
                continue
            result.append((item, box))
        except Exception:
            continue
    return result


def union_box(boxes):
    if not boxes:
        return None
    left = min(b["x"] for b in boxes)
    top = min(b["y"] for b in boxes)
    right = max(b["x"] + b["width"] for b in boxes)
    bottom = max(b["y"] + b["height"] for b in boxes)
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def wait_stable_union(page, seconds=40):
    """等所有已绘制画布的位置与像素哈希连续两次采样一致，返回并集区域。"""
    deadline = monotonic() + seconds
    prev = None
    same = 0
    while monotonic() < deadline:
        items = painted_canvases(page)
        if items:
            boxes = [b for _, b in items]
            union = union_box(boxes)
            hashes = []
            for item, _ in items:
                try:
                    hashes.append(item.evaluate(PIXEL_HASH_JS))
                except Exception:
                    hashes.append(None)
            fp = (round(union["x"], 1), round(union["y"], 1), round(union["width"], 1), round(union["height"], 1), tuple(hashes))
            if prev == fp:
                same += 1
                if same >= 2:
                    return union
            else:
                same = 0
            prev = fp
        else:
            prev = None
            same = 0
        page.wait_for_timeout(600)
    return None


def capture_canvas_union(page, out):
    """截取所有已绘制画布的并集区域；失败时退回最大单画布截图。"""
    items = painted_canvases(page)
    if not items:
        return False
    union = union_box([b for _, b in items])
    try:
        page.screenshot(path=str(out), clip=union)
        return True
    except Exception:
        pass
    biggest = max(items, key=lambda t: t[1]["width"] * t[1]["height"])[0]
    try:
        biggest.screenshot(path=str(out))
        return True
    except Exception:
        return False


def scrape_pages(context, original, page, total, pages_dir, mode, payload):
    """新版阅读器主循环：blob 原图 > 直连下载 > 画布截图。"""
    pages_dir.mkdir(parents=True, exist_ok=True)
    template, offset = (payload if mode == "template" else (None, 0))
    for number in range(1, total + 1):
        if page_done(pages_dir, number):
            continue
        try:
            clear_capture(page)
            page.goto(reader_url_with_seq(original, number), wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
            saved = False
            if mode == "blob":
                blobs = collect_captured(page)
                for blob in sorted(blobs, key=lambda b: b["size"], reverse=True):
                    data = blob["data"]
                    if "," not in data:
                        continue
                    try:
                        body = base64.b64decode(data.split(",", 1)[1])
                    except Exception:
                        continue
                    ext = image_ext_from_bytes(body)
                    if ext is None:
                        continue
                    (pages_dir / f"page_{number:04d}.{ext}").write_bytes(body)
                    saved = True
                    print(f"第 {number}/{total} 页 完成（fetch 截获原图 {blob['size']:,} 字节）")
                    break
            if not saved:
                saved = save_img_from_page(context, page, number, pages_dir)
            if not saved and mode == "template":
                try:
                    resp = context.request.get(template.format(number - 1 + offset),
                                                headers={"referer": original}, timeout=60000)
                    if resp.ok and resp.body() and resp.body()[:1] != b"<":
                        content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                        ext = IMAGE_EXT.get(content_type, "png")
                        (pages_dir / f"page_{number:04d}.{ext}").write_bytes(resp.body())
                        saved = True
                        print(f"第 {number}/{total} 页 完成（直连下载）")
                    else:
                        print(f"第 {number}/{total} 页 直连下载失败，改用画布截图。")
                except Exception as exc:
                    print(f"第 {number}/{total} 页 直连下载失败（{str(exc).splitlines()[0]}），改用画布截图。")
            if not saved:
                try:
                    page.evaluate("window.scrollTo(0, 0)")
                except Exception:
                    pass
                union = wait_stable_union(page)
                if union is None:
                    print(f"第 {number}/{total} 页失败（画布未稳定绘制）")
                    continue
                out = pages_dir / f"page_{number:04d}.png"
                if capture_canvas_union(page, out):
                    print(f"第 {number}/{total} 页 完成（画布截图 {int(union['width'])}x{int(union['height'])}）")
                else:
                    print(f"第 {number}/{total} 页失败（截图未成功）")
        except Exception as exc:
            print(f"第 {number}/{total} 页失败：{str(exc).splitlines()[0]}")


def scrape_by_screenshot(original, page, total, pages_dir):
    """旧版阅读器退回方案：逐页翻页并截图页面图片元素。"""
    pages_dir.mkdir(parents=True, exist_ok=True)
    for number in range(1, total + 1):
        if page_done(pages_dir, number):
            continue
        out = pages_dir / f"page_{number:04d}.png"
        ok = False
        for attempt in range(2):
            try:
                if attempt == 0:
                    page.goto(reader_url_with_seq(original, number), wait_until="domcontentloaded", timeout=60000)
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


def build_pdf(pages_dir, pdf_path, total=None):
    images = sorted(p for p in pages_dir.iterdir() if p.suffix.lower() in (".png", ".jpg", ".gif", ".webp"))
    if not images:
        print("没有抓取到任何页面图片。")
        return
    if total:
        numbers = set()
        for p in images:
            match = re.match(r"page_(\d{4})", p.stem)
            if match:
                numbers.add(int(match.group(1)))
        missing = [n for n in range(1, total + 1) if n not in numbers]
        tiny = [p.name for p in images if p.stat().st_size < 10000]
        if missing:
            print(f"警告：缺少 {len(missing)} 页：{missing[:20]}{'...' if len(missing) > 20 else ''}")
        if tiny:
            print(f"警告：{len(tiny)} 张图片体积过小，可能为空白页：{tiny[:10]}")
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


def default_output(page, article):
    """用页面标题生成默认 PDF 文件名，失败时退回编号。"""
    try:
        title = re.sub(r"\s*on JSTOR\s*$", "", page.title(), flags=re.I).strip()
    except Exception:
        title = ""
    if title:
        slug = re.sub(r'[\\/:*?"<>|]+', "_", title)
        return re.sub(r"\s+", " ", slug).strip()[:80]
    return article


def main():
    parser = argparse.ArgumentParser(description="爬取 JSTOR 在线阅读器中的全部页面图片并合成 PDF。")
    parser.add_argument("url", help="阅读器网址，如 https://www.jstor.org/stable/<编号>?seq=1#page_scan_tab_contents")
    parser.add_argument("-o", "--output", type=Path, help="合成 PDF 的路径；默认按页面标题命名")
    parser.add_argument("--total", type=int, help="总页数；默认自动识别")
    args = parser.parse_args()
    try:
        article = parse_article(args.url)
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        print('请先运行 python -m pip install "playwright>=1.51" 和 python -m playwright install chromium。', file=sys.stderr)
        return 1
    try:
        with sync_playwright() as pw, pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR), headless=False, accept_downloads=True,
            device_scale_factor=2, viewport=VIEWPORT,
        ) as context:
            context.add_init_script(CAPTURE_INIT_JS)
            page = context.pages[0] if context.pages else context.new_page()
            print(f"正在打开 {args.url}")
            page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
            print("请在弹出的浏览器窗口中完成验证与登录（如未登录）；脚本会自动检测在线阅读器。")
            result = wait_for_reader(context, article)
            if not result:
                for dump_page in reversed(context.pages):
                    if is_reader_page(dump_page, article):
                        dump = Path("reader_debug.html")
                        dump.write_text(dump_page.content(), encoding="utf-8")
                        print(f"已把当前页面源码保存到 {dump.resolve()}，可据此排查。")
                        break
                raise RuntimeError("等待在线阅读器超时。请确认浏览器窗口里已登录有在线阅读权限的账号。")
            reader_page, mode, scan = result
            print(f"已检测到在线阅读器（{'新版缩略图阅读器' if mode == 'thumbnails' else '旧版扫描阅读器'}）。")
            output = (args.output or Path(f"{default_output(reader_page, article)}.pdf")).expanduser()
            if output.exists():
                raise FileExistsError(f"{output} 已存在，请用 -o 指定其他文件名。")
            # 首选：直接下载阅读器使用的原始 PDF 流（无损、完整）
            if download_pdf_stream(reader_page, article, output):
                return 0
            total = args.total
            if total is None:
                total = detect_total(reader_page, mode)
            if total is None:
                raise RuntimeError("未能自动识别总页数，请用 --total 20 指定。")
            pages_dir = output.parent / f"{output.stem}_pages"
            print(f"总页数：{total}，页面图片保存到 {pages_dir.resolve()}")
            direct = probe_iiif(context, article, total, pages_dir, args.url)
            if not direct and mode == "scan":
                template = scan_url_template(scan)
                direct = template is not None and fetch_page_images(context, article, total, pages_dir, template, args.url)
                if not direct:
                    scrape_by_screenshot(args.url, reader_page, total, pages_dir)
            elif not direct:
                probe_mode, payload = probe_capture(context, reader_page, args.url)
                scrape_pages(context, args.url, reader_page, total, pages_dir, probe_mode, payload)
            build_pdf(pages_dir, output, total)
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            print("请先运行 python -m playwright install chromium。", file=sys.stderr)
            return 1
        if "has been closed" in str(exc) or "Connection closed" in str(exc):
            print("未完成。浏览器进程已退出或配置目录被占用。请关闭所有脚本打开的浏览器窗口后重新运行"
                  "（已抓取的页面会自动跳过）。", file=sys.stderr)
            return 1
        print(f"未完成。浏览器操作失败，{str(exc).splitlines()[0]}", file=sys.stderr)
        return 1
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n操作已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
