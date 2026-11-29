CREATE TABLE IF NOT EXISTS signatures (
    id TEXT PRIMARY KEY,
    owner_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    uid TEXT NOT NULL DEFAULT '',
    city TEXT,
    years INTEGER NOT NULL CHECK (years BETWEEN 0 AND 40),
    message TEXT NOT NULL DEFAULT '',
    drawing_key TEXT UNIQUE,
    drawing_width INTEGER,
    drawing_height INTEGER,
    strokes_json TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'hidden', 'deleted')),
    picked INTEGER NOT NULL DEFAULT 0 CHECK (picked IN (0, 1)),
    reject_reason TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (drawing_key IS NULL AND drawing_width IS NULL AND drawing_height IS NULL)
        OR (drawing_key IS NOT NULL AND drawing_width > 0 AND drawing_height > 0)
    )
);

CREATE INDEX IF NOT EXISTS signature_wall ON signatures (status, created_at DESC);

CREATE TABLE IF NOT EXISTS moderation_log (
    id INTEGER PRIMARY KEY,
    signature_id TEXT NOT NULL REFERENCES signatures (id),
    action TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prior_status TEXT NOT NULL,
    prior_reason TEXT NOT NULL,
    revision_after INTEGER NOT NULL
);

-- 登录过的账号。这里存本站账号码（HMAC）和登录时间。
-- 管理员靠账号码的前 12 位（识别码）互相添加，所以要先在这里记一笔。
CREATE TABLE IF NOT EXISTS accounts (
    owner_key TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

-- 管理员名单。账号码即 signatures.owner_key，删除一行就收回管理权限。
CREATE TABLE IF NOT EXISTS admins (
    owner_key TEXT PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 核对过水友群名单的账号。只存哈希：qq_hash 用于查重，库里没有、也不需要明文 QQ 号。
-- 每个 QQ 号只能被一个账号认领，每个账号只能认领一个 QQ 号。
CREATE TABLE IF NOT EXISTS claims (
    qq_hash TEXT PRIMARY KEY,
    owner_key TEXT NOT NULL UNIQUE REFERENCES accounts (owner_key),
    created_at TEXT NOT NULL
);

-- 启动迁移会为 archived = 0 的记录建立按账号的唯一索引。
CREATE TABLE IF NOT EXISTS danmaku (
    id INTEGER PRIMARY KEY,
    owner_key TEXT NOT NULL REFERENCES accounts (owner_key),
    phrase_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1))
);
