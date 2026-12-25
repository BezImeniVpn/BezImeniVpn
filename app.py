#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MY VPN — Telegram-бот подписки в стиле KROT VPN (для Happ).

Один процесс = Telegram-бот (long polling) + HTTP-сервер подписки.
Зависимости: только стандартная библиотека Python (+ необязательно segno для QR).

Переменные окружения (см. .env.example):
  BOT_TOKEN          токен бота от @BotFather
  ADMIN_USERNAME     юзернейм админа без @ (по умолчанию Dur0vEbanatik — админка только у него)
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
ADMIN_USERNAME = (os.environ.get("ADMIN_USERNAME", "Dur0vEbanatik") or "Dur0vEbanatik").strip().lstrip("@").lower()
SERVICE_NAME = os.environ.get("SERVICE_NAME", "MY VPN").strip() or "MY VPN"
SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "").strip().lstrip("@")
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
]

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
    # Админка — только у @Dur0vEbanatik (ADMIN_USERNAME).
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
            c.get("pbk") or "", c["transport"], c.get("path") or "", c.get("host_header") or "")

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

def take_mixed(pool, n):
    pool = sorted(pool, key=pref)
    out, seen = [], set()
    def add(lst, lim):
        cnt = 0
        for c in lst:
            if cnt >= lim or len(out) >= n:
                break
            k = dedup_key(c)
            if k not in seen:
                seen.add(k); out.append(c); cnt += 1
    seg = max(1, n // 4)
    add([c for c in pool if c["security"] == "reality" and c["transport"] == "tcp"], seg)
    add([c for c in pool if c["transport"] in ("xhttp", "ws")], seg)
    add([c for c in pool if c["security"] == "tls" and c["transport"] == "tcp"], seg)
    add(pool, n)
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
    for key in ["igblack", "main", "reality", "bypass", "kort", "au1rxx", "kasnysys", "DE", "NL", "FI", "PL", "FR", "GB", "SE", "EE", "LV", "LT", "US"]:
        all_pool += alive.get(key, [])
    # Автовыбор: большой микс reality/tcp + xhttp/ws + tls
    auto = take_mixed(all_pool, 72)
    # При глушилках: ПРИОРИТЕТ — списки, протестированные внутри RU.
    # Порядок важен: сначала белые списки, потом мобильные, потом RU-SNI фронты kort.
    glue_seen = set(); glue = []
    def glue_add(c):
        k = dedup_key(c)
        if k not in glue_seen:
            glue_seen.add(k); glue.append(c)
    for key in ["igwhite", "igwhitecidr", "mobile"]:
        for c in alive.get(key, []):
            glue_add(c)
    # RU-SNI фронты kort — гарантированно часть лимита (под белые списки)
    for c in sorted(alive.get("kort", []), key=pref):
        if len(glue) >= 75:
            break
        glue_add(c)
    for c in alive.get("igblackmob", []):
        if len(glue) >= 90:
            break
        glue_add(c)
    for c in sorted(all_pool, key=pref):
        if len(glue) >= 90:
            break
        if c["transport"] in ("xhttp", "ws") or c["security"] == "tls":
            glue_add(c)
    # YouTube без рекламы: ближайшие страны NL/DE/FI/PL (+ RU-протестированные оттуда же)
    yt_pool = (alive.get("NL", []) + alive.get("DE", []) + alive.get("FI", []) + alive.get("PL", [])
               + [c for c in alive.get("igblack", []) if country_of(c) in ("NL", "DE", "FI", "PL")]
               + [c for c in alive.get("kasnysys", []) if country_of(c) in ("NL", "DE", "FI", "PL")])
    youtube = take_mixed(yt_pool, 60) if len(yt_pool) >= 10 else take_mixed(all_pool, 60)
    # DE усиленная защита: Германия, только Reality+TCP
    de_pool = ([c for c in alive.get("DE", []) if c["security"] == "reality" and c["transport"] == "tcp"]
               + [c for c in alive.get("igblack", []) if c["security"] == "reality" and c["transport"] == "tcp" and country_of(c) == "DE"]
               + [c for c in alive.get("kasnysys", []) if c["security"] == "reality" and c["transport"] == "tcp" and country_of(c) == "DE"])
    if len(de_pool) < 5:
        de_pool += [c for c in all_pool if country_of(c) == "DE" and c["security"] == "reality" and c["transport"] == "tcp"]
    de_seen, de = set(), []
    for c in sorted(de_pool, key=pref):
        k = dedup_key(c)
        if k not in de_seen:
            de_seen.add(k); de.append(c)
        if len(de) >= 36:
            break
    cache = {"updated_at": int(time.time()), "counts": raw_counts,
             "cats": {"auto": auto, "glue": glue[:90], "youtube": youtube, "de": de}}
    kv_set("servers_cache", json.dumps(cache))
    print(f"[sources] refreshed: {raw_counts} -> auto={len(auto)} glue={len(glue)} youtube={len(youtube)} de={len(de)}", flush=True)
    return cache

def get_cache():
    raw = kv_get("servers_cache")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {"updated_at": 0, "counts": {}, "cats": {"auto": [], "glue": [], "youtube": [], "de": []}}

def cache_stale(cache):
    return int(time.time()) - int(cache.get("updated_at") or 0) > 3 * 3600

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
                "profile-update-interval": "3",
                "subscription-userinfo": f"upload=0; download={_down}; total={_total}; expire={user_expire(user)}",
            }
            if SUPPORT_USERNAME:
                headers["support-url"] = f"https://t.me/{SUPPORT_USERNAME}"
            self._send(200, body, "application/json; charset=utf-8", headers)
            return
        # landing
        name = html.escape(SERVICE_NAME)
        page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>{name}</title><meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;background:#0f1115;color:#eee;max-width:640px;margin:40px auto;padding:0 16px;line-height:1.55}}
