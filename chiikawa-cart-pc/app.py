"""ちいかわカートURL作成 — backend（PCローカル実行版）.

商品ページ（chiikawamarket.jp）から商品名・価格・バリエーションを取り出し、
カートインURLを組み立てるためのデータを返す。
取得はすべてこのサーバー側で行う。

このファイルを直接実行すると、http://127.0.0.1:5050 で起動し、
ブラウザが自動で開く。終了は黒い画面を閉じるか Ctrl+C。
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = "index.html"

# 同じフォルダの index.html を配信するため、Flask 標準の static は使わない。
app = Flask(__name__, static_folder=None)
try:
    app.json.ensure_ascii = False  # 日本語をそのまま返す
    app.json.sort_keys = False
except Exception:
    pass

# キャッシュの置き場所（既定はこのフォルダ内の data）。
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
CACHE_TTL = 900            # 商品データのキャッシュ（15分）
IMG_TTL = 7 * 24 * 3600    # 商品画像のキャッシュ（7日）
MAX_URLS = 10
_RUN_PORT = None     # 実際に使っているポート（/api/health が返す）
APP_ID = "chiikawa-cart-pc"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.6",
    "Referer": "https://chiikawamarket.jp/",
}

_SESSION = requests.Session()
_SESSION.headers.update(HEADERS)

# 初期表示用のサンプル（ナースなちいかわ）。変わらない値だけを返す。
SAMPLE = {
    "handle": "4571609408697",
    "title": "ちいかわ ちいかわクリニック おだいじにね。マスコット（ナースなちいかわ）",
    "price": 1980,
    "currency": "JPY",
    "price_label": "¥1,980",
    "image": "https://cdn.shopify.com/s/files/1/0626/7142/1681/files/4571609408697_1.jpg?v=1794292370",
    "url": "https://chiikawamarket.jp/products/4571609408697",
    "variants": [
        {
            "id": "67475340361969",
            "title": "通常",
            "price": 1980,
            "price_label": "¥1,980",
            "sku": "4571609408697",
            "available": None,
        }
    ],
    "default_variant_id": "67475340361969",
}


class ProductError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _ensure(*parts):
    path = os.path.join(DATA_DIR, *parts)
    os.makedirs(path, exist_ok=True)
    return path


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def fmt_price(amount, currency):
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return ""
    if currency == "JPY":
        return "¥{:,.0f}".format(amount)
    if currency == "USD":
        return "${:,.2f}".format(amount)
    return "{:,.2f} {}".format(amount, currency or "")


# ---------------------------------------------------------------- URL parsing

def split_urls(text):
    return [chunk for chunk in re.split(r"[\s,、]+", text or "") if chunk]


def parse_product_url(raw):
    """URL から (handle, variant_id) を取り出す。"""
    raw = (raw or "").strip()
    if not raw:
        raise ProductError("URLが空です。")
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw.lstrip("/")
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "chiikawamarket.jp":
        raise ProductError("ちいかわマーケットのURLではありません。")
    match = re.search(r"/products/([^/?#]+)", parsed.path)
    if not match:
        raise ProductError("商品ページのURL（/products/…）ではありません。")
    handle = unquote(match.group(1)).strip()
    if not handle:
        raise ProductError("商品ページのURL（/products/…）ではありません。")
    query = parse_qs(parsed.query)
    variant = (query.get("variant") or [None])[0]
    return handle, variant


def extract_url_path(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw.lstrip("/")
    p = urlparse(raw).path.rstrip("/")
    return p if p else None


# ---------------------------------------------------------------- scraping

LD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S
)


def _variant_id_from_url(url):
    try:
        q = parse_qs(urlparse(url or "").query)
        v = (q.get("variant") or [None])[0]
        return str(v) if v else None
    except Exception:
        return None


class _SimpleResp:
    def __init__(self, status_code, text, content=b""):
        self.status_code = status_code
        self.text = text
        self.content = content


def _fetch_via_curl(url):
    """requests が TLS 指紋等で 403 になるとき、OS 付属の curl で再試行する。"""
    try:
        proc = subprocess.run(
            [
                "curl",
                "-sSL",
                "--max-time",
                "8",
                "-A",
                UA,
                "-H",
                "Accept-Language: ja-JP,ja;q=0.9,en;q=0.6",
                "-w",
                "\n__STATUS__:%{http_code}",
                url,
            ],
            capture_output=True,
            timeout=10,
        )
    except Exception:
        return None
    raw = proc.stdout or b""
    marker = b"\n__STATUS__:"
    pos = raw.rfind(marker)
    if pos < 0:
        return None
    try:
        code = int(raw[pos + len(marker):].decode("ascii", "ignore").strip())
    except ValueError:
        return None
    body = raw[:pos]
    return _SimpleResp(code, body.decode("utf-8", "replace"), body)


def _fetch(url, json_mode=False):
    last_error = None
    last_code = None
    for attempt in range(2):
        try:
            if json_mode:
                r = requests.get(
                    url,
                    headers={"Accept": "application/json"},
                    timeout=8,
                    allow_redirects=True,
                )
            else:
                r = _SESSION.get(url, timeout=8, allow_redirects=True)
        except requests.RequestException:
            last_error = ProductError(
                "サイトに接続できませんでした。通信環境を確認してください。"
            )
            time.sleep(0.6)
            continue
        last_code = r.status_code
        if r.status_code == 200:
            return r
        if r.status_code == 404:
            raise ProductError("商品が見つかりませんでした。URLを確認してください。")
        if r.status_code == 429:
            retry_after = r.headers.get("Retry-After")
            try:
                wait_s = min(max(float(retry_after), 1.0), 8.0) if retry_after else 3.0
            except (TypeError, ValueError):
                wait_s = 3.0
            if attempt == 0:
                time.sleep(wait_s)
                continue
            raise ProductError(
                "ちいかわマーケットのアクセス制限（HTTP 429）中です。1〜2分ほど待ってからもう一度お試しください。"
            )
        if r.status_code == 403:
            cr = _fetch_via_curl(url)
            if cr is not None:
                if cr.status_code == 200:
                    return cr
                if cr.status_code == 404:
                    raise ProductError("商品が見つかりませんでした。URLを確認してください。")
                last_code = cr.status_code
        time.sleep(0.8)

    if last_error and last_code is None:
        raise last_error
    detail = " (HTTP {})".format(last_code) if last_code else ""
    raise ProductError(
        "ちいかわマーケットが混み合っています。少し時間をおいて試してください。" + detail
    )


def _parse_html(html):
    product_ld = None
    for raw in LD_RE.findall(html):
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "Product":
                product_ld = item

    meta_variants = []
    idx = html.find("var meta = ")
    if idx >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(html[idx + len("var meta = "):])
            meta_variants = (obj.get("product") or {}).get("variants") or []
        except Exception:
            meta_variants = []

    offers = {}
    currency = None
    if product_ld:
        offers_raw = product_ld.get("offers") or []
        if isinstance(offers_raw, dict):
            offers_raw = [offers_raw]
        for offer in offers_raw:
            if not isinstance(offer, dict):
                continue
            vid = _variant_id_from_url(offer.get("url", ""))
            if vid:
                offers[vid] = offer
            if not currency and offer.get("priceCurrency"):
                currency = offer["priceCurrency"]

    if not currency:
        m = re.search(r'"currencyCode":"([A-Z]{3})"', html)
        currency = m.group(1) if m else "JPY"

    title = ""
    image = ""
    if product_ld:
        title = (product_ld.get("name") or "").strip()
        img = product_ld.get("image")
        if isinstance(img, list) and img:
            image = img[0] or ""
        elif isinstance(img, str):
            image = img
    if not title:
        m = re.search(r'<meta property="og:title" content="([^"]*)"', html)
        title = (m.group(1) if m else "").strip()
    if not image:
        m = re.search(r'<meta property="og:image" content="([^"]*)"', html)
        image = (m.group(1) if m else "").strip()

    variants = []
    for mv in meta_variants:
        try:
            vid = str(mv.get("id"))
        except Exception:
            continue
        minor = mv.get("price")
        amount = (minor / 100.0) if isinstance(minor, (int, float)) else None
        offer = offers.get(vid) or {}
        available = None
        availability = offer.get("availability") or ""
        if availability:
            available = availability.endswith("InStock")
        option = (mv.get("public_title") or "").strip() or "通常"
        variants.append(
            {
                "id": vid,
                "title": option,
                "price": amount,
                "price_label": fmt_price(amount, currency) if amount is not None else "",
                "sku": (mv.get("sku") or "").strip(),
                "available": available,
            }
        )

    if not variants:
        # meta が読めない場合は JSON-LD の offers から組み立てる
        for vid, offer in offers.items():
            try:
                amount = float(offer.get("price"))
            except (TypeError, ValueError):
                amount = None
            availability = offer.get("availability") or ""
            variants.append(
                {
                    "id": vid,
                    "title": "通常",
                    "price": amount,
                    "price_label": fmt_price(amount, currency) if amount is not None else "",
                    "sku": (offer.get("sku") or "").strip(),
                    "available": availability.endswith("InStock") if availability else None,
                }
            )

    if not variants or not title:
        raise ProductError("商品ページの内容を読み取れませんでした。")

    prices = [v["price"] for v in variants if v.get("price") is not None]
    price = min(prices) if prices else None
    return {
        "title": title,
        "image": image,
        "currency": currency,
        "price": price,
        "price_label": fmt_price(price, currency) if price is not None else "",
        "variants": variants,
    }


def _parse_shop_json(handle, url_path=None):
    """Shopify の .json を取得する（/collections/.../products/... 形式にも対応）。"""
    candidates = []
    if url_path and url_path != "/products/{}".format(handle):
        candidates.append("https://chiikawamarket.jp{}.json".format(url_path))
    candidates.append("https://chiikawamarket.jp/products/{}.json".format(quote(handle)))

    r = None
    last_err = None
    for idx, json_url in enumerate(candidates):
        try:
            r = _fetch(json_url, json_mode=True)
            break
        except ProductError as err:
            last_err = err
            if "見つかりませんでした" in err.message and idx + 1 < len(candidates):
                continue
            raise
    if r is None:
        raise last_err or ProductError("商品が見つかりませんでした。URLを確認してください。")
    try:
        data = json.loads(r.text)
        product = data["product"]
    except Exception:
        raise ProductError("商品ページの内容を読み取れませんでした。")
    variants = []
    currency = "JPY"
    for v in product.get("variants") or []:
        if v.get("price_currency"):
            currency = v.get("price_currency")
        try:
            amount = float(v.get("price"))
        except (TypeError, ValueError):
            amount = None
        variants.append(
            {
                "id": str(v.get("id")),
                "title": (v.get("title") or "").strip() or "通常",
                "price": amount,
                "price_label": fmt_price(amount, currency) if amount is not None else "",
                "sku": (v.get("sku") or "").strip(),
                "available": None,
            }
        )
    if not variants:
        raise ProductError("この商品には購入できるバリエーションがありません。")
    image = (product.get("image") or {}).get("src") or ""
    prices = [v["price"] for v in variants if v.get("price") is not None]
    price = min(prices) if prices else None
    return {
        "title": (product.get("title") or "").strip(),
        "image": image,
        "currency": currency,
        "price": price,
        "price_label": fmt_price(price, currency) if price is not None else "",
        "variants": variants,
    }


def scrape_product(handle, url_path=None):
    # まず軽量な Shopify .json を1リクエストで試す（HTML より 429 になりにくい）。
    try:
        return _parse_shop_json(handle, url_path=url_path)
    except ProductError as err:
        if "見つかりませんでした" in err.message or "429" in err.message:
            raise
    page_path = url_path or "/products/{}".format(quote(handle))
    url = "https://chiikawamarket.jp{}?country=JP".format(page_path)
    r = _fetch(url)
    return _parse_html(r.text)


_cached = {}


def get_product(handle, url_path=None):
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", handle)[:100]
    if safe in _cached:
        return _cached[safe]
    path = os.path.join(_ensure("cache"), safe + ".json")
    cached = _read_json(path)
    if cached and time.time() - cached.get("_ts", 0) < CACHE_TTL:
        _cached[safe] = cached["product"]
        return cached["product"]
    try:
        product = scrape_product(handle, url_path=url_path)
    except ProductError:
        if cached and cached.get("product"):
            _cached[safe] = cached["product"]
            return cached["product"]
        raise
    _write_json(path, {"_ts": time.time(), "product": product})
    _cached[safe] = product
    return product


# ------------------------------------------------------------------ update
#
# 新しい版は GitHub の公開リポジトリ「Pickle-tools」で配っている。
# 起動したときに version.json を見て、新しい版があれば
# このフォルダのファイルだけを差し替える（data/ には一切触れない）。
#
# 通信は requests → だめなら OS の curl（Windows は curl.exe）の順で試し、
# GitHub が取れないときは CDN（jsDelivr）も見る。どれもだめなときは
# 「オフライン」として、アプリはそのまま動かす。

import hashlib
from datetime import datetime as _upd_datetime, timedelta as _upd_timedelta, timezone as _upd_timezone

_UPD_JST = _upd_timezone(_upd_timedelta(hours=9))

APP_VERSION = "1.1.0"          # このフォルダのファイルの版
APP_REPO_DIR = "chiikawa-cart-pc"              # リポジトリ内のこのアプリのフォルダ
APP_MANIFEST_KEY = "chiikawa_pc"          # version.json の中の名前
UPDATE_DEFAULT_PORT = 5050
REPO_SLUG = "gochoku85-bit/Pickle-tools"
REPO_BRANCH = "main"
UPDATE_MANIFEST_URLS = [
    "https://raw.githubusercontent.com/{}/{}/version.json".format(REPO_SLUG, REPO_BRANCH),
    "https://cdn.jsdelivr.net/gh/{}@{}/version.json".format(REPO_SLUG, REPO_BRANCH),
]
UPDATE_BASES = [
    "https://raw.githubusercontent.com/{}/{}/".format(REPO_SLUG, REPO_BRANCH),
    "https://cdn.jsdelivr.net/gh/{}@{}/".format(REPO_SLUG, REPO_BRANCH),
]
UPDATE_TIMEOUT = 10
EXT_FOLDER = "chrome-extension"
EXT_DIR = os.path.join(BASE_DIR, EXT_FOLDER)
# data/（商品データ・画像・履歴）と、開発用のフォルダは絶対に触らない。
UPDATE_SAFE_DIRS = ("data", "work", "memory", ".venv", "__pycache__")
UPDATE_ALLOWED_EXT = (
    ".py", ".html", ".css", ".js", ".json", ".txt", ".md",
    ".svg", ".png", ".jpg", ".ico", ".bat", ".command", ".sh",
)
UPDATE_STATE_FILE = os.path.join(DATA_DIR, "update_state.json")
UPDATE_HANDOFF_FILE = os.path.join(DATA_DIR, "restart_handoff.json")
_UPDATE_LOCK = threading.Lock()


def _upd_say(line):
    """黒い画面に1行だけ出す。出せなくても止めない。"""
    try:
        print(line, flush=True)
    except Exception:
        pass


def _upd_curl(url, timeout=None):
    """curl で GET して (status, body)。使えなければ (0, b"")。"""
    timeout = timeout or UPDATE_TIMEOUT
    cmd = "curl.exe" if os.name == "nt" else "curl"
    args = [
        cmd, "-sS", "-L", "--compressed", "--max-time", str(timeout),
        "-A", "PickleToolsUpdater/1.0", "-H", "Cache-Control: no-cache",
        "-w", "\n%{http_code}", url,
    ]
    try:
        proc = subprocess.run(
            args, capture_output=True, timeout=timeout + 3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return 0, b""
    raw = proc.stdout or b""
    pos = raw.rfind(b"\n")
    if pos <= 0:
        return 0, b""
    try:
        status = int(raw[pos + 1:].decode("ascii", "ignore").strip() or 0)
    except ValueError:
        return 0, b""
    return status, raw[:pos]


def _upd_get(url, timeout=None):
    """GET して (status, body)。requests がだめなら curl で取り直す。"""
    status, body = 0, b""
    try:
        r = requests.get(
            url,
            timeout=(4, timeout or UPDATE_TIMEOUT),
            headers={
                "User-Agent": "PickleToolsUpdater/1.0",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        status, body = r.status_code, r.content or b""
    except Exception:
        status = 0
    if status != 200:
        cstatus, cbody = _upd_curl(url, timeout)
        if cstatus:
            status, body = cstatus, cbody
    return status, body


def _upd_manifest():
    """GitHub の version.json を取る。(dict, "") か (None, 理由)。"""
    tried = []
    for url in UPDATE_MANIFEST_URLS:
        status, body = _upd_get(url)
        host = url.split("//")[-1].split("/")[0]
        if status != 200:
            tried.append("%s=%s" % (host, status or "NG"))
            continue
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            tried.append("%s=JSON NG" % host)
            continue
        if isinstance(data, dict) and data:
            return data, ""
        tried.append("%s=形式が不正" % host)
    return None, " ".join(tried) or "取得できませんでした"


def _upd_ver_tuple(value):
    """"1.10.2" → (1, 10, 2)。数字が無ければ空。"""
    parts = []
    for chunk in str(value or "").strip().lstrip("vV").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _upd_newer(remote, local):
    """remote が local より新しいか（同じ・古い・不明なら False）。"""
    r = _upd_ver_tuple(remote)
    l = _upd_ver_tuple(local)
    return bool(r) and r > l


def _upd_read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _upd_write_json(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _upd_state():
    return _upd_read_json(UPDATE_STATE_FILE) or {}


def _upd_local_version():
    """フォルダの中のファイルの版（差し替え済みならその版）。"""
    saved = str(_upd_state().get("version") or "")
    if saved and _upd_newer(saved, APP_VERSION):
        return saved
    return APP_VERSION


def _upd_restart_pending():
    """ファイルは新しいが、まだ動いているのが古い版か。"""
    return _upd_newer(str(_upd_state().get("version") or ""), APP_VERSION)


def _upd_local_ext_version():
    data = _upd_read_json(os.path.join(EXT_DIR, "manifest.json")) or {}
    return str(data.get("version") or "")


def _upd_entry(manifest, key):
    """version.json の1区画 → {"version": str, "files": [{"path", "sha256"}]}。"""
    node = manifest.get(key) if isinstance(manifest, dict) else None
    if not isinstance(node, dict):
        return {"version": "", "files": []}
    files = []
    for item in node.get("files") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").replace("\\", "/").strip().lstrip("/")
        digest = str(item.get("sha256") or "").strip().lower()
        if path and digest:
            files.append({"path": path, "sha256": digest})
    return {"version": str(node.get("version") or ""), "files": files}


def _upd_target(path):
    """version.json のパス → このフォルダの書き込み先。対象外は None。"""
    p = str(path or "").replace("\\", "/").strip()
    if not p or p.startswith("/") or ".." in p.split("/"):
        return None
    if p.startswith(APP_REPO_DIR + "/"):
        rel = p[len(APP_REPO_DIR) + 1:]
        base = BASE_DIR
    elif p.startswith(EXT_FOLDER + "/"):
        rel = p[len(EXT_FOLDER) + 1:]
        base = EXT_DIR
    else:
        return None
    parts = [x for x in rel.split("/") if x]
    if not parts:
        return None
    if parts[0].lower() in UPDATE_SAFE_DIRS:
        return None
    if os.path.splitext(parts[-1])[1].lower() not in UPDATE_ALLOWED_EXT:
        return None
    root = os.path.normpath(base)
    target = os.path.normpath(os.path.join(root, *parts))
    if target != root and not target.startswith(root + os.sep):
        return None
    return target


def _upd_fetch_file(path, digest):
    """リポジトリ内の1ファイルを取ってきて SHA-256 を確かめる。"""
    reason = ""
    for base in UPDATE_BASES:
        status, body = _upd_get(base + path)
        if status != 200:
            reason = "HTTP %s" % (status or "NG")
            continue
        if hashlib.sha256(body).hexdigest() != digest:
            reason = "sha256 が違います"
            continue
        return body, ""
    return None, reason or "取得できませんでした"


def _upd_apply(manifest):
    """version.json のとおりにファイルを差し替える（data/ は触らない）。"""
    app_node = _upd_entry(manifest, APP_MANIFEST_KEY)
    ext_node = _upd_entry(manifest, "chrome_extension")
    local_ext = _upd_local_ext_version()
    ext_files = ext_node["files"] if _upd_newer(ext_node["version"], local_ext) else []

    wanted = list(app_node["files"]) + list(ext_files)
    if not wanted:
        return {"ok": False, "error": "更新するファイルが version.json にありません"}

    # まず全部ダウンロードして SHA-256 を確かめる（1つでも違えば何も書き換えない）。
    staged = []
    for item in wanted:
        target = _upd_target(item["path"])
        if target is None:
            continue
        body, reason = _upd_fetch_file(item["path"], item["sha256"])
        if body is None:
            return {
                "ok": False,
                "error": "ダウンロードに失敗しました（{}: {}）".format(item["path"], reason),
            }
        staged.append({"path": item["path"], "target": target, "body": body})

    if not staged:
        return {"ok": False, "error": "書き換えるファイルがありません"}

    applied = []
    app_py_changed = False
    app_py = os.path.normpath(os.path.join(BASE_DIR, "app.py"))
    for item in staged:
        target = item["target"]
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = target + ".new"
        with open(tmp, "wb") as f:
            f.write(item["body"])
        try:
            if os.path.exists(target):
                os.chmod(tmp, os.stat(target).st_mode & 0o777)
            elif target.endswith((".command", ".sh")):
                os.chmod(tmp, 0o755)
        except Exception:
            pass
        os.replace(tmp, target)
        applied.append(item["path"])
        if os.path.normpath(target) == app_py:
            app_py_changed = True

    new_ver = app_node["version"] or _upd_local_version()
    state = {
        "version": new_ver,
        "app_version_running": APP_VERSION,
        "ext_version": _upd_local_ext_version(),
        "applied_at": _upd_datetime.now(_UPD_JST).strftime("%Y-%m-%d %H:%M:%S"),
        "files": applied,
    }
    try:
        _upd_write_json(UPDATE_STATE_FILE, state)
    except Exception as exc:
        _upd_say("[update] 状態を保存できませんでした: {}".format(exc))

    ext_done = bool(ext_files)
    _upd_say(
        "[update] {} → {}（{}ファイル{}）".format(
            APP_VERSION, new_ver, len(applied), "・拡張も更新" if ext_done else ""
        )
    )
    message = "最新 v{} に更新しました".format(new_ver)
    if ext_done:
        message += "。Chrome拡張も更新しました"
    return {
        "ok": True,
        "updated": applied,
        "version": new_ver,
        "local_version": _upd_local_version(),
        "ext_updated": ext_done,
        "ext_version": state["ext_version"],
        "restart_required": app_py_changed,
        "message": message,
    }


def _upd_spawn_app(log_path):
    """app.py を直接、裏で起動し直す（start 用のファイルが無いとき）。"""
    with open(log_path, "ab") as log:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE_DIR, "app.py")],
            cwd=BASE_DIR,
            env=dict(os.environ),
            stdout=log,
            stderr=log,
            start_new_session=(os.name != "nt"),
        )


def _upd_restart_proc():
    """応答を返し終えてから、新しい app.py で起動し直す。"""
    time.sleep(1.0)
    # 新しいプロセスは、このプロセスが消えるまで待ってから受付を始める。
    handoff_port = _RUN_PORT or UPDATE_DEFAULT_PORT
    os.environ["PORT"] = str(handoff_port)
    _upd_write_handoff(handoff_port)
    log_path = os.path.join(DATA_DIR, "restart.log")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        if os.name == "nt" and os.path.exists(os.path.join(BASE_DIR, "start_windows.bat")):
            # ダブルクリックと同じ（新しい黒い画面が開いて、そこで動き続ける）。
            os.startfile(os.path.join(BASE_DIR, "start_windows.bat"))
        elif os.name != "nt" and os.path.exists(os.path.join(BASE_DIR, "start_mac.command")):
            script = os.path.join(BASE_DIR, "start_mac.command")
            try:
                # ダブルクリックと同じ（ターミナルの画面が開いて、そこで動き続ける）
                subprocess.Popen(["open", "-a", "Terminal", script], cwd=BASE_DIR)
            except Exception:
                with open(log_path, "ab") as log:
                    subprocess.Popen(
                        ["/bin/bash", script], cwd=BASE_DIR,
                        stdout=log, stderr=log, start_new_session=True,
                    )
        else:
            _upd_spawn_app(log_path)
    except Exception as exc:
        _upd_say("[update] 再起動できませんでした: {}".format(exc))
        return
    _upd_say("[update] 新しい版で起動し直しました（この画面は閉じて大丈夫です）")
    time.sleep(0.3)
    os._exit(0)


def _upd_write_handoff(port):
    """起動し直すときの引き継ぎ票（ポートと時刻）。data/ に置く。"""
    try:
        _upd_write_json(UPDATE_HANDOFF_FILE, {"port": int(port or 0), "at": time.time()})
    except Exception:
        pass


def _upd_take_handoff():
    """起動し直しなら (ポート, 待つ秒数) を返して、票を消す。"""
    data = _upd_read_json(UPDATE_HANDOFF_FILE)
    if not data:
        return 0, 0.0
    try:
        os.remove(UPDATE_HANDOFF_FILE)
    except Exception:
        pass
    try:
        port = int(data.get("port") or 0)
    except Exception:
        port = 0
    try:
        wait = float(data.get("at") or 0) + 3.0 - time.time()
    except Exception:
        wait = 0.0
    return port, max(0.0, min(wait, 10.0))


def _upd_wait_port_free(port, tries=25):
    """そのポートが空くまで少し待つ（前のプロセスが消えるのを待つ）。"""
    for _ in range(tries):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            time.sleep(0.4)
        finally:
            sock.close()
    return False


def _upd_wait_before_bind():
    """更新のあとの起動し直しなら、前のプロセスが消えるまで待つ。

    戻り値は「使うポート」（指定が無ければ 0）。
    """
    port, wait = _upd_take_handoff()
    if wait > 0:
        _upd_say("更新を反映して起動し直しています（{}秒ほどお待ちください）…".format(int(wait) + 1))
        time.sleep(wait)
    if port:
        _upd_wait_port_free(port)
    return port


# ------------------------------------------------------------------ update routes

@app.get("/api/update/check")
def update_check():
    """新しい版があるか。ネットにつながらないときも ok:false を返すだけで止めない。"""
    local = _upd_local_version()
    local_ext = _upd_local_ext_version()
    manifest, reason = _upd_manifest()
    if manifest is None:
        return jsonify(
            ok=False, offline=True, error=reason,
            local_version=local, running_version=APP_VERSION,
            local_ext_version=local_ext, restart_pending=_upd_restart_pending(),
        )
    app_node = _upd_entry(manifest, APP_MANIFEST_KEY)
    ext_node = _upd_entry(manifest, "chrome_extension")
    return jsonify(
        ok=True,
        offline=False,
        local_version=local,
        running_version=APP_VERSION,
        remote_version=app_node["version"],
        has_update=_upd_newer(app_node["version"], local),
        restart_pending=_upd_restart_pending(),
        local_ext_version=local_ext,
        remote_ext_version=ext_node["version"],
        ext_updated=_upd_newer(ext_node["version"], local_ext),
        updated_at=str(manifest.get("updated_at") or ""),
        notes=str(manifest.get("notes") or ""),
    )


@app.post("/api/update/apply")
def update_apply():
    """version.json のとおりにファイルを差し替える。"""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return jsonify(ok=False, error="すでに更新中です"), 200
    try:
        manifest, reason = _upd_manifest()
        if manifest is None:
            return jsonify(ok=False, offline=True, error="更新情報を取得できません（{}）".format(reason))
        return jsonify(_upd_apply(manifest))
    except Exception as exc:
        _upd_say("[update] apply NG: {}".format(exc))
        return jsonify(ok=False, error="更新中にエラーが起きました（{}）".format(exc))
    finally:
        _UPDATE_LOCK.release()


@app.post("/api/update/restart")
def update_restart():
    """更新したファイルを反映するため、アプリを起動し直す。"""
    threading.Thread(target=_upd_restart_proc, daemon=True).start()
    return jsonify(ok=True, message="再起動しています。画面が戻るまで少し待ってください")


# ---------------------------------------------------------------- routes

@app.get("/")
@app.get("/index.html")
def index():
    resp = send_from_directory(BASE_DIR, INDEX_FILE)
    # 更新した index.html がすぐ反映されるよう、HTML 自体はキャッシュしない。
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def healthz():
    return jsonify(ok=True, app=APP_ID, port=_RUN_PORT)


@app.get("/api/health")
def health():
    """起動確認用（更新のあとの再起動待ちにも使う）。"""
    return jsonify(ok=True, app=APP_ID, port=_RUN_PORT)


@app.get("/api/load")
def load():
    return jsonify(
        ok=True,
        sample=SAMPLE,
        sample_url="https://chiikawamarket.jp/collections/20261127/products/4571609408697",
        max_urls=MAX_URLS,
    )


@app.post("/api/resolve")
def resolve():
    payload = request.get_json(silent=True)
    urls = []
    if isinstance(payload, dict):
        raw = payload.get("urls")
        if isinstance(raw, str):
            urls = split_urls(raw)
        elif isinstance(raw, list):
            urls = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(payload, list):
        urls = [str(x).strip() for x in payload if str(x).strip()]
    else:
        urls = split_urls(request.get_data(as_text=True))

    if not urls:
        return jsonify(ok=True, items=[], errors=[{"url": "", "message": "URLが入っていません。"}])

    errors = []
    if len(urls) > MAX_URLS:
        urls = urls[:MAX_URLS]
        errors.append(
            {"url": "", "message": "一度に追加できるのは{}件までです。".format(MAX_URLS)}
        )

    parsed = []  # (raw, handle, variant)
    handles = []
    handle_paths = {}
    for raw in urls:
        try:
            handle, variant = parse_product_url(raw)
        except ProductError as exc:
            errors.append({"url": raw, "message": exc.message})
            continue
        parsed.append((raw, handle, variant))
        if handle not in handles:
            handles.append(handle)
        if handle not in handle_paths:
            handle_paths[handle] = extract_url_path(raw)

    products = {}
    for idx, handle in enumerate(handles):
        if idx > 0:
            # レート制限（HTTP 429）を避けるため、1件ずつ少し間隔を空けて取得する。
            time.sleep(0.6)
        try:
            products[handle] = get_product(handle, url_path=handle_paths.get(handle))
        except ProductError as exc:
            products[handle] = exc
        except Exception:
            products[handle] = ProductError(
                "商品ページを取得できませんでした。少し時間をおいて試してください。"
            )

    items = []
    for raw, handle, variant in parsed:
        product = products.get(handle)
        if isinstance(product, ProductError):
            errors.append({"url": raw, "message": product.message})
            continue
        if not isinstance(product, dict):
            errors.append({"url": raw, "message": "商品ページを取得できませんでした。"})
            continue
        variant_ids = [v["id"] for v in product["variants"]]
        default_variant = variant if variant in variant_ids else variant_ids[0]
        items.append(
            {
                "url": "https://chiikawamarket.jp/products/{}".format(handle),
                "handle": handle,
                "title": product["title"],
                "image": product["image"],
                "currency": product["currency"],
                "price": product["price"],
                "price_label": product["price_label"],
                "variants": product["variants"],
                "default_variant_id": default_variant,
            }
        )

    return jsonify(ok=True, items=items, errors=errors)


@app.get("/api/image")
def image():
    handle = request.args.get("h", "")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,100}", handle):
        return Response(status=404)
    safe = handle
    img_dir = _ensure("img")
    bin_path = os.path.join(img_dir, safe + ".img")
    meta_path = os.path.join(img_dir, safe + ".json")

    meta = _read_json(meta_path)
    if meta and os.path.exists(bin_path) and time.time() - meta.get("_ts", 0) < IMG_TTL:
        try:
            with open(bin_path, "rb") as f:
                return Response(
                    f.read(),
                    mimetype=meta.get("type") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
        except Exception:
            pass

    try:
        product = get_product(handle)
    except ProductError:
        return Response(status=404)
    src = (product.get("image") or "").strip()
    if not src:
        return Response(status=404)
    if src.startswith("//"):
        src = "https:" + src
    if not src.startswith("https://"):
        return Response(status=404)
    # CDN の縮小画像を使う
    if "width=" in src:
        src = re.sub(r"width=\d+", "width=240", src)
    else:
        sep = "&" if "?" in src else "?"
        src = src + sep + "width=240"

    try:
        r = requests.get(src, headers=HEADERS, timeout=5)
    except requests.RequestException:
        return Response(status=404)
    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
    if r.status_code != 200 or not ctype.startswith("image") or len(r.content) > 400000:
        return Response(status=404)
    try:
        with open(bin_path, "wb") as f:
            f.write(r.content)
        _write_json(meta_path, {"_ts": time.time(), "type": ctype})
    except Exception:
        pass
    return Response(
        r.content, mimetype=ctype, headers={"Cache-Control": "public, max-age=86400"}
    )


# ---------------------------------------------------------------- local launch

def _pick_port(preferred=5050, span=10):
    """preferred が使用中なら近い番号、だめなら OS 任せで空きポートを返す。"""
    candidates = [preferred] + [preferred + i for i in range(1, span + 1)]
    for port in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            sock.close()
        return port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main():
    global _RUN_PORT
    try:
        preferred = int(os.environ.get("PORT") or 5050)
    except ValueError:
        preferred = 5050
    hint = _upd_wait_before_bind()
    if hint:
        preferred = hint
    port = _pick_port(preferred)
    _RUN_PORT = port
    url = "http://127.0.0.1:{}/".format(port)

    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

    print("")
    print("ちいかわカートURL作成ツールを起動しています...")
    print("")
    print("  ブラウザで開くURL: {}".format(url))
    print("")
    print("ブラウザが自動で開かないときは、上のURLをブラウザに貼り付けてください。")
    print("終了するときは、この画面を閉じるか Ctrl+C を押してください。")
    print("-" * 50)

    threading.Timer(0.8, _open_browser, args=(url,)).start()

    try:
        app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print("サーバーを起動できませんでした: {}".format(exc))
        print("別のポート番号で試すには、環境変数 PORT を指定して実行してください。")
        sys.exit(1)

    print("")
    print("アプリを終了しました。")


if __name__ == "__main__":
    main()
