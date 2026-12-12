"""メロジョイ 12時速購入 — backend（PCローカル実行版）.

mellojoyjapan.com（Shopify）の products.json を監視して、毎日12時の新作が
出た瞬間の情報（商品名・価格・種類・在庫）を記録し、ページに返す。
取得はすべてこのサーバー側で行う。

このファイルを直接実行すると http://127.0.0.1:8765/ で起動し、ブラウザが自動で開く。
8765 がふさがっているときは 8766, 8767 … と番号をずらす（起動ログに表示）。
終了は黒い画面を閉じるか Ctrl+C。
"""

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

try:
    import requests
    from flask import Flask, Response, jsonify, request, send_from_directory
except ImportError:
    # 部品が入っていないときは、英語のエラーではなく日本語で案内する。
    sys.stderr.write(
        "\n必要な部品（flask, requests）が入っていません。\n\n"
        "Windows は「start_windows.bat」、Mac は「start_mac.command」を\n"
        "ダブルクリックして起動してください（初回に自動で入ります）。\n\n"
        "手動で入れるときは、このフォルダで次のコマンドを実行します:\n"
        "  python -m pip install -r requirements.txt\n\n"
    )
    sys.exit(1)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = "index.html"

# 同じフォルダの index.html を配信するため、Flask 標準の static は使わない。
app = Flask(__name__, static_folder=None)
try:
    app.json.ensure_ascii = False  # 日本語をそのまま返す
    app.json.sort_keys = False
except Exception:
    pass

# データ（カタログ・検出履歴・画像キャッシュ）はこのフォルダの中の data/。
# ZIP には含めない（初回起動で自動的に作られる）。
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
JST = timezone(timedelta(hours=9))

APP_ID = "mellojoy-race-pc"
DEFAULT_PORT = 8765
PORT_TRIES = 20      # 8765〜8784 まで試す
_RUN_PORT = None     # 実際に使っているポート（/api/health が返す）

STORE = "https://www.mellojoyjapan.com"
PRODUCTS_URL = STORE + "/products.json?limit=250"
ACCOUNT_URL = STORE + "/account"

IMG_TTL = 7 * 24 * 3600
IMG_FAIL_TTL = 60  # 取れなかった画像を、しばらく取りに行かない（画面が固まるのを防ぐ）

# 12時の窓（JST）。この間だけ 5秒間隔で取りに行く。
WINDOW_START = (11, 57, 30)
WINDOW_END = (12, 10, 0)
GAP_IN_WINDOW = 4.6
GAP_OUT_WINDOW = 30.0
GAP_FORCED = 2.0
THROTTLE_SECONDS = 45

UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.6",
    "Referer": STORE + "/",
}

BOILER = ("開封後", "キャンセル", "ブラインド", "歳以上", "対象", "おもちゃ")


# ------------------------------------------------------------------ http
#
# mellojoyjapan.com は Cloudflare の後ろにあり、requests の TLS 指紋を
# 弾いて 403/429 を返すことがある（Windows の実機で products.json が
# 403 になり、写真が1枚も出なかった）。そのときは OS に最初から入って
# いる curl（Windows 10/11 は curl.exe）で同じURLを取り直す。
# ちいかわカートのPC版でも、同じ手で Windows の 403 を抜けている。

FALLBACK_CODES = (403, 429, 503)


def _say(line):
    """黒い画面（標準出力）に1行だけ出す。出せなくても止めない。"""
    try:
        print(line, flush=True)
    except Exception:
        pass


def _curl_cmd():
    """Windows 10/11 には curl.exe が入っている。Mac/Linux は curl。"""
    return "curl.exe" if os.name == "nt" else "curl"


