import base64
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from flask import Flask, Response, abort, g, jsonify, redirect, request, send_file
from PIL import Image
from werkzeug.exceptions import HTTPException


ROOT = Path(__file__).resolve().parent
MAX_PNG = 300 * 1024
MAX_SIDE = 4096
MAX_PIXELS = 4_000_000
SESSION_TTL = 12 * 60 * 60
OAUTH_TTL = 10 * 60
TRANSITIONS = {
    "pending": {"approved", "rejected", "deleted"},
    "approved": {"hidden", "deleted"},
    "rejected": {"pending", "deleted"},
    "hidden": {"approved", "deleted"},
}
QQ_NUMBER = re.compile(r"[1-9][0-9]{4,10}")
# 本地演示模式自带的名单：10000 管理员、10001 测试 A、10002 测试 B
DEMO_ROSTER = frozenset({"10000", "10001", "10002"})
DANMAKU_LIMIT = 1
DANMAKU_PHRASES = {
    "happy": "新婚快乐，百年好合！",
    "together": "愿你们并肩看遍世界！",
    "daily": "把平凡的日子过成诗！",
    "joy": "愿你们天天有糖，常常有笑！",
    "forever": "白头偕老，岁岁相伴！",
    "home": "一屋两人，三餐四季！",
    "cheers": "为你们的幸福干杯！",
    "mutual": "愿你们永远是彼此的偏爱！",
}


def parse_roster(text):
    # 名单文件一行一个 QQ 号，空行和 # 开头的注释行忽略。其余内容一律报错：
    # 宁可启动失败，也不要把时间戳之类的数字悄悄当成 QQ 号放进来。
    numbers, bad = set(), []
    for number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if QQ_NUMBER.fullmatch(line):
            numbers.add(line)
        else:
            bad.append(number)
    if bad:
        shown = "、".join(map(str, bad[:5]))
        raise ValueError(f"第 {shown} 行不是 QQ 号（共 {len(bad)} 行有问题）")
    return numbers


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def qq_request(endpoint, params):
    opener = build_opener(NoRedirects)
    url = f"https://graph.qq.com/oauth2.0/{endpoint}?{urlencode(params)}"
    with opener.open(url, timeout=10) as response:
        payload = response.read(16384).decode("utf-8").strip()
    if payload.startswith("callback(") or payload.startswith("callback ("):
        payload = payload[payload.index("(") + 1:payload.rindex(")")].strip()
    if payload.startswith("{"):
        value = json.loads(payload)
        if isinstance(value, dict):
            return value
        raise ValueError("Unexpected QQ response")
    return {key: values[0] for key, values in parse_qs(payload).items()}


def qq_openid(app_id, app_key, callback, code):
    token = qq_request("token", {
        "grant_type": "authorization_code",
        "client_id": app_id,
        "client_secret": app_key,
        "code": code,
        "redirect_uri": callback,
        "fmt": "json",
    }).get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("QQ did not return an access token")
    identity = qq_request("me", {"access_token": token, "fmt": "json"})
    openid = identity.get("openid")
    if str(identity.get("client_id")) != app_id or not isinstance(openid, str) or not openid:
        raise ValueError("QQ did not verify this application's OpenID")
    return openid


def city_reader(path):
    if not path:
        return None
    import maxminddb

    reader = maxminddb.open_database(path)
    if "City" not in reader.metadata().database_type:
        raise RuntimeError("GEOIP_DB 必须指向城市级 MMDB")
    return reader


def lookup_city(reader, raw_ip):
    if not reader or not raw_ip:
        return None
    try:
        ip = ipaddress.ip_address(raw_ip)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return None
        names = (reader.get(str(ip)) or {}).get("city", {}).get("names", {})
        return names.get("zh-CN") or names.get("en")
    except ValueError:
        return None


def entry(row):
    if row is None:
        return None
    key = row["drawing_key"]
    raw_strokes = row["strokes_json"] if "strokes_json" in row.keys() else None
    strokes = None
    if raw_strokes:
        try:
            strokes = json.loads(raw_strokes)
        except ValueError:
            strokes = None
    return {
        "id": row["id"], "name": row["name"], "uid": row["uid"],
        "city": row["city"] or "", "years": row["years"], "msg": row["message"],
        "date": row["created_at"], "status": row["status"], "pick": bool(row["picked"]),
        "rejectReason": row["reject_reason"], "revision": row["revision"],
        "draw": ({"url": f"/api/drawings/{key}.png",
                  "w": row["drawing_width"], "h": row["drawing_height"]} if key else None),
        "strokes": strokes,
    }


