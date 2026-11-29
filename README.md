# 哔哩哔哩漫画 API - EdgeOne Pages Flask 解决方案

一个基于 Flask 的哔哩哔哩漫画 RESTful API 服务，部署在腾讯云 EdgeOne Pages（Makers）平台。

## ✨ 特性

- 🔍 **搜索漫画** - 中文关键词分页搜索
- 📖 **漫画详情** - 标题 / 封面 / 标签 / 章节数
- 🖼️ **章节图片** - 逐页实时换取真实图片地址
- 🎛️ **图片处理** - 缩放 / JPEG 质量 / PNG 量化 / LVGL 预解码，适配低性能设备
- 🍪 **Cookie 支持** - 转发请求方携带的 bilibili Cookie（SESSDATA），支持已购付费章节
- ⚡ **Serverless** - 无服务器架构，惰性 token + 多级缓存，上游调用最小化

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

```bash
pip install -r requirements.txt
python cloud-functions/index.py
```

或使用 EdgeOne CLI 模拟线上环境：

```bash
npm i -g edgeone
edgeone pages dev
```

## 🚀 EdgeOne Pages 部署

1. Fork 或克隆此仓库
2. 在 EdgeOne Makers 控制台导入 Git 仓库
3. **区域**：哔哩哔哩漫画为国内服务，使用默认区域即可
4. **超时**：`edgeone.json` 已配置 `maxDuration: 120`
5. **公网地址**：EdgeOne Pages 会将 `Host` 改写为内部域名，原始域名经 `Eo-Pages-Host` 请求头透传（强制 HTTPS），本服务已自动识别。若有异常可配置环境变量 `PUBLIC_URL=https://your-domain` 强制指定。访问 `/debug/headers` 可检查解析结果

## 📖 API 文档

基础URL: `https://your-project.edgeone.app`

| 端点 | 说明 |
| --- | --- |
| `GET /config` | 漫画源配置 |
| `GET /search/<keyword>/<page>` | 搜索漫画，`page` 从 1 开始 |
| `GET /album/<comic_id>` | 漫画详情，`comic_id` 即详情页 `mcxxxxx` 中的数字 |
| `GET /album/<comic_id>/cover` | 漫画封面 |
| `GET /photo/<comic_id>/chapter/<chapter>` | 章节图片列表，`chapter` 从 1 开始 |
| `GET /photo/<comic_id>/chapter/<chapter>/<page>.jpg` | 单页图片，`page` 从 1 开始 |
| `GET /debug/headers` | 诊断：回显请求头与解析出的公网地址 |
| `GET /debug/cpx-image` | 诊断：验证 cpx 图片 AES 解密链路 |

### 图片参数（封面 / 单页图片通用）

| 参数 | 说明 |
| --- | --- |
| `width` | 目标宽度，封面默认 200，正文默认 600 |
| `quality` | JPEG 质量 / PNG 量化，1-100，默认 50 |
| `ifPNG` | 为 `1` 时返回 PNG |
| `ifLVGL` | 为 `1` 时返回 LVGL 预解码二进制（优先级高于 ifPNG） |
| `lvgl` | LVGL 头版本：`8`（默认）或 `9`；与 `ifLVGL` 配合使用 |

## 🍪 付费章节与 Cookie

- 免费章节无需登录即可阅读；付费章节需在 bilibili 漫画购买后，由请求方携带含 `SESSDATA` 的 Cookie 访问，服务端自动转发。
- 图片地址带 `cpx` 参数的内容经 AES-CBC 加密，服务端自动解密还原。
- 🔒 **缓存安全**：带 Cookie 的请求不读写缓存，付费内容不会泄露给无 Cookie 的用户。
- ♻️ **失效自动回退**：`SESSDATA` 过期/无效时自动降级为匿名态，免费内容不受影响；访问付费章节返回 403 并提示重新上传 Cookie。
- ⚠️ **搜索限流**：bilibili 对匿名搜索有频率限制，触发后返回 429，携带 Cookie 可解除。

## 🔧 实现说明

- twirp 请求自动携带 `buvid3/buvid4` 风控指纹（6 小时缓存，`code 99` 自动刷新）。
- 搜索接口使用 WEB 风格参数，详情 / 图片索引 / 图片 token 接口使用 APP 风格参数。
- **惰性 token**：图片列表只调 `ComicDetail + GetImageIndex` 生成编号图片 URL；`ImageToken` 在逐页请求时才对单页路径实时调用。

## ⚠️ 免责声明

本项目仅用于学习和研究目的，请勿用于商业用途。漫画内容版权归哔哩哔哩漫画及原作者所有，请支持正版。使用者应对其行为负责，作者不承担任何法律责任。

## 📄 许可证

MIT License
# 三平台部署更新

统一核心、惰性 token/CPX、鉴权缓存隔离和部署步骤见 [部署说明](docs/DEPLOYMENT.md)。
