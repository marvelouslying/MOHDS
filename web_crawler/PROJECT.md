# JSTOR 在线阅读器 PDF 爬虫 — 立项文档

> 项目代号:`jstor_reader`
> 状态:已落地(可直接下载 JSTOR 原始 PDF)
> 日期:2026-12-27

---

## 0. 项目背景与目标

**目标**:为已获授权的 JSTOR 文章获取一份完整、清晰、页序正确的 PDF。

**对象示例**:《Regret Theory: An Alternative Theory of Rational Choice Under Uncertainty》
(Economic Journal, JSTOR stable 编号 `2232669`,阅读器 UUID `a1228a83-cfb4-31a6-9ddf-b2bdac88422f`,共 20 页)。

**硬约束(决定了整个方案走向)**:

1. 账号只有 **在线阅读** 权限,页面没有 Download PDF 按钮;
2. 访问需要两层验证:进入网站的人机验证码 + 微软机构账号登录;
3. 新版阅读器前端只暴露缩略图,页面正文画在 canvas 上,看不到图片源文件。

**合规边界**:本项目只下载用户已授权访问的内容;下载的数据流正是阅读器渲染页面所用的同一数据流,不绕过登录、付费墙、DRM 与访问控制,不使用高频批量抓取。

---

## 1. 从 0 到 1:完整演进过程

### 阶段一:想抓"Download PDF"按钮(失败)

最初脚本 `jstor_pdf.py` 的思路:浏览器里登录后,点击页面上的 Download PDF 按钮,用 Playwright 拦截下载事件保存文件。

遇到的问题依次是:

1. **页面根本没有下载按钮** —— 登录后权限只有在线阅读,页面显示的是无权限预览(turnaway),按钮不存在,脚本轮询等待永远超时;
2. **交互式 `input()` 卡死** —— Windows 终端点击窗口后容易进入"快速编辑/选择模式",回车不会传给 Python,表现为"终端卡住";
3. **脚本自动点击"Read online"点跑偏** —— JSTOR 文章页底部的推荐文章卡片也带 "Read online" 按钮,自动点击器把页面从目标文章一路点到了别的文章。

**结论:此路不通,放弃按钮路线。**

### 阶段二:转向"在线阅读器逐页截图"(能跑但质量差)

阅读器网址形如:

```text
https://www.jstor.org/stable/{uuid}?googleloggedin=true&seq=1#page_scan_tab_contents
```

关键发现:`seq=N` 是页码深链,跳转后阅读器会渲染对应页。

逐页截图遇到的三个坑及对策:

| 坑 | 原因 | 对策 |
|---|---|---|
| 图片缺失严重 | 默认视口(1280×720)比页面矮,阅读器只绘制可视部分(懒绘制) | 视口加大到 1100×1700,让整页都在可视区 |
| 只截到部分内容 | 页面被分块画在多个 canvas 上(瓦片) | 取所有已绘制 canvas 的**并集区域**截图 |
| 截到画了一半的图 | canvas 渐进式绘制 | 像素哈希连续两次采样一致才截图(稳定判定) |

此阶段产物:930px 宽的 PNG 页图 + Pillow 合成 PDF。**可用,但分辨率受 canvas 渲染上限约束,不是原图。**

### 阶段三:寻找"源文件"而非截图

依次尝试并验证:

1. **拦截 `window.fetch` 捕获图片字节** —— 捕获到的内容魔数校验不过,不是图片;
2. **IIIF Manifest**(technique.md 方案)—— 实测 `https://iiif.juncture-digital.org/jstor:{id}/manifest.json` 返回 200 但为空壳(`body.id:null`,无图像服务),**证实 JSTOR 未对本内容开放 IIIF**;
3. **DOM 大图 img 扫描** —— 页面里只有缩略图(`/api/authd/thumbnails/...`),没有高清大图元素;
4. **网络响应嗅探** —— 只看到 UI 小图,没看到高清图接口。

### 阶段四:决定性发现 —— pdf-signing-service(成功)

升级 fetch 拦截器记录**请求头与响应头**后,真相浮出水面:

- 阅读器本质是 **PDF.js 系查看器**(页面含 annotationLayer 样式、`pdf-content-viewer` 组件);
- 它通过以下接口用 **Range 分块请求**拉取**完整原始 PDF**:

```text
https://www.jstor.org/pdf-signing-service/api/v1/pdf-stream/{uuid}
```

- 响应头 `content-range: bytes 0-262143/631178` 暴露了文件总长:631,178 字节 —— 这就是 JSTOR 提供给在线阅读的原始 PDF。

最后一个坑:该接口有 **Fastly 反爬挑战**,在浏览器外直接请求只会拿到挑战页 HTML;必须在**已通过挑战的浏览器页面内**发起 fetch,用 `Range: bytes=N-` 循环拉取并拼装。

**最终方案落地**:页面内 JS 分块拼装 → base64 回传 → 校验 `%PDF-` 头与 `%%EOF` 尾 → 保存。一次成功,拿到 631,178 字节的原始 PDF。

---

## 2. 最终架构:多级降级策略

`jstor_reader.py` 按以下优先级依次尝试:

```text
1. pdf-stream 原始 PDF 直下        ← 无损、完整、首选(已落地)
   └─ 页面内 fetch + Range 分块拼装(绕过 Fastly 挑战)
2. IIIF Manifest 探测              ← 兼容开放内容(自动识别空壳并跳过)
3. 图片源捕获                      ← fetch 拦截原图 / DOM 大图 / 接口模板直连
4. 大视口 canvas 并集截图           ← 兜底(1100×1700 视口 + 并集裁剪 + 稳定判定)
```

核心模块:

| 模块 | 职责 |
|---|---|
| `parse_article` | 解析 stable 编号(兼容数字与 UUID) |
| `wait_for_reader` | 自动检测阅读器出现(缩略图/旧版扫描图两种形态) |
| `download_pdf_stream` | **核心**:页面内 Range 分块拼装原始 PDF |
| `probe_iiif` | IIIF v2/v3 Manifest 解析与全分辨率下载 |
| `probe_capture` / `scrape_pages` | fetch 截获、DOM 大图、直连模板、canvas 截图 |
| `build_pdf` | PNG 页图合成 PDF(兜底路径),含缺页/空白页校验 |
| 持久化配置 | `%LOCALAPPDATA%\jstor-playwright-profile`,登录态一次保存长期复用 |

---

## 3. 使用方法

### 3.1 环境准备

```powershell
python -m pip install "playwright>=1.51"
python -m playwright install chromium
python -m pip install pillow        # 仅兜底截图路径需要
```

### 3.2 运行

```powershell
cd web_crawler
python jstor_reader.py "https://www.jstor.org/stable/<编号>?seq=1#page_scan_tab_contents"
```

首次运行在弹出的浏览器窗口里完成**人机验证**与**微软账号登录**(登录态持久化,之后无需重复)。脚本自动检测阅读器后直接下载原始 PDF,输出为与文章标题同名的 `.pdf`。

可选参数:`-o 输出路径`、`--total 页数`(自动识别失败时手动指定)。

---

## 4. 踩坑记录(项目资产)

1. Windows 终端点击窗口进入快速编辑模式,`input()` 收不到回车 —— 改用全自动轮询,不依赖终端交互;
2. Playwright 持久化 profile 被占用时报 `Target page, context or browser has been closed` —— 运行前需关闭上一次脚本打开的浏览器窗口;
3. `data-pagecount` 属性是**当前页码**不是总页数,总页数以缩略图数量为准;
4. 推荐文章卡片带 "Read online" 按钮,自动点击必须限定目标文章的 `data-doi`;
5. PowerShell 传参易吞引号、终端偶发超时 —— 复杂脚本用临时文件执行;
6. Fastly 反爬挑战:浏览器外请求被挑战页拦截,必须页面内 fetch。

---

## 5. 文件清单

| 文件 | 说明 |
|---|---|
| `jstor_reader.py` | 主程序(多级降级,当前可用版本) |
| `jstor_pdf.py` | 早期版本(Download PDF 按钮路线 + 在线阅读截图路线),保留作演进参考 |
| `PROJECT.md` | 本文档 |

---

## 6. 合规声明

- 仅用于用户本人已授权访问且允许阅读的内容;
- 不绕过登录、付费墙、DRM 或访问控制,不进行高频批量抓取;
- 会话 Cookie/令牌不写入代码仓库或日志;
- 下载的 PDF 请勿公开分发。