def now_drawing(value):
    if not isinstance(value, str) or not value.startswith("data:image/png;base64,"):
        abort(400, "画作必须为 PNG。")
    encoded = value.split(",", 1)[1]
    if len(encoded) > 4 * ((MAX_PNG + 2) // 3):
        abort(413, "画作不能超过 300 KiB。")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_PNG:
            abort(413, "画作不能超过 300 KiB。")
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as source:
            width, height = source.size
            if max(width, height) > MAX_SIDE or width * height > MAX_PIXELS:
                abort(400, "画作尺寸过大。")
            source.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as source:
            pixels = source.convert("RGBA")
        if not pixels.getchannel("A").getbbox():
            abort(400, "画作没有可见内容。")
        # Re-encode the decoded pixels so ancillary data is never stored.
        clean = Image.frombytes("RGBA", pixels.size, pixels.tobytes())
        output = io.BytesIO()
        clean.save(output, format="PNG", optimize=True)
        if output.tell() > MAX_PNG:
            abort(413, "画作不能超过 300 KiB。")
        return output.getvalue(), width, height
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        abort(400, "无法读取这张 PNG 画作。")


def initialize_schema(db):
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")
    with db:
        db.executescript("BEGIN IMMEDIATE;\n" + schema)
        if "strokes_json" not in {row[1] for row in db.execute("PRAGMA table_info(signatures)")}:
            db.execute("ALTER TABLE signatures ADD COLUMN strokes_json TEXT")
        # 旧版本曾在 claims 里存过明文 QQ 号。库和网页都从不读这一列，启动时整表重建把它抹掉。
        if "qq_number" in {row[1] for row in db.execute("PRAGMA table_info(claims)")}:
            db.execute("""
                CREATE TABLE claims_hash_only (
                    qq_hash TEXT PRIMARY KEY,
                    owner_key TEXT NOT NULL UNIQUE REFERENCES accounts (owner_key),
                    created_at TEXT NOT NULL
                )
            """)
            db.execute("""
                INSERT INTO claims_hash_only (qq_hash, owner_key, created_at)
                SELECT qq_hash, owner_key, created_at FROM claims
            """)
            db.execute("DROP TABLE claims")
            db.execute("ALTER TABLE claims_hash_only RENAME TO claims")
        danmaku_columns = {row[1] for row in db.execute("PRAGMA table_info(danmaku)")}
        if "archived" not in danmaku_columns:
            db.execute("""
                ALTER TABLE danmaku ADD COLUMN archived INTEGER NOT NULL DEFAULT 0
                CHECK (archived IN (0, 1))
            """)
            db.execute("""
                UPDATE danmaku SET archived = 1
                WHERE id NOT IN (SELECT MIN(id) FROM danmaku GROUP BY owner_key)
            """)
        if "updated_at" not in danmaku_columns:
            db.execute("ALTER TABLE danmaku ADD COLUMN updated_at TEXT")
        # The legacy table-level UNIQUE also matched archived phrases.
        if any(row[3] == "u" for row in db.execute("PRAGMA index_list(danmaku)")):
            db.execute("""
                CREATE TABLE danmaku_editable (
                    id INTEGER PRIMARY KEY,
                    owner_key TEXT NOT NULL REFERENCES accounts (owner_key),
                    phrase_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT,
                    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1))
                )
            """)
            db.execute("""
                INSERT INTO danmaku_editable (id, owner_key, phrase_id, created_at, updated_at, archived)
                SELECT id, owner_key, phrase_id, created_at, updated_at, archived FROM danmaku
            """)
            db.execute("DROP TABLE danmaku")
            db.execute("ALTER TABLE danmaku_editable RENAME TO danmaku")
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS danmaku_one_per_account
            ON danmaku (owner_key) WHERE archived = 0
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS danmaku_recent
            ON danmaku (COALESCE(updated_at, created_at) DESC, id DESC) WHERE archived = 0
        """)


def sanitize_strokes(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        abort(400, "画作笔迹格式无效。")
    raw_strokes = value.get("strokes")
    if not isinstance(raw_strokes, list) or not 1 <= len(raw_strokes) <= 80:
        abort(400, "画作笔迹数量无效。")
    clean_strokes = []
    total_points = 0
    for stroke in raw_strokes:
        if not isinstance(stroke, list) or not stroke:
            continue
        clean_pts = []
        for pt in stroke:
            if not isinstance(pt, dict):
                continue
            x = pt.get("x")
            y = pt.get("y")
            if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                continue
            if not (-2.0 <= x <= 2.0 and -2.0 <= y <= 2.0):
                continue
            clean_pts.append({"x": round(float(x), 4), "y": round(float(y), 4)})
            total_points += 1
            if total_points > 2500:
                abort(400, "画作笔迹点数过多。")
        if clean_pts:
            clean_strokes.append(clean_pts)
    if not clean_strokes:
        return None
    raw_color = value.get("color", "#FFFFFF")
    color = raw_color.strip().upper() if isinstance(raw_color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", raw_color.strip()) else "#FFFFFF"
    raw_width = value.get("strokeWidth", 3.4)
    if isinstance(raw_width, bool) or not isinstance(raw_width, (int, float)):
        stroke_width = 3.4
    else:
        stroke_width = round(float(max(1.0, min(20.0, raw_width))), 2)
    encoded = json.dumps({"color": color, "strokeWidth": stroke_width, "strokes": clean_strokes}, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 96 * 1024:
        abort(413, "画作笔迹数据过大。")
    return encoded


def create_app(overrides=None):
    app = Flask(__name__, static_folder=None)
    app.config.from_mapping(
        DATA_DIR=os.environ.get("SIGNWALL_DATA_DIR", ""),
        QQ_APP_ID=os.environ.get("QQ_APP_ID", ""),
        QQ_APP_KEY=os.environ.get("QQ_APP_KEY", ""),
        QQ_REDIRECT_URI=os.environ.get("QQ_REDIRECT_URI", ""),
        GEOIP_DB=os.environ.get("GEOIP_DB", ""),
        TRUSTED_PROXY_IP=os.environ.get("TRUSTED_PROXY_IP", ""),
        ROSTER=os.environ.get("SIGNWALL_ROSTER", ""),
        LOCAL_DEMO=os.environ.get("SIGNWALL_LOCAL_DEMO") == "1",
        MAX_CONTENT_LENGTH=512 * 1024,
    )
    app.config.update(overrides or {})
    config = app.config
    default_dir = ROOT / "data" / ("demo" if config["LOCAL_DEMO"] else "live")
    data_dir = Path(config["DATA_DIR"] or default_dir)
    config["DB_PATH"] = str(data_dir / "signwall.sqlite3")
    drawings_dir = data_dir / "drawings"
    drawings_dir.mkdir(parents=True, exist_ok=True)
    secret_path = data_dir / "ownership.key"
    if not secret_path.exists():
        if (data_dir / "signwall.sqlite3").exists():
            raise RuntimeError("找不到 ownership.key，请从与数据库同一份的备份恢复")
        with secret_path.open("xb") as file:
            file.write(secrets.token_bytes(32))
    ownership_key = secret_path.read_bytes()
    if len(ownership_key) != 32:
        raise RuntimeError("ownership.key 无效，请从备份恢复")

    # 名单在内存里以哈希匹配。之后留在内存里的、写进数据库的都只有哈希。
    roster_key = hmac.new(ownership_key, b"roster", hashlib.sha256).digest()
    roster = {"mtime": None, "hashes": frozenset(), "count": 0}

    def qq_hash(qq):
        return hmac.new(roster_key, qq.encode("ascii"), hashlib.sha256).hexdigest()

    def load_roster():
        path = config["ROSTER"]
        try:
            mtime = os.stat(path).st_mtime_ns
            numbers = parse_roster(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            if roster["mtime"] is None:
                raise RuntimeError(f"读不了水友群名单 {path}：{error}") from error
            # 服务运行中名单被改坏了：继续用上一版，等下一次核对时再试
            app.logger.warning("Roster file unreadable, keeping the previous copy: %s", error)
            return
        roster.update(mtime=mtime, hashes=frozenset(map(qq_hash, numbers)), count=len(numbers))
        app.logger.info("Roster loaded: %d QQ numbers", roster["count"])

    if config["ROSTER"]:
        load_roster()
    elif config["LOCAL_DEMO"]:
        roster.update(mtime=-1, count=len(DEMO_ROSTER),
                      hashes=frozenset(map(qq_hash, DEMO_ROSTER)))

    def roster_hashes():
        # 核对时顺手看一眼文件有没有变，改名单不用重启服务
        if config["ROSTER"]:
            try:
                if os.stat(config["ROSTER"]).st_mtime_ns != roster["mtime"]:
                    load_roster()
            except OSError:
                pass
        return roster["hashes"]
    callback = urlsplit(config["QQ_REDIRECT_URI"])
    qq_ready = all(config[key] for key in ("QQ_APP_ID", "QQ_APP_KEY", "QQ_REDIRECT_URI"))
    if qq_ready and (callback.scheme != "https" or not callback.hostname or
                     callback.username or callback.path != "/auth/qq/callback" or
                     callback.query or callback.fragment):
        raise RuntimeError("QQ_REDIRECT_URI 必须为已注册域名下的 HTTPS /auth/qq/callback 地址")
    public_origin = f"{callback.scheme}://{callback.netloc}" if qq_ready else None
    allowed_hosts = {"localhost", "127.0.0.1", "::1"}
    if public_origin:
        allowed_hosts.add(callback.hostname)
    reader = city_reader(config["GEOIP_DB"])
    trusted_proxy = config["TRUSTED_PROXY_IP"]
    if trusted_proxy:
        trusted_proxy = str(ipaddress.ip_address(trusted_proxy))

    def connect():
        db = sqlite3.connect(data_dir / "signwall.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    db = connect()
    try:
        db.execute("PRAGMA journal_mode = WAL")
        initialize_schema(db)
    finally:
        db.close()

    def database():
        if "db" not in g:
            g.db = connect()
        return g.db

    @app.teardown_appcontext
    def close_database(_error):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @contextmanager
    def write():
        db = database()
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    sessions = {}
    states = {}
    lock = Lock()
    session_name = "signwall_session"
    state_name = "signwall_qq_state"

    def owner_key(namespace, uid):
        return hmac.new(ownership_key, f"{namespace}\0{uid}".encode(), hashlib.sha256).hexdigest()

    def prune(records):
        now = time.monotonic()
        for key in [key for key, value in records.items() if value["expires"] <= now]:
            del records[key]

    def local_request():
        return (request.remote_addr in {"127.0.0.1", "::1"}
                and urlsplit(request.host_url).hostname in {"localhost", "127.0.0.1", "::1"}
                and not qq_ready)

    def secure_cookie():
        return public_origin is not None and request.host.lower() == callback.netloc.lower()

    def sign_in(response, owner):
        # owner 为 None 表示只读访客：有会话、能看，但不能写，也不记账号码
        token = secrets.token_urlsafe(32)
        if owner is not None:
            now = utc_now()
            with write() as db:
                db.execute("""
                    INSERT INTO accounts (owner_key, first_seen, last_seen) VALUES (?, ?, ?)
                    ON CONFLICT (owner_key) DO UPDATE SET last_seen = excluded.last_seen
                """, (owner, now, now))
        with lock:
            prune(sessions)
            sessions.pop(request.cookies.get(session_name), None)
            sessions[token] = {"owner": owner, "expires": time.monotonic() + SESSION_TTL,
                               "verify_after": 0, "verify_misses": 0}
        response.set_cookie(session_name, token, max_age=SESSION_TTL,
                            httponly=True, samesite="Lax", secure=secure_cookie())
        return response

    def session():
        with lock:
            token = request.cookies.get(session_name)
            value = sessions.get(token)
            if value and value["expires"] > time.monotonic():
                return value
            sessions.pop(token, None)
        return None

    def is_admin(owner=None):
        # 每次都查库，所以移除管理员后对方立刻失去权限，不用等会话过期
        if owner is None:
            value = g.session
            if not value:
                return False
            owner = value["owner"]
        if owner is None:
            return False
        return database().execute("SELECT 1 FROM admins WHERE owner_key = ?",
                                  (owner,)).fetchone() is not None

    def user(admin=False):
        value = g.session
        if not value:
            abort(401, "请先登录。")
        if admin and not is_admin():
            abort(403, "需要管理员权限。")
        return value["owner"]

    def can_write(owner):
        # 「谁可以填写」只由这里决定：在水友群名单里核对过 QQ 号的账号，或者管理员。
        # 管理员由现任管理员添加，不一定在群里，所以不用再核对。
        if owner is None:
            return False
        db = database()
        return (db.execute("SELECT 1 FROM claims WHERE owner_key = ?", (owner,)).fetchone() is not None
                or is_admin(owner))

    def writer():
        owner = user()
        if not can_write(owner):
            abort(403, "访客只能浏览，不能填写祝福。" if owner is None else "核对 QQ 号之后才能填写祝福。")
        return owner

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400, "请求内容无效。")
        return data

    @app.before_request
    def check_request():
        if urlsplit(request.host_url).hostname not in allowed_hosts:
            abort(400, "网站地址无效。")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected = public_origin if secure_cookie() else request.host_url.rstrip("/")
            if request.headers.get("Origin") != expected:
                abort(403, "请求来源无效。")
        g.session = session()

    @app.after_request
    def privacy_headers(response):
        if request.endpoint in {"login_art", "static_asset"} and response.status_code in {200, 304}:
            # Public static assets do not identify visitors.
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description), error.code

    STATIC_DIR = (ROOT / "static").resolve()
    STATIC_MIMES = {
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".json": "application/json; charset=utf-8",
    }

    @app.get("/")
    def home():
        return send_file(ROOT / "index.html")

    @app.get("/static/login-bg.jpg")
    def login_art():
        # 路径写死，不接收用户输入，因此不存在路径穿越的问题
        return send_file(ROOT / "static" / "login-bg.jpg", mimetype="image/jpeg", max_age=86400)


    @app.get("/static/wall/<path:filename>", defaults={"directory": "wall"})
    @app.get("/static/vendor/three/<path:filename>", defaults={"directory": "vendor/three"})
    def static_asset(filename, directory):
        root = (STATIC_DIR / directory).resolve()
        target = (root / filename).resolve()
        if root not in target.parents or not target.is_file():
            abort(404)
        mime = STATIC_MIMES.get(target.suffix.lower())
        if not mime:
            abort(404)
        return send_file(target, mimetype=mime, max_age=86400)

    @app.get("/auth/qq")
    def qq_login():
        if not qq_ready or not secure_cookie():
            return redirect("/?login=unavailable")
        state = secrets.token_urlsafe(32)
        with lock:
            prune(states)
            states.pop(request.cookies.get(state_name), None)
            states[state] = {"expires": time.monotonic() + OAUTH_TTL}
        params = {"response_type": "code", "client_id": config["QQ_APP_ID"],
                  "redirect_uri": config["QQ_REDIRECT_URI"], "state": state}
        response = redirect("https://graph.qq.com/oauth2.0/authorize?" + urlencode(params))
        response.set_cookie(state_name, state, max_age=OAUTH_TTL, httponly=True,
                            samesite="Lax", secure=True)
        return response

    @app.get("/auth/qq/callback")
    def qq_callback():
        state = request.args.get("state", "")
        code = request.args.get("code", "")
        cookie = request.cookies.get(state_name, "")
        response = redirect("/?login=failed")
        if qq_ready and secure_cookie() and state and state == cookie:
            with lock:
                prune(states)
                allowed = states.pop(state, None)
            if allowed and code:
                try:
                    openid = qq_openid(config["QQ_APP_ID"], config["QQ_APP_KEY"],
                                      config["QQ_REDIRECT_URI"], code)
                    owner = owner_key(f"qq:{config['QQ_APP_ID']}", openid)
                    # 第一次登录还没核对 QQ 号，先去核对页；核对过的直接进墙
                    response = sign_in(redirect("/#/wall" if can_write(owner) else "/#/verify"), owner)
                except (URLError, OSError, ValueError):
                    pass
        response.delete_cookie(state_name, secure=True, httponly=True, samesite="Lax")
        return response

    @app.post("/api/dev/login")
    def dev_login():
        if not config["LOCAL_DEMO"] or not local_request():
            abort(404)
        account = body().get("account")
        if account not in ("guest-a", "guest-b", "admin"):
            abort(400, "未知的测试账号。")
        owner = owner_key("local-demo", account)
        if account == "admin":
            with write() as db:
                db.execute("INSERT OR IGNORE INTO admins (owner_key, note, created_at) VALUES (?, '本地测试账号', ?)",
                           (owner, utc_now()))
        return sign_in(jsonify(ok=True), owner)

    @app.post("/api/guest")
    def guest_login():
        # 任何人都可以以访客身份进来看；访客没有账号码，写接口会一律拒绝
        return sign_in(jsonify(ok=True), None)

    @app.post("/api/verify")
    def verify_qq():
        # QQ 互联不返回 QQ 号，所以由本人填一次，服务端拿哈希去名单里对。
        # 对上就把这个账号记进 claims，以后登录不用再填；对不上什么都不记。
        owner = user()
        if owner is None:
            abort(403, "访客不能核对 QQ 号，请先用 QQ 登录。")
        if can_write(owner):
            # 已经核对过（或是管理员）的账号再填一次只是走个过场，填什么都不记、不比对
            return jsonify(ok=True)
        qq = body().get("qq")
        if not isinstance(qq, str) or not QQ_NUMBER.fullmatch(qq.strip()):
            abort(400, "请输入 5–11 位的 QQ 号，只填数字。")
        qq = qq.strip()
        value = g.session
        with lock:
            wait = value["verify_after"] - time.monotonic()
            if wait > 0:
                abort(429, f"试得有点快，请 {int(wait) + 1} 秒后再试。")
        digest = qq_hash(qq)
        if digest not in roster_hashes():
            # 一个会话里连着输错会越来越慢，别人没法拿程序一个个试号
            with lock:
                value["verify_misses"] += 1
                value["verify_after"] = time.monotonic() + min(60, 2 ** max(0, value["verify_misses"] - 5))
            abort(403, "这个 QQ 号不在水友群名单里。请检查有没有输错；如果确实在群里，请联系管理员。")
        with write() as db:
            if db.execute("SELECT 1 FROM claims WHERE qq_hash = ?", (digest,)).fetchone():
                abort(403, "这个 QQ 号已经被另一个账号核对过了。如果这确实是你的号，请联系管理员。")
            try:
                db.execute("INSERT INTO claims (qq_hash, owner_key, created_at) VALUES (?, ?, ?)",
                           (digest, owner, utc_now()))
            except sqlite3.IntegrityError:
                # 同一个账号同时发了两个不同的号：先到的那条算数，后到的不重复认领
                abort(403, "这个账号已经核对过了，刷新页面即可。")
        app.logger.info("Account verified against the roster")
        return jsonify(ok=True)

    @app.post("/api/logout")
    def logout():
        with lock:
            sessions.pop(request.cookies.get(session_name), None)
        response = jsonify(ok=True)
        response.delete_cookie(session_name, secure=secure_cookie(), httponly=True, samesite="Lax")
        return response

    def account_by_code(code):
        # 识别码 = 账号码的前 12 位，只是给人抄写用的简写
        row = database().execute("SELECT owner_key FROM accounts WHERE substr(owner_key, 1, 12) = ?",
                                 (code,)).fetchone()
        if row is None:
            abort(404, "没有找到这个账号。请让对方先登录一次，再把他页面上的识别码发给你。")
        return row["owner_key"]

    @app.post("/api/admin/role")
    def admin_role():
        # 管理员之间靠 12 位识别码互相添加、移除。对方必须至少登录过一次。
        me = user(admin=True)
        data = body()
        code, grant = data.get("code"), data.get("admin")
        if (not isinstance(code, str) or len(code) != 12 or type(grant) is not bool):
            abort(400, "请填写 12 位识别码。")
        code = code.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{12}", code):
            abort(400, "识别码格式不对。")
        target = account_by_code(code)
        if target == me:
            abort(400, "不能移除自己的管理员身份。")
        with write() as db:
            if grant:
                db.execute("INSERT OR IGNORE INTO admins (owner_key, note, created_at) VALUES (?, '管理员添加', ?)",
                           (target, utc_now()))
            else:
                db.execute("DELETE FROM admins WHERE owner_key = ?", (target,))
        return jsonify(ok=True)

    @app.post("/api/admin/claim")
    def admin_claim():
        # 有人的 QQ 号被别人抢先核对了：管理员粘贴本人的识别码，删掉抢注的那条，
        # 本人在核对页重新填一次就恢复了。本人的签名不受影响。
        user(admin=True)
        data = body()
        code, revoke = data.get("code"), data.get("revoke")
        if (not isinstance(code, str) or len(code) != 12 or revoke is not True):
            abort(400, "请填写 12 位识别码。")
        code = code.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{12}", code):
            abort(400, "识别码格式不对。")
        target = account_by_code(code)
        with write() as db:
            removed = db.execute("DELETE FROM claims WHERE owner_key = ?", (target,)).rowcount
        return jsonify(ok=True, removed=removed)

    def own_signature(db, owner):
        return db.execute("SELECT * FROM signatures WHERE owner_key = ?", (owner,)).fetchone()

    def current_undo(db):
        return db.execute("""
            SELECT l.*, s.name, s.status FROM moderation_log l
            JOIN signatures s ON s.id = l.signature_id
            WHERE l.id = (SELECT MAX(id) FROM moderation_log)
                AND l.action = 'status' AND s.status <> 'deleted'
                AND s.revision = l.revision_after
        """).fetchone()

    def log_change(db, row, action, note):
        db.execute("""
            INSERT INTO moderation_log
                (signature_id, action, note, created_at, prior_status, prior_reason, revision_after)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (row["id"], action, note, utc_now(), row["status"], row["reject_reason"],
              row["revision"] + 1))

    @app.get("/api/state")
    def state():
        # 登没登录都带上这两个环境标记，前端据此决定显示哪些按钮
        meta = dict(qqEnabled=qq_ready and secure_cookie(),
                    localDemo=config["LOCAL_DEMO"] and local_request())
        if not g.session:
            return jsonify(loggedIn=False, canWrite=False, **meta)
        db = database()
        owner = g.session["owner"]
        admin = is_admin()
        scope = "status <> 'deleted'" if admin else "status = 'approved'"
        rows = db.execute(f"SELECT * FROM signatures WHERE {scope} ORDER BY created_at DESC, id")
        mine = own_signature(db, owner) if owner else None
        audit = []
        admins = []
        undo = None
        if admin:
            audit = [{"action": row["action"], "targetId": row["signature_id"],
                      "note": row["note"], "at": row["created_at"]} for row in db.execute(
                          "SELECT * FROM moderation_log ORDER BY id DESC LIMIT 200")]
            row = current_undo(db)
            if row:
                undo = {"id": row["id"], "name": row["name"], "to": row["status"]}
            admins = [{"code": item["owner_key"][:12], "name": item["name"] or "", "at": item["created_at"]}
                     for item in db.execute("""
                        SELECT a.owner_key, a.created_at, s.name FROM admins a
                        LEFT JOIN signatures s ON s.owner_key = a.owner_key AND s.status <> 'deleted'
                        ORDER BY a.created_at, a.owner_key
                     """)]
        return jsonify(loggedIn=True, isAdmin=admin, entries=[entry(row) for row in rows],
                       mine=entry(mine) if mine and mine["status"] != "deleted" else None,
                        audit=audit, undo=undo, canWrite=can_write(owner),
                       code=owner[:12] if owner else None, admins=admins, **meta)

    def own_danmaku(db, owner):
        if owner is None:
            return None
        return db.execute(
            "SELECT id, phrase_id FROM danmaku WHERE owner_key = ? AND archived = 0", (owner,)
        ).fetchone()

    def danmaku_feed(db, owner):
        recent = [
            {"id": row["id"], "text": DANMAKU_PHRASES[row["phrase_id"]]}
            for row in db.execute("""
                SELECT id, phrase_id FROM danmaku WHERE archived = 0
                ORDER BY COALESCE(updated_at, created_at) DESC, id DESC LIMIT 60
            """)
            if row["phrase_id"] in DANMAKU_PHRASES
        ]
        own = own_danmaku(db, owner)
        mine = {"id": own["id"], "text": DANMAKU_PHRASES.get(own["phrase_id"])} if own else None
        return dict(
            options=[{"id": key, "text": text} for key, text in DANMAKU_PHRASES.items()],
            limit=DANMAKU_LIMIT, sent=[own["phrase_id"]] if own else [],
            recent=recent, mine=mine,
        )

    @app.get("/api/danmaku")
    def read_danmaku():
        # 登录页顶部也飘弹幕，所以没登录的人也能读；写接口仍然要核对过
        value = g.session
        owner = value["owner"] if value else None
        db = database()
        db.execute("BEGIN")
        return jsonify(danmaku_feed(db, owner))

    @app.route("/api/danmaku", methods=["POST", "PUT"])
    def save_danmaku():
        with write() as db:
            owner = writer()
            phrase = body().get("phrase")
            if not isinstance(phrase, str) or phrase not in DANMAKU_PHRASES:
                abort(400, "请从预设祝福中选择一句。")
            own = own_danmaku(db, owner)
            if own and own["phrase_id"] == phrase:
                return jsonify(danmaku_feed(db, owner))
            if request.method == "PUT":
                if not own:
                    abort(404, "还没有可修改的祝福弹幕。")
                db.execute(
                    "UPDATE danmaku SET phrase_id = ?, updated_at = ? WHERE id = ?",
                    (phrase, utc_now(), own["id"]),
                )
            else:
                if own:
                    abort(409, "每个账号只能发送一条弹幕。")
                db.execute(
                    "INSERT INTO danmaku (owner_key, phrase_id, created_at) VALUES (?, ?, ?)",
                    (owner, phrase, utc_now()),
                )
            result = danmaku_feed(db, owner)
            result["posted"] = result["mine"]
        return jsonify(result), 200 if own else 201

    def remove_file(key):
        if key:
            try:
                (drawings_dir / f"{key}.png").unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Could not remove an unreferenced drawing file")

    @app.put("/api/mine")
    def save_signature():
        owner = writer()
        data = body()
        fields = {}
        for field, limit in (("name", 24), ("uid", 20), ("msg", 500)):
            value = data.get(field, "")
            if not isinstance(value, str) or len(value.strip()) > limit:
                abort(400, "请检查昵称、UID 或祝福的长度。")
            fields[field] = value.strip()
        years = data.get("years", 0)
        if type(years) is not int or not 0 <= years <= 40 or not fields["name"]:
            abort(400, "请填写昵称，陪伴年数须为 0–40 的整数。")
        edit_revision = data.get("revision")
        if edit_revision is not None and type(edit_revision) is not int:
            abort(400, "签名版本无效。")
        mode = data.get("drawingMode", "keep")
        if mode not in ("keep", "replace", "remove"):
            abort(400, "画作操作无效。")
        replacement = now_drawing(data.get("drawing")) if mode == "replace" else None
        replacement_strokes = sanitize_strokes(data.get("drawingStrokes")) if mode == "replace" else None
        ip = request.remote_addr
        if trusted_proxy and ip == trusted_proxy:
            ip = request.headers.get("X-Real-IP")
        city = lookup_city(reader, ip)
        new_key = None
        obsolete_key = None
        try:
            with write() as db:
                existing = own_signature(db, owner)
                active = existing if existing and existing["status"] != "deleted" else None
                if edit_revision != (active["revision"] if active else None):
                    abort(409, "签名已更新。请刷新后再修改。")
                key, width, height, strokes_json = (
                    active["drawing_key"], active["drawing_width"],
                    active["drawing_height"], active["strokes_json"]
                ) if active else (None, None, None, None)
                if mode != "keep":
                    obsolete_key = key
                    key, width, height, strokes_json = None, None, None, None
                if len(fields["msg"]) < 4 and key is None and replacement is None:
                    abort(400, "请写至少四个字，或者留下一幅手绘。")
                if replacement is not None:
                    png, width, height = replacement
                    strokes_json = replacement_strokes
                    key = new_key = secrets.token_hex(16)
                    with (drawings_dir / f"{key}.png").open("xb") as file:
                        file.write(png)
                now = utc_now()
                signature_id = existing["id"] if existing else secrets.token_hex(16)
                values = (fields["name"], fields["uid"], city, years, fields["msg"],
                          key, width, height, strokes_json)
                if existing:
                    db.execute("""
                        UPDATE signatures SET name = ?, uid = ?, city = ?, years = ?, message = ?,
                            drawing_key = ?, drawing_width = ?, drawing_height = ?, strokes_json = ?,
                            status = 'pending', picked = 0, reject_reason = '', revision = revision + 1,
                            updated_at = ?
                        WHERE id = ?
                    """, (*values, now, signature_id))
                else:
                    db.execute("""
                        INSERT INTO signatures
                            (name, uid, city, years, message, drawing_key, drawing_width, drawing_height,
                             strokes_json, status, created_at, updated_at, id, owner_key)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """, (*values, now, now, signature_id, owner))
                saved = entry(own_signature(db, owner))
        except Exception:
            remove_file(new_key)
            raise
        remove_file(obsolete_key)
        return jsonify(saved), 200 if active else 201

    def erase(db, row):
        db.execute("""
            UPDATE signatures SET name = '', uid = '', city = NULL, years = 0, message = '',
                drawing_key = NULL, drawing_width = NULL, drawing_height = NULL, strokes_json = NULL,
                status = 'deleted', picked = 0, reject_reason = '', revision = revision + 1,
                updated_at = ? WHERE id = ?
        """, (utc_now(), row["id"]))

    @app.delete("/api/mine")
    def delete_signature():
        owner = writer()
        revision = body().get("revision")
        with write() as db:
            row = own_signature(db, owner)
            if not row or row["status"] == "deleted":
                abort(404, "找不到这条签名。")
            if type(revision) is not int or row["revision"] != revision:
                abort(409, "签名已更新。请刷新后再删除。")
            erase(db, row)
        remove_file(row["drawing_key"])
        return jsonify(ok=True)

    @app.get("/api/drawings/<key>.png")
    def drawing(key):
        owner = user()
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            abort(404)
        row = database().execute(
            "SELECT owner_key, status FROM signatures WHERE drawing_key = ?", (key,)
        ).fetchone()
        if row is None or (row["status"] != "approved" and row["owner_key"] != owner
                           and not is_admin()):
            abort(404)
        path = drawings_dir / f"{key}.png"
        try:
            return Response(path.read_bytes(), mimetype="image/png")
        except FileNotFoundError:
            abort(404)

    @app.post("/api/admin/review")
    def review():
        user(admin=True)
        data = body()
        action = data.get("action")
        target = data.get("status")
        reason = data.get("reason", "")
        items = data.get("items")
        if (action not in ("status", "pick") or
            action == "status" and not isinstance(target, str) or
            not isinstance(reason, str) or len(reason) > 100 or
            not isinstance(items, list) or not 1 <= len(items) <= 2000):
            abort(400, "审核请求无效。")
        if len(items) > 1 and (action != "status" or target != "approved"):
            abort(400, "批量操作只支持通过。")
        removed = []
        with write() as db:
            for item in items:
                if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                        or type(item.get("revision")) is not int):
                    abort(400, "审核目标无效。")
                row = db.execute("SELECT * FROM signatures WHERE id = ?", (item["id"],)).fetchone()
                if not row or row["revision"] != item["revision"]:
                    abort(409, "有签名已更新，请刷新后再审核。")
                if action == "pick":
                    if row["status"] != "approved":
                        abort(409, "只有已上墙的签名可以设为精选。")
                    db.execute("""
                        UPDATE signatures SET picked = 1 - picked, revision = revision + 1,
                            updated_at = ? WHERE id = ?
                    """, (utc_now(), row["id"]))
                    log_change(db, row, "pick", "取消精选" if row["picked"] else "设为精选")
                    continue
                if target not in TRANSITIONS.get(row["status"], set()):
                    abort(409, "当前状态不允许执行此操作。")
                note = (reason.strip() or "未说明原因") if target == "rejected" else ""
                if target == "deleted":
                    erase(db, row)
                    removed.append(row["drawing_key"])
                else:
                    db.execute("""
                        UPDATE signatures SET status = ?, reject_reason = ?, revision = revision + 1,
                            updated_at = ? WHERE id = ?
                    """, (target, note, utc_now(), row["id"]))
                log_change(db, row, "status", f"{row['status']} → {target}" + (f"（{note}）" if note else ""))
        for key in removed:
            remove_file(key)
        return jsonify(count=len(items))

    @app.post("/api/admin/undo")
    def undo_review():
        user(admin=True)
        operation_id = body().get("id")
        with write() as db:
            operation = current_undo(db)
            if not operation or operation["id"] != operation_id:
                abort(409, "这次审核操作已无法撤销。")
            row = db.execute("SELECT * FROM signatures WHERE id = ?",
                             (operation["signature_id"],)).fetchone()
            db.execute("""
                UPDATE signatures SET status = ?, reject_reason = ?, revision = revision + 1,
                    updated_at = ? WHERE id = ?
            """, (operation["prior_status"], operation["prior_reason"], utc_now(), row["id"]))
            log_change(db, row, "undo", f"{row['status']} → {operation['prior_status']}")
        return jsonify(ok=True)

    @app.get("/api/admin/export")
    def export():
        user(admin=True)
        db = database()
        rows = db.execute("SELECT * FROM signatures WHERE status <> 'deleted' ORDER BY created_at")
        audit = db.execute("""
            SELECT signature_id, action, note, created_at FROM moderation_log ORDER BY id
        """)
        response = jsonify(exportedAt=utc_now(), entries=[entry(row) for row in rows],
                           audit=[dict(row) for row in audit])
        response.headers["Content-Disposition"] = "attachment; filename=signwall.json"
        return response

    return app