.card{{background:#171b22;border-radius:14px;padding:20px}}code{{background:#000;padding:2px 6px;border-radius:6px}}a{{color:#7cc4ff}}</style></head>
<body><div class="card"><h1>🔒 {name}</h1>
<p>Подписка для Happ выдаётся в Telegram-боте сервиса.</p>
<ol><li>Открой бота и нажми <b>«🚀 Получить подписку»</b> — новичкам даётся бесплатный пробник на {TRIAL_DAYS} дней.</li>
<li>Скопируй ссылку-подписку из бота.</li>
<li>В Happ: <b>Подписки → «+» → Ссылка</b> — вставь ссылку и обнови.</li></ol>
<p>Внутри: ⚡ BZI Автоподбор · 🛡 BZI Антиглушилка · ▶️ BZI YouTube без рекламы · 🔒 BZI Германия Про.</p>
</div></body></html>"""
        self._send(200, page, "text/html; charset=utf-8")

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
        rows.append([("👑 Админка (только ты)", "admin_menu")])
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
            "4) Выбери профиль: ⚡ BZI Автоподбор — обычно лучший; 🛡 BZI Антиглушилка — при белых списках/глушении мобильного интернета; ▶️ BZI YouTube без рекламы — для YouTube; 🔒 BZI Германия Про — Германия Reality.\n"
            "Автообновление подписки в Happ уже стоит на 3 часа.")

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
    send_msg(tg_id, msg, main_menu(tg_id, username))
    return True

def admin_promo_view(chat_id):
    con = db()
    rows = con.execute("SELECT * FROM promos ORDER BY id DESC LIMIT 20").fetchall()
    con.close()
    if not rows:
        send_msg(chat_id, "🎁 Промокоды\n\nПока нет ни одного промокода.\nНажми «➕ Создать промокод» ниже.",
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
        send_msg(chat_id, f"Твой Telegram ID: {tg_id}\nЮзернейм: @{username or '-'}\nАдминка в боте — только у @Dur0vEbanatik.")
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
        send_msg(chat_id, head, main_menu(tg_id, username))
        return
    # обычное сообщение -> меню
    get_or_create_user(tg_id, username)
    send_msg(chat_id, "Выбери действие кнопками ниже 👇", main_menu(tg_id, username))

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
        answer_cb(cb_id); set_state(tg_id, None); send_msg(chat_id, "Главное меню 👇", main_menu(tg_id, username)); return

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
        answer_cb(cb_id); send_msg(chat_id, status_text(user), main_menu(tg_id)); return
    if data == "howto":
        answer_cb(cb_id); send_msg(chat_id, howto_text(), main_menu(tg_id, username)); return

    # --- промокод у обычного пользователя ---
    if data == "promo_menu":
        answer_cb(cb_id)
        send_msg(chat_id,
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
        answer_cb(cb_id); send_msg(chat_id, "👑 Админка — только ты её видишь.", admin_menu_kb()); return
    if data == "admin_me":
        answer_cb(cb_id)
        me_kb = kb([
            [("➕5 дней себе", f"ext5_{tg_id}"), ("➕30 дней себе", f"ext30_{tg_id}")],
            [("🎁 +5 ГБ себе", f"gb5_{tg_id}"), ("🎁 +15 ГБ себе", f"gb15_{tg_id}")],
            [("🎁 +30 ГБ себе", f"gb30_{tg_id}"), ("🎁 ГБ без лимита ∞", f"gb0_{tg_id}")],
            [("🏠 Админка", "admin_menu")],
        ])
        send_msg(chat_id, "👤 Ты — админ, но и пользователь:\n\n" + status_text(user) + "\n\nКнопками ниже добавляй себе время и гигабайты.", me_kb); return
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
        send_msg(chat_id,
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
        send_msg(chat_id,
                 f"📊 {SERVICE_NAME}\nПользователей: {total} (активных: {active})\n"
                 f"Серверы в профилях: автоподбор {len(cats.get('auto') or [])}, глушилки {len(cats.get('glue') or [])}, YouTube {len(cats.get('youtube') or [])}, DE {len(cats.get('de') or [])}\n"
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