def _curl_get(url, headers, timeout):
    """curl で GET して (status, body) を返す。使えなければ (0, b"")。"""
    headers = headers or {}
    cmd = [
        _curl_cmd(),
        "-sS",
        "-L",
        "--compressed",
        "--max-time",
        str(timeout),
        "-A",
        headers.get("User-Agent") or UA,
        "-H",
        "Accept: " + (headers.get("Accept") or "*/*"),
        "-H",
        "Accept-Language: " + (headers.get("Accept-Language") or "ja-JP,ja;q=0.9,en;q=0.6"),
        "-H",
        "Referer: " + (headers.get("Referer") or STORE + "/"),
        "-w",
        "\n%{http_code}",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout + 2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        _say("[fetch] curl NG: {} ({})".format(url, type(exc).__name__))
        return 0, b""
    raw = proc.stdout or b""
    pos = raw.rfind(b"\n")
    if pos < 0:
        return 0, b""
    try:
        status = int(raw[pos + 1:].decode("ascii", "ignore").strip())
    except ValueError:
        return 0, b""
    return status, raw[:pos]


def _http_get_bytes(url, headers=None, timeout=8, tag=""):
    """GET して (status, body) を返す。status が 0 なら「取れなかった」。

    まず requests。403/429/503 か接続エラーのときは curl で取り直し、
    それでも駄目なら原因がすぐ分かるよう黒い画面に1行残す。
    """
    headers = dict(headers or {})
    name = tag or url
    tried = []
    who = "requests"
    status = 0
    body = b""

    try:
        r = requests.get(url, headers=headers, timeout=(3, timeout))
    except requests.RequestException as exc:
        tried.append("requests=" + type(exc).__name__)
    else:
        status, body = r.status_code, r.content
        tried.append("requests=%d" % status)

    if status in FALLBACK_CODES or status == 0:
        cstatus, cbody = _curl_get(url, headers, timeout)
        tried.append("curl=%s" % (cstatus if cstatus else "NG"))
        if cstatus:
            status, body, who = cstatus, cbody, "curl"

    detail = " ".join(tried)
    if status == 200:
        if who == "curl":
            _say("[fetch] {} ok via curl ({}) {} byte".format(name, detail, len(body)))
    else:
        _say("[fetch] {} failed: {} ({} byte)".format(name, detail, len(body)))
    return status, body


def _guess_image_type(body):
    """curl で取った画像の種類を、先頭のバイトから見分ける（無ければ空）。"""
    b = body or b""
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b"<svg" in b[:400]:
        return "image/svg+xml"
    return ""


# 最初から一覧に入れておく27商品・41種類。2026-12-09〜12-12 実測（税込・円）。
# ここに無い商品は products.json から自動で一覧に入る（source=auto）。
# 画像URL（image_cdn）は公式ストアのCDNにあるものだけを入れる。
# 見つからない商品は空のまま（アプリ側は箱アイコンを出す）。
SEED_CATALOG = [
    {"code": "Z072-12", "name": "タロ芋スフレ（中号）", "price": 2399,
     "id": "10383969976560",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/eceee4ba0917ce2e7e570da248b73717.png?v=1794306485&width=1920",
     "variants": [("50755623289072", "1ボックス")]},
    {"code": "Z087", "name": "モメンドウフ", "price": 2399,
     "id": "10378248552688",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/DOUFU.png?v=1794567482",
     "variants": [("50731794399472", "Z087-1 クリーミークリーム"),
                  ("50772836188400", "Z087-2 ムースクリーム")]},
    {"code": "Z078", "name": "ふわふわ肉球ミルクパフ", "price": 2499,
     "id": "10083557638384",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/78.png?v=1788429960",
     "variants": [("49968294854896", "Z078-1 ねっとりヨーグルト"),
                  ("50368876839152", "Z078-2 ムースクリーム"),
                  ("50647964614896", "Z078-3 もちもちもち")]},
    {"code": "Z001-L", "name": "メロジョイスフレ ラージサイズ(L)", "price": 2599,
     "id": "10424863719664",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/42e78b1dc0e8d98b74897a7dd81df23e_bd21c679-5b71-4f96-9b38-05d8911a2dc9.jpg?v=1796292217&width=1946",
     "variants": [("51268920148208", "開封せず発送"),
                  ("51268935155952", "Z001-10 贅沢"),
                  ("51268935188720", "Z001-13 いちご"),
                  ("51268935221488", "Z001-14 タロ芋")]},
    {"code": "Z001", "name": "クリーミークリーム 贅沢スフレ", "price": 2599,
     "id": "9523683229936",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/20250606-192716.jpg?v=1749809239",
     "variants": [("47816183218416", "開封せず発送"),
                  ("47712222806256", "Z001-1 贅沢"),
                  ("47712222839024", "Z001-2 いちご"),
                  ("47712222871792", "Z001-3 抹茶"),
                  ("48086199894256", "Z001-4 シーソルト"),
                  ("48086199927024", "Z001-5 タロ芋"),
                  ("48086199959792", "Z001-6 チョコレート")]},
    {"code": "A042", "name": "ドーパミン王国シリーズ第二弾", "price": 2999,
     "id": "10409760620784",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/1_7feddee5-01f8-451e-a3de-1c3c7b757319.jpg?v=1796176715&width=1946",
     "variants": [("51203252846832", "1ボックス")]},
    {"code": "A039", "name": "メロジョイ極み・鮨", "price": 2899,
     "id": "10253442941168",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/42e78b1dc0e8d98b74897a7dd81df23e_adc29ab4-cd5d-479e-829e-fde77db75eef.jpg?v=1788861274",
     "variants": [("50407719010544", "1ボックス")]},
    {"code": "A040", "name": "もこもこ山の野菜＆フルーツパーティー", "price": 2799,
     "id": "10171964129520",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/42e78b1dc0e8d98b74897a7dd81df23e_4a385d48-34be-49f0-87c5-1c3dfd2f73c9.jpg?v=1785401118&width=1200",
     "variants": [("50159556395248", "1ボックス")]},
    {"code": "A032", "name": "にぎにぎおにぎり", "price": 2699,
     "id": "9893447532784",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/A032.jpg",
     "variants": [("49015389946096", "1ボックス")]},
    {"code": "Z094", "name": "クリスマスジンジャーブレッドシリーズ", "price": 2799,
     "id": "10419242008816",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/1_4aa05138-7997-4ce0-9560-6c2d2a7955a5.jpg?v=1796027186",
     "variants": [("51244933808368", "1ボックス")]},
    {"code": "D002", "name": "Melloyaスターウィッシュツリー", "price": 4400,
     "id": "10428750561520",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/img_v3_02182_ebcb3c95-a4a5-4441-80b5-a7bbe4f4fdfg.png?v=1796433115",
     "variants": [("51281641570544", "1ボックス")]},
    {"code": "Z095-2", "name": "クリスマス ストッキングのクリームわん", "price": 2999,
     "id": "10419352928496",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/20261201-090322.jpg?v=1796087108",
     "variants": [("51245719388400", "1ボックス")]},
    {"code": "Z095-1", "name": "クリスマスイブの大変身！", "price": 2999,
     "id": "10419336741104",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/20261201-090315.jpg?v=1796087108",
     "variants": [("51245492535536", "1ボックス")]},
    # --- 2026-12-10 12:00 公開分（Z087 は既存のため除く）9商品・10種類 ---
    {"code": "B002", "name": "Melloya 誕生石ぬいぐるみマスコットシリーズ", "price": 3740,
     "id": "10435913285872",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/42e78b1dc0e8d98b74897a7dd81df23e_e28f8f3d-ef76-4d48-aaa2-fca4b55ae534.jpg?v=1796801257",
     "variants": [("51331910271216", "1ボックス")]},
    {"code": "Z072-13", "name": "抹茶スフレ（中号M）", "price": 2399,
     "id": "10232589091056",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/20260902170817_721_6.png?v=1788340965&width=1946",
     "variants": [("50358908748016", "1ボックス")]},
    {"code": "A041", "name": "オー！ドーナツー", "price": 2899,
     "id": "10339901898992",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/429b565c4419098bb232c1c97c626b86_b75ef6fb-f700-46e9-9f62-d47624ccfc70.png?v=1790754177&width=1946",
     "variants": [("50556280537328", "1ボックス")]},
    {"code": "Z079", "name": "アイス（特濃牛乳・プレミアム抹茶）", "price": 2599,
     "id": "10253757153520",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/429b565c4419098bb232c1c97c626b86_96a8cff3-9a40-4014-a787-2b137787e28f.png?v=1788858089&width=1946",
     "variants": [("50408637661424", "Z079-3 特濃牛乳アイス"),
                  ("50408637694192", "Z079-4 プレミアム抹茶アイス")]},
    {"code": "Z072-5", "name": "贅沢スフレ（中号M）", "price": 2399,
     "id": "9994691477744",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/072_520_45.jpg?v=1777111175",
     "variants": [("49612062621936", "1ボックス")]},
    {"code": "A043", "name": "メロジョイの日", "price": 2799,
     "id": "10395409481968",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/42e78b1dc0e8d98b74897a7dd81df23e_6d17ebba-4a17-4dc0-9d5d-13754b6f8b9e.jpg?v=1794887199",
     "variants": [("51085871874288", "1ボックス")]},
    {"code": "A037", "name": "メロイアの暮らしの図鑑", "price": 2699,
     "id": "10213043077360",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/IMG_9700.png?v=1787360484&width=1946",
     "variants": [("50271437521136", "1ボックス")]},
    {"code": "Z002", "name": "バター", "price": 1599,
     "id": "9523683393776",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/20250623095402.jpg?v=1750643843",
     "variants": [("47712223985904", "1ボックス")]},
    {"code": "A036", "name": "メロジョイトーストスティック、集合！", "price": 2799,
     "id": "10055402062064",
     "image_cdn": "https://www.mellojoyjapan.com/cdn/shop/files/cec1531b0ae50338fe88648bde1d9dc0_9a1f7712-1936-4cf6-8003-1bb78a356f89.jpg?v=1781176152&width=1946",
     "variants": [("49831452737776", "1ボックス")]},
    # --- 2026-12-11 12:00 初登場分 3商品・3種類（Z048-8 は既存の画像を補完）---
    {"code": "A028", "name": "Mellojoy - ムースクリーム - キングオブバーガースクィーズシリーズ ストレス解消グッズ【A028】", "price": 2899,
     "id": "9790220992752",
     "handle": "a028-mellojoy-キングオブバーガースクィーズシリーズ-ストレス解消グッズ-開封後のキャンセルができません-ブラインドボックスのおもちゃ",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/0b1d6dbd6064d291214589adf3c9cbfe.jpg?v=1793950688",
     "variants": [("48632480399600", "1 * ボックス")]},
    {"code": "A038", "name": "Mellojoy - ねっとりヨーグルト&もちもちもち - 空色の鯉物語【A038】", "price": 2599,
     "id": "10105395609840",
     "handle": "mellojoy-ねっとりヨーグルト-空色の鯉物語-a038-開封後のキャンセルができません-ブラインドボックスのおもちゃ-12歳以上対象",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/20260817180435_653_6.png?v=1787015604",
     "variants": [("50041823101168", "1 * ボックス")]},
    {"code": "Z048-8", "name": "Mellojoy - ムースクリーム - メロジョイいちごショートケーキスライス【Z048-8】", "price": 2299,
     "id": "9966894317808",
     "handle": "mellojoy-ムースクリーム-メロジョイいちごショートケーキスライス-z048-8-ブラインドボックスのおもちゃ-12歳以上対象",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/38d7ad821a5d4244af722ecbd193255a_tplv-aphluv4xwc-origin-jpeg.jpg?v=1774943396",
     "variants": [("49487400534256", "1 * ボックス")]},
    # --- 2026-12-12 12:00 初登場分 2商品・3種類 ---
    {"code": "Z089", "name": "ムースクリーム&もちもちもち メロジョイチョコレコード", "price": 2799,
     "id": "10369844969712",
     "handle": "mellojoy-ムースクリーム-もちもちもち-メロジョイチョコレコード-z089-開封後のキャンセルができません-ブラインドボックスのおもちゃ-12歳以上対象",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/42e78b1dc0e8d98b74897a7dd81df23e_b33aab06-aa20-4b9a-bc48-d05f65632cc5.jpg?v=1793959311",
     "variants": [("50667291476208", "【Z089-1】もちもちもち- メロジョイチョコレコード"),
                  ("50740929528048", "【Z089-2】ムースクリーム- メロジョイチョコレコード")]},
    {"code": "Z060-2", "name": "もちもちもち ダブルブレッド·極厚仕立て ココナッツアイル", "price": 2499,
     "id": "10024745074928",
     "handle": "mellojoy-もちもちもち-ダブルブレッド-極厚仕立て-ココナッツアイル-z060-2-ブラインドボックスのおもちゃ-12歳以上対象",
     "image_cdn": "https://cdn.shopify.com/s/files/1/0694/6580/0944/files/cf3164d764ca30d790b435ab3bda742f.jpg?v=1778925848",
     "variants": [("49734474694896", "1 * ボックス")]},
]

CATALOG_LIMIT = 150
# 既存の data/ を持っている環境でも、この版の一覧を一度だけ入れ直すためのマーカー。
# 旧版は画像埋め戻し用に "catalog_seed_v2" を既に使っているので、
# 同じキーにすると旧環境でセット追加がスキップされる。別名にする。
SEED_META = "catalog_seed_items_v2"
# 商品IDと画像URLの埋め戻しは、追加した版ごとにキーを進める。
# v3: 22商品すべての商品IDと、画像が分かった5商品（Z001/Z002/A032/Z072-13/A041）。
# v4: 画像を11商品に追加（Z079/A043/A036/A037/Z072-12/Z087/Z078/Z001-L/A042/A039/A040）。
# v5: Z072-5 の画像を追加、Z078 の商品名の誤記（わふわ→ふわふわ）を訂正。
# v6: 2026-12-11 の3商品（A028/A038/Z048-8）を追加、B002 の画像を補完。
#     既存データに自動追加（source=auto）で入っている商品は二重に作らず引き取る。
# v7: 2026-12-12 の2商品（Z089/Z060-2）を追加。
SEED_FILL_META = "catalog_seed_fill_v7"

# 商品名の訂正。ストア側の表記が誤っているものは、取り込むときに直す。
# products.json の値をそのまま入れると、再公開のたびに誤表記へ戻ってしまうため。
# 商品ID → (誤, 正)
NAME_FIXES = {
    "10083557638384": ("わふわ肉球ミルクパフ", "ふわふわ肉球ミルクパフ"),  # Z078
}


# ------------------------------------------------------------------ storage

def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(os.path.join(DATA_DIR, "race.sqlite"), timeout=8)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS products (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    return conn


def _meta_get(conn, key, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else default


def _meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO meta (k, v) VALUES (?, ?) "
        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, str(value)),
    )
    conn.commit()


def _rec_get(conn, pid):
    row = conn.execute("SELECT payload FROM products WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def _rec_put(conn, pid, rec):
    conn.execute(
        "INSERT INTO products (id, payload) VALUES (?, ?) "
        "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
        (pid, json.dumps(rec, ensure_ascii=False)),
    )
    conn.commit()


def _cached_products(conn, ttl=20.0):
    """products.json を短時間だけ使い回して返す（variant ID の照会用）。

    返り値は (products, source)。products は list か None。
    取得に失敗しても、前に取れていたものがあればそれを返す。
    ここでは throttle_until を立てない（12時の検出を止めてしまうため）。
    """
    now = time.time()
    raw = _meta_get(conn, "lookup_products")
    ts = float(_meta_get(conn, "lookup_ts") or 0)
    if raw and now - ts < ttl:
        try:
            return json.loads(raw), "cached"
        except Exception:
            pass
    try:
        status, body = _http_get_bytes(
            PRODUCTS_URL, HEADERS, timeout=5, tag="products.json(cached)"
        )
        if status == 200:
            try:
                data = json.loads(body.decode("utf-8-sig", "replace"))
            except ValueError:
                data = None
            if isinstance(data, dict):
                products = [
                    p for p in (data.get("products") or []) if isinstance(p, dict)
                ]
                _meta_set(conn, "lookup_products", json.dumps(products, ensure_ascii=False))
                _meta_set(conn, "lookup_ts", now)
                return products, "fresh"
        src = "http_%d" % status if status else "error"
    except Exception:
        src = "error"
    if raw:
        try:
            return json.loads(raw), "stale"
        except Exception:
            pass
    return None, src


# ------------------------------------------------------------------ parsing

def parse_pub(raw):
    """published_at（+08:00 で返る）を JST の datetime にする。"""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt.astimezone(JST)


def split_title(title):
    """商品名から型番（【Z094】など）とシリーズ名を取り出す。"""
    text = (title or "").strip()
    tokens = re.findall(r"【([^】]*)】", text)
    code = ""
    for t in tokens:
        t2 = t.strip()
        if re.match(r"^[A-Za-z]{1,3}[-−]?\d", t2):
            code = t2
            break
    name = text
    for t in tokens:
        if t.strip() == code or any(b in t for b in BOILER):
            name = name.replace("【" + t + "】", " ")
    name = re.sub(r"^\s*Mellojoy\s*[-–—]\s*", "", name, flags=re.I)
    name = re.sub(r"^\s*Mellojoy\s*", "", name, flags=re.I)
    name = re.sub(
        r"(?<=[^\x00-\x7F])\s*[-–—]\s*|\s*[-–—]\s*(?=[^\x00-\x7F])", " ", name
    )
    name = re.sub(r"\s+", " ", name).strip(" -–—・")
    if not name:
        name = text
    return code, name


def clean_variant_title(raw):
    t = (raw or "").strip()
    if not t or t.lower() == "default title":
        return "通常"
    t = re.sub(r"\s*\*\s*", "", t)
    t = re.sub(r"\s+", " ", t)
    return t or "通常"


def fmt_price(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    if abs(n - round(n)) < 0.005:
        return "¥{:,.0f}".format(n)
    return "¥{:,.2f}".format(n)


def _merge_variants(old, new):
    """見つけた時点の種類を失わずに、在庫と情報を更新する。"""
    merged = []
    seen = set()
    for v in new:
        prev = next((o for o in old if o.get("id") == v.get("id")), None)
        item = dict(v)
        if prev and not item.get("title"):
            item["title"] = prev.get("title")
        merged.append(item)
        seen.add(v.get("id"))
    for o in old:
        if o.get("id") not in seen:
            merged.append(o)  # 消えた種類も、最後に見えた状態で残す
    merged.sort(key=lambda v: (not v.get("available"),))
    return merged


# ------------------------------------------------------------------ catalog
#
# マイリストの土台になる「カタログ」。SEED（最初の13商品）と、
# products.json から自動で取り込んだ商品（source=auto）を1枚の表に持つ。
# 商品IDでも variant ID でも重複しないようにマージし、
# 名前・価格・handle・画像は最後に見た値で上書きする。


def _cat_all(conn):
    rows = conn.execute("SELECT key, payload FROM catalog").fetchall()
    out = []
    for key, payload in rows:
        try:
            rec = json.loads(payload)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        rec["key"] = key
        out.append(rec)
    return out


def _cat_put(conn, rec):
    conn.execute(
        "INSERT INTO catalog (key, payload) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
        (rec["key"], json.dumps(rec, ensure_ascii=False)),
    )


def _cat_prices(variants):
    out = []
    for v in variants:
        try:
            out.append(float(v.get("price")))
        except (TypeError, ValueError):
            continue
    return out


def _ensure_seed(conn, now):
    """SEED_CATALOG を一度だけ入れる。既にある商品は二重に入れない。"""
    added = 0
    if _meta_get(conn, SEED_META) != "1":
        recs = {r["key"]: r for r in _cat_all(conn)}
        have = set()
        for r in recs.values():
            for v in r.get("variants") or []:
                if v.get("id"):
                    have.add(str(v["id"]))
        for i, s in enumerate(SEED_CATALOG):
            key = "s:" + s["code"].lower()
            if key in recs:
                continue
            vids = [vid for vid, _t in s["variants"]]
            if any(vid in have for vid in vids):
                continue  # すでに自動で入っている商品
            rec = {
                "key": key,
                "shopify_id": str(s.get("id") or ""),
                "code": s["code"],
                "name": s["name"],
                "price": float(s["price"]),
                "price_label": fmt_price(s["price"]),
                "handle": s.get("handle") or "",
                "image_cdn": s.get("image_cdn") or "",
                "first_seen": now,
                "last_seen": now,
                "source": "seed",
                "in_store": False,
                "rank": i + 1,
                "variants": [
                    {"id": vid, "title": title, "price": str(s["price"]),
                     "price_label": fmt_price(s["price"]), "available": False}
                    for vid, title in s["variants"]
                ],
            }
            _cat_put(conn, rec)
            recs[key] = rec
            have.update(vids)
            added += 1
        _meta_set(conn, SEED_META, "1")
        conn.commit()
    _seed_fill(conn)
    return added


def _fix_name(rec):
    """NAME_FIXES に載っている商品の名前を正しい表記に直す（直したら True）。"""
    fix = NAME_FIXES.get(str(rec.get("shopify_id") or ""))
    if not fix:
        return False
    wrong, right = fix
    if (rec.get("name") or "").strip() == wrong:
        rec["name"] = right
        return True
    return False


def _seed_record(conn, s, rank, now):
    """SEED_CATALOG の1件を、カタログの記録にして入れる。"""
    key = "s:" + s["code"].lower()
    rec = {
        "key": key,
        "shopify_id": str(s.get("id") or ""),
        "code": s["code"],
        "name": s["name"],
        "price": float(s["price"]),
        "price_label": fmt_price(s["price"]),
        "handle": s.get("handle") or "",
        "image_cdn": s.get("image_cdn") or "",
        "first_seen": now,
        "last_seen": now,
        "source": "seed",
        "in_store": False,
        "rank": rank,
        "variants": [
            {"id": vid, "title": title, "price": str(s["price"]),
             "price_label": fmt_price(s["price"]), "available": False}
            for vid, title in s["variants"]
        ],
    }
    _cat_put(conn, rec)
    return rec


def _seed_fill(conn):
    """前の版の data/ が残っているときも、SEED に後から足した商品を
    一度だけ反映する（既にある値は上書きしない）。
    商品名の訂正（NAME_FIXES）だけは、誤った値があれば上書きする。

    v5: Z072-5 の画像を追加、Z078 の名前を訂正（既存DBの誤表記も上書き）。
    v6: A028/A038/Z048-8 を追加、B002 の画像を補完。
        A038/Z048-8 のように自動追加（source=auto）で先に入っている商品は、
        二重に作らず、その記録をシードとして引き取る。
    v7: Z089/Z060-2 を追加（2026-12-12 初登場分）。
    """
    if _meta_get(conn, SEED_FILL_META) == "1":
        return 0
    recs = {r["key"]: r for r in _cat_all(conn)}
    by_pid = {}
    by_var = {}
    for key, r in recs.items():
        pid = str(r.get("shopify_id") or "")
        if pid:
            by_pid.setdefault(pid, key)
        for v in r.get("variants") or []:
            vid = str(v.get("id") or "")
            if vid:
                by_var.setdefault(vid, key)
    changed = 0
    done = set()
    now = time.time()
    for i, s in enumerate(SEED_CATALOG):
        key = "s:" + s["code"].lower()
        rec = recs.get(key)
        if not rec:
            # 商品ID か variant ID が同じ記録があれば、それをシードとして引き取る。
            target = by_pid.get(str(s.get("id") or ""))
            if not target:
                for vid, _t in s["variants"]:
                    if vid in by_var:
                        target = by_var[vid]
                        break
            if target:
                rec = recs[target]
                rec["source"] = "seed"
                rec["rank"] = i + 1
                if s.get("id") and not rec.get("shopify_id"):
                    rec["shopify_id"] = str(s["id"])
                if s.get("image_cdn") and not rec.get("image_cdn"):
                    rec["image_cdn"] = s["image_cdn"]
                if not rec.get("code"):
                    rec["code"] = s["code"]
                if not rec.get("name"):
                    rec["name"] = s["name"]
                if s.get("handle") and not rec.get("handle"):
                    rec["handle"] = s["handle"]
                _cat_put(conn, rec)
                changed += 1
            else:
                rec = _seed_record(conn, s, i + 1, now)
                recs[key] = rec
                if rec["shopify_id"]:
                    by_pid[rec["shopify_id"]] = key
                for vid, _t in s["variants"]:
                    by_var[vid] = key
                changed += 1
            done.add(key)
            continue
        touched = False
        if s.get("id") and not rec.get("shopify_id"):
            rec["shopify_id"] = str(s["id"])
            touched = True
        if s.get("image_cdn") and not rec.get("image_cdn"):
            rec["image_cdn"] = s["image_cdn"]
            touched = True
        if s.get("handle") and not rec.get("handle"):
            rec["handle"] = s["handle"]
            touched = True
        if _fix_name(rec):
            touched = True
        if touched:
            _cat_put(conn, rec)
            changed += 1
        done.add(key)
    # シード以外のキーで入っている商品（再公開時に自動で入ったもの）も同じく訂正。
    for key, rec in recs.items():
        if key in done:
            continue
        if _fix_name(rec):
            _cat_put(conn, rec)
            changed += 1
    _meta_set(conn, SEED_FILL_META, "1")
    conn.commit()
    return changed


def _catalog_merge(conn, products, now):
    """products.json の全商品をカタログへ取り込む（新着判定とは別）。"""
    _ensure_seed(conn, now)
    recs = {r["key"]: r for r in _cat_all(conn)}
    by_var = {}
    by_pid = {}
    for key, rec in recs.items():
        pid = str(rec.get("shopify_id") or "")
        if pid:
            by_pid[pid] = key
        for v in rec.get("variants") or []:
            vid = str(v.get("id") or "")
            if vid:
                by_var[vid] = key

    touched = set()
    stats = {"added": 0, "updated": 0, "seed_matched": 0}

    for p in products:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "")
        if not pid:
            continue
        pvars = []
        for v in p.get("variants") or []:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "")
            if not vid:
                continue
            pvars.append(
                {
                    "id": vid,
                    "title": clean_variant_title(v.get("title")),
                    "price": v.get("price"),
                    "price_label": fmt_price(v.get("price")),
                    "available": bool(v.get("available")),
                }
            )

        target = by_pid.get(pid)
        if not target:
            for v in pvars:
                k = by_var.get(v["id"])
                if k:
                    target = k
                    break

        code, name = split_title(p.get("title"))
        images = [i for i in (p.get("images") or []) if isinstance(i, dict)]
        image = (images[0].get("src") or "") if images else ""
        handle = p.get("handle") or ""
        prices = _cat_prices(pvars)
        price = min(prices) if prices else None

        if target:
            rec = recs[target]
            if not rec.get("shopify_id"):
                rec["shopify_id"] = pid
            rec["code"] = code or rec.get("code") or ""
            rec["name"] = name or rec.get("name") or ""
            _fix_name(rec)
            rec["handle"] = handle or rec.get("handle") or ""
            if image:
                rec["image_cdn"] = image
            rec["variants"] = _merge_variants(rec.get("variants") or [], pvars)
            if price is not None:
                rec["price"] = price
                rec["price_label"] = fmt_price(price)
            rec["last_seen"] = now
            rec["in_store"] = True
            if rec.get("source") == "seed":
                stats["seed_matched"] += 1
            stats["updated"] += 1
        else:
            key = "p:" + pid
            rec = {
                "key": key,
                "shopify_id": pid,
                "code": code,
                "name": name or p.get("title") or "",
                "price": price,
                "price_label": fmt_price(price) if price is not None else "",
                "handle": handle,
                "image_cdn": image,
                "first_seen": now,
                "last_seen": now,
                "source": "auto",
                "in_store": True,
                "rank": 0,
                "variants": pvars,
            }
            recs[key] = rec
            by_pid[pid] = key
            stats["added"] += 1

        for v in rec.get("variants") or []:
            vid = str(v.get("id") or "")
            if vid:
                by_var[vid] = rec["key"]
        touched.add(rec["key"])

    # 今回の取得に載っていない商品は「いまは非公開」。記録は消さない。
    for key, rec in recs.items():
        if key in touched:
            continue
        if rec.get("in_store"):
            rec["in_store"] = False
            _cat_put(conn, rec)
    for key in touched:
        _cat_put(conn, recs[key])

    _meta_set(conn, "catalog_ts", now)
    _meta_set(conn, "catalog_last_merge", json.dumps(stats, ensure_ascii=False))
    conn.commit()
    return stats


def _cat_present(rec):
    pid = str(rec.get("shopify_id") or "")
    price = rec.get("price")
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    image_url = ""
    if pid and rec.get("image_cdn"):
        image_url = "api/image?k=" + quote(pid)
    return {
        "id": pid or rec.get("key"),
        "key": rec.get("key"),
        "code": rec.get("code") or "",
        "name": rec.get("name") or "",
        "price": price,
        "price_label": rec.get("price_label") or (fmt_price(price) if price is not None else ""),
        "handle": rec.get("handle") or "",
        "image_url": image_url,
        "first_seen": float(rec.get("first_seen") or 0),
        "last_seen": float(rec.get("last_seen") or 0),
        "source": rec.get("source") or "auto",
        "in_store": bool(rec.get("in_store")),
        "variants": [
            {
                "id": v.get("id"),
                "title": v.get("title") or "通常",
                "price": v.get("price"),
                "price_label": fmt_price(v.get("price")),
                "available": bool(v.get("available")),
            }
            for v in (rec.get("variants") or [])
            if v.get("id")
        ],
    }


def _catalog_view(conn, sel_ids=None, limit=CATALOG_LIMIT):
    """last_seen の新しい順に最大 limit 件。選択中の variant を含む商品は必ず含める。"""
    _ensure_seed(conn, time.time())
    recs = _cat_all(conn)

    def sort_key(r):
        try:
            last = float(r.get("last_seen") or 0)
        except (TypeError, ValueError):
            last = 0.0
        try:
            rank = int(r.get("rank") or 0)
        except (TypeError, ValueError):
            rank = 0
        return (-last, rank, str(r.get("code") or ""), str(r.get("name") or ""))

    recs.sort(key=sort_key)
    sel = set(str(s) for s in (sel_ids or []))
    picked = []
    hidden = 0
    for r in recs:
        keep = any(str(v.get("id")) in sel for v in (r.get("variants") or []))
        if keep or len(picked) < limit:
            picked.append(r)
        else:
            hidden += 1
    counts = {"total": len(recs), "auto": 0, "seed": 0}
    for r in recs:
        src = r.get("source") or "auto"
        if src in counts:
            counts[src] += 1
    return [_cat_present(r) for r in picked], counts, hidden


# ------------------------------------------------------------------ fetching

def fetch_and_store(conn):
    now = time.time()
    status, body = _http_get_bytes(PRODUCTS_URL, HEADERS, timeout=8, tag="products.json")

    if status in (429, 403, 503):
        _meta_set(conn, "throttle_until", now + THROTTLE_SECONDS)
        _meta_set(conn, "last_fetch", now)
        _meta_set(conn, "last_result", "throttled")
        return "throttled"
    if status != 200:
        _meta_set(conn, "last_fetch", now)
        _meta_set(conn, "last_result", "error")
        return "error"

    try:
        data = json.loads(body.decode("utf-8-sig", "replace"))
    except ValueError:
        _say("[fetch] products.json failed: JSONではない応答 ({} byte)".format(len(body)))
        _meta_set(conn, "last_fetch", now)
        _meta_set(conn, "last_result", "error")
        return "error"
    if not isinstance(data, dict):
        _meta_set(conn, "last_fetch", now)
        _meta_set(conn, "last_result", "error")
        return "error"

    products = data.get("products") or []
    baseline = _meta_get(conn, "baseline") == "1"
    today = datetime.now(JST).date().isoformat()

    for p in products:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "")
        if not pid:
            continue
        pub = parse_pub(p.get("published_at"))
        variants = []
        for v in p.get("variants") or []:
            if not isinstance(v, dict):
                continue
            variants.append(
                {
                    "id": str(v.get("id") or ""),
                    "title": clean_variant_title(v.get("title")),
                    "price": v.get("price"),
                    "available": bool(v.get("available")),
                }
            )
        images = [i for i in (p.get("images") or []) if isinstance(i, dict)]
        image = (images[0].get("src") or "") if images else ""
        code, name = split_title(p.get("title"))

        existing = _rec_get(conn, pid)
        if existing:
            existing["variants"] = _merge_variants(
                existing.get("variants") or [], variants
            )
            existing["title"] = p.get("title") or existing.get("title")
            existing["handle"] = p.get("handle") or existing.get("handle")
            existing["image"] = image or existing.get("image")
            existing["code"] = code or existing.get("code")
            existing["name"] = name or existing.get("name")
            existing["seen_last_ts"] = now
            _rec_put(conn, pid, existing)
            continue

        is_new = True
        if not baseline and (pub is None or pub.date().isoformat() != today):
            # 初回の取得では、前日までの商品を「新着」として並べない。
            is_new = False

        _rec_put(
            conn,
            pid,
            {
                "id": pid,
                "title": p.get("title") or "",
                "code": code,
                "name": name,
                "handle": p.get("handle") or "",
                "image": image,
                "published_at": p.get("published_at") or "",
                "published_ts": pub.timestamp() if pub else None,
                "variants": _merge_variants([], variants),
                "is_new": is_new,
                "detected_ts": now,
                "first_seen_ts": now,
                "seen_last_ts": now,
            },
        )

    if not baseline:
        _meta_set(conn, "baseline", "1")

    # いま products.json に載っている＝「出品中」の variant。
    # 非公開の商品は products.json に出てこない（＝カートURLが410になる）ので、
    # この一覧がそのまま「カートリンクが通る variant」になる。追加の取得はしない。
    live = []
    seen_live = set()
    for p in products:
        if not isinstance(p, dict):
            continue
        for v in p.get("variants") or []:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "")
            if vid and vid not in seen_live:
                seen_live.add(vid)
                live.append(vid)
    _meta_set(conn, "live_variants", json.dumps(live))
    _meta_set(conn, "live_ts", now)

    # 新着判定とは別に、公開中の全商品をマイリストのカタログへ取り込む。
    # 追加の外部リクエストは無し（この取得結果を使い回す）。
    try:
        _catalog_merge(conn, products, now)
    except Exception:
        pass

    _meta_set(conn, "last_fetch", now)
    _meta_set(conn, "last_ok", now)
    _meta_set(conn, "last_result", "ok")
    _meta_set(conn, "last_count", len(products))
    return "ok"