def admin_cli(app, argv):
    """在服务器上直接管理管理员，不通过网络、不需要任何密码。

    第一个管理员只能这样产生：让对方先 QQ 登录一次，拿到他页面上的 12 位识别码，
    再在服务器上跑 --grant-admin。之后的人可以由现任管理员在管理台里添加。
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="app.py", description="签绘墙管理员管理（直接读写服务器上的数据库）")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list-admins", action="store_true", help="列出当前所有管理员")
    group.add_argument("--grant-admin", metavar="识别码", help="把某个账号设为管理员")
    group.add_argument("--revoke-admin", metavar="识别码", help="取消某个账号的管理员身份")
    args = parser.parse_args(argv)

    db = sqlite3.connect(app.config["DB_PATH"], timeout=10)
    db.row_factory = sqlite3.Row
    try:
        if args.list_admins:
            rows = db.execute(
                "SELECT a.owner_key, a.note, a.created_at, s.name FROM admins a "
                "LEFT JOIN signatures s ON s.owner_key = a.owner_key "
                "ORDER BY a.created_at").fetchall()
            if not rows:
                print("现在还没有管理员。用 --grant-admin <识别码> 加第一个。")
                return 0
            print(f"共 {len(rows)} 位管理员：")
            for row in rows:
                print(f"  {row['owner_key'][:12]}　{row['name'] or '(还没填过签名)'}　"
                      f"{row['created_at'][:10]}　来源：{row['note']}")
            return 0

        code = (args.grant_admin or args.revoke_admin).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{12}", code):
            print("识别码是 12 位十六进制，形如 3f9a1c7b02de。")
            return 2
        row = db.execute("SELECT owner_key FROM accounts WHERE substr(owner_key, 1, 12) = ?",
                         (code,)).fetchone()
        if row is None:
            print(f"没有找到识别码 {code} 对应的账号。")
            print("让对方先用 QQ 登录一次——登录后在他「我的签名」页上能看到这 12 位识别码。")
            return 1
        owner = row["owner_key"]

        if args.grant_admin:
            db.execute("INSERT OR IGNORE INTO admins (owner_key, note, created_at) VALUES (?, '命令行添加', ?)",
                       (owner, utc_now()))
            db.commit()
            print(f"已把 {code} 设为管理员。对方刷新页面就能进管理台，不用重新登录。")
        else:
            changed = db.execute("DELETE FROM admins WHERE owner_key = ?", (owner,)).rowcount
            db.commit()
            print(f"已取消 {code} 的管理员身份。" if changed else f"{code} 本来就不是管理员。")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    # Werkzeug's access log would contain remote IPs and OAuth callback query strings.
    logging.getLogger("werkzeug").setLevel(logging.CRITICAL)
    # Only the app's own messages (roster size, verification results) reach the console.
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    app_logger.addHandler(logging.StreamHandler())
    application = create_app()
    if sys.argv[1:]:
        # 带参数=命令行管理管理员，不启动服务；不带参数=正常起服务
        raise SystemExit(admin_cli(application, sys.argv[1:]))
    application.run(host="127.0.0.1", port=int(os.environ.get("SIGNWALL_PORT", "8765")))
