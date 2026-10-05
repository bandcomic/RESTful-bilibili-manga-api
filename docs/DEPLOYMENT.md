# 三平台部署

业务核心 `cloud-functions/backend.py`；根 index.py 用于 Vercel/Gunicorn，EdgeOne
两入口只转发核心WSGI应用。Cookie按请求隔离，指纹仍复用；图片token惰性获取，
短TTL合并，失效签名仅刷新一次。付费和失效Cookie错误保持原业务判断，CPX仍解密。
debug头已脱敏。缓存成品命中在任何章节/token解析之前。

VPS：Python3.14 venv，安装 requirements.txt，加载从 `.env.example` 复制的 `.env`，
`gunicorn -c gunicorn.conf.py index:app`。Vercel使用Flask自动识别index.py和Python3.12；
EdgeOne使用Python云函数，辅助模块直接位于cloud-functions产物目录。

VPS设置持久CACHE_DB，各worker共用；Serverless留空，暖实例内协调。可选REDIS_URL
用于跨实例元数据/成品/租约；noeviction，协调异常503，不无界回源。
默认2worker×2thread，单worker冷图片1、全局2，内存64MiB/worker，磁盘内容512MiB。
SQLite事务原子提交、90秒所有者租约、TTL和容量淘汰；实际磁盘还包含WAL/空闲页。
下载20MiB、解码3200万像素、响应4MiB；width/w、quality/q、LVGL>PNG>JPEG，
透明白底、LVGL宽高≤2047，完整返回Content-Length。资源通过环境变量配置。

PUBLIC_URL可含代理前缀。Nginx转发127.0.0.1:3003，传Host/X-Forwarded-Host/Proto，
读超时25秒。公共图24h，鉴权private,no-store，错误no-store；CDN鉴权跳过缓存读写，
保留全部规格和图片身份参数。诊断 `/health/runtime`、X-Cache、尺寸头。
实际EdgeOne/Vercel、Linux原生依赖和真机链路需上线验证。
