-- Windows 单用户收藏库。每个新连接均须启用外键；时间均为 UTC Unix 秒。
PRAGMA foreign_keys = ON;
BEGIN TRANSACTION;

CREATE TABLE IF NOT EXISTS items (
    item_id              INTEGER PRIMARY KEY,
    platform             TEXT NOT NULL DEFAULT 'unknown'
                         CHECK (platform IN ('douyin', 'bilibili', 'xiaohongshu', 'unknown')),
    content_type         TEXT NOT NULL DEFAULT 'unknown'
                         CHECK (content_type IN ('video', 'image_text', 'unknown')),
    title                TEXT,
    original_url         TEXT,
    -- 仅在作品和选择范围均已可靠识别时填值，例如带分P和起始秒的 B 站定位。
    -- 未确认的地址令 identity_key 为 NULL；原始分享文本始终写入 submissions。
    identity_key         TEXT UNIQUE,
    selected_part        INTEGER CHECK (selected_part IS NULL OR selected_part >= 1),
    start_seconds        INTEGER CHECK (start_seconds IS NULL OR start_seconds >= 0),
    watch_state          TEXT NOT NULL DEFAULT 'unwatched'
                         CHECK (watch_state IN ('unwatched', 'watching', 'watched')),
    last_position_seconds INTEGER CHECK (last_position_seconds IS NULL OR last_position_seconds >= 0),
    -- 首次收藏的收件时间；回放排序按 created_at、item_id 确定平局顺序。
    created_at           INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);

-- 保留已删除条目的收件回执和已保存文件，供后续同步校验和备份。
CREATE TABLE IF NOT EXISTS deleted_items (
    item_id INTEGER PRIMARY KEY REFERENCES items(item_id)
);

CREATE VIEW IF NOT EXISTS active_items AS
    SELECT i.* FROM items i
    WHERE NOT EXISTS (SELECT 1 FROM deleted_items d WHERE d.item_id=i.item_id);

-- 保存手动补充的作品页地址，同时保留最初的原分享链接。
CREATE TABLE IF NOT EXISTS item_details (
    item_id         INTEGER PRIMARY KEY REFERENCES items(item_id),
    source_url      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id   TEXT PRIMARY KEY NOT NULL CHECK (length(submission_id) = 36),
    source_seq      INTEGER NOT NULL UNIQUE CHECK (source_seq > 0),
    item_id         INTEGER NOT NULL REFERENCES items(item_id),
    raw_share_text  TEXT NOT NULL CHECK (length(raw_share_text) > 0),
    received_at     INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS submissions_by_item ON submissions(item_id);

-- 单收件箱、单消费端；只确认已按序持久化到此游标的整批数据。
CREATE TABLE IF NOT EXISTS sync_state (
    singleton       INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_seq        INTEGER NOT NULL DEFAULT 0 CHECK (last_seq >= 0)
);
INSERT OR IGNORE INTO sync_state (singleton, last_seq) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS jobs (
    job_id              INTEGER PRIMARY KEY,
    -- 调用方为每个明确意图产生稳定的键，网络重试使用同一键。
    request_key         TEXT NOT NULL UNIQUE CHECK (length(request_key) > 0),
    item_id             INTEGER NOT NULL REFERENCES items(item_id),
    kind                TEXT NOT NULL CHECK (kind IN ('resolve', 'import', 'record')),
    state               TEXT NOT NULL DEFAULT 'pending' CHECK (
        state IN ('pending', 'running', 'retry', 'needs_action', 'done', 'failed', 'cancelled')
    ),
    -- import 保存用户选中的本地文件位置；录制须由上层检查来源与作品授权再入队。
    input_path          TEXT,
    authorization_basis TEXT,
    attempt_count       INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    available_at        INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    lease_token         TEXT,
    lease_expires_at    INTEGER,
    last_error          TEXT,
    created_at          INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    CHECK (kind <> 'import' OR (input_path IS NOT NULL AND length(trim(input_path)) > 0)),
    CHECK (kind <> 'record' OR (authorization_basis IS NOT NULL AND length(trim(authorization_basis)) > 0)),
    CHECK (
        (state = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR (state <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)
    ),
    UNIQUE (item_id, job_id)
);

CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(state, available_at);

-- 只登记通过校验、已移入媒体目录的文件；每个产物任务最多发布一个文件。
-- 入库前检查相对路径在媒体根目录内。clip_* 是原视频中的区间，未知可留空。
CREATE TABLE IF NOT EXISTS media_files (
    media_id            INTEGER PRIMARY KEY,
    item_id             INTEGER NOT NULL REFERENCES items(item_id),
    job_id              INTEGER UNIQUE,
    coverage            TEXT NOT NULL CHECK (coverage IN ('full', 'clip')),
    relative_path       TEXT COLLATE NOCASE NOT NULL UNIQUE CHECK (length(trim(relative_path)) > 0),
    byte_size           INTEGER NOT NULL CHECK (byte_size > 0),
    duration_seconds    REAL CHECK (duration_seconds IS NULL OR duration_seconds > 0),
    clip_start_seconds  REAL CHECK (clip_start_seconds IS NULL OR clip_start_seconds >= 0),
    clip_end_seconds    REAL CHECK (clip_end_seconds IS NULL OR clip_end_seconds > 0),
    created_at          INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    CHECK (coverage = 'clip' OR (clip_start_seconds IS NULL AND clip_end_seconds IS NULL)),
    CHECK (clip_end_seconds IS NULL OR clip_start_seconds IS NULL OR clip_end_seconds > clip_start_seconds),
    FOREIGN KEY (item_id, job_id) REFERENCES jobs(item_id, job_id)
);

CREATE INDEX IF NOT EXISTS media_files_by_item ON media_files(item_id);
COMMIT;