# ------------------------------------------------------------------ present

def present(rec):
    variants = rec.get("variants") or []
    ids = [v.get("id") for v in variants if v.get("id")]
    avail = [v for v in variants if v.get("available")]
    prices = []
    for v in variants:
        try:
            prices.append(float(v.get("price")))
        except (TypeError, ValueError):
            continue
    price = min(prices) if prices else None
    handle = rec.get("handle") or ""
    default_variant = (avail[0].get("id") if avail else (ids[0] if ids else ""))
    product_url = STORE + "/products/" + quote(handle)
    if default_variant:
        product_url += "?variant=" + default_variant
    det = rec.get("detected_ts") or rec.get("first_seen_ts") or 0
    try:
        det_j = datetime.fromtimestamp(float(det), JST)
    except Exception:
        det_j = None
    return {
        "id": rec.get("id"),
        "code": rec.get("code") or "",
        "name": rec.get("name") or rec.get("title") or "",
        "title": rec.get("title") or "",
        "handle": handle,
        "product_url": product_url,
        "image_url": "api/image?k=" + quote(str(rec.get("id") or "")),
        "price": price,
        "price_label": fmt_price(price) if price is not None else "",
        "variants": [
            {
                "id": v.get("id"),
                "title": v.get("title") or "通常",
                "price": v.get("price"),
                "price_label": fmt_price(v.get("price")),
                "available": bool(v.get("available")),
            }
            for v in variants
            if v.get("id")
        ],
        "available_count": len(avail),
        "total_count": len(variants),
        "detected_ts": det,
        "detected_at": det_j.strftime("%H:%M:%S") if det_j else "",
        "day": det_j.date().isoformat() if det_j else "",
    }


