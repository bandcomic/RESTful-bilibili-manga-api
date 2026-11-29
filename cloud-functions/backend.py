import hashlib
import json
import logging
import os
import re
import struct
import time
from io import BytesIO
from threading import Lock
from urllib.parse import unquote, urlencode

from runtime import http as requests
from runtime import create_app, public_url, memoize, serve, cache, scope, ApiError as ServiceError, _legacy_lvgl_major
from flask import Flask, Response, g, jsonify, request
from PIL import Image

app = create_app(__name__)
app.debug = False
app.json.ensure_ascii = False


class WSGIPathFixMiddleware:
    """修复部分 Serverless 运行时（如 EdgeOne）将 URL 解码为 Unicode 后
    直接放入 PATH_INFO/QUERY_STRING 的问题。

    PEP 3333 要求 PATH_INFO 为 latin-1 范围内的 str（表示原始字节），
    Werkzeug 会 encode('latin1') 还原字节。若运行时放入的是真正的
    Unicode 字符串（如 /search/明日方舟/1），需要重新按 UTF-8 编码
    再按 latin-1 解码，恢复 WSGI 标准格式。
    """

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        for key in ("PATH_INFO", "QUERY_STRING", "SCRIPT_NAME"):
            value = environ.get(key)
            if not value:
                continue
            try:
                value.encode("latin1")
            except UnicodeEncodeError:
                environ[key] = value.encode("utf-8").decode("latin1")
        return self.wsgi_app(environ, start_response)


app.wsgi_app = WSGIPathFixMiddleware(app.wsgi_app)

