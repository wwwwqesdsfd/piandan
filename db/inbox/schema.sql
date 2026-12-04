-- 私人收件箱：单用户、一个同步到电脑的收藏库。时间均为 UTC Unix 秒。
-- 每个新连接都须启用外键；同一版本的初始化脚本可重复执行。
PRAGMA foreign_keys = ON;
BEGIN TRANSACTION;

CREATE TABLE IF NOT EXISTS inbox_submissions (
    -- 删除或整理数据后也不能复用序号；拉取以 seq 升序分页。
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id   TEXT NOT NULL UNIQUE CHECK (length(submission_id) = 36),
    payload_sha256  TEXT NOT NULL CHECK (
        length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    raw_share_text  TEXT,
    received_at     INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    acknowledged_at INTEGER,
    CHECK (
        (acknowledged_at IS NULL AND raw_share_text IS NOT NULL AND length(raw_share_text) > 0)
        OR (acknowledged_at IS NOT NULL AND raw_share_text IS NULL)
    )
);

-- API 先校验小写标准 UUID；哈希按原始分享字符串的 UTF-8 字节计算。
-- 同 UUID、同哈希返回已有 seq；内容冲突由 API 报错，禁止以新正文覆盖旧提交。
-- 本地事务持久化后可累计 ACK，对已拉取行同时设置 acknowledged_at、清空正文。
-- 保留回执行，以便手机在响应丢失或电脑已确认后仍能安全重试。
COMMIT;