def _window(now_j):
    start = now_j.replace(
        hour=WINDOW_START[0], minute=WINDOW_START[1], second=WINDOW_START[2], microsecond=0
    )
    end = now_j.replace(
        hour=WINDOW_END[0], minute=WINDOW_END[1], second=WINDOW_END[2], microsecond=0
    )
    noon = now_j.replace(hour=12, minute=0, second=0, microsecond=0)
    next_start = noon if now_j < noon else noon + timedelta(days=1)
    return start, end, next_start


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

APP_VERSION = "1.2.0"          # このフォルダのファイルの版
APP_REPO_DIR = "mellojoy-race-pc"              # リポジトリ内のこのアプリのフォルダ
APP_MANIFEST_KEY = "mellojoy_pc"          # version.json の中の名前
UPDATE_DEFAULT_PORT = 8765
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


# ------------------------------------------------------------------ routes

@app.get("/")
@app.get("/index.html")
def index():
    resp = send_from_directory(BASE_DIR, INDEX_FILE)
    # 更新した index.html がすぐ反映されるよう、HTML 自体はキャッシュしない。
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/health")
def health():
    """起動確認用（二重起動の検知にも使う）。"""
    return jsonify(ok=True, app=APP_ID, port=_RUN_PORT)


@app.get("/api/load")
def load():
    """開いた瞬間に渡る固定の設定。時刻など毎回変わるものは入れない。"""
    return jsonify(
        ok=True,
        store=STORE,
        account_url=ACCOUNT_URL,
        window_start="{:02d}:{:02d}:{:02d}".format(*WINDOW_START),
        window_end="{:02d}:{:02d}:{:02d}".format(*WINDOW_END),
        poll_seconds=5,
        checklist=[
            {"key": "shoppay", "label": "Shop（Shop Pay）でログイン",
             "hint": "住所とカードが出てきて支払いは1タップ。PayPalは停止中なのでカード必須",
             "url": ACCOUNT_URL},
            {"key": "address", "label": "住所を入れておく",
             "hint": "Shop Pay に入れておけば入力いらず", "url": ACCOUNT_URL},
            {"key": "payment", "label": "支払い方法（カード）",
             "hint": "Shop Pay にカードを1枚登録", "url": ACCOUNT_URL},
        ],
    )


