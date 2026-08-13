import base64
import json
import logging
import os
import re
import struct
import time
from io import BytesIO
from threading import Lock
from urllib.parse import unquote, urlencode

import requests
from flask import Flask, Response, jsonify, request
from PIL import Image

app = Flask(__name__)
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


def build_cookie():
    """拼装请求 bilibili 所需的 Cookie：buvid + 用户上传的 Cookie（如 SESSDATA）"""
    refresh_buvid()
    parts = []
    if _buvid_cache["b3"]:
        parts.append(f"buvid3={_buvid_cache['b3']}")
    if _buvid_cache["b4"]:
        parts.append(f"buvid4={_buvid_cache['b4']}")
    user_cookie = request.headers.get("Cookie")
    if user_cookie:
        parts.append(user_cookie)
    return "; ".join(parts)


def bili_post(path, body, style="app", retry=True):
    """调用 bilibili 漫画 twirp 接口，自动携带 buvid 与用户 Cookie"""
    query = {"ts": int(time.time())}
    query.update(APP_QUERY if style == "app" else WEB_QUERY)
    url = f"{MANGA_HOST}{path}?{urlencode(query)}"
    headers = {
        "User-Agent": BILI_UA,
        "Content-Type": "application/json",
        "Cookie": build_cookie(),
    }
    if style == "web":
        headers["Origin"] = MANGA_HOST
        headers["Referer"] = MANGA_HOST + "/"

    resp = requests.post(url, json=body, headers=headers, timeout=20)
    data = resp.json()

    # code 99 多为风控指纹失效，刷新 buvid 重试一次
    if retry and data.get("code") == 99:
        refresh_buvid(force=True)
        headers["Cookie"] = build_cookie()
        resp = requests.post(url, json=body, headers=headers, timeout=20)
        data = resp.json()
    return data


def get_api_url():
    """获取对外可访问的 API 基础地址。

    Serverless 网关（EdgeOne 等）调用函数时会改写 Host 为内部域名，
    依次尝试 X-Forwarded-Host / Forwarded / Host 还原公网地址。
    也可用环境变量 PUBLIC_URL 强制指定（如 https://your-app.edgeone.app）。
    """
    public = os.environ.get("PUBLIC_URL")
    if public:
        return public.rstrip("/")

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


def encode_image_url(url: str) -> str:
    """将图片地址编码为 base64url。

    bilibili 图片地址带有 ?token=xxx&ts=yyy 查询参数，若直接作为
    ?url=<percent-encoded> 嵌套传递，部分 Serverless 网关（EdgeOne）
    会解码 QUERY_STRING，导致内部的 &ts= 被拆散成顶层参数、token 丢失。
    base64url 字符集不含 % & = + /，无论如何解码都能原样保留。
    """
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def decode_image_url(value: str) -> str:
    """还原图片地址：兼容明文 URL 与 base64url 编码两种形式"""
    if "://" in value:
        return value
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding).decode("utf-8")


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


def _convert_to_lvgl8(image):
    """将 PIL Image 转换为 LVGL8 indexed-8 二进制格式"""
    if image.mode == "RGBA":
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.split()[-1])
        image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")

    image = image.quantize(colors=256, method=Image.Quantize.MEDIANCUT)

    w, h = image.size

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

    cf = 10
    always_zero = 0
    reserved = 0

    header_word1 = cf | (always_zero << 5) | (reserved << 8) | (w << 10) | (h << 21)

    output = BytesIO()
    output.write(struct.pack("<I", header_word1))

    for r, g, b in palette:
        output.write(bytes([b, g, r, 0xFF]))

    output.write(image.tobytes())

    return output


def fetch_image(image_url: str) -> Image.Image:
    """下载 bilibili 漫画图片并返回 PIL Image"""
    resp = requests.get(
        https_url(image_url),
        headers={
            "User-Agent": BILI_UA,
            "Referer": MANGA_HOST + "/",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"图片下载失败: {resp.status_code}")
    return Image.open(BytesIO(resp.content))


def get_comic_detail(item_id: int):
    """获取漫画详情（APP 风格参数），失败返回 None"""
    data = bili_post("/twirp/comic.v1.Comic/ComicDetail", {"comicId": item_id})
    if data.get("code") != 0 or not data.get("data"):
        return None, data.get("msg") or "Comic not found"
    return data["data"], None


def get_sorted_ep_list(detail: dict):
    """ep_list 默认最新章节在前，按 ord 升序排序"""
    eps = detail.get("ep_list") or []
    return sorted(eps, key=lambda e: e.get("ord", 0))


@app.get("/")
def read_root():
    return """
it works!
    """


@app.get("/debug/headers")
def debug_headers():
    """回显请求头与解析出的公网地址，用于排查部署环境的 Host 透传情况"""
    return jsonify(
        {
            "resolved_api_url": get_api_url(),
            "headers": {k: v for k, v in request.headers.items()},
        }
    )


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
                "cover": f"{api_url}/album/{item_id}/cover",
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
                    "cover_url": f"{api_url}/album/{comic_id}/cover",
                    "pages": 0,
                }
            )

        return jsonify({"page": client_page, "has_more": has_more, "results": results})

    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/photo/<int:item_id>/chapter/<int:chapter>")