MANGA_HOST = "https://manga.bilibili.com"
BILI_UA = (
    "Mozilla/5.0 (Linux; Android 12; SM-G9730) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
WEB_QUERY = {"device": "pc", "platform": "web", "nov": "27", "a": "810"}
APP_QUERY = {
    "appkey": "cc8617fd6961e070",
    "mobi_app": "android_comic",
    "version": "4.13.0",
    "build": "36413002",
    "channel": "bilicomic",
    "platform": "android",
    "device": "android",
}

# buvid 缓存（bilibili 风控指纹，所有 twirp 请求都需要）
_buvid_cache = {"b3": "", "b4": "", "ts": 0}
_buvid_lock = Lock()
BUVID_TTL = 6 * 3600


def refresh_buvid(force=False):
    """从 bilibili 指纹接口获取 buvid3/buvid4 并缓存"""
    now = time.time()
    if not force and _buvid_cache["b3"] and now - _buvid_cache["ts"] < BUVID_TTL:
        return
    with _buvid_lock:
        if not force and _buvid_cache["b3"] and now - _buvid_cache["ts"] < BUVID_TTL:
            return
        try:
            resp = requests.get(
                "https://api.bilibili.com/x/frontend/finger/spi",
                headers={
                    "User-Agent": BILI_UA,
                    "Referer": MANGA_HOST + "/",
                },
                timeout=10,
            )
            data = resp.json().get("data") or {}
            if data.get("b_3"):
                _buvid_cache["b3"] = data["b_3"]
                _buvid_cache["b4"] = data.get("b_4", "")
                _buvid_cache["ts"] = now
        except Exception as e:
            logging.warning(f"获取 buvid 失败: {e}")


def build_cookie(allow_user=True):
    """拼装请求 bilibili 所需的 Cookie：buvid + 用户上传的 Cookie（如 SESSDATA）"""
    refresh_buvid()
    parts = []
    if _buvid_cache["b3"]:
        parts.append(f"buvid3={_buvid_cache['b3']}")
    if _buvid_cache["b4"]:
        parts.append(f"buvid4={_buvid_cache['b4']}")
    if allow_user:
        user_cookie = request.headers.get("Cookie")
        if user_cookie:
            parts.append(user_cookie)
    return "; ".join(parts)


# 失效用户 Cookie 黑名单：bilibili 对无效 SESSDATA 会返回 internal 错误，
# 标记后短期内直接跳过，避免每个请求都白付一次失败开销
_bad_cookies = {}
_bad_cookies_lock = Lock()
BAD_COOKIE_TTL = 10 * 60


def _cookie_id(cookie: str) -> str:
    import hashlib

    return hashlib.md5(cookie.encode("utf-8")).hexdigest()


def is_bad_cookie(cookie) -> bool:
    if not cookie:
        return False
    key = _cookie_id(cookie)
    now = time.time()
    with _bad_cookies_lock:
        ts = _bad_cookies.get(key)
        if ts and now - ts < BAD_COOKIE_TTL:
            return True
        if ts:
            del _bad_cookies[key]
    return False


def mark_bad_cookie(cookie: str):
    now = time.time()
    with _bad_cookies_lock:
        for k in [k for k, v in _bad_cookies.items() if now - v >= BAD_COOKIE_TTL]:
            del _bad_cookies[k]
        if len(_bad_cookies)>=1024: _bad_cookies.pop(next(iter(_bad_cookies)))
        _bad_cookies[_cookie_id(cookie)] = now


def bili_post(path, body, style="app", retry=True):
    """调用 bilibili 漫画 twirp 接口，自动携带 buvid 与用户 Cookie。

    用户 Cookie 失效（SESSDATA 过期等）导致 internal 错误时，
    自动降级为匿名态重试，保证免费内容不受影响。
    """
    query = {"ts": int(time.time())}
    query.update(APP_QUERY if style == "app" else WEB_QUERY)
    url = f"{MANGA_HOST}{path}?{urlencode(query)}"
    headers = {
        "User-Agent": BILI_UA,
        "Content-Type": "application/json",
    }
    if style == "web":
        headers["Origin"] = MANGA_HOST
        headers["Referer"] = MANGA_HOST + "/"

    user_cookie = request.headers.get("Cookie")
    attach_user = bool(user_cookie) and not is_bad_cookie(user_cookie)

    headers["Cookie"] = build_cookie(attach_user)
    resp = requests.post(url, json=body, headers=headers, timeout=20)
    data = resp.json()

    # 用户 Cookie 失效 -> 标记并回退匿名态重试一次
    if data.get("code") == "internal" and attach_user:
        mark_bad_cookie(user_cookie)
        g.cookie_fallback = True
        headers["Cookie"] = build_cookie(False)
        resp = requests.post(url, json=body, headers=headers, timeout=20)
        data = resp.json()

    # code 99 多为风控指纹失效，刷新 buvid 重试一次
    if retry and data.get("code") == 99:
        refresh_buvid(force=True)
        headers["Cookie"] = build_cookie(
            bool(user_cookie) and not is_bad_cookie(user_cookie)
        )
        resp = requests.post(url, json=body, headers=headers, timeout=20)
        data = resp.json()
    return data


def get_api_url():
    """获取对外可访问的 API 基础地址。

    EdgeOne Pages 会将 Host 改写为内部 SCF 域名，
    原始访问域名通过 Eo-Pages-Host 请求头透传（平台强制 HTTPS）。
    优先级：PUBLIC_URL 环境变量 > Eo-Pages-Host > X-Forwarded-* > Forwarded > Host。
    """
    public = os.environ.get("PUBLIC_URL")
    if public:
        return public.rstrip("/")

    eo_host = request.headers.get("Eo-Pages-Host", "").strip()
    if eo_host:
        return f"https://{eo_host}"

    host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()

    if not host or not proto:
        forwarded = request.headers.get("Forwarded", "")
        if not host:
            m = re.search(r'host="?([^;,"]+)"?', forwarded, re.I)
            if m:
                host = m.group(1)
        if not proto:
            m = re.search(r'proto="?([^;,"]+)"?', forwarded, re.I)
            if m:
                proto = m.group(1)

    if not host:
        host = request.host
    if not proto:
        proto = request.scheme
    return f"{proto}://{host}"


def decode_search_value(value: str) -> str:
    """判断并解码搜索值，如果是 URL 编码则解码"""
    url_encoded_pattern = r"%[0-9A-Fa-f]{2}"

    if re.search(url_encoded_pattern, value):
        try:
            decoded = unquote(value)
            while re.search(url_encoded_pattern, decoded):
                temp = unquote(decoded)
                if temp == decoded:
                    break
                decoded = temp
            return decoded
        except Exception:
            return value
    return value


def is_truthy_arg(name: str) -> bool:
    value = request.args.get(name, "0")
    return value in ("1", "true", "True", "yes", "on")


def https_url(url: str) -> str:
    if url and url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def normalize_rgb_image(image):
    if image.mode in ["RGBA", "LA", "P"]:
        background = Image.new("RGB", image.size, (255, 255, 255))
        if image.mode in ["RGBA", "LA"]:
            background.paste(image, mask=image.split()[-1])
        else:
            background.paste(image)
        return background
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def optimize_png_image(image, quality: int):
    quality = max(1, min(100, quality))
    image = normalize_rgb_image(image)

    if quality >= 95:
        return image

    colors = max(16, min(256, int(16 + quality * 2.4)))
    return image.quantize(
        colors=colors,
        method=Image.Quantize.MEDIANCUT,
    )


def build_image_response(image, filename_base: str, quality: int = 50):
    img_io = BytesIO()

    if is_truthy_arg("ifPNG"):
        image = optimize_png_image(image, quality)
        image.save(
            img_io,
            "PNG",
            optimize=True,
            compress_level=9,
        )
        mimetype = "image/png"
        filename = f"{filename_base}.png"
    else:
        image = normalize_rgb_image(image)
        image.save(img_io, "JPEG", quality=quality, optimize=True)
        mimetype = "image/jpeg"
        filename = f"{filename_base}.jpg"

    img_io.seek(0)
    return Response(
        img_io.getvalue(),
        mimetype=mimetype,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "public, max-age=86400",
            "Content-Type": mimetype,
        },
    )