@app.get("/api/lookup")
def lookup():
    """variant ID から、いま公開中の商品名・価格・種類を引く。"""
    raw = (request.args.get("v") or "").strip()
    if not re.fullmatch(r"[0-9]{6,25}", raw or ""):
        return jsonify(ok=False, error="bad_variant"), 400

    conn = _db()
    try:
        products, source = _cached_products(conn)
    finally:
        conn.close()

    if products is None:
        return jsonify(ok=False, error="upstream", source=source), 502

    for p in products:
        for v in p.get("variants") or []:
            if not isinstance(v, dict):
                continue
            if str(v.get("id") or "") != raw:
                continue
            code, name = split_title(p.get("title"))
            handle = p.get("handle") or ""
            images = [i for i in (p.get("images") or []) if isinstance(i, dict)]
            has_img = bool((images[0].get("src") if images else ""))
            pid = str(p.get("id") or "")
            return jsonify(
                ok=True,
                source=source,
                variant={
                    "id": raw,
                    "title": clean_variant_title(v.get("title")),
                    "price": v.get("price"),
                    "price_label": fmt_price(v.get("price")),
                    "available": bool(v.get("available")),
                },
                product={
                    "id": pid,
                    "title": p.get("title") or "",
                    "code": code,
                    "name": name,
                    "handle": handle,
                    "image_url": ("api/image?k=" + quote(pid)) if (pid and has_img) else "",
                    "product_url": STORE + "/products/" + quote(handle),
                },
            )

    return jsonify(ok=False, error="not_found", source=source), 404


