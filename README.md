# 哔哩哔哩漫画 API - EdgeOne Pages Flask 解决方案

一个基于 Flask 的哔哩哔哩漫画（manga.bilibili.com）API 服务，部署在腾讯云 EdgeOne Pages（Makers）平台，可作为[腕上漫画](https://github.com/sf-yuzifu/bandcomic)的自定义漫画源使用。

## ✨ 特性

- 🔍 **搜索漫画** - 支持中文关键词分页搜索
- 📖 **漫画详情** - 标题 / 封面 / 标签 / 章节数
- 🖼️ **章节图片** - 自动通过 ImageToken 换取真实图片地址
- 🎛️ **图片处理** - 支持 `width` / `quality` / `ifPNG` / `ifLVGL` 参数，适配腕上漫画 IoT 设备
- 🍪 **Cookie 支持** - 自动转发用户上传的 bilibili Cookie（SESSDATA），用于已购买的付费章节
- ⚡ **EdgeOne Pages 部署** - 无服务器架构

## 🗂️ 项目结构

```
bilibili-manga/
├── cloud-functions/
│   ├── index.py          # Flask 入口 (路由 /)
│   └── [[default]].py    # Flask 入口 (路由 /*)
├── requirements.txt      # Python 依赖
├── edgeone.json          # EdgeOne 配置文件
└── README.md
```

> 注意：`cloud-functions/` 下两个入口文件内容一致，修改代码时需保持两份同步。

## 🛠️ 本地开发

1. **安装依赖**
```bash
pip install -r requirements.txt
```

2. **启动服务**
```bash
python cloud-functions/index.py
```

或使用 EdgeOne CLI 模拟线上环境：

```bash
npm i -g edgeone
edgeone pages dev
```

## 🚀 EdgeOne Pages 部署

1. Fork 或克隆此仓库
2. 在 EdgeOne Makers 控制台导入 Git 仓库（Importing a Git Repository）
3. **区域**：哔哩哔哩漫画为国内服务，使用默认区域即可，无需像 jmcomic 源那样指定海外区域
4. **超时**：`edgeone.json` 已配置 `maxDuration: 120`
5. **公网地址**：EdgeOne Pages 调用函数时会把 `Host` 改写为内部 SCF 域名，原始访问域名通过 `Eo-Pages-Host` 请求头透传（平台强制 HTTPS），本服务已自动识别。优先级为 `PUBLIC_URL` 环境变量 > `Eo-Pages-Host` > `X-Forwarded-*` > `Host`。部署后访问 `https://your-domain/debug/headers` 可检查 `resolved_api_url` 是否正确；若仍不对，请在项目环境变量中配置 `PUBLIC_URL=https://your-domain`（不带结尾 `/`）

## 📖 API 文档

基础URL: `https://your-project.edgeone.app`

### 漫画源配置

```
GET /config
```

腕上漫画同步器通过该接口获取漫画源配置。

### 诊断

```
GET /debug/headers
```

回显请求头与解析出的公网地址，用于排查部署环境的 Host 透传。

### 搜索漫画

```
GET /search/<keyword>/<page>
```

| 参数 | 说明 |
| --- | --- |
| `keyword` | 搜索关键词（URL 编码中文亦可） |
| `page` | 页码，从 1 开始 |

### 漫画详情

```
GET /album/<comic_id>
```

| 参数 | 说明 |
| --- | --- |
| `comic_id` | 漫画 ID（即 bilibili 漫画详情页 `mcxxxxx` 中的数字） |

### 漫画封面

```
GET /album/<comic_id>/cover?width=80&quality=50
```

### 章节图片列表

```
GET /photo/<comic_id>/chapter/<chapter>
```

| 参数 | 说明 |
| --- | --- |
| `comic_id` | 漫画 ID |
| `chapter` | 章节序号，从 1 开始（按 `ord` 升序） |

返回的 `images[].url` 为路径式图片地址，形如 `/photo/<comic_id>/chapter/<chapter>/<page>.jpg`。

### 单页图片

```
GET /photo/<comic_id>/chapter/<chapter>/<page>.jpg?width=600&quality=50&ifPNG=1&ifLVGL=1
```

| 参数 | 说明 |
| --- | --- |
| `page` | 页码，从 1 开始 |
| `width` | 目标宽度，默认 600 |
| `quality` | JPEG 质量 / PNG 量化，1-100 |
| `ifPNG` | 为 `1` 时返回 PNG |
| `ifLVGL` | 为 `1` 时返回 LVGL 预解码二进制（优先级高于 ifPNG） |

图片真实地址（含 token）在**逐页请求时**才实时换取：图片路径（mangav4 路径）为稳定标识并缓存 30 分钟，token 不过期问题自然免疫。漫画详情缓存 10 分钟。带 Cookie 的请求均不读不写缓存。

## 🍪 付费章节与 Cookie

- 免费章节无需登录即可阅读。
- 付费章节需要先在 bilibili 漫画购买，然后通过 AstroBox 腕上漫画同步器上传你在 manga.bilibili.com 的 Cookie（需包含 `SESSDATA`）。API 会自动转发该 Cookie。
- 已购章节的图片大多为普通 JPEG，可直接阅读。
- 少数图片地址带 `cpx` 参数的内容经 AES-CBC 加密（IV 藏于 `cpx` 参数、密钥附于数据尾部），服务端已支持自动解密还原，无需额外配置。
- 🔒 **缓存安全**：带 Cookie 的请求不会读写章节图片缓存，付费内容解析结果绝不会泄露给无 Cookie 的用户。
- ♻️ **失效自动回退**：`SESSDATA` 过期/无效时，服务端自动降级为匿名态重试，免费内容不受影响；访问付费章节会返回 403 并提示重新上传 Cookie。失效 Cookie 会缓存 10 分钟避免重复开销。
- ⚠️ **搜索限流**：bilibili 对匿名搜索有频率限制（`search limit! need login.`），触发后返回 429，上传 Cookie 可解除限制。

## 🔧 实现说明

- 所有 twirp 请求都会先从 `https://api.bilibili.com/x/frontend/finger/spi` 获取 `buvid3/buvid4` 指纹 Cookie（带 6 小时缓存，`code 99` 时自动刷新重试）。
- 搜索接口使用 WEB 风格参数（`device=pc&platform=web`），详情 / 图片索引 / 图片 token 接口使用 APP 风格参数（`mobi_app=android_comic`）。
- **惰性 token**：图片列表路由只调 `ComicDetail + GetImageIndex` 生成编号图片 URL；`ImageToken` 在逐页请求时才对单页路径实时调用，上游调用量最小化。

## ⚠️ 免责声明

本项目仅用于学习和研究目的，请勿用于商业用途。漫画内容版权归哔哩哔哩漫画及原作者所有，请支持正版。使用者应对其行为负责，作者不承担任何法律责任。

## 📄 许可证

MIT License
