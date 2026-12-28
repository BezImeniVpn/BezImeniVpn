#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MY VPN — Telegram-бот подписки в стиле KROT VPN (для Happ).

Один процесс = Telegram-бот (long polling) + HTTP-сервер подписки.
Зависимости: только стандартная библиотека Python (+ необязательно segno для QR).

Переменные окружения (см. .env.example):
  BOT_TOKEN          токен бота от @BotFather
  ADMIN_USERNAME     юзернейм админа без @ (по умолчанию BezImeniVpn_Admin — админка только у него)
  SERVICE_NAME       название подписки в Happ, например "KROT VPN"
  SUPPORT_USERNAME   юзернейм поддержки без @ (для кнопки и заголовка support-url)
  PUBLIC_BASE_URL    публичный URL сервиса, например https://myvpn.onrender.com
                     (на Render подхватится сам из RENDER_EXTERNAL_URL)
  PORT               порт HTTP-сервера (Render выставляет сам)
  DISABLE_TELEGRAM=1 не запускать бота (только сервер подписки, для тестов/превью)
"""
import base64
import hashlib
import html
import io
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import concurrent.futures
import time
import urllib.parse as up
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import segno  # optional, for QR pictures
except Exception:
    segno = None

# ----------------------------- config -----------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
try:
    ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
except ValueError:
    ADMIN_ID = 0
# Админ — ТОЛЬКО этот аккаунт (без @, регистр не важен)
ADMIN_USERNAME = (os.environ.get("ADMIN_USERNAME", "BezImeniVpn_Admin") or "BezImeniVpn_Admin").strip().lstrip("@").lower()
SERVICE_NAME = os.environ.get("SERVICE_NAME", "MY VPN").strip() or "MY VPN"
SUPPORT_USERNAME = (os.environ.get("SUPPORT_USERNAME") or "BezImeniVpn_Admin").strip().lstrip("@")
BOT_USERNAME = (os.environ.get("BOT_USERNAME") or "BezImeniVpn_Bot").strip().lstrip("@")
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8000") or 8000)
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db"))
DISABLE_TELEGRAM = os.environ.get("DISABLE_TELEGRAM", "") == "1"
TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "5") or 5)
TRAFFIC_LIMIT_BYTES = 15 * 1024 * 1024 * 1024  # 15 GB как у KROT

_SUB = "https://cdn.jsdelivr.net/gh/indelingDanil/MyAppVPN-subs@output/"
SOURCE_URLS = {
    "main": _SUB + "vless.txt",
    "reality": _SUB + "reality.txt",
    "mobile": _SUB + "mobile.txt",
    "DE": _SUB + "by-country/DE.txt",
    "NL": _SUB + "by-country/NL.txt",
    "FI": _SUB + "by-country/FI.txt",
    "PL": _SUB + "by-country/PL.txt",
    "FR": _SUB + "by-country/FR.txt",
    "GB": _SUB + "by-country/GB.txt",
    "SE": _SUB + "by-country/SE.txt",
    "EE": _SUB + "by-country/EE.txt",
    "LV": _SUB + "by-country/LV.txt",
    "LT": _SUB + "by-country/LT.txt",
    "US": _SUB + "by-country/US.txt",
    # Списки, которые тестируются ВНУТРИ России каждые 2-4 часа (igareck):
    "igblack": "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/BLACK_VLESS_RUS.txt",
    "igblackmob": "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/BLACK_VLESS_RUS_mobile.txt",
    "igwhite": "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Vless-Reality-White-Lists-Rus-Mobile.txt",
    "igwhitecidr": "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/WHITE-CIDR-RU-all.txt",
    # RU-SNI фронты и bypass-подборки:
    "kort": "https://raw.githubusercontent.com/kort0881/vpn-vless-configs-russia/main/data/githubmirror/ru-sni/vless.txt",
    "bypass": "https://raw.githubusercontent.com/whoahaow/rjsxrd/main/githubmirror/bypass/bypass-all.txt",
    "au1rxx": "https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/v2ray-base64.txt",
}
KASNYSYS_URL = "https://kasnysys.github.io/vps.github.io/vless.json"

GROUPS = [
    ("⚡ BZI Автоподбор", "auto"),
    ("🛡 BZI Антиглушилка", "glue"),
    ("▶️ BZI YouTube без рекламы", "youtube"),
    ("🔒 BZI Германия Про", "de"),
    ("🇳🇱 BZI Нидерланды", "nl"),
    ("🇫🇮 BZI Финляндия", "fi"),
    ("🇵🇱 BZI Польша", "pl"),
    ("🇫🇷 BZI Франция", "fr"),
    ("🇬🇧 BZI Великобритания", "gb"),
    ("🇸🇪 BZI Швеция", "se"),
    ("🇺🇸 BZI США", "us"),
]
COUNTRY_SPECS = [("NL", "nl", 36), ("FI", "fi", 36), ("PL", "pl", 36), ("FR", "fr", 36),
                 ("GB", "gb", 36), ("SE", "se", 36), ("US", "us", 36)]

# Картинки GUI в Telegram (встроены в код одной строкой base64, чтобы на Render
# всё работало одним файлом app.py без отдельных файлов картинок)
_GUI_AVATAR_B64 = (
    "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"
    "AXD1LwXFe9oK9laR7NCMOXxWO4q9KSSrBXqxRuRS454KhVEqkqxFiEqd5VKkqSQRhCaAWUIwhSACaSagAhCEAuKAhHJSACEIUADy"
    "SJwFUkQOqECanhCOikgSMISyhI+CSEIAQhCEghCEAIQhACAhAQFY5I6pBPPFSjkecHCYVJHHKakhlQV1h4hWgVUCoOTNhdgjittQ"
    "y7j2nK0cb1nUs2CFKKLI5R6U09cm6h0FbKvf3p6Npt83f7HGM/ySB71yV6qjTu3GDflf81v6z4LH2IXVtRcq3Tk0m7HdId6LPITR"
    "5I+Iz8Ai7QyUtTOJsmbfIeTzGDjHuV03urx7HhRq23SRjmhgrLNcqWZvbVjou3p35xuyM4kDzZvjzwuEvdI6/S1EsYYyobD27AOH"
    "aOjZ7QHiWgldYLi+lnZNGcPjcHN7shYFbZRUyVTLe07zGispcHiYsElnmBvD8wrx7MpPJ6MXsSl7HCV/ZSU1LXMHtVWXPPc4cHfb"
    "x9663SmuK3TFA75Nq5o6k7u45o9nBB3mkHrnGCudlouzbVWxwx2eKqnz1aRkj4f0Vl1FifQ2O23MTxSR1pcdxhy6Pcdg73dlZNQ6"
    "7UoyNEtrWGVVuoay/wBFXSVcz5ZS9sznOOS7JwT8d1V6dc6ptdbFuuIiaHk44D/fj8FqbUwQV0lNMMNk3oHZ6Z4Z9xwfcr9vuBt1"
    "xp2vp44jD+BlDQQZBk5Ls9eJHuColWknGK+ZEoJJxidVZLobhpavsrjmekkFbTA88t4PA82kn3LvaO8P1Js1e2PdM1tljjnyMvEI"
    "Jcw+4l49yh2pqpLDfTI0udIx5d2jnZ7UE5z72n7V2OzvVUVt1OW1b2/J9xHq1TnkWO+a8+RwT71kv0zw5RXzK7K21ldyddnl3h1J"
    "pt9krnsM8IMTSTnh0PiP1FR1WaQm0tqqCIu7EtqGzU57sPHsn38v9qv2uV+g9b/JNTvdnI4PgmDuD4ePDHeOX5pUv6isEerrWx0e"
    "58oU4EkUg/hG9CF59FkqbHt6P+6/6M0U5cLqv7ogbblBE3U2/G870U0wY1p4hokJGD054/NXFad1A+hnEbnGNhfvtI/gn9ceHh3e"
    "Sm/UWzmLU9NWXRjy2ua8vqqV5DSx55uYT0J445ccKDb3pye31D9zLg0kl2Mcj8c+C30212R2Mu3xs9Mu56C0jfbZq6zPtN5hEjGA"
    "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"
    "GEtTLL+H9TOs2MovF4qLjVz1dVO+eomcXySPOS5x6laSacknJRLNvErFe7JXr11qKwjZCCQSPzlWXOycIL1QStKWC9IM4SJQTwVB"
    "4LtI6wMlInPJJC6SJDHcl4Jo6qSQCCmhQASRxQgDqhHFCkAmhCgC5JoQgEhCFIBHVCFABCEcUA0imkgDCEcU1JAuipJyqiqUA+iS"
    "EIB4SQhACOSeEIBIQhCQQhMIQCSaOqASEBNAAVSp6I4oB4QllMIQHmqs8VShpQFRTCpynlSCoOVxrvFWkwiIMqOTd5LPoauSnlZL"
    "HI+ORjg5jmnDmkciCORWqY/CvRyFWRkVTjkmm0X217TaZtvvb4KPUmA2KseQyG4nkGyH6EvQP5O6rjdQ6SrLLUyxVEEkbonbj2vb"
    "hzD3OHTz5HouVgqN3qpN05tEpLxRxWXV7nvYxnZU12a3flpm9GSj+Fi/nN6ZXqafVpR8u3mP91/18vy9jzrqGnuh1I6mp8E8MFW4"
    "ZJaWZksUj4pGHLXtOC0+BXeap0PU2mVr4wyWCZvaQyQu34p2fWjd9IeHMLjKinLCRhXX6falKPKZxTep8PqZXbUV2jEczYaSpJ4u"
    "PswSnvcB+9u/Gb7PeBzWhudgmp5nwvie14G8Y3j2sd4xwc38ZvArKIIKzKe5SMphS1DG1NK05bG8nMZ72O5sPlwPUFebZTGXU1wm"
    "48o499NLTnMRJA+ieiXbMm4SDdf8D/tXTzU0dS4vh3px1aQBKPcOD/McfBa2qtsNQzeYQ4D3EFefZQ49DbC9P4jUuaWnvQQSFcko"
    "6im447Ro7+aojkY44J3T9U8Fn+TLuvKKMcVsKOz1dbF2zWCKnBwZ5nbkY955+QyVkR11ot8DHQ0vrVWRxdUHfa0/isHD3uJ8k6eK"
    "96nmDgH7g4do88GDuHQeQCjHsT2Eai2WkHANbUD5r3twweTOZ83fBZFLbLxqZ/byudBTu4GWQ8x3D9g4LrLJsygpKUXW5ywQUgPG"
    "trnbkGe5o+dI7waD7lvarVtBY4hHp6nd2+MfKddCO1//AAQHhGO5z8nuCshpnLllM7YwLNk0PadKU0VZepn0bZRmKJrA+tq/8HH9"
    "Fv47sDzWJqPXL6ukNtoaaKjt2ciiidvNeRydO/nM7w+YO4rmq641FbNNLLLLJJMcyyyvL5JT3vceJ8uQ7litYSeStliKwjLO1yKn"
    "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"
)
_GUI_MASCOT_B64 = (
    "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"
    "hAwTuSEIAc3YqaH42+aEJAf/2Q=="
)

# ----------------------------- db -----------------------------
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db()
    con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            token TEXT UNIQUE NOT NULL,
            created_at INTEGER NOT NULL,
            trial_end INTEGER NOT NULL,
            extend_until INTEGER DEFAULT 0,
            banned INTEGER DEFAULT 0,
            traffic_limit_mb INTEGER DEFAULT 15360,
            used_mb REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS manual_servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link TEXT UNIQUE NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS state (
            tg_id INTEGER PRIMARY KEY,
            mode TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kv (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS promos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            days INTEGER DEFAULT 0,
            add_gb_mb INTEGER DEFAULT 0,
            unlimited_gb INTEGER DEFAULT 0,
            max_uses INTEGER DEFAULT 1,
            used_count INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1,
            created_at INTEGER NOT NULL,
            created_by INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS promo_uses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            promo_id INTEGER NOT NULL,
            tg_id INTEGER NOT NULL,
            used_at INTEGER NOT NULL,
            UNIQUE(promo_id, tg_id)
        );
    """)
    # миграция для уже созданной базы: колонки трафика
    cols = [r["name"] for r in con.execute("PRAGMA table_info(users)").fetchall()]
    if "traffic_limit_mb" not in cols:
        con.execute("ALTER TABLE users ADD COLUMN traffic_limit_mb INTEGER DEFAULT 15360")
    if "used_mb" not in cols:
        con.execute("ALTER TABLE users ADD COLUMN used_mb REAL DEFAULT 0")
    con.commit(); con.close()