def _convert_to_lvgl8(image, version=8):
    """将 PIL Image 转换为 LVGL indexed-8 二进制格式（version=8/9）"""
    if image.mode == "RGBA":
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.split()[-1])
        image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")

    image = image.quantize(colors=256, method=Image.Quantize.MEDIANCUT)

    w, h = image.size
    if not (1 <= w <= 2047 and 1 <= h <= 2047):
        raise ApiError(413, "LVGL 宽高必须为 1–2047")

    raw_palette = image.getpalette()
    palette = []
    for i in range(256):
        idx = i * 3
        if idx + 2 < len(raw_palette):
            palette.append(
                (raw_palette[idx], raw_palette[idx + 1], raw_palette[idx + 2])
            )
        else:
            palette.append((0, 0, 0))

    output = BytesIO()
    if version == 9:
        output.write(struct.pack("<BBHHHHH", 0x19, 10, 0, w, h, w, 0))
    else:
        header_word1 = 10 | (0 << 5) | (0 << 8) | (w << 10) | (h << 21)
        output.write(struct.pack("<I", header_word1))

    for r, g, b in palette:
        output.write(bytes([b, g, r, 0xFF]))

    output.write(image.tobytes())

    return output


def fetch_image(image_url: str) -> Image.Image:
    """下载 bilibili 漫画图片并返回 PIL Image（带 cpx 参数的内容自动 AES 解密）"""
    resp = requests.get(
        https_url(image_url),
        headers={
            "User-Agent": BILI_UA,
            "Referer": MANGA_HOST + "/",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise ServiceError(resp.status_code if resp.status_code in (403,404,410,429) else 502,"图片下载失败")
    data = maybe_decrypt_cpx_image(resp.content, image_url)
    return Image.open(BytesIO(data))


def maybe_decrypt_cpx_image(data: bytes, image_url: str) -> bytes:
    """图片 URL 含 cpx 参数时，图片数据为 AES-CBC 加密，按约定格式解密还原。

    数据格式: [0]=标志位(1) [1:5]=大端data_length [5:5+data_length]=加密内容
              [5+data_length:]=AES密钥；IV 由 cpx 参数 base64 解码后取 [60:76]。
    内容超过 20496 字节时仅前 20496 字节加密，其余为明文拼接。
    """
    from urllib.parse import parse_qs, urlparse

    cpx = parse_qs(urlparse(image_url).query).get("cpx", [None])[0]
    if not cpx:
        return data

    # 已是合法图片则直接返回
    try:
        Image.open(BytesIO(data)).verify()
        return data
    except Exception:
        pass

    try:
        if len(data) < 5 or data[0] != 1:
            return data
        data_length = int.from_bytes(data[1:5], "big")
        if data_length + 5 > len(data):
            return data

        import base64

        from Crypto.Cipher import AES

        iv = base64.b64decode(unquote(cpx))[60:76]
        key = data[data_length + 5:]
        content = data[5:data_length + 5]

        cipher = AES.new(key, AES.MODE_CBC, iv)
        head = content[:20496]
        decrypted = cipher.decrypt(head)
        # 去除 PKCS7 填充
        pad = decrypted[-1]
        if 1 <= pad <= 16:
            decrypted = decrypted[:-pad]
        return decrypted + content[20496:]
    except Exception as e:
        logging.warning(f"cpx 图片解密失败: {e}")
        return data


# 漫画详情缓存：详情被详情/列表/单页/封面多个路由复用，短 TTL 缓存
# 可显著减少上游调用。带用户 Cookie 的请求不读也不写（防付费信息泄露）。
_detail_cache = {}
_detail_cache_lock = Lock()
DETAIL_CACHE_TTL = 10 * 60


def get_comic_detail(item_id: int):
    """获取漫画详情（APP 风格参数），失败返回 (None, 错误信息)"""
    now = time.time()
    use_cache = not request.headers.get("Cookie")

    if use_cache:
        with _detail_cache_lock:
            hit = _detail_cache.get(item_id)
            if hit and hit[0] > now:
                return hit[1], None

    data = bili_post("/twirp/comic.v1.Comic/ComicDetail", {"comicId": item_id})
    if data.get("code") != 0 or not data.get("data"):
        return None, data.get("msg") or "Comic not found"

    detail = data["data"]
    if use_cache:
        with _detail_cache_lock:
            for k in [k for k, v in _detail_cache.items() if v[0] <= now]:
                del _detail_cache[k]
            if len(_detail_cache)>=500: _detail_cache.pop(next(iter(_detail_cache)))
            _detail_cache[item_id] = (now + DETAIL_CACHE_TTL, detail)

    return detail, None


def get_sorted_ep_list(detail: dict):
    """ep_list 默认最新章节在前，按 ord 升序排序"""
    eps = detail.get("ep_list") or []
    return sorted(eps, key=lambda e: e.get("ord", 0))


class ApiError(Exception):
    """上游业务错误，status 为返回给客户端的 HTTP 状态码"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# 章节图片路径缓存：缓存的是 GetImageIndex 返回的图片路径（mangav4 路径，
# 为稳定标识、不含 token、不过期）；token 在逐页请求时才实时换取。
# 注意：带用户 Cookie 的请求不读也不写缓存——
# 否则付费章节的解析结果会被无 Cookie 的用户共享命中，造成付费内容泄露。
_chapter_cache = {}
_chapter_cache_lock = Lock()
CHAPTER_CACHE_TTL = 30 * 60


def resolve_chapter_paths(item_id: int, chapter: int):
    """解析某章节的图片路径列表（不含 token），返回 (title, [path, ...])"""
    key = (item_id, chapter)
    now = time.time()
    use_cache = not request.headers.get("Cookie")

    if use_cache:
        with _chapter_cache_lock:
            hit = _chapter_cache.get(key)
            if hit and hit[0] > now:
                return hit[1], hit[2]

    detail, err = get_comic_detail(item_id)
    if detail is None:
        raise ApiError(404, err)

    ep_list = get_sorted_ep_list(detail)
    if chapter < 1 or chapter > len(ep_list):
        raise ApiError(404, "Chapter not found")

    ep = ep_list[chapter - 1]

    idx = bili_post("/twirp/comic.v1.Comic/GetImageIndex", {"epId": ep["id"]})
    if idx.get("code") != 0 or not idx.get("data"):
        msg = idx.get("msg") or "GetImageIndex failed"
        if "need buy" in msg:
            user_cookie = request.headers.get("Cookie")
            cookie_invalid = getattr(g, "cookie_fallback", False) or (
                user_cookie and is_bad_cookie(user_cookie)
            )
            if cookie_invalid:
                raise ApiError(
                    403,
                    "登录态已失效（SESSDATA 过期），请重新上传 bilibili Cookie；"
                    "若尚未购买该章节，请先在 bilibili 漫画购买",
                )
            raise ApiError(403, "该章节为付费章节，请购买后通过同步器上传 bilibili Cookie")
        raise ApiError(500, msg)

    images = idx["data"].get("images") or []
    paths = [img["path"] for img in images if img.get("path")]

    title = ep.get("title") or ep.get("short_title") or f"Chapter {chapter}"

    if use_cache:
        with _chapter_cache_lock:
            for k in [k for k, v in _chapter_cache.items() if v[0] <= now]:
                del _chapter_cache[k]
            if len(_chapter_cache)>=200: _chapter_cache.pop(next(iter(_chapter_cache)))
            _chapter_cache[key] = (now + CHAPTER_CACHE_TTL, title, paths)

    return title, paths


def get_image_url_by_path(path: str) -> str:
    """用 ImageToken 将单个 mangav4 路径实时换成带 token 的真实图片地址"""
    tok = bili_post("/twirp/comic.v1.Comic/ImageToken", {"urls": json.dumps([path])})
    if tok.get("code") != 0 or not tok.get("data"):
        raise ApiError(500, tok.get("msg") or "ImageToken failed")
    t = tok["data"][0]
    return t.get("complete_url") or (t.get("url", "") + "?token=" + t.get("token", ""))


def build_page_image_response(image, filename_base: str):
    """正文图片统一处理：缩放 -> LVGL / PNG / JPEG"""
    target_width = int(request.args.get("width", 600))
    quality = int(request.args.get("quality", 50))
    raw_lvgl = request.args.get("lvgl")
    if raw_lvgl is None:
        lvgl_major = _legacy_lvgl_major()
    elif raw_lvgl in ("8", "9"):
        lvgl_major = int(raw_lvgl)
    else:
        raise ApiError(400, "lvgl 必须为 8 或 9")

    # 等比缩放（原图小于目标宽度时保持原尺寸），单边不超过 2047
    ratio = min(1, target_width / float(image.size[0]), 2047 / float(image.size[1]))
    if ratio < 1:
        image = image.resize(
            (max(1, int(image.size[0] * ratio)), max(1, int(image.size[1] * ratio))),
            Image.Resampling.LANCZOS,
        )

    if is_truthy_arg("ifLVGL"):
        output_buffer = _convert_to_lvgl8(image, lvgl_major)
        headers = {
            "Cache-Control": "public, max-age=86400",
            "Content-Type": "application/octet-stream",
        }
        if raw_lvgl is None:
            headers["Cache-Control"] = "private, no-store"
            headers["CDN-Cache-Control"] = "private, no-store"
        return Response(
            output_buffer.getvalue(),
            mimetype="application/octet-stream",
            headers=headers,
        )

    return build_image_response(image, filename_base, quality)


@app.get("/")
@app.get("/health")
def read_root():
    return jsonify(status="ok", source="BilibiliManga")


@app.get("/debug/headers")
def debug_headers():
    """回显请求头与解析出的公网地址，用于排查部署环境的 Host 透传情况"""
    return jsonify(
        {
            "resolved_api_url": get_api_url(),
            "headers": {k: ("[redacted]" if k.lower() in ("cookie","authorization") else v) for k,v in request.headers.items()},
        }
    )


@app.get("/debug/cpx-image")
def debug_cpx_image():
    """生成测试图 -> 按 cpx 格式 AES-CBC 加密 -> 走解密流程 -> 返回解密后的图。
    浏览器访问能看到 "CPX DECRYPT OK" 字样即说明 cpx 解密链路正常。"""
    import base64
    import os

    from Crypto.Cipher import AES
    from PIL import ImageDraw

    # 1. 生成测试图
    image = Image.new("RGB", (360, 240), (35, 90, 190))
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 350, 230), outline=(255, 255, 255), width=3)
    draw.text((60, 110), "CPX DECRYPT OK", fill=(255, 255, 255))
    buf = BytesIO()
    image.save(buf, "JPEG", quality=90)
    plain = buf.getvalue()

    # 2. 按 bilibili cpx 格式加密：标志位+长度+AES-CBC内容+尾部密钥
    key = os.urandom(16)
    iv = os.urandom(16)
    pad_len = 16 - (len(plain) % 16)
    padded = plain + bytes([pad_len]) * pad_len
    encrypted = AES.new(key, AES.MODE_CBC, iv).encrypt(padded)
    blob = bytes([1]) + len(encrypted).to_bytes(4, "big") + encrypted + key
    # 真实场景中 cpx 在 URL 里是 percent-encode 过的
    from urllib.parse import quote as urlquote

    cpx = urlquote(base64.b64encode(b"A" * 60 + iv + b"B" * 8).decode(), safe="")

    # 3. 走生产解密流程
    decrypted = maybe_decrypt_cpx_image(
        blob, f"https://manga.hdslb.com/bfs/manga/test.jpg?token=x&cpx={cpx}"
    )
    result = Image.open(BytesIO(decrypted))
    return build_image_response(result, "cpx_test", 90)


@app.get("/config")
@app.get("/config/")
def config():
    api_url = get_api_url()
    return jsonify(
        {
            "BilibiliManga": {
                "name": "哔哩哔哩漫画",
                "apiUrl": api_url,
                "detailPath": "/album/<id>",
                "photoPath": "/photo/<id>/chapter/<chapter>",
                "searchPath": "/search/<text>/<page>",
                "type": "bilibili",
                "idType": "numeric",
                "lvgl": True,
            },
        }
    )


@app.get("/album/<int:item_id>")
@app.get("/album/<int:item_id>/")
def get_album_info(item_id: int):
    try:
        detail, err = get_comic_detail(item_id)
        if detail is None:
            return jsonify({"code": 404, "message": err}), 404

        ep_list = get_sorted_ep_list(detail)

        # 获取第一话页数作为初始 page_count（阅读页会根据图片列表重新更新）
        page_count = 0
        if ep_list:
            idx = bili_post(
                "/twirp/comic.v1.Comic/GetImageIndex", {"epId": ep_list[0]["id"]}
            )
            if idx.get("code") == 0 and idx.get("data"):
                page_count = len(idx["data"].get("images") or [])

        api_url = get_api_url()
        return jsonify(
            {
                "item_id": item_id,
                "name": detail.get("title") or "",
                "page_count": page_count,
                "views": detail.get("interact_value") or 0,
                "cover": f"{api_url}/image/cover/{item_id}/cover.jpg",
                "tags": detail.get("styles") or [],
                "total_chapters": len(ep_list) or 1,
            }
        )
    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/album/<int:item_id>/cover")
def get_album_cover(item_id: int):
    """返回封面图片（竖版封面），支持 width/quality/ifPNG 参数"""
    try:
        detail, err = get_comic_detail(item_id)
        if detail is None:
            return jsonify({"code": 404, "message": err}), 404

        cover = (
            detail.get("vertical_cover")
            or detail.get("square_cover")
            or detail.get("horizontal_cover")
        )
        if not cover:
            return jsonify({"code": 404, "message": "No cover found"}), 404

        image = fetch_image(cover)

        original_width, original_height = image.size
        width = request.args.get("width") or request.args.get("w")
        max_width = int(width) if width and width.isdigit() else 200

        if original_width > max_width:
            new_height = int((max_width / original_width) * original_height)
            image = image.resize((max_width, new_height), Image.Resampling.LANCZOS)

        quality = request.args.get("quality", 50, type=int)
        return build_image_response(image, f"{item_id}_cover", quality)

    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/search/<value>")
@app.get("/search/<value>/")
@app.get("/search/<value>/<int:client_page>")
def get_search(value, client_page=1):
    try:
        search_keyword = decode_search_value(value)
        page_size = 10

        # 搜索接口需要 WEB 风格参数
        data = bili_post(
            "/twirp/comic.v1.Comic/Search",
            {"key_word": search_keyword, "page_num": client_page, "page_size": page_size},
            style="web",
        )
        if data.get("code") != 0:
            if data.get("code") == 503:
                return (
                    jsonify(
                        {
                            "code": 429,
                            "message": "搜索频率受限，请稍后再试（上传 bilibili Cookie 可解除限制）",
                        }
                    ),
                    429,
                )
            return (
                jsonify({"code": 500, "message": data.get("msg") or "Search failed"}),
                500,
            )

        result_data = data.get("data") or {}
        items = result_data.get("list") or []
        total = result_data.get("total_num") or 0
        has_more = client_page * page_size < total

        api_url = get_api_url()
        results = []
        for item in items:
            comic_id = item.get("id")
            # title 带 <em> 高亮标签，优先使用无标签的标题
            title = (
                item.get("real_title")
                or item.get("org_title")
                or re.sub(r"<[^>]+>", "", item.get("title") or "")
            )
            results.append(
                {
                    "comic_id": comic_id,
                    "title": title,
                    "cover_url": f"{api_url}/image/cover/{comic_id}/cover.jpg",
                    "pages": 0,
                }
            )

        return jsonify({"page": client_page, "has_more": has_more, "results": results})

    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/image/cover/<int:item_id>/<filename>")
def get_stable_cover(item_id: int, filename: str):
    return cached_cover(item_id)


@app.get("/photo/<int:item_id>/chapter/<int:chapter>")
def get_photo_chapter(item_id: int, chapter: int = 1):
    try:
        # 列表只需图片数量生成编号 URL，无需换取 token（惰性 token：
        # token 在逐页请求时才实时换取，既省上游调用又免疫 token 过期）
        title, paths = resolve_chapter_paths(item_id, chapter)

        api_url = get_api_url()
        out_images = [
            {"url": f"{api_url}/photo/{item_id}/chapter/{chapter}/{page}.jpg"}
            for page in range(1, len(paths) + 1)
        ]

        return jsonify({"title": title, "images": out_images})

    except ApiError as e:
        return jsonify({"code": e.status, "message": e.message}), e.status
    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/photo/<int:item_id>/chapter/<int:chapter>/<path:page>")
def get_photo_page(item_id: int, chapter: int, page: str):
    """章节单页图片，格式 /photo/<id>/chapter/<chapter>/<page>.jpg"""
    try:
        m = re.match(r"^(\d+)", page or "")
        if not m:
            return jsonify({"code": 400, "message": "无效的页码"}), 400
        page_num = int(m.group(1))

        title, paths = resolve_chapter_paths(item_id, chapter)
        if page_num < 1 or page_num > len(paths):
            return jsonify({"code": 404, "message": "Page not found"}), 404

        complete_url = get_image_url_by_path(paths[page_num - 1])
        image = fetch_image(complete_url)
        return build_page_image_response(image, f"{item_id}_{chapter}_{page_num}")

    except ApiError as e:
        return jsonify({"code": e.status, "message": e.message}), e.status
    except Exception as e:
        logging.error(f"图片处理失败: {str(e)}")
        return jsonify({"code": 500, "message": f"图片处理失败: {str(e)}"}), 500


def cached_detail(item_id):
    detail,error=_original_detail(item_id)
    if detail is None: raise ServiceError(404,error or "Comic not found")
    return detail,None


_original_detail = get_comic_detail
get_comic_detail = memoize(600)(cached_detail)
resolve_chapter_paths = memoize(600)(resolve_chapter_paths)
bili_post = memoize(30)(bili_post)
get_api_url = public_url
decode_search_value = lambda value: value  # Flask already decoded once.


def cached_cover(item_id):
    def load():
        detail,err = get_comic_detail(item_id)
        if detail is None: raise ServiceError(404,err)
        url = detail.get("vertical_cover") or detail.get("square_cover") or detail.get("horizontal_cover")
        if not url: raise ServiceError(404,"No cover found")
        return fetch_image(url)
    return serve(["cover",item_id],load,200,ttl=3600)


def cached_page(item_id,chapter,page):
    match=re.fullmatch(r"([1-9]\d*)(?:\.jpg)?",page)
    if not match: raise ServiceError(400,"无效页码")
    number=int(match[1])
    def load():
        _,paths=resolve_chapter_paths(item_id,chapter)
        if number>len(paths): raise ServiceError(404,"Page not found")
        return load_bili_path(paths[number-1])
    return serve(["page",item_id,chapter,number],load,ttl=600)


def load_bili_path(path):
    url=get_image_url_by_path(path)
    try:
        return fetch_image(url)
    except ServiceError as e:
        if e.status not in (403,404,410): raise
        def refresh():
            cache.delete(cache.key(["bili_post",[("/twirp/comic.v1.Comic/ImageToken",{"urls":json.dumps([path])}),{}],scope()]))
            return get_image_url_by_path(path)
        packed,_=cache.load(cache.key(["refresh-token",path,url,scope()]),lambda:json.dumps(refresh()).encode(),5)
        return fetch_image(json.loads(packed))


@memoize(1800)
def episode_paths(ep_id):
    result=bili_post("/twirp/comic.v1.Comic/GetImageIndex",{"epId":ep_id})
    if result.get("code")!=0 or not result.get("data"):
        raise ServiceError(403 if "buy" in str(result.get("msg")) else 502,result.get("msg") or "Chapter unavailable")
    return [image["path"] for image in result["data"].get("images") or [] if image.get("path")]


def paths_token(paths):
    return hashlib.sha256("|".join(paths).encode()).hexdigest()[:16]


@app.get("/image/episode/<int:ep_id>/<int:page>")
def stable_episode(ep_id,page):
    def load():
        paths=episode_paths(ep_id)
        if not 1<=page<=len(paths): raise ServiceError(404,"Page not found")
        return load_bili_path(paths[page-1])
    return serve(["episode",ep_id,page],load)


@app.get("/image/episode/<int:ep_id>/<content_hash>/<int:page>")
def stable_episode_versioned(ep_id,content_hash,page):
    def load():
        paths=episode_paths(ep_id)
        if paths_token(paths)!=content_hash: raise ServiceError(404,"图片内容版本已变更，请重新获取章节列表")
        if not 1<=page<=len(paths): raise ServiceError(404,"Page not found")
        return load_bili_path(paths[page-1])
    return serve(["episode-versioned",ep_id,content_hash,page],load)


def stable_list(item_id,chapter):
    detail,_=get_comic_detail(item_id)
    episodes=get_sorted_ep_list(detail)
    if not 1<=chapter<=len(episodes): raise ServiceError(404,"Chapter not found")
    ep=episodes[chapter-1]; paths=episode_paths(ep["id"]); token=paths_token(paths)
    return jsonify(title=ep.get("title") or ep.get("short_title") or f"Chapter {chapter}",images=[{"url":public_url()+f"/image/episode/{ep['id']}/{token}/{page}"} for page in range(1,len(paths)+1)])


app.view_functions["get_album_cover"] = cached_cover
app.view_functions["get_photo_page"] = cached_page
app.view_functions["get_photo_chapter"] = stable_list


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