@app.get("/api/state")
def state():
    force = request.args.get("force") in ("1", "true")
    now_j = datetime.now(JST)
    now = now_j.timestamp()
    start, end, next_start = _window(now_j)
    in_window = start <= now_j < end

    conn = _db()
    try:
        last = float(_meta_get(conn, "last_fetch") or 0)
        throttle_until = float(_meta_get(conn, "throttle_until") or 0)
        polled = False
        upstream = "idle"
        if now < throttle_until:
            upstream = "throttled"
        else:
            gap = GAP_IN_WINDOW if in_window else GAP_OUT_WINDOW
            if force:
                gap = GAP_FORCED
            if now - last >= gap:
                upstream = fetch_and_store(conn)
                polled = True

        rows = conn.execute("SELECT payload FROM products").fetchall()
        cutoff = now - 48 * 3600
        all_items = []
        known = 0
        for (payload,) in rows:
            try:
                rec = json.loads(payload)
            except Exception:
                continue
            known += 1
            if not rec.get("is_new"):
                continue
            if float(rec.get("detected_ts") or 0) < cutoff:
                continue
            all_items.append(present(rec))

        # 今日検出した分を優先。今日がまだ無いときは直近の日（昨日など）を残すが、
        # 12:00前後の準備・争奪の時間帯（11:00〜12:30）には前日の商品を並べない。
        today = now_j.date().isoformat()
        items = [i for i in all_items if i["day"] == today]
        near_drop = (11 * 60) <= (now_j.hour * 60 + now_j.minute) < (12 * 60 + 30)
        if not items and all_items and not near_drop:
            latest = max(i["day"] for i in all_items)
            items = [i for i in all_items if i["day"] == latest]
        items.sort(key=lambda x: (x["detected_ts"], x["code"] or x["name"]))

        # 直近に取得できた「出品中」の variant 一覧（取れていなければ空・live_ts=0）。
        live_list = []
        live_raw = _meta_get(conn, "live_variants")
        if live_raw:
            try:
                got = json.loads(live_raw)
                if isinstance(got, list):
                    live_list = [str(x) for x in got if x]
            except Exception:
                live_list = []
        live_ts = float(_meta_get(conn, "live_ts") or 0)

        # マイリストのカタログ（最大150件）。ページの選択中 variant は必ず含める。
        sel_raw = request.args.get("sel") or ""
        sel_ids = [
            s.strip() for s in sel_raw.split(",")
            if re.fullmatch(r"[0-9]{6,25}", s.strip() or "")
        ]
        try:
            catalog, cat_counts, cat_hidden = _catalog_view(conn, sel_ids)
        except Exception:
            catalog, cat_counts, cat_hidden = [], {"total": 0, "auto": 0, "seed": 0}, 0

        return jsonify(
            ok=True,
            now=now_j.isoformat(),
            now_ts=now,
            live_variants=live_list,
            live_count=len(live_list),
            live_ts=live_ts,
            live_age_s=(max(0.0, round(now - live_ts, 1)) if live_ts else None),
            catalog=catalog,
            catalog_total=cat_counts.get("total", 0),
            catalog_auto=cat_counts.get("auto", 0),
            catalog_seed=cat_counts.get("seed", 0),
            catalog_shown=len(catalog),
            catalog_hidden=cat_hidden,
            catalog_limit=CATALOG_LIMIT,
            catalog_ts=float(_meta_get(conn, "catalog_ts") or 0),
            today=now_j.date().isoformat(),
            in_window=in_window,
            window_start_ts=start.timestamp(),
            window_end_ts=end.timestamp(),
            next_start_ts=next_start.timestamp(),
            polled=polled,
            upstream=upstream,
            last_fetch_ts=float(_meta_get(conn, "last_fetch") or 0),
            throttle_until_ts=float(_meta_get(conn, "throttle_until") or 0),
            last_result=_meta_get(conn, "last_result") or "",
            count=len(items),
            known=known,
            items=items,
        )
    finally:
        conn.close()