def kv_get(key, default=None):
    con = db(); cur = con.execute("SELECT value FROM kv WHERE key=?", (key,))
    r = cur.fetchone(); con.close()
    return r["value"] if r else default

def kv_set(key, value):
    con = db()
    con.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    con.commit(); con.close()

def _tg_username(tg_id, username=""):
    uname = (username or "").strip().lstrip("@").lower()
    if uname:
        return uname
    try:
        con = db()
        row = con.execute("SELECT username FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
        con.close()
        if row and row["username"]:
            return str(row["username"]).strip().lstrip("@").lower()
    except Exception:
        pass
    return ""

def is_admin(tg_id, username=""):
    # Админка — только у @BezImeniVpn_Admin (ADMIN_USERNAME).
    # Первый /start админа больше НЕ назначает.
    if ADMIN_USERNAME:
        return _tg_username(tg_id, username) == ADMIN_USERNAME
    if ADMIN_ID:
        return int(tg_id) == ADMIN_ID
    return False

def maybe_claim_admin(tg_id, username=""):
    # Совместимость со старым кодом: админ теперь назначается только по юзернейму.
    return

def get_or_create_user(tg_id, username=""):
    tg_id = int(tg_id)
    con = db()
    row = con.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    if row:
        if username and username != (row["username"] or ""):
            con.execute("UPDATE users SET username=? WHERE tg_id=?", (username, tg_id)); con.commit()
            row = con.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        con.close(); return dict(row)
    now = int(time.time())
    token = secrets.token_urlsafe(24)
    con.execute("INSERT INTO users(tg_id,username,token,created_at,trial_end) VALUES(?,?,?,?,?)",
                (tg_id, username or "", token, now, now + TRIAL_DAYS * 86400))
    con.commit()
    row = con.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    con.close(); return dict(row)

def user_expire(u):
    return max(int(u.get("trial_end") or 0), int(u.get("extend_until") or 0))

def user_active(u):
    return bool(u) and not u.get("banned") and user_expire(u) > int(time.time())

def fmt_date(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    except Exception:
        return "—"

def public_base(req_base=""):
    return (PUBLIC_BASE_URL or req_base or "").rstrip("/")

def sub_url_for(user, req_base=""):
    base = public_base(req_base)
    if not base:
        return "https://ТВОЙ-СЕРВЕР/sub/" + user["token"]
    return base + "/sub/" + user["token"]

# ----------------------------- vless parse / Happ outbound -----------------------------
def parse_vless(link):
    link = (link or "").strip()
    if not link.lower().startswith("vless://"):
        return None
    try:
        u = up.urlparse(link)
        uuid = up.unquote(u.username or "").strip()
        host = (u.hostname or "").strip().lower()
        port = u.port or 443
        q = {k: v[0] for k, v in up.parse_qs(u.query).items()}
        name = up.unquote(u.fragment or "")
    except Exception:
        return None
    if not uuid or not host:
        return None
    return {
        "raw": link, "uuid": uuid, "host": host, "port": int(port),
        "security": (q.get("security") or "none").lower(),
        "transport": (q.get("type") or "tcp").lower() if (q.get("type") or "tcp").lower() != "raw" else "tcp",
        "flow": q.get("flow") or "",
        "encryption": q.get("encryption") or "none",
        "sni": q.get("sni") or q.get("serverName") or "",
        "fp": q.get("fp") or "chrome",
        "pbk": q.get("pbk") or q.get("publicKey") or "",
        "sid": q.get("sid") or q.get("shortId") or "",
        "path": up.unquote(q.get("path") or ""),
        "host_header": q.get("host") or "",
        "service_name": q.get("serviceName") or "",
        "mode": q.get("mode") or "",
        "insecure": (q.get("allowInsecure") or q.get("insecure") or "") == "1",
        "alpn": q.get("alpn") or "",
        "orig_name": name,
    }

def valid(c):
    if not c or c["security"] not in ("reality", "tls"):
        return False
    if c["transport"] not in ("tcp", "ws", "xhttp", "grpc"):
        return False
    if c["security"] == "reality" and not c["pbk"]:
        return False
    if c["insecure"]:  # TLS без проверки сертификата — дроп (MITM)
        return False
    if c["encryption"] not in ("none", ""):
        return False
    if c["flow"] not in ("", "xtls-rprx-vision", "xtls-rprx-vision-udp443"):
        return False
    return True

def to_happ_outbound(c, tag):
    ss = {"network": c["transport"], "security": c["security"]}
    if c["security"] == "reality":
        rs = {"fingerprint": c["fp"] or "chrome", "publicKey": c["pbk"], "serverName": c["sni"], "show": False}
        if c["sid"]:
            rs["shortId"] = c["sid"]
        ss["realitySettings"] = rs
    elif c["security"] == "tls":
        ts = {"serverName": c["sni"] or c["host_header"] or c["host"], "fingerprint": c["fp"] or "chrome", "allowInsecure": False}
        if c.get("alpn"):
            ts["alpn"] = [a.strip() for a in c["alpn"].split(",") if a.strip()]
        ss["tlsSettings"] = ts
    t = c["transport"]
    if t == "tcp":
        ss["tcpSettings"] = {"header": {"type": "none"}}
    elif t == "ws":
        wss = {"path": c.get("path") or "/"}
        h = c.get("host_header") or c.get("sni")
        if h:
            wss["headers"] = {"Host": h}
        ss["wsSettings"] = wss
    elif t == "xhttp":
        xs = {"path": c.get("path") or "/"}
        if c.get("host_header"):
            xs["host"] = c["host_header"]
        if c.get("mode"):
            xs["mode"] = c["mode"]
        ss["xhttpSettings"] = xs
    elif t == "grpc":
        sn = c.get("service_name") or (c.get("path") or "").lstrip("/") or "gun"
        ss["grpcSettings"] = {"serviceName": sn, "multiMode": False}
    return {"tag": tag, "protocol": "vless",
            "settings": {"address": c["host"], "port": c["port"], "id": c["uuid"],
                         "encryption": "none", "flow": c.get("flow") or "", "level": 8, "security": "auto"},
            "streamSettings": ss}

def country_of(c):
    name = c.get("orig_name") or ""
    letters = [ch for ch in name if 127462 <= ord(ch) <= 127487]
    if len(letters) >= 2:
        return "".join(chr(ord(ch) - 127462 + 65) for ch in letters[:2])
    m = re.search(r"\b([A-Z]{2})\b", name.upper())
    if m and m.group(1) in ("DE", "NL", "FI", "FR", "GB", "US", "PL", "SE", "LV", "LT", "EE", "RU", "JP", "SG", "HK", "CA", "TR", "ES", "IT"):
        return m.group(1)
    return "XX"

def dedup_key(c):
    return (c["uuid"].lower(), c["host"], c["port"], c["security"], (c.get("sni") or "").lower(),
            c.get("pbk") or "", c["transport"], c.get("path") or "", c.get("host_header") or "",
            c.get("sid") or "", c.get("service_name") or "")

def pref(c):
    return (0 if c["security"] == "reality" else 1,
            {"tcp": 0, "xhttp": 1, "ws": 2, "grpc": 3}.get(c["transport"], 9),
            0 if c["port"] == 443 else 1)

def fetch_text(url, timeout=25, cap=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (vpn-sub-bot)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(cap).decode("utf-8", errors="ignore")

def parse_links(text):
    out, seen = [], set()
    def collect(src):
        for m in re.finditer(r"vless://[^\s\"'<>`]+", src or ""):
            link = m.group(0).rstrip(",;)\]}")
            c = parse_vless(link)
            if valid(c):
                k = dedup_key(c)
                if k not in seen:
                    seen.add(k); out.append(c)
    collect(text)
    if not out:
        # base64-подписка одной строкой (Au1rxx и т.п.)
        cleaned = "".join(l.strip() for l in (text or "").splitlines() if l.strip() and not l.strip().startswith("#"))
        cleaned = re.sub(r"[^A-Za-z0-9+/=]", "", cleaned)
        if len(cleaned) > 100:
            try:
                collect(base64.b64decode(cleaned).decode("utf-8", errors="ignore"))
            except Exception:
                pass
    return out

_KASNYSYS_COUNTRY = {
    "Нидерланды": "NL", "Германия": "DE", "Финляндия": "FI", "Польша": "PL", "Франция": "FR",
    "Великобритания": "GB", "Британия": "GB", "Швеция": "SE", "Эстония": "EE", "Латвия": "LV",
    "Литва": "LT", "США": "US", "Япония": "JP", "Сингапур": "SG", "Чехия": "CZ", "Австрия": "AT",
    "Швейцария": "CH", "Бельгия": "BE", "Испания": "ES", "Италия": "IT", "Дания": "DK", "Норвегия": "NO",
    "Канада": "CA", "Турция": "TR", "Казахстан": "KZ", "Люксембург": "LU", "Гонконг": "HK",
}

def _kasnysys_country(remarks):
    letters = [ch for ch in (remarks or "") if 127462 <= ord(ch) <= 127487]
    if len(letters) >= 2:
        return "".join(chr(ord(ch) - 127462 + 65) for ch in letters[:2])
    for name, cc in _KASNYSYS_COUNTRY.items():
        if name in (remarks or ""):
            return cc
    return "XX"

def parse_kasnysys_profiles(js_text):
    """kasnysys отдаёт готовые Happ-профили. Конвертируем их outbound обратно в кандидаты."""
    out, seen = [], set()
    try:
        arr = json.loads(js_text)
    except Exception:
        return out
    for prof in arr if isinstance(arr, list) else []:
        cc = _kasnysys_country(prof.get("remarks") or "")
        for o in prof.get("outbounds") or []:
            if o.get("protocol") != "vless":
                continue
            s = o.get("settings") or {}
            ss = o.get("streamSettings") or {}
            if not s.get("address") or not s.get("id"):
                continue
            sec = ss.get("security") or "none"
            net = ss.get("network") or "tcp"
            if net == "raw":
                net = "tcp"
            q = {"encryption": "none", "type": net, "security": sec}
            if s.get("flow"):
                q["flow"] = s["flow"]
            rs = ss.get("realitySettings") or {}
            if rs:
                q["sni"] = rs.get("serverName") or ""
                q["fp"] = rs.get("fingerprint") or "chrome"
                q["pbk"] = rs.get("publicKey") or ""
                if rs.get("shortId"):
                    q["sid"] = rs["shortId"]
            ts = ss.get("tlsSettings") or {}
            if ts:
                q["sni"] = ts.get("serverName") or ""
                q["fp"] = ts.get("fingerprint") or "chrome"
            ws = ss.get("wsSettings") or {}
            if ws:
                q["path"] = ws.get("path") or "/"
                hdrs = ws.get("headers") or {}
                if hdrs.get("Host"):
                    q["host"] = hdrs["Host"]
            xs = ss.get("xhttpSettings") or {}
            if xs:
                q["path"] = xs.get("path") or "/"
                if xs.get("host"):
                    q["host"] = xs["host"]
                if xs.get("mode"):
                    q["mode"] = xs["mode"]
            gs = ss.get("grpcSettings") or {}
            if gs:
                q["serviceName"] = gs.get("serviceName") or ""
            link = f"vless://{s['id']}@{s['address']}:{s.get('port') or 443}?" + up.urlencode(q) + "#" + up.quote(f"{cc} kasnysys")
            c = parse_vless(link)
            if valid(c):
                c["orig_name"] = f"{cc} kasnysys"
                k = dedup_key(c)
                if k not in seen:
                    seen.add(k); out.append(c)
    return out

def _add_diverse(lst, lim, out, seen, cap):
    # Добавить до lim серверов из lst (уже отсортирован вызывающим по pref):
    # проход 1 — разные SNI-фронты, проход 2 — разные хосты/IP, проход 3 — остальные.
    # Один заблокированный фронт/IP тогда не убьёт весь профиль.
    added = 0
    def _try(c):
        nonlocal added
        if added >= lim or len(out) >= cap:
            return False
        k = dedup_key(c)
        if k in seen:
            return False
        seen.add(k); out.append(c); added += 1
        return True
    seen_fronts = set()
    for c in lst:
        if added >= lim or len(out) >= cap:
            break
        front = (c.get("sni") or c["host"]).lower()
        if front in seen_fronts:
            continue
        seen_fronts.add(front); _try(c)
    seen_hosts = {c["host"] for c in out}
    for c in lst:
        if added >= lim or len(out) >= cap:
            break
        if c["host"] in seen_hosts:
            continue
        seen_hosts.add(c["host"]); _try(c)
    for c in lst:
        if added >= lim or len(out) >= cap:
            break
        _try(c)
    return added

def take_mixed(pool, n):
    pool = sorted(pool, key=pref)
    out, seen = [], set()
    seg = max(1, n // 4)
    _add_diverse([c for c in pool if c["security"] == "reality" and c["transport"] == "tcp"], seg, out, seen, n)
    # Сегмент XHTTP/WS делим: иначе pref-сортировка всегда выберет только reality/xhttp, а ws так и не попадёт.
    _add_diverse([c for c in pool if c["transport"] == "xhttp"], max(1, seg // 2), out, seen, n)
    _add_diverse([c for c in pool if c["transport"] in ("ws", "grpc")], max(1, seg - seg // 2), out, seen, n)
    _add_diverse([c for c in pool if c["security"] == "tls" and c["transport"] == "tcp"], seg, out, seen, n)
    _add_diverse(pool, n, out, seen, n)
    return out[:n]

def _tcp_ok(c, cache):
    key = (c["host"], c["port"])
    if key in cache:
        return cache[key]
    ok = False
    try:
        s = socket.create_connection((c["host"], c["port"]), timeout=2.5)
        s.close(); ok = True
    except Exception:
        ok = False
    cache[key] = ok
    return ok

def _tcp_filter(lst, cache):
    if not lst:
        return lst
    with concurrent.futures.ThreadPoolExecutor(max_workers=60) as ex:
        oks = list(ex.map(lambda c: _tcp_ok(c, cache), lst))
    return [c for c, ok in zip(lst, oks) if ok]

def refresh_servers():
    """Скачать публичные списки, отфильтровать TCP-мёртвые, разложить по группам как на фото KROT."""
    data = {}
    raw_counts = {}
    for key, url in SOURCE_URLS.items():
        try:
            lst = parse_links(fetch_text(url))
        except Exception as e:
            print(f"[sources] {key} fetch failed: {e}", flush=True)
            lst = []
        data[key] = lst; raw_counts[key] = len(lst)
    try:
        data["kasnysys"] = parse_kasnysys_profiles(fetch_text(KASNYSYS_URL))
    except Exception as e:
        print(f"[sources] kasnysys fetch failed: {e}", flush=True)
        data["kasnysys"] = []
    raw_counts["kasnysys"] = len(data["kasnysys"])
    # TCP-фильтр (кроме RU-протестированных списков: их уже проверили в России,
    # наш EU-TCP может ошибочно отрезать то, что работает только через RU-сети/SNI)
    NO_TCP = {"mobile", "igblack", "igblackmob", "igwhite", "igwhitecidr"}
    tcp_cache = {}
    alive = {}
    for key, lst in data.items():
        alive[key] = lst if key in NO_TCP else _tcp_filter(lst, tcp_cache)
    print("[sources] tcp alive:", {k: len(v) for k, v in alive.items()}, flush=True)
    all_pool = []
    for key in ["igblack", "igblackmob", "igwhite", "igwhitecidr", "mobile", "au1rxx", "main", "reality", "bypass", "kort", "kasnysys", "DE", "NL", "FI", "PL", "FR", "GB", "SE", "EE", "LV", "LT", "US"]:
        all_pool += alive.get(key, [])
    # Автовыбор пересобран по замерам: сначала igareck (проверка ИЗ РОССИИ каждые 2-4ч),
    # mobile и ежечасно HTTP-верифицированный Au1rxx; generic-списки — только добор до 120.
    auto, auto_seen = [], set()
    _add_diverse(sorted(alive.get("igblack", []), key=pref), 50, auto, auto_seen, 120)
    _add_diverse(sorted(alive.get("igblackmob", []), key=pref), 30, auto, auto_seen, 120)
    _add_diverse(sorted(alive.get("au1rxx", []), key=pref), 30, auto, auto_seen, 120)
    _add_diverse(sorted(alive.get("mobile", []), key=pref), 40, auto, auto_seen, 120)
    _add_diverse(sorted(all_pool, key=pref), 120, auto, auto_seen, 120)
    # При глушилках: ПРИОРИТЕТ — списки, протестированные внутри RU.
    # Порядок важен: сначала белые списки, потом мобильные, потом RU-SNI фронты kort.
    glue_seen = set(); glue = []
    GLUE_N = 180
    def glue_add(c):
        k = dedup_key(c)
        if k not in glue_seen:
            glue_seen.add(k); glue.append(c)
    for key in ["igwhite", "igwhitecidr", "mobile"]:
        for c in alive.get(key, []):
            glue_add(c)
    # RU-протестированные мобильные igblackmob — до 90, разные SNI/хосты
    _add_diverse(sorted(alive.get("igblackmob", []), key=pref), 90, glue, glue_seen, GLUE_N)
    # RU-SNI фронты kort — до 60 разных фронтов (под белые списки)
    _add_diverse(sorted(alive.get("kort", []), key=pref), 60, glue, glue_seen, GLUE_N)
    # RU-протестированный igblack (все транспорты) — до 40
    _add_diverse(sorted(alive.get("igblack", []), key=pref), 40, glue, glue_seen, GLUE_N)
    # Добор: сначала ежечасно HTTP-верифицированный Au1rxx, потом generic-пул
    _add_diverse(sorted(alive.get("au1rxx", []), key=pref), 30, glue, glue_seen, GLUE_N)
    _add_diverse(sorted(all_pool, key=pref), GLUE_N, glue, glue_seen, GLUE_N)
    # YouTube без рекламы: ближайшие страны NL/DE/FI/PL (+ RU-протестированные оттуда же)
    yt_pool = [c for c in all_pool if country_of(c) in ("NL", "DE", "FI", "PL", "EE", "GB")]
    yt_ru = [c for c in (alive.get("igblack", []) + alive.get("igblackmob", []))
             if country_of(c) in ("NL", "DE", "FI", "PL", "EE", "GB")]
    youtube, yt_seen = [], set()
    _add_diverse(sorted(yt_ru, key=pref), 50, youtube, yt_seen, 90)
    _add_diverse(sorted(yt_pool, key=pref), 90, youtube, yt_seen, 90)
    if len(youtube) < 10:
        youtube = take_mixed(all_pool, 90)
    # DE пересобран: сначала RU-протестированная Германия из igareck (до 40, любые транспорты),
    # сверху квоты XHTTP/WS/gRPC и TLS из общего DE-пула + добор до 60.
    de_ru = ([c for c in alive.get("igblack", []) if country_of(c) == "DE"]
             + [c for c in alive.get("igblackmob", []) if country_of(c) == "DE"])
    de_seen, de = set(), []
    _add_diverse(sorted(de_ru, key=pref), 40, de, de_seen, 60)
    de_all = [c for c in all_pool if country_of(c) == "DE"]
    # Гарантированные квоты другим транспортерам Германии, иначе pref доберёт только reality/tcp.
    _add_diverse(sorted([c for c in de_all if c["transport"] in ("xhttp", "ws", "grpc")], key=pref), 8, de, de_seen, 60)
    _add_diverse(sorted([c for c in de_all if c["security"] == "tls" and c["transport"] == "tcp"], key=pref), 8, de, de_seen, 60)
    _add_diverse(sorted(de_all, key=pref), 60, de, de_seen, 60)
    # Группы по странам (каждая страна — свой профиль в Happ)
    country_cats = {}
    for cc, ckey, clim in COUNTRY_SPECS:
        pool = (list(alive.get(cc, []))
                + [c for c in alive.get("igblack", []) if country_of(c) == cc]
                + [c for c in alive.get("igblackmob", []) if country_of(c) == cc]
                + [c for c in alive.get("au1rxx", []) if country_of(c) == cc]
                + [c for c in alive.get("kasnysys", []) if country_of(c) == cc])
        if len(pool) < 5:
            pool += [c for c in all_pool if country_of(c) == cc]
        country_cats[ckey] = take_mixed(pool, clim) if pool else []
    cache = {"updated_at": int(time.time()), "counts": raw_counts,
             "cats": {"auto": auto, "glue": glue[:180], "youtube": youtube, "de": de, **country_cats}}
    kv_set("servers_cache", json.dumps(cache))
    print(f"[sources] refreshed: {raw_counts} -> auto={len(auto)} glue={len(glue)} youtube={len(youtube)} de={len(de)} countries={ {k: len(v) for k, v in country_cats.items()} }", flush=True)
    return cache

def get_cache():
    raw = kv_get("servers_cache")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {"updated_at": 0, "counts": {}, "cats": {"auto": [], "glue": [], "youtube": [], "de": [], "nl": [], "fi": [], "pl": [], "fr": [], "gb": [], "se": [], "us": []}}

def cache_stale(cache):
    return int(time.time()) - int(cache.get("updated_at") or 0) > 3600

def refresh_loop():
    while True:
        try:
            cache = get_cache()
            if cache_stale(cache):
                refresh_servers()
        except Exception as e:
            print(f"[sources] refresh error: {e}", flush=True)
        time.sleep(300)

def manual_servers():
    con = db()
    rows = con.execute("SELECT link FROM manual_servers ORDER BY id").fetchall()
    con.close()
    out = []
    for r in rows:
        c = parse_vless(r["link"])
        if valid(c):
            out.append(c)
    return out

def make_profile(remarks, servers):
    obs = [to_happ_outbound(c, tag=f"s-{i+1}") for i, c in enumerate(servers)]
    return {
        "remarks": remarks,
        "api": {"listen": "[::1]:10085", "services": ["StatsService"], "tag": "api"},
        "dns": {"hosts": {"domain:googleapis.cn": "googleapis.com"}, "queryStrategy": "UseIP",
                "servers": ["1.1.1.1", {"address": "1.1.1.1", "domains": [], "port": 53},
                            {"address": "8.8.8.8", "domains": ["domain:bank.com", "domain:gov.ru", "domain:ru", "domain:su", "domain:рф", "domain:xn--p1ai"], "port": 53}]},
        "inbounds": [{"listen": "127.0.0.1", "port": 10808, "protocol": "socks",
                      "settings": {"accounts": [{"user": "happ-socks", "pass": "happ"}], "auth": "password", "udp": True, "userLevel": 8},
                      "sniffing": {"destOverride": ["http", "tls", "quic"], "enabled": True}, "tag": "socks"}],
        "log": {"access": "/data/user/0/com.happproxy/files/logs/access/access_log.txt", "dnsLog": True,
                "error": "/data/user/0/com.happproxy/files/logs/error/error_log.txt", "loglevel": "warning"},
        "outbounds": obs + [{"tag": "direct", "protocol": "freedom"}, {"tag": "block", "protocol": "blackhole"}],
        "observatory": {"subjectSelector": ["s-"], "probeUrl": "https://www.gstatic.com/generate_204", "probeInterval": "24h", "enableConcurrency": True},
        "policy": {"levels": {"8": {"connIdle": 300, "downlinkOnly": 1, "handshake": 4, "uplinkOnly": 1}},
                   "system": {"statsOutboundUplink": True, "statsOutboundDownlink": True}},
        "routing": {"domainStrategy": "IPIfNonMatch",
                    "balancers": [{"tag": "auto", "selector": ["s-"], "strategy": {"type": "leastPing"}}],
                    "rules": [
                        {"domain": ["geosite:category-ads-all"], "outboundTag": "block"},
                        {"domain": ["domain:bank.com", "domain:gov.ru", "domain:ru", "domain:su", "domain:рф", "domain:xn--p1ai"], "outboundTag": "direct"},
                        {"ip": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "224.0.0.0/4", "255.255.255.255"], "outboundTag": "direct"},
                        {"network": "tcp,udp", "balancerTag": "auto"}]},
        "stats": {},
    }

def generate_profiles():
    cache = get_cache()
    cats = dict(cache.get("cats") or {})
    man = manual_servers()
    if man:
        cats["auto"] = man + list(cats.get("auto") or [])
        cats["glue"] = man + list(cats.get("glue") or [])
    profiles = []
    for title, key in GROUPS:
        servers = cats.get(key) or []
        if servers:
            profiles.append(make_profile(title, servers))
    return profiles

LANDING_HTML_RAW = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SERVICE_NAME__ — без имени, без следа</title>
<meta name="description" content="BezImeni VPN: обход белых списков и глушилок, YouTube без рекламы, автовыбор сервера в Happ. 5 дней бесплатно в Telegram-боте.">
<style>
:root{--green:#39ff8e;--green2:#16d96a;--dark:#04121f;--card:#0a1e33cc;--line:#1f4d73;--txt:#eaf6ff;--muted:#9fb8d8}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:radial-gradient(900px 600px at 85% -10%,#14532d66,transparent 60%),radial-gradient(800px 700px at -10% 30%,#1d4ed866,transparent 55%),linear-gradient(180deg,#04101d,#071a2e 55%,#04121f);color:var(--txt);min-height:100vh;overflow-x:hidden}
.glow{position:fixed;border-radius:50%;filter:blur(70px);opacity:.5;pointer-events:none;z-index:0}
.g1{width:340px;height:340px;background:#16d96a55;top:-80px;right:-60px;animation:drift 9s ease-in-out infinite alternate}
.g2{width:300px;height:300px;background:#2563eb55;bottom:-60px;left:-80px;animation:drift 12s ease-in-out infinite alternate-reverse}
@keyframes drift{from{transform:translateY(0)}to{transform:translateY(40px)}}
.wrap{position:relative;z-index:1;max-width:980px;margin:0 auto;padding:28px 18px 60px}
.badge{display:inline-flex;gap:8px;align-items:center;background:#0a2c1acc;border:1px solid #1db95466;color:var(--green);border-radius:999px;padding:7px 16px;font-weight:700;font-size:14px;letter-spacing:.4px}
.hero{text-align:center;padding-top:18px}
h1{font-size:clamp(44px,9vw,84px);line-height:1.02;margin:18px 0 8px;font-weight:900;letter-spacing:-1px}
h1 .vpn{color:var(--green);text-shadow:0 0 26px #39ff8e88}
.slogan{font-size:clamp(16px,3.4vw,22px);color:var(--muted);margin:0 0 6px}
.slogan b{color:var(--green)}
.molebox{position:relative;margin:22px auto 4px;width:min(330px,74vw)}
.mole{width:100%;height:auto;border-radius:28px;box-shadow:0 0 0 2px #39ff8e33,0 24px 60px #00000099,0 0 60px #39ff8e26;cursor:pointer;animation:floaty 3.2s ease-in-out infinite;user-select:none;-webkit-tap-highlight-color:transparent}
@keyframes floaty{0%,100%{transform:translateY(0) rotate(-.4deg)}50%{transform:translateY(-10px) rotate(.4deg)}}
.bubble{position:absolute;left:50%;top:-14px;transform:translate(-50%,-100%) scale(.9);background:#eafff3;color:#04240f;font-weight:800;padding:10px 16px;border-radius:16px;font-size:15px;opacity:0;pointer-events:none;transition:.25s;max-width:92%;box-shadow:0 10px 30px #0008}
.bubble.show{opacity:1;transform:translate(-50%,-100%) scale(1)}
.bubble:after{content:"";position:absolute;left:50%;bottom:-8px;transform:translateX(-50%);border:9px solid transparent;border-top-color:#eafff3;border-bottom:0}
.eggs{margin-top:10px;color:var(--muted);font-size:14px}
.eggs b{color:var(--green)}
.cta{display:flex;gap:14px;justify-content:center;flex-wrap:wrap;margin:26px 0 8px}
.btn{display:inline-flex;align-items:center;gap:10px;text-decoration:none;font-weight:900;border-radius:18px;padding:17px 28px;font-size:18px;transition:.18s;border:2px solid transparent}
.btn:active{transform:scale(.97)}
.btn-bot{background:linear-gradient(180deg,#4dff9d,#17c964);color:#03240f;box-shadow:0 12px 34px #39ff8e44,0 0 0 1px #39ff8e66}
.btn-bot:hover{box-shadow:0 16px 44px #39ff8e66,0 0 0 1px #39ff8eaa;transform:translateY(-2px)}
.btn-sup{background:transparent;color:var(--txt);border-color:var(--line)}
.btn-sup:hover{border-color:var(--green);color:var(--green)}
.ticker{overflow:hidden;border-top:1px solid var(--line);border-bottom:1px solid var(--line);margin:34px -18px 0;padding:10px 0;background:#04101daa}
.ticker-track{display:flex;gap:0;width:max-content;animation:tick 26s linear infinite}
.ticker span{white-space:nowrap;font-weight:800;letter-spacing:1px;color:var(--muted);padding-right:12px}
.ticker b{color:var(--green)}
@keyframes tick{from{transform:translateX(0)}to{transform:translateX(-50%)}}
h2{font-size:clamp(26px,5vw,38px);margin:52px 0 6px;text-align:center}
.sub{text-align:center;color:var(--muted);margin:0 auto 22px;max-width:640px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:26px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px 10px;text-align:center}
.stat .num{font-size:26px;font-weight:900;color:var(--green)}
.stat .lbl{color:var(--muted);font-size:13px;margin-top:2px}
@media(max-width:640px){.stats{grid-template-columns:repeat(2,1fr)}}
.chips{display:flex;flex-wrap:wrap;gap:10px;justify-content:center}
.chip{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:10px 18px;font-weight:700;font-size:15px}
.chip.hot{border-color:#39ff8e88;color:#baffd9;box-shadow:0 0 18px #39ff8e22}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
@media(max-width:720px){.steps{grid-template-columns:1fr}}
.step{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:22px}
.step .n{width:38px;height:38px;border-radius:12px;background:var(--green);color:#03240f;font-weight:900;display:flex;align-items:center;justify-content:center;font-size:18px;margin-bottom:12px}
.step p{color:var(--muted);margin:0;line-height:1.5}
.step b{color:var(--txt)}
.promo{background:linear-gradient(135deg,#0b2f1a,#0a1e33);border:1px solid #1db95466;border-radius:24px;padding:26px;text-align:center;margin-top:14px}
.roulette{text-align:center;background:var(--card);border:1px solid var(--line);border-radius:24px;padding:26px;margin-top:14px}
#rouletteOut{font-size:22px;font-weight:900;min-height:60px;display:flex;align-items:center;justify-content:center;color:var(--green)}
.small{color:var(--muted);font-size:13px}
button.btn{cursor:pointer;font-family:inherit}
footer{text-align:center;color:var(--muted);margin-top:56px;font-size:14px;line-height:1.9}
footer a{color:var(--green);text-decoration:none;font-weight:700}
.secret{background:none;border:0;color:#3d5a74;font-size:12px;cursor:pointer;padding:6px}
.secret:hover{color:var(--green)}
.confetti{position:fixed;width:9px;height:14px;z-index:50;pointer-events:none;top:-20px}
body.party{animation:hue 2.4s linear infinite}
@keyframes hue{from{filter:hue-rotate(0)}to{filter:hue-rotate(360deg)}}
</style>
</head>
<body>
<div class="glow g1"></div><div class="glow g2"></div>
<div class="wrap">
  <div class="hero">
    <div class="badge">🎉 МЫ ОТКРЫЛИСЬ · ВЕРСИЯ 2.0</div>
    <h1>BezImeni <span class="vpn">VPN</span></h1>
    <p class="slogan"><b>Без имени.</b> Без следа. Без глушилок.</p>
    <p class="sub">Обход белых списков, YouTube без рекламы и автовыбор самого быстрого сервера — всё в одном Telegram-боте для Happ.</p>
    <div class="molebox">
      <div class="bubble" id="moleSay">Привет! Я крот. Нажми на меня ещё разок…</div>
      <img class="mole" id="mole" src="__AVATAR_URI__" alt="Крот BezImeni VPN" onerror="this.style.display='none'">
    </div>
    <div class="eggs">🥚 Пасхалок найдено: <b id="eggCount">0/3</b> <span>(подсказка: тыкай крота, жми секретные клавиши, не трогай маленькую кнопку внизу… или трогай)</span></div>
    <div class="cta">
      <a class="btn btn-bot" href="https://t.me/__BOT_USERNAME__" target="_blank" rel="noopener">🚀 Открыть бота · @__BOT_USERNAME__</a>
      <a class="btn btn-sup" href="https://t.me/__SUPPORT_USERNAME__" target="_blank" rel="noopener">💬 Поддержка · @__SUPPORT_USERNAME__</a>
    </div>
    <div class="stats">
      <div class="stat"><div class="num">11</div><div class="lbl">профилей в Happ</div></div>
      <div class="stat"><div class="num">700+</div><div class="lbl">серверов в подписке</div></div>
      <div class="stat"><div class="num">__TRIAL_DAYS__ дн.</div><div class="lbl">бесплатно новичкам</div></div>
      <div class="stat"><div class="num">1 клик</div><div class="lbl">в боте — и ты в сети</div></div>
    </div>
  </div>

  <div class="ticker"><div class="ticker-track">
    <span>БЕЗ ИМЕНИ <b>•</b> БЕЗ СЛЕДА <b>•</b> БЕЛЫЕ СПИСКИ? НЕ СЛЫШАЛИ <b>•</b> ГЛУШИЛКИ? ПРОЕЗЖАЛИ <b>•</b> YOUTUBE БЕЗ РЕКЛАМЫ <b>•</b> __TRIAL_DAYS__ ДНЕЙ БЕСПЛАТНО <b>•</b> 1 КЛИК В TELEGRAM <b>•</b> </span>
    <span aria-hidden="true">БЕЗ ИМЕНИ <b>•</b> БЕЗ СЛЕДА <b>•</b> БЕЛЫЕ СПИСКИ? НЕ СЛЫШАЛИ <b>•</b> ГЛУШИЛКИ? ПРОЕЗЖАЛИ <b>•</b> YOUTUBE БЕЗ РЕКЛАМЫ <b>•</b> __TRIAL_DAYS__ ДНЕЙ БЕСПЛАТНО <b>•</b> 1 КЛИК В TELEGRAM <b>•</b> </span>
  </div></div>

  <h2>🛡 Что внутри</h2>
  <p class="sub">Главные профили — сверху, дальше выбирай страну сам:</p>
  <div class="chips">
    <span class="chip hot">⚡ BZI Автоподбор</span>
    <span class="chip hot">🛡 BZI Антиглушилка</span>
    <span class="chip hot">▶️ BZI YouTube без рекламы</span>
    <span class="chip hot">🔒 BZI Германия Про</span>
    <span class="chip">🇳🇱 Нидерланды</span><span class="chip">🇫🇮 Финляндия</span>
    <span class="chip">🇵🇱 Польша</span><span class="chip">🇫🇷 Франция</span>
    <span class="chip">🇬🇧 Великобритания</span><span class="chip">🇸🇪 Швеция</span><span class="chip">🇺🇸 США</span>
  </div>

  <h2>📱 Как подключить</h2>
  <p class="sub">Три шага — и интернет снова твой:</p>
  <div class="steps">
    <div class="step"><div class="n">1</div><p>Открой бота <b>@__BOT_USERNAME__</b> и нажми <b>«🚀 Получить подписку»</b>.</p></div>
    <div class="step"><div class="n">2</div><p>Скопируй персональную ссылку. Новичкам — <b>__TRIAL_DAYS__ дней бесплатно</b>, без карты и регистрации.</p></div>
    <div class="step"><div class="n">3</div><p>В Happ: <b>Подписки → «+» → Ссылка</b> — вставь, обнови и выбери ⚡ Автоподбор.</p></div>
  </div>

  <h2>🎁 Промокоды</h2>
  <div class="promo">
    <p style="margin:0 0 16px;line-height:1.6">Дали промокод в канале или от админа?<br>В боте жми <b>«🎁 Промокод»</b> — дни и гигабайты упадут сразу.</p>
    <a class="btn btn-bot" href="https://t.me/__BOT_USERNAME__" target="_blank" rel="noopener">🎁 Ввести промокод в боте</a>
  </div>

  <h2>🎰 Рулетка сервера</h2>
  <div class="roulette">
    <div id="rouletteOut">Крути — крот выберет тебе страну 😎</div>
    <button class="btn btn-bot" id="spinBtn" type="button">🎰 Крутить рулетку</button>
    <p class="small">Это игрушка: настоящий пинг серверов мерит Happ уже после подключения.</p>
  </div>

  <footer>
    <div>🔒 <b>__SERVICE_NAME__</b> · Без имени — без следа</div>
    <div>Бот: <a href="https://t.me/__BOT_USERNAME__" target="_blank" rel="noopener">@__BOT_USERNAME__</a> · Поддержка: <a href="https://t.me/__SUPPORT_USERNAME__" target="_blank" rel="noopener">@__SUPPORT_USERNAME__</a></div>
    <div class="small">Серверы публичные, отбираются проверкой из России и обновляются каждый час.</div>
    <button class="secret" id="secretBtn" type="button">не нажимай</button>
  </footer>
</div>
<script>
(function(){
  var found = {};
  var countEl = document.getElementById("eggCount");
  var say = document.getElementById("moleSay");
  function setEgg(k){
    if(found[k]) return;
    found[k]=true;
    var n=Object.keys(found).length;
    countEl.textContent = n + "/3";
    if(n===3){
      bubble("🏆 ВСЕ ПАСХАЛКИ НАЙДЕНЫ! Ты легенда. А теперь — в бота за своими днями 😎");
      confetti(120);
    }
  }
  var sayTimer=null;
  function bubble(t){
    say.textContent=t;
    say.classList.add("show");
    clearTimeout(sayTimer);
    sayTimer=setTimeout(function(){say.classList.remove("show")}, 3400);
  }
  function confetti(n){
    var colors=["#39ff8e","#4da3ff","#ffd84d","#ff6b9d","#b388ff"];
    for(var i=0;i<n;i++){
      var d=document.createElement("div");
      d.className="confetti";
      d.style.left=(Math.random()*100)+"vw";
      d.style.background=colors[i%colors.length];
      d.style.transform="rotate("+(Math.random()*360)+"deg)";
      document.body.appendChild(d);
      var fall=d.animate([
        {transform:"translateY(0) rotate(0deg)",opacity:1},
        {transform:"translateY("+(window.innerHeight+60)+"px) rotate("+(360+Math.random()*540)+"deg)",opacity:.7}
      ],{duration:2200+Math.random()*1800,easing:"cubic-bezier(.2,.7,.3,1)",delay:Math.random()*350});
      fall.onfinish=(function(el){return function(){el.remove()}})(d);
    }
  }
  // Пасхалка 1: тыкай крота
  var phrases=[
    "Глушилки? Не слышал. Я крот, я под землёй живу.",
    "Белые списки? Мы их обходим. Это наша суперсила.",
    "Тыкай ещё… у меня терпение бесконечное.",
    "Пасхалка №1 найдена! Осталось две 🥚",
    "Если интернет не работает — жми Антиглушилку. Проверено кротом.",
    "Без имени — без следа. Запомни."
  ];
  var clicks=0, mole=document.getElementById("mole");
  mole.addEventListener("click", function(){
    clicks++;
    if(clicks===1){ bubble(phrases[0]); return; }
    if(clicks===2){ bubble(phrases[1]); return; }
    if(clicks===3){ bubble(phrases[2]); return; }
    if(clicks===4){ bubble(phrases[3]); setEgg("mole"); confetti(50); return; }
    bubble(phrases[4 + (clicks % 2)]);
  });
  // Пасхалка 2: Konami
  var seq=["ArrowUp","ArrowUp","ArrowDown","ArrowDown","ArrowLeft","ArrowRight","ArrowLeft","ArrowRight","b","a"];
  var pos=0;
  document.addEventListener("keydown", function(e){
    var k = e.key.length===1 ? e.key.toLowerCase() : e.key;
    if(k===seq[pos]){ pos++; } else { pos = (k===seq[0]) ? 1 : 0; }
    if(pos===seq.length){
      pos=0;
      document.body.classList.add("party");
      bubble("🎉 КОД KONAMI! Режим вечеринки на 3 секунды!");
      confetti(80);
      setEgg("konami");
      setTimeout(function(){document.body.classList.remove("party")}, 3000);
    }
  });
  // Пасхалка 3: секретная кнопка
  document.getElementById("secretBtn").addEventListener("click", function(){
    bubble("А я же предупреждал 😄 Скидка: ноль. Настроение: +100");
    setEgg("secret");
    confetti(35);
  });
  // Рулетка
  var countries=[
    ["🇳🇱 Нидерланды", 18],["🇩🇪 Германия", 24],["🇫🇮 Финляндия", 31],["🇵🇱 Польша", 27],
    ["🇫🇷 Франция", 38],["🇬🇧 Великобритания", 35],["🇸🇪 Швеция", 33],["🇺🇸 США", 95],
    ["⚡ Автовыбор Happ", 12],["🛡 Антиглушилка", 0]
  ];
  var out=document.getElementById("rouletteOut");
  var spinning=null;
  document.getElementById("spinBtn").addEventListener("click", function(){
    if(spinning) return;
    var ticks=0;
    spinning=setInterval(function(){
      ticks++;
      var c=countries[Math.floor(Math.random()*countries.length)];
      var ping = c[0].indexOf("Антиглушилка")>-1 ? "секретный" : (c[1]+Math.floor(Math.random()*22))+" мс*";
      out.textContent = c[0] + " · " + ping;
      if(ticks>16){
        clearInterval(spinning); spinning=null;
        out.textContent = "🎯 Выпало: " + c[0] + " — бери в боте и подключай!";
        confetti(25);
      }
    }, 90);
  });
})();
</script>
</body>
</html>"""

def landing_html():
    avatar_uri = ("data:image/jpeg;base64," + _GUI_AVATAR_B64) if _GUI_AVATAR_B64 else ""
    page = LANDING_HTML_RAW
    page = page.replace("__AVATAR_URI__", avatar_uri)
    page = page.replace("__SERVICE_NAME__", html.escape(SERVICE_NAME))
    page = page.replace("__BOT_USERNAME__", html.escape(BOT_USERNAME))
    page = page.replace("__SUPPORT_USERNAME__", html.escape(SUPPORT_USERNAME or "BezImeniVpn_Admin"))
    page = page.replace("__TRIAL_DAYS__", str(TRIAL_DAYS))
    return page

# ----------------------------- HTTP subscription server -----------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = up.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        req_base = f"{self.headers.get('X-Forwarded-Proto', 'https')}://{self.headers.get('Host', '')}"
        if path == "/health":
            cache = get_cache()
            con = db(); n = con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]; con.close()
            self._send(200, json.dumps({"ok": True, "users": n, "servers_updated": cache.get("updated_at"),
                                        "servers_counts": (cache.get("cats") and {k: len(v) for k, v in cache["cats"].items()}) or {}}))
            return
        if path.startswith("/sub/"):
            token = path[len("/sub/"):]
            con = db()
            row = con.execute("SELECT * FROM users WHERE token=?", (token,)).fetchone()
            con.close()
            if not row:
                self._send(404, "unknown token"); return
            user = dict(row)
            if user.get("banned"):
                self._send(403, "banned"); return
            if not user_active(user):
                self._send(403, "expired"); return
            cache = get_cache()
            if cache_stale(cache):
                threading.Thread(target=refresh_servers, daemon=True).start()
            profiles = generate_profiles()
            body = json.dumps(profiles, ensure_ascii=False)
            _limit_mb = user.get("traffic_limit_mb")
            _total = 0 if (_limit_mb is not None and int(_limit_mb) == 0) else int((_limit_mb if _limit_mb is not None else 15360)) * 1024 * 1024
            _down = int(float(user.get("used_mb") or 0) * 1024 * 1024)
            headers = {
                "profile-title": SERVICE_NAME,
                "profile-update-interval": "1",
                "subscription-userinfo": f"upload=0; download={_down}; total={_total}; expire={user_expire(user)}",
            }
            if SUPPORT_USERNAME:
                headers["support-url"] = f"https://t.me/{SUPPORT_USERNAME}"
            self._send(200, body, "application/json; charset=utf-8", headers)
            return
        # landing: сайт BezImeni VPN с пасхалками
        self._send(200, landing_html(), "text/html; charset=utf-8")

def start_http():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[http] listening on 0.0.0.0:{PORT}", flush=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

# ----------------------------- Telegram bot (stdlib only) -----------------------------
def tg_api(method, payload=None, files=None):
    if not BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        if files:
            boundary = "----vpnbot" + secrets.token_hex(8)
            parts = []
            for key, val in (payload or {}).items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n".encode())
            for key, (fname, data, ctype) in files.items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{fname}\"\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
            req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            body = json.dumps(payload or {}).encode()
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        print(f"[tg] {method} failed: {e}", flush=True)
        return None

def send_msg(chat_id, text, markup=None):
    p = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markup:
        p["reply_markup"] = markup
    return tg_api("sendMessage", p)

def _gui_bytes(kind):
    s = _GUI_AVATAR_B64 if kind == "avatar" else _GUI_MASCOT_B64
    if not s:
        return None
    try:
        return base64.b64decode(s)
    except Exception:
        return None

def send_photo(chat_id, kind, caption, markup=None):
    # GUI-карточка в Telegram: неоновая картинка + текст + кнопки.
    # Не ушло фото (нет токена/сеть) — падаем обратно в обычный текст.
    data = _gui_bytes(kind)
    txt = caption or ""
    if not data:
        return send_msg(chat_id, txt, markup)
    if len(txt) > 1024:
        txt = txt[:1021] + "..."
    p = {"chat_id": chat_id, "caption": txt}
    if markup:
        p["reply_markup"] = json.dumps(markup)
    r = tg_api("sendPhoto", p, files={"photo": (f"gui_{kind}.jpg", data, "image/jpeg")})
    if r:
        return r
    return send_msg(chat_id, txt, markup)

def answer_cb(cb_id, text=""):
    return tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})

def kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} if not t.startswith("url:") else {"text": t[4:], "url": d} for t, d in row] for row in rows]}

def main_menu(tg_id, username=""):
    rows = [
        [("🚀 Получить подписку", "get_sub"), ("📋 Ссылка для Happ", "copy_link")],
        [("📱 QR-код", "qr"), ("⏳ Мой срок", "status")],
        [("🎁 Промокод", "promo_menu")],
        [("▶️ Как подключить в Happ", "howto")],
    ]
    if SUPPORT_USERNAME:
        rows.append([(f"url:💬 Поддержка @{SUPPORT_USERNAME}", f"https://t.me/{SUPPORT_USERNAME}")])
    if is_admin(tg_id, username):
        rows.append([("👑 Админка", "admin_menu")])
    return kb(rows)

def admin_menu_kb():
    return kb([
        [("👤 Мой аккаунт (ГБ и время)", "admin_me"), ("📊 Статистика", "admin_stats")],
        [("🔄 Обновить серверы", "admin_refresh"), ("👥 Пользователи", "admin_users")],
        [("➕ Добавить сервер", "admin_add"), ("🖥 Серверы вручную", "admin_servers")],
        [("🎁 Промокоды", "admin_promo"), ("📣 Рассылка всем", "admin_broadcast")],
        [("🏠 Меню юзера", "back_menu")],
    ])

def fmt_gb(mb):
    try:
        mb = float(mb or 0)
    except Exception:
        mb = 0
    return f"{mb/1024:g} ГБ"

def traffic_text(user):
    lim = user.get("traffic_limit_mb")
    used = float(user.get("used_mb") or 0)
    lim_s = "без лимита ∞" if (lim is not None and int(lim) == 0) else fmt_gb(lim if lim is not None else 15360)
    return f"Трафик: использовано ~{used/1024:g} ГБ из {lim_s}"

def set_state(tg_id, mode):
    con = db()
    if mode:
        con.execute("INSERT INTO state(tg_id,mode) VALUES(?,?) ON CONFLICT(tg_id) DO UPDATE SET mode=excluded.mode", (int(tg_id), mode))
    else:
        con.execute("DELETE FROM state WHERE tg_id=?", (int(tg_id),))
    con.commit(); con.close()

def get_state(tg_id):
    con = db(); r = con.execute("SELECT mode FROM state WHERE tg_id=?", (int(tg_id),)).fetchone(); con.close()
    return r["mode"] if r else None

def status_text(user):
    exp = user_expire(user)
    left = max(0, (exp - int(time.time())) // 86400)
    st = "⛔ забанен" if user.get("banned") else ("✅ активна" if user_active(user) else "⏰ истекла")
    return (f"Подписка: {st}\n"
            f"Истекает: {fmt_date(exp)} (осталось ≈ {left} дн.)\n"
            f"{traffic_text(user)}*\n"
            f"Устройств: одна ссылка для всех твоих устройств\n"
            f"*публичные серверы трафик сами не измеряют: лимит и «использовано» ставит админ вручную.")

def howto_text():
    return ("Как подключить в Happ:\n"
            "1) Нажми «🚀 Получить подписку» и скопируй ссылку.\n"
            "2) Открой Happ → Подписки → «+» → Ссылка.\n"
            "3) Вставь ссылку → Обновить.\n"
            "4) Выбери профиль:\n"
            "⚡ BZI Автоподбор — обычно лучший и самый быстрый;\n"
            "🛡 BZI Антиглушилка — при белых списках / глушении мобильного интернета;\n"
            "▶️ BZI YouTube без рекламы — для YouTube;\n"
            "🔒 BZI Германия Про — Германия Reality;\n"
            "🌍 По странам: 🇳🇱 Нидерланды, 🇫🇮 Финляндия, 🇵🇱 Польша, 🇫🇷 Франция, 🇬🇧 Великобритания, 🇸🇪 Швеция, 🇺🇸 США.\n"
            "Автообновление подписки в Happ уже стоит на 1 час — серверы освежаются сами.")

# ----------------------------- Промокоды -----------------------------
# Пресеты для админки: ключ -> (дней, ГБ, безлимит_ГБ)
PROMO_PRESETS = {
    "d5": (5, 0, 0),
    "d30": (30, 0, 0),
    "d30g15": (30, 15, 0),
    "d5g5": (5, 5, 0),
    "g15": (0, 15, 0),
    "d30unlim": (30, 0, 1),
}

def promo_desc(days, gb_mb, unlimited_gb):
    parts = []
    if days:
        parts.append(f"+{int(days)} дн.")
    if unlimited_gb:
        parts.append("ГБ без лимита ∞")
    elif gb_mb:
        parts.append(f"+{float(gb_mb)/1024:g} ГБ")
    return ", ".join(parts) or "—"

def promo_uses_text(p):
    mx = int(p["max_uses"] or 1)
    return f"{int(p['used_count'] or 0)}/{'∞' if mx >= 999999 else mx}"

def generate_promo_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(20):
        code = "BZI-" + "".join(secrets.choice(alphabet) for _ in range(8))
        con = db()
        row = con.execute("SELECT id FROM promos WHERE code=?", (code,)).fetchone()
        con.close()
        if not row:
            return code
    return "BZI-" + secrets.token_hex(4).upper()

def create_promo(code, days, gb, unlimited_gb, max_uses, created_by=0):
    code = (code or "").strip().upper()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO promos(code,days,add_gb_mb,unlimited_gb,max_uses,used_count,active,created_at,created_by) VALUES(?,?,?,?,?,0,1,?,?)",
            (code, int(days or 0), int(gb or 0) * 1024, 1 if unlimited_gb else 0,
             int(max_uses or 1), int(time.time()), int(created_by or 0)))
        con.commit()
        pid = cur.lastrowid
    except Exception:
        con.close()
        return None
    row = con.execute("SELECT * FROM promos WHERE id=?", (pid,)).fetchone()
    con.close()
    return dict(row) if row else None

def redeem_promo(tg_id, raw_code):
    # Активировать промокод. Возвращает (ok, текст_ответа).
    code = "".join((raw_code or "").strip().split()).upper()
    if not code:
        return False, "❌ Ты прислал пустой промокод. Нажми «🎁 Промокод» → «✅ Ввести промокод» и пришли код ещё раз."
    con = db()
    promo = con.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
    if not promo:
        con.close()
        return False, "❌ Промокод не найден. Проверь буквы и цифры — код можно писать маленькими буквами, бот сам поймёт."
    p = dict(promo)
    if not p.get("active"):
        con.close()
        return False, "⛔ Этот промокод отключён админом."
    if int(p["used_count"] or 0) >= int(p["max_uses"] or 1):
        con.close()
        return False, "⛔ Все активации этого промокода уже использованы. Он закончился."
    already = con.execute("SELECT id FROM promo_uses WHERE promo_id=? AND tg_id=?", (p["id"], int(tg_id))).fetchone()
    if already:
        con.close()
        return False, "⚠️ Ты уже активировал этот промокод. Один промокод можно ввести только один раз."
    user_row = con.execute("SELECT * FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
    if not user_row:
        con.close()
        return False, "⚠️ Сначала нажми /start, чтобы бот создал твою подписку, и введи промокод ещё раз."
    u = dict(user_row)
    now = int(time.time())
    days = int(p["days"] or 0); gb_mb = int(p["add_gb_mb"] or 0); unlim = int(p["unlimited_gb"] or 0)
    if days > 0:
        base = max(user_expire(u), now)
        con.execute("UPDATE users SET extend_until=?, banned=0 WHERE tg_id=?", (base + days * 86400, int(tg_id)))
    if unlim:
        con.execute("UPDATE users SET traffic_limit_mb=0 WHERE tg_id=?", (int(tg_id),))
    elif gb_mb > 0:
        cur = u.get("traffic_limit_mb")
        if cur is None or int(cur) != 0:
            con.execute("UPDATE users SET traffic_limit_mb=? WHERE tg_id=?",
                        (int(cur if cur is not None else 15360) + gb_mb, int(tg_id)))
    try:
        con.execute("INSERT INTO promo_uses(promo_id,tg_id,used_at) VALUES(?,?,?)", (p["id"], int(tg_id), now))
    except Exception:
        con.close()
        return False, "⚠️ Ты уже активировал этот промокод. Один промокод можно ввести только один раз."
    con.execute("UPDATE promos SET used_count=used_count+1 WHERE id=?", (p["id"],))
    con.commit()
    new_row = con.execute("SELECT * FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
    con.close()
    nu = dict(new_row)
    return True, (f"🎉 Промокод активирован! Что ты получил: {promo_desc(days, gb_mb, unlim)}\n\n"
                  f"Истекает: {fmt_date(user_expire(nu))}\n{traffic_text(nu)}\n\n"
                  "Нажми «🚀 Получить подписку» — и обнови подписку в Happ.")

def handle_user_text(tg_id, username, text):
    if get_state(tg_id) != "promo_redeem":
        return False
    set_state(tg_id, None)
    get_or_create_user(tg_id, username)
    ok, msg = redeem_promo(tg_id, text)
    if ok:
        send_photo(tg_id, "avatar", msg, main_menu(tg_id, username))
    else:
        send_msg(tg_id, msg, main_menu(tg_id, username))
    return True

def admin_promo_view(chat_id):
    con = db()
    rows = con.execute("SELECT * FROM promos ORDER BY id DESC LIMIT 20").fetchall()
    con.close()
    if not rows:
        send_photo(chat_id, "avatar", "🎁 Промокоды\n\nПока нет ни одного промокода.\nНажми «➕ Создать промокод» ниже.",
                 kb([[("➕ Создать промокод", "apromo_new")], [("🏠 Админка", "admin_menu")]]))
        return
    lines = ["🎁 Промокоды (последние):"]
    btns = []
    for r in rows:
        p = dict(r)
        st = "✅" if p.get("active") else "⛔ выключен"
        lines.append(f"{p['code']}: {promo_desc(p['days'], p['add_gb_mb'], p['unlimited_gb'])}, активаций {promo_uses_text(p)} {st}")
        btns.append([(("⏸ Выключить " if p.get("active") else "▶️ Включить ") + p["code"], f"apromo_tog_{p['id']}"),
                     ("🗑 Удалить", f"apromo_del_{p['id']}")])
    btns.append([("➕ Создать промокод", "apromo_new")])
    btns.append([("🏠 Админка", "admin_menu")])
    send_msg(chat_id, "\n".join(lines), kb(btns))

def handle_admin_text(tg_id, text):
    mode = get_state(tg_id)
    if not mode:
        return False
    if mode.startswith("setused_"):
        try:
            target = int(mode.split("_", 1)[1])
            val = float((text or "").strip().replace(",", "."))
            if not (0 <= val <= 100000):
                raise ValueError
        except Exception:
            send_msg(tg_id, "❌ Напиши число ГБ, например: 2.5 — или /cancel", admin_menu_kb())
            return True
        con = db()
        con.execute("UPDATE users SET used_mb=? WHERE tg_id=?", (val * 1024, target))
        con.commit(); con.close()
        send_msg(tg_id, f"✅ Пользователю {target} установлено использовано: {val:g} ГБ", admin_menu_kb())
    elif mode == "broadcast":
        con = db(); ids = [r["tg_id"] for r in con.execute("SELECT tg_id FROM users").fetchall()]; con.close()
        ok = 0
        for uid in ids:
            if send_msg(uid, f"📣 Сообщение сервиса {SERVICE_NAME}:\n\n{text}"):
                ok += 1
        send_msg(tg_id, f"✅ Рассылка отправлена: {ok}/{len(ids)}", admin_menu_kb())
    elif mode == "add_server":
        m = re.search(r"vless://[^\s\"'<>`]+", text or "")
        if not m:
            send_msg(tg_id, "❌ Не нашёл vless:// ссылку. Пришли ссылку ещё раз или /cancel", admin_menu_kb())
            return True
        link = m.group(0).rstrip(",;)\]}")
        c = parse_vless(link)
        if not valid(c):
            send_msg(tg_id, "❌ Ссылка не прошла проверку (нужен VLESS reality/tls без insecure).", admin_menu_kb())
            return True
        con = db()
        con.execute("INSERT OR IGNORE INTO manual_servers(link,created_at) VALUES(?,?)", (link, int(time.time())))
        con.commit(); con.close()
        send_msg(tg_id, "✅ Сервер добавлен в профили «BZI Автоподбор» и «BZI Антиглушилка».", admin_menu_kb())
    elif mode == "promo_custom":
        tokens = (text or "").strip().split()
        code_input = None
        nums = tokens
        if len(tokens) == 4 and re.fullmatch(r"[A-Za-z0-9_-]{3,32}", tokens[0]) and not re.fullmatch(r"-?\d+", tokens[0]):
            code_input = tokens[0].upper()
            nums = tokens[1:]
        usage = ("Пришли так: 30 15 10\n"
                 "Это значит: +30 дней, +15 ГБ, можно активировать 10 раз.\n"
                 "ГБ = 0 — без ГБ. ГБ = ∞ или -1 — безлимит ГБ.\n"
                 "Можно своё слово-код: START30 30 15 10\nИли /cancel")
        if len(nums) != 3:
            send_msg(tg_id, "❌ Не понял формат.\n" + usage, admin_menu_kb())
            return True
        try:
            days = int(float(nums[0])) if re.fullmatch(r"\d+(\.\d+)?", nums[0]) else -1
            uses = int(float(nums[2])) if re.fullmatch(r"\d+(\.\d+)?", nums[2]) else -1
            if nums[1].lower() in ("∞", "inf", "-1", "безлимит"):
                gb, unlim = 0, 1
            elif re.fullmatch(r"\d+(\.\d+)?", nums[1]):
                gb, unlim = int(float(nums[1])), 0
            else:
                gb, unlim = -1, 0
        except Exception:
            days, gb, unlim, uses = -1, -1, 0, -1
        if not (0 <= days <= 3650 and 0 <= gb <= 100000 and 1 <= uses <= 999999) or (days == 0 and gb == 0 and not unlim):
            send_msg(tg_id, "❌ Числа не подходят (дни от 0, ГБ от 0, активации от 1, и хоть что-то должно даваться).\n" + usage, admin_menu_kb())
            return True
        code = code_input or generate_promo_code()
        promo = create_promo(code, days, gb, unlim, uses, created_by=tg_id)
        if not promo:
            send_msg(tg_id, f"❌ Промокод {code} уже существует. Придумай другой или /cancel", admin_menu_kb())
            return True
        send_msg(tg_id,
                 f"✅ Готов промокод:\n\n{code}\n\nЧто даёт: {promo_desc(days, gb * 1024, unlim)}\nАктиваций: {uses if uses < 999999 else '∞'}\n\n"
                 "Отправь этот код людям. Они введут его кнопкой «🎁 Промокод» в боте.",
                 kb([[("🎁 Промокоды", "admin_promo")], [("⬅️ Админка", "admin_menu")]]))
    set_state(tg_id, None)
    return True

def handle_message(msg):
    chat_id = msg.get("chat", {}).get("id")
    tg_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()
    username = msg.get("from", {}).get("username") or ""
    if chat_id is None or tg_id is None:
        return
    if text.startswith("/id"):
        _note = "\n👑 Админка — только у тебя." if is_admin(tg_id, username) else ""
        send_msg(chat_id, f"Твой Telegram ID: {tg_id}\nЮзернейм: @{username or '-'}{_note}")
        return
    if text.startswith("/cancel"):
        set_state(tg_id, None)
        send_msg(chat_id, "Отменено.", main_menu(tg_id, username))
        return
    if is_admin(tg_id, username) and handle_admin_text(tg_id, text):
        return
    if not text.startswith("/") and handle_user_text(tg_id, username, text):
        return
    if text.startswith("/start") or text.startswith("/help"):
        maybe_claim_admin(tg_id, username)
        is_new = get_or_create_user(tg_id, username).get("created_at", 0) >= int(time.time()) - 5
        user = get_or_create_user(tg_id, username)
        head = f"🔒 {SERVICE_NAME}\n\n"
        if is_new:
            head += f"🎁 Бесплатный пробник на {TRIAL_DAYS} дней активирован!\n"
        if user.get("banned"):
            head += "⛔ Твоя подписка заблокирована. Напиши поддержке.\n"
        elif not user_active(user):
            head += "⏰ Твой пробник истёк. Нажми «🎁 Промокод» и введи код, или напиши поддержке.\n"
        else:
            head += f"✅ Подписка активна до {fmt_date(user_expire(user))}.\n"
        head += "\nНажми «🚀 Получить подписку» — Happ сам подтянет серверы."
        send_photo(chat_id, "mascot", head, main_menu(tg_id, username))
        return
    # обычное сообщение -> меню
    get_or_create_user(tg_id, username)
    send_photo(chat_id, "mascot", "Выбери действие кнопками ниже 👇", main_menu(tg_id, username))

def handle_callback(cb):
    data = cb.get("data") or ""
    tg_id = cb.get("from", {}).get("id")
    chat_id = cb.get("message", {}).get("chat", {}).get("id", tg_id)
    username = cb.get("from", {}).get("username") or ""
    cb_id = cb.get("id")
    if tg_id is None:
        return
    user = get_or_create_user(tg_id, username)

    if data.startswith("admin_") or data.startswith("apromo_") or data.startswith("ext") or data.startswith("ban") or data.startswith("unban") or data.startswith("del_") or data.startswith("gb"):
        if not is_admin(tg_id, username):
            answer_cb(cb_id, "⛔ Только для админа")
            return

    if data == "back_menu":
        answer_cb(cb_id); set_state(tg_id, None); send_photo(chat_id, "mascot", "Главное меню 👇", main_menu(tg_id, username)); return

    if data in ("get_sub", "copy_link"):
        answer_cb(cb_id)
        if user.get("banned"):
            send_msg(chat_id, "⛔ Подписка заблокирована. Напиши поддержке.", main_menu(tg_id)); return
        if not user_active(user):
            send_msg(chat_id, f"⏰ Подписка истекла {fmt_date(user_expire(user))}. Пробник — {TRIAL_DAYS} дней. Нажми «🎁 Промокод» и введи код или напиши поддержке.", main_menu(tg_id, username)); return
        url = sub_url_for(user)
        if "ТВОЙ-СЕРВЕР" in url:
            send_msg(chat_id, "⚠️ Владелец ещё не настроил PUBLIC_BASE_URL на хостинге — ссылка пока неполная. Скажи админу сервиса.", main_menu(tg_id)); return
        send_msg(chat_id,
                 f"🔗 Твоя ссылка для Happ (действует до {fmt_date(user_expire(user))}):\n\n{url}\n\n"
                 "В Happ: Подписки → «+» → Ссылка → вставь → Обновить.\n"
                 "Ссылка персональная — не публикуй её публично.",
                 main_menu(tg_id))
        return

    if data == "qr":
        answer_cb(cb_id)
        if not user_active(user):
            send_msg(chat_id, "⏰ Подписка неактивна — QR недоступен. Активируй её кнопкой «🎁 Промокод» или напиши поддержке.", main_menu(tg_id, username)); return
        url = sub_url_for(user)
        if segno is None:
            send_msg(chat_id, f"QR недоступен на сервере (нет segno). Твоя ссылка:\n{url}", main_menu(tg_id)); return
        try:
            bio = io.BytesIO()
            segno.make(url, error="m").save(bio, kind="png", scale=8, border=2)
            tg_api("sendPhoto", {"chat_id": chat_id, "caption": "Сканируй в Happ: «+» → QR 📱"}, files={"photo": ("qr.png", bio.getvalue(), "image/png")})
        except Exception as e:
            send_msg(chat_id, f"Не удалось сделать QR ({e}). Ссылка:\n{url}", main_menu(tg_id))
        return

    if data == "status":
        answer_cb(cb_id); send_photo(chat_id, "mascot", status_text(user), main_menu(tg_id, username)); return
    if data == "howto":
        answer_cb(cb_id); send_photo(chat_id, "avatar", howto_text(), main_menu(tg_id, username)); return

    # --- промокод у обычного пользователя ---
    if data == "promo_menu":
        answer_cb(cb_id)
        send_photo(chat_id, "avatar",
                 "🎁 Промокод\n\n"
                 "Введи код, который дал админ. Промокод добавит тебе дни и/или гигабайты к подписке.\n"
                 "Один промокод можно активировать только один раз.\n\n"
                 "Нажми кнопку ниже и пришли код одним сообщением.",
                 kb([[("✅ Ввести промокод", "promo_enter")], [("🏠 Меню", "back_menu")]]))
        return
    if data == "promo_enter":
        answer_cb(cb_id)
        set_state(tg_id, "promo_redeem")
        send_msg(chat_id,
                 "✏️ Пришли промокод одним сообщением, например:\nBZI-AB12CD34\n\n"
                 "Писать можно маленькими буквами — бот сам поймёт. Отмена: кнопка «🏠 Меню» или /cancel",
                 kb([[("🏠 Меню", "back_menu")]]))
        return

    # --- admin ---
    if data == "admin_menu":
        answer_cb(cb_id); send_photo(chat_id, "avatar", "👑 Админка", admin_menu_kb()); return
    if data == "admin_me":
        answer_cb(cb_id)
        me_kb = kb([
            [("➕5 дней себе", f"ext5_{tg_id}"), ("➕30 дней себе", f"ext30_{tg_id}")],
            [("🎁 +5 ГБ себе", f"gb5_{tg_id}"), ("🎁 +15 ГБ себе", f"gb15_{tg_id}")],
            [("🎁 +30 ГБ себе", f"gb30_{tg_id}"), ("🎁 ГБ без лимита ∞", f"gb0_{tg_id}")],
            [("🏠 Админка", "admin_menu")],
        ])
        send_photo(chat_id, "mascot", "👤 Ты — админ, но и пользователь:\n\n" + status_text(user) + "\n\nКнопками ниже добавляй себе время и гигабайты.", me_kb); return
    if data.startswith("gbmenu_"):
        answer_cb(cb_id)
        m = re.match(r"gbmenu_(\d+)", data)
        if not m:
            return
        target = int(m.group(1))
        con = db(); row = con.execute("SELECT * FROM users WHERE tg_id=?", (target,)).fetchone(); con.close()
        if not row:
            send_msg(chat_id, "Пользователь не найден.", admin_menu_kb()); return
        u = dict(row)
        gb_kb = kb([
            [("➕5 дней", f"ext5_{target}"), ("➕30 дней", f"ext30_{target}")],
            [("🎁 +5 ГБ", f"gb5_{target}"), ("🎁 +15 ГБ", f"gb15_{target}")],
            [("🎁 +30 ГБ", f"gb30_{target}"), ("🎁 Без лимита ∞", f"gb0_{target}")],
            [("✏️ Установить «использовано»", f"gbset_{target}"), ("♻️ Сброс использованного", f"gbreset_{target}")],
            [("👥 Пользователи", "admin_users")],
        ])
        send_photo(chat_id, "avatar",
                 f"👤 @{u['username'] or '-'} (id={u['tg_id']})\n"
                 f"Истекает: {fmt_date(user_expire(u))}\n{traffic_text(u)}\n\n"
                 "Что дать этому человеку?", gb_kb); return
    if data.startswith("gb") and not data.startswith("gbmenu"):
        m = re.match(r"gb(5|15|30|0|reset|set)_(\d+)", data)
        if not m:
            answer_cb(cb_id); return
        act, target = m.group(1), int(m.group(2))
        if act == "set":
            answer_cb(cb_id, "Пришли число ГБ")
            set_state(tg_id, f"setused_{target}")
            send_msg(chat_id,
                     f"✏️ Сколько ГБ «использовано» у пользователя {target}? Пришли одним сообщением число, например: 2.5\nОтмена: /cancel",
                     kb([[("↩️ К пользователю", f"gbmenu_{target}")]]))
            return
        answer_cb(cb_id, "Готово")
        con = db(); row = con.execute("SELECT * FROM users WHERE tg_id=?", (target,)).fetchone()
        if row:
            u = dict(row)
            if act == "reset":
                con.execute("UPDATE users SET used_mb=0 WHERE tg_id=?", (target,))
            elif act == "0":
                con.execute("UPDATE users SET traffic_limit_mb=0 WHERE tg_id=?", (target,))
            else:
                add_mb = int(act) * 1024
                cur = u.get("traffic_limit_mb")
                if cur is not None and int(cur) == 0:
                    pass  # уже без лимита
                else:
                    con.execute("UPDATE users SET traffic_limit_mb=? WHERE tg_id=?",
                                (int(cur if cur is not None else 15360) + add_mb, target))
            con.commit()
            row = con.execute("SELECT * FROM users WHERE tg_id=?", (target,)).fetchone()
        con.close()
        if row:
            send_msg(chat_id, f"✅ Готово. Теперь у {target}:\n{traffic_text(dict(row))}\nИстекает: {fmt_date(user_expire(dict(row)))}",
                     kb([[("↩️ К пользователю", f"gbmenu_{target}")]]))
            if target != tg_id:
                send_msg(target, f"🔔 Админ обновил твой трафик/время: {traffic_text(dict(row))}, до {fmt_date(user_expire(dict(row)))}", main_menu(target))
        return
    if data == "admin_stats":
        answer_cb(cb_id)
        con = db()
        total = con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        rows = con.execute("SELECT * FROM users").fetchall()
        con.close()
        active = sum(1 for r in rows if user_active(dict(r)))
        cache = get_cache()
        cats = cache.get("cats") or {}
        upd = fmt_date(cache.get("updated_at")) if cache.get("updated_at") else "ещё не загружались"
        send_photo(chat_id, "avatar",
                 f"📊 {SERVICE_NAME}\nПользователей: {total} (активных: {active})\n"
                 f"Серверы: ⚡ Автоподбор {len(cats.get('auto') or [])} · 🛡 Антиглушилка {len(cats.get('glue') or [])} · ▶️ YouTube {len(cats.get('youtube') or [])} · 🔒 DE {len(cats.get('de') or [])}\n"
                 f"По странам: 🇳🇱 {len(cats.get('nl') or [])} · 🇫🇮 {len(cats.get('fi') or [])} · 🇵🇱 {len(cats.get('pl') or [])} · 🇫🇷 {len(cats.get('fr') or [])} · 🇬🇧 {len(cats.get('gb') or [])} · 🇸🇪 {len(cats.get('se') or [])} · 🇺🇸 {len(cats.get('us') or [])}\n"
                 f"Всего групп с серверами: {len([k for k, v in cats.items() if v])}\n"
                 f"Обновлено: {upd}\nРучных серверов: {len(manual_servers())}",
                 admin_menu_kb()); return
    if data == "admin_refresh":
        answer_cb(cb_id, "Обновляю…")
        threading.Thread(target=refresh_servers, daemon=True).start()
        send_msg(chat_id, "🔄 Обновление серверов запущено в фоне (пара минут). Проверь статистику чуть позже.", admin_menu_kb()); return
    if data == "admin_users":
        answer_cb(cb_id)
        con = db(); rows = con.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 10").fetchall(); con.close()
        if not rows:
            send_msg(chat_id, "Пользователей пока нет.", admin_menu_kb()); return
        lines = ["👥 Последние пользователи:"]
        btns = []
        for r in rows:
            u = dict(r)
            lines.append(f"• @{u['username'] or '-'} id={u['tg_id']} — до {fmt_date(user_expire(u))}, {traffic_text(u)}{' ⛔' if u.get('banned') else ''}")
            btns.append([("➕5 дней", f"ext5_{u['tg_id']}"), ("➕30 дней", f"ext30_{u['tg_id']}")])
            btns.append([("🎁 ГБ / время", f"gbmenu_{u['tg_id']}"),
                         (("✅ Разбан" if u.get("banned") else "🚫 Бан"), f"{'unban' if u.get('banned') else 'ban'}_{u['tg_id']}")])
        btns.append([("🏠 Админка", "admin_menu")])
        send_msg(chat_id, "\n".join(lines) + "\n\nКнопки под каждым: продлить дни или 🎁 ГБ/время (добавить гигабайты, безлимит, установить «использовано»).", kb(btns)); return
    if data.startswith("ext") or data.startswith("ban_") or data.startswith("unban_"):
        answer_cb(cb_id, "Готово")
        m = re.match(r"(ext5|ext30|ban|unban)_(\d+)", data)
        if not m:
            return
        act, target = m.group(1), int(m.group(2))
        con = db()
        if act in ("ext5", "ext30"):
            days = 5 if act == "ext5" else 30
            row = con.execute("SELECT * FROM users WHERE tg_id=?", (target,)).fetchone()
            if row:
                base = max(user_expire(dict(row)), int(time.time()))
                con.execute("UPDATE users SET extend_until=?, banned=0 WHERE tg_id=?", (base + days * 86400, target))
        elif act == "ban":
            con.execute("UPDATE users SET banned=1 WHERE tg_id=?", (target,))
        else:
            con.execute("UPDATE users SET banned=0 WHERE tg_id=?", (target,))
        con.commit(); con.close()
        send_msg(chat_id, f"✅ Действие {act} выполнено для {target}", admin_menu_kb())
        send_msg(target, "🔔 Твоя подписка обновлена админом. Нажми «🚀 Получить подписку» в боте.", main_menu(target))
        return
    if data == "admin_add":
        answer_cb(cb_id); set_state(tg_id, "add_server")
        send_msg(chat_id, "➕ Пришли vless:// ссылку серверa одним сообщением. Он добавится в «BZI Автоподбор» и «BZI Антиглушилка». Отмена: /cancel", admin_menu_kb()); return
    if data == "admin_servers":
        answer_cb(cb_id)
        man = manual_servers()
        if not man:
            send_msg(chat_id, "Ручных серверов нет — сейчас работают только публичные списки.", admin_menu_kb()); return
        con = db(); rows = con.execute("SELECT id,link FROM manual_servers ORDER BY id").fetchall(); con.close()
        btns = [[(f"🗑 Удалить #{r['id']}", f"del_{r['id']}")] for r in rows]
        btns.append([("🏠 Админка", "admin_menu")])
        lines = "\n".join(f"#{r['id']}: {r['link'][:70]}…" for r in rows)
        send_msg(chat_id, lines, kb(btns)); return
    if data.startswith("del_"):
        answer_cb(cb_id, "Удалено")
        try:
            sid = int(data.split("_", 1)[1])
            con = db(); con.execute("DELETE FROM manual_servers WHERE id=?", (sid,)); con.commit(); con.close()
        except Exception:
            pass
        send_msg(chat_id, "✅ Сервер удалён.", admin_menu_kb()); return
    # --- промокоды в админке ---
    if data in ("admin_promo", "apromo_list"):
        answer_cb(cb_id); set_state(tg_id, None); admin_promo_view(chat_id); return
    if data == "apromo_new":
        answer_cb(cb_id); set_state(tg_id, None)
        new_kb = kb([
            [("+5 дней", "apromo_preset_d5"), ("+30 дней", "apromo_preset_d30")],
            [("+30 дней и +15 ГБ", "apromo_preset_d30g15"), ("+5 дней и +5 ГБ", "apromo_preset_d5g5")],
            [("Только +15 ГБ", "apromo_preset_g15"), ("30 дней + ГБ без лимита", "apromo_preset_d30unlim")],
            [("✏️ Свои настройки (текстом)", "apromo_custom")],
            [("⬅️ Промокоды", "admin_promo")],
        ])
        send_msg(chat_id, "➕ Создать промокод\n\nВыбери, что промокод будет давать человеку:", new_kb); return
    if data.startswith("apromo_preset_"):
        key = data[len("apromo_preset_"):]
        if key not in PROMO_PRESETS:
            answer_cb(cb_id, "Выбери кнопками ниже"); return
        answer_cb(cb_id)
        days, gb, unlim = PROMO_PRESETS[key]
        set_state(tg_id, f"promo_uses:{days}:{gb}:{unlim}")
        uses_kb = kb([
            [("1 раз", "apromo_use_1"), ("10 раз", "apromo_use_10")],
            [("100 раз", "apromo_use_100"), ("Без лимита ∞", "apromo_use_999999")],
            [("⬅️ Назад", "apromo_new")],
        ])
        send_msg(chat_id, f"Что даст: {promo_desc(days, gb * 1024, unlim)}\n\nСколько раз можно активировать этот промокод? (1 раз = только один человек)", uses_kb); return
    if data.startswith("apromo_use_"):
        answer_cb(cb_id, "Создаю промокод…")
        mode = get_state(tg_id) or ""
        m = re.fullmatch(r"promo_uses:(\d+):(\d+):(\d+)", mode)
        try:
            max_uses = int(data[len("apromo_use_"):])
        except Exception:
            max_uses = 0
        if not m or max_uses not in (1, 10, 100, 999999):
            set_state(tg_id, None)
            send_msg(chat_id, "⚠️ Что-то сбилось. Создай промокод заново кнопками.", kb([[("🎁 Промокоды", "admin_promo")]])); return
        days, gb, unlim = int(m.group(1)), int(m.group(2)), int(m.group(3))
        code = generate_promo_code()
        promo = create_promo(code, days, gb, unlim, max_uses, created_by=tg_id)
        set_state(tg_id, None)
        if not promo:
            send_msg(chat_id, "❌ Не получилось создать код (такой уже есть?). Попробуй ещё раз.", kb([[("🎁 Промокоды", "admin_promo")]])); return
        send_msg(chat_id,
                 f"✅ Готов промокод:\n\n{code}\n\nЧто даёт: {promo_desc(days, gb * 1024, unlim)}\nАктиваций: {'∞' if max_uses >= 999999 else max_uses}\n\n"
                 "Отправь этот код людям. Они введут его кнопкой «🎁 Промокод» в боте.",
                 kb([[("🎁 Список промокодов", "apromo_list")], [("🏠 Админка", "admin_menu")]])); return
    if data == "apromo_custom":
        answer_cb(cb_id); set_state(tg_id, "promo_custom")
        send_msg(chat_id,
                 "✏️ Свои настройки одним сообщением:\n\n30 15 10\n\n"
                 "Это значит: +30 дней, +15 ГБ, можно активировать 10 раз.\n"
                 "ГБ = 0 — без ГБ. ГБ = ∞ или -1 — безлимит ГБ.\n"
                 "Можно своё слово-код: START30 30 15 10\n\nОтмена: /cancel",
                 kb([[("⬅️ Промокоды", "admin_promo")]])); return
    m_promo = re.fullmatch(r"apromo_(tog|del)_(\d+)", data or "")
    if m_promo:
        answer_cb(cb_id, "Готово")
        act, pid = m_promo.group(1), int(m_promo.group(2))
        con = db()
        if act == "tog":
            con.execute("UPDATE promos SET active=1-active WHERE id=?", (pid,))
        else:
            con.execute("DELETE FROM promo_uses WHERE promo_id=?", (pid,))
            con.execute("DELETE FROM promos WHERE id=?", (pid,))
        con.commit(); con.close()
        admin_promo_view(chat_id); return
    if data == "admin_broadcast":
        answer_cb(cb_id); set_state(tg_id, "broadcast")
        send_msg(chat_id, "📣 Пришли одним сообщением текст рассылки всем пользователям. Отмена: /cancel", admin_menu_kb()); return

    answer_cb(cb_id)
    send_msg(chat_id, "Выбери действие кнопками ниже 👇", main_menu(tg_id))

def telegram_loop():
    offset = 0
    print("[tg] polling started", flush=True)
    while True:
        try:
            r = tg_api("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]})
            if not r:
                time.sleep(3); continue
            for upd in r.get("result") or []:
                try:
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as e:
                    print(f"[tg] update error: {e}", flush=True)
        except Exception as e:
            print(f"[tg] loop error: {e}", flush=True)
            time.sleep(5)

def main():
    init_db()
    bootstrap_needed = False  # админ — только ADMIN_USERNAME, первый /start админа не назначает
    start_http()
    if DISABLE_TELEGRAM or not BOT_TOKEN:
        print(f"[app] Telegram отключён (DISABLE_TELEGRAM={DISABLE_TELEGRAM}, токен задан: {bool(BOT_TOKEN)}). Работает только сервер подписки.", flush=True)
    else:
        threading.Thread(target=telegram_loop, daemon=True).start()
    threading.Thread(target=refresh_loop, daemon=True).start()
    print(f"[app] Админка только у @{ADMIN_USERNAME}", flush=True)
    print(f"[app] {SERVICE_NAME} запущен. Публичный URL: {PUBLIC_BASE_URL or 'не задан (поставь PUBLIC_BASE_URL)'}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