def get_photo_chapter(item_id: int, chapter: int = 1):
    try:
        detail, err = get_comic_detail(item_id)
        if detail is None:
            return jsonify({"code": 404, "message": err}), 404

        ep_list = get_sorted_ep_list(detail)
        if chapter < 1 or chapter > len(ep_list):
            return jsonify({"code": 404, "message": "Chapter not found"}), 404

        ep = ep_list[chapter - 1]

        idx = bili_post("/twirp/comic.v1.Comic/GetImageIndex", {"epId": ep["id"]})
        if idx.get("code") != 0 or not idx.get("data"):
            msg = idx.get("msg") or "GetImageIndex failed"
            if "need buy" in msg:
                return (
                    jsonify(
                        {
                            "code": 403,
                            "message": "该章节为付费章节，请购买后通过同步器上传 bilibili Cookie",
                        }
                    ),
                    403,
                )
            return jsonify({"code": 500, "message": msg}), 500

        images = idx["data"].get("images") or []
        paths = [img["path"] for img in images if img.get("path")]

        # 通过 ImageToken 批量换取完整图片 URL（mangav4 加密路径 => 真实 URL）
        complete_urls = []
        batch_size = 50
        for i in range(0, len(paths), batch_size):
            batch = paths[i : i + batch_size]
            tok = bili_post(
                "/twirp/comic.v1.Comic/ImageToken", {"urls": json.dumps(batch)}
            )
            if tok.get("code") != 0:
                return (
                    jsonify(
                        {"code": 500, "message": tok.get("msg") or "ImageToken failed"}
                    ),
                    500,
                )
            for t in tok.get("data") or []:
                url = t.get("complete_url") or (
                    t.get("url", "") + "?token=" + t.get("token", "")
                )
                complete_urls.append(url)

        api_url = get_api_url()
        out_images = [
            {"url": f"{api_url}/image/proxy?url={encode_image_url(u)}"}
            for u in complete_urls
        ]

        title = ep.get("title") or ep.get("short_title") or f"Chapter {chapter}"
        return jsonify({"title": title, "images": out_images})

    except Exception as e:
        return jsonify({"code": 500, "message": str(e)}), 500


@app.get("/image/proxy")
def image_proxy():
    """图片代理接口，处理图片尺寸和质量"""
    try:
        image_url = request.args.get("url")
        if not image_url:
            return jsonify({"code": 400, "message": "缺少 url 参数"}), 400

        try:
            image_url = decode_image_url(image_url)
        except Exception:
            return jsonify({"code": 400, "message": "url 参数无效"}), 400

        # 只允许代理 bilibili 图床，防止滥用
        if "hdslb.com" not in image_url and "bilibili" not in image_url:
            return jsonify({"code": 400, "message": "不允许的图片地址"}), 400

        target_width = int(request.args.get("width", 600))
        quality = int(request.args.get("quality", 50))

        original_image = fetch_image(image_url)

        # 等比例缩放（原图小于目标宽度时保持原尺寸）
        if original_image.size[0] > target_width:
            width_percent = target_width / float(original_image.size[0])
            target_height = int(float(original_image.size[1]) * float(width_percent))
            resized_image = original_image.resize(
                (target_width, target_height), Image.Resampling.LANCZOS
            )
        else:
            resized_image = original_image

        if is_truthy_arg("ifLVGL"):
            output_buffer = _convert_to_lvgl8(resized_image)
            return Response(
                output_buffer.getvalue(),
                mimetype="application/octet-stream",
                headers={
                    "Cache-Control": "public, max-age=86400",
                    "Content-Type": "application/octet-stream",
                },
            )

        return build_image_response(resized_image, "image", quality)

    except Exception as e:
        logging.error(f"图片处理失败: {str(e)}")
        return jsonify({"code": 500, "message": f"图片处理失败: {str(e)}"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