@app.get("/api/image")
def image():
    key = request.args.get("k", "")
    if not re.fullmatch(r"[0-9]{1,25}", key or ""):
        return Response(status=404)

    img_dir = os.path.join(DATA_DIR, "img")
    os.makedirs(img_dir, exist_ok=True)
    bin_path = os.path.join(img_dir, key + ".img")
    meta_path = os.path.join(img_dir, key + ".json")

    if os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            meta = {}
        # さっき取れなかった画像は、すぐには取りに行かない（13枚×待ちで画面が止まる）。
        if float(meta.get("fail_ts") or 0) and time.time() - float(meta["fail_ts"]) < IMG_FAIL_TTL:
            return Response(status=404)
        if os.path.exists(bin_path) and time.time() - float(meta.get("_ts") or 0) < IMG_TTL:
            try:
                with open(bin_path, "rb") as f:
                    data = f.read()
                return Response(
                    data,
                    mimetype=meta.get("type") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
            except Exception:
                pass

    conn = _db()
    try:
        rec = _rec_get(conn, key)
    finally:
        conn.close()
    src = (rec or {}).get("image") or ""
    if not src:
        # カタログ（シードの13商品も含む）に持っている画像URLを使う。
        conn = _db()
        try:
            for cat in _cat_all(conn):
                if str(cat.get("shopify_id") or "") != key:
                    continue
                src = cat.get("image_cdn") or ""
                if src:
                    break
        finally:
            conn.close()
    if not src:
        # products テーブルにまだ載っていない商品（variant ID を貼って追加した直後など）は、
        # すでに取得してあった products.json から画像URLを拾う（新たな通信はしない）。
        conn = _db()
        try:
            raw_cached = _meta_get(conn, "lookup_products")
        finally:
            conn.close()
        try:
            cached = json.loads(raw_cached) if raw_cached else []
        except Exception:
            cached = []
        for p in cached if isinstance(cached, list) else []:
            if not isinstance(p, dict) or str(p.get("id") or "") != key:
                continue
            imgs = [i for i in (p.get("images") or []) if isinstance(i, dict)]
            src = (imgs[0].get("src") or "") if imgs else ""
            break
    if src.startswith("//"):
        src = "https:" + src
    if not src.startswith("https://"):
        return Response(status=404)
    if "cdn.shopify.com" not in src and "mellojoyjapan.com" not in src:
        return Response(status=404)
    if "width=" in src:
        src = re.sub(r"width=\d+", "width=280", src)
    else:
        src += ("&" if "?" in src else "?") + "width=280"

    status, body = _http_get_bytes(
        src, {"User-Agent": UA, "Referer": STORE + "/"}, timeout=6, tag="image " + key
    )
    ctype = _guess_image_type(body)
    if status != 200 or not ctype or len(body) > 500000:
        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"fail_ts": time.time()}, f)
        except Exception:
            pass
        return Response(status=404)
    try:
        with open(bin_path, "wb") as f:
            f.write(body)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"_ts": time.time(), "type": ctype}, f)
    except Exception:
        pass
    return Response(
        body, mimetype=ctype, headers={"Cache-Control": "public, max-age=86400"}
    )


# ------------------------------------------------------------------ local launch
#
# ポートは毎回同じ番号で開けることが大事（選択内容はブラウザの localStorage に
# オリジン＝スキーム+ホスト+ポート単位で保存されるため）。
# まず 8765 を試し、使用中なら 8766, 8767 … とずらす。
# 8765 が「このアプリ自身」だったときは、二重起動とみなして終了する
# （同じポートの画面を開くだけ）。


def _is_ours(port, timeout=0.8):
    """そのポートで、このアプリがすでに動いているか。"""
    try:
        r = requests.get(
            "http://127.0.0.1:{}/api/health".format(port), timeout=timeout
        )
        if r.status_code != 200:
            return False
        data = r.json()
        return isinstance(data, dict) and data.get("app") == APP_ID
    except Exception:
        return False


def _listening(port, timeout=0.5):
    """そのポートで誰かが接続を受け付けているか（＝ほかのアプリが使っている）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        sock.close()


def _port_free(port):
    """このアプリが使えるポートか。

    さっきまで使っていた接続は TIME_WAIT で数十秒残ることがあり、
    そのままだと bind できずに毎回 8766 などへずれてしまう。
    起動する側（werkzeug）も SO_REUSEADDR で bind するので、
    判定も同じ条件で行う。待ち受けているアプリがあるときは使わない。
    """
    if _listening(port):
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _pick_port(preferred=DEFAULT_PORT, tries=PORT_TRIES):
    """(port, running) を返す。running は既に同じアプリが動いているポート。

    空きポートが見つからなければ (None, None)。
    """
    for port in range(preferred, preferred + tries):
        if _is_ours(port):
            return port, port
        if _port_free(port):
            return port, None
    return None, None


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main():
    global _RUN_PORT

    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

    try:
        preferred = int(os.environ.get("PORT") or DEFAULT_PORT)
    except ValueError:
        preferred = DEFAULT_PORT

    hint = _upd_wait_before_bind()
    if hint:
        preferred = hint
    port, running = _pick_port(preferred)

    if running is not None:
        url = "http://127.0.0.1:{}/".format(running)
        print("")
        print("すでに起動しています（{}）。".format(url))
        print("開いている画面をそのまま使ってください。ブラウザを開きます…")
        _open_browser(url)
        print("")
        return

    if port is None:
        print("")
        print("空いているポートが見つかりませんでした（{}〜{} を試しました）。".format(
            preferred, preferred + PORT_TRIES - 1
        ))
        print("ほかのアプリを閉じてから、もう一度 start を実行してください。")
        print("")
        return

    _RUN_PORT = port
    url = "http://127.0.0.1:{}/".format(port)

    print("")
    print("メロジョイ 12時速購入（PC版）を起動しています…")
    print("")
    print("  ブラウザで開くURL: {}".format(url))
    if port != DEFAULT_PORT:
        print("")
        print("  ※ {}番はほかのアプリが使っていたため、{}番で起動しました。".format(
            DEFAULT_PORT, port
        ))
        print("    選択内容（マイリストのチェック）はポート番号ごとに保存されるので、")
        print("    これまでと違う番号のときは、チェックを入れ直してください。")
    print("")
    print("ブラウザが自動で開かないときは、上のURLをブラウザに貼り付けてください。")
    print("終了するときは、この画面を閉じるか Ctrl+C を押してください。")
    print("-" * 50)

    # サーバーが受け付けてからブラウザを開く（1秒後）。
    threading.Timer(1.0, _open_browser, args=(url,)).start()

    try:
        app.run(
            host="127.0.0.1", port=port, debug=False, use_reloader=False, threaded=True
        )
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print("")
        print("サーバーを起動できませんでした: {}".format(exc))
        print("別のポート番号で試すには、環境変数 PORT を指定して実行してください。")
        sys.exit(1)

    print("")
    print("アプリを終了しました。")


if __name__ == "__main__":
    main()
