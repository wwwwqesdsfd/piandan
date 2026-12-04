"""Create and restore verified snapshots of the desktop collection (Python 3.8+)."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from itertools import zip_longest


DB_NAME = "library/library.sqlite"
INBOX_NAME = "inbox/inbox.sqlite"
MEDIA_PREFIX = "library/media/"
NAS_MEDIA_PREFIX = MEDIA_PREFIX + "nas/"
NAS_FOLDER = "NAS同步"
FORMAT = "personal-video-library/v1"
CHUNK = 1024 * 1024


def checked_path(path):
    path = Path(os.path.abspath(os.fspath(path)))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("路径包含符号链接或目录联接：{}".format(part))
    return path


def contained_in(path, parent):
    return path == parent or parent in path.parents


def regular_file(path):
    path = checked_path(path)
    if not path.is_file():
        raise ValueError("所需文件不存在：{}".format(path))
    return path


def validate_media_name(name):
    if not isinstance(name, str):
        raise ValueError("媒体相对路径无效")
    parts = name.split("/")
    if parts[0] == "nas" and len(parts) != 2:
        raise ValueError("NAS 同步媒体路径无效：{}".format(name))
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or re.search(r'[<>:"\\|?*\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()):
            raise ValueError("媒体相对路径无效：{}".format(name))
    return name


def media_data_path(data, snapshot_name):
    if snapshot_name.startswith(NAS_MEDIA_PREFIX):
        return data / NAS_FOLDER / snapshot_name[len(NAS_MEDIA_PREFIX):]
    return data / snapshot_name


def file_digest(path, output=None):
    digest = hashlib.sha256()
    size = 0
    with regular_file(path).open("rb") as src:
        before = os.fstat(src.fileno())
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            if output is not None:
                output.write(chunk)
        after = os.fstat(src.fileno())
    if size != before.st_size or size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
        raise ValueError("复制期间文件发生变化：{}".format(path))
    return {"bytes": size, "sha256": digest.hexdigest()}


def copy_file(src, dest, size, checksum=None):
    checked_path(dest).parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as output:
        actual = file_digest(src, output)
        if actual["bytes"] != size or (checksum is not None and actual["sha256"] != checksum):
            raise ValueError("文件大小或 SHA-256 校验失败：{}".format(src))
        output.flush()
        os.fsync(output.fileno())
    return actual


def open_snapshot(path):
    db = sqlite3.connect(regular_file(path).as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


@contextmanager
def freeze_writes(path):
    for suffix in ("-wal", "-shm", "-journal"):
        checked_path(str(path) + suffix)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=20)) as guard:
        guard.execute("BEGIN IMMEDIATE")
        yield


def copy_database(source_path, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(str(target))) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")


def inbox_info(inbox_path, library_path, local_seq):
    with closing(open_snapshot(inbox_path)) as inbox, closing(open_snapshot(library_path)) as local:
        if inbox.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("收件箱快照完整性检查失败")
        latest, acked, pending = inbox.execute(
            "SELECT coalesce(max(seq),0),coalesce(max(CASE WHEN acknowledged_at IS NOT NULL "
            "THEN seq END),0),count(raw_share_text) FROM inbox_submissions"
        ).fetchone()
        if not acked <= local_seq <= latest:
            raise ValueError("同机收件箱回执与桌面游标不一致，请核对数据根目录和备份")
        receipts = inbox.execute("SELECT seq,submission_id,payload_sha256 FROM inbox_submissions "
                                 "WHERE seq<=? ORDER BY seq", (local_seq,))
        shares = local.execute("SELECT source_seq,submission_id,raw_share_text FROM submissions ORDER BY source_seq")
        for receipt, share in zip_longest(receipts, shares):
            if (receipt is None or share is None or receipt[:2] != share[:2]
                    or hashlib.sha256(share[2].encode("utf-8")).hexdigest() != receipt[2]):
                raise ValueError("收件箱与桌面分享记录不匹配，请核对是否属于同一组设备")
        return {"latest_seq": latest, "acknowledged_through": acked, "pending": pending}


def snapshot_info(db_path):
    with closing(open_snapshot(db_path)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite 快照完整性检查失败")
        counts = {"items": db.execute("SELECT count(*) FROM items").fetchone()[0],
                  "submissions": db.execute("SELECT count(*) FROM submissions").fetchone()[0]}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_items'").fetchone():
            counts["items"] -= db.execute("SELECT count(*) FROM deleted_items").fetchone()[0]
        cursor = db.execute("SELECT last_seq FROM sync_state WHERE singleton=1").fetchone()
        if not cursor:
            raise ValueError("快照缺少同步游标")
        counts["last_seq"] = cursor[0]
        media = {}
        query = ("SELECT m.relative_path,m.byte_size,j.request_key FROM media_files m "
                 "LEFT JOIN jobs j ON j.job_id=m.job_id")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_deletions'").fetchone():
            # Keep receipt metadata, while honoring deletion requests in this snapshot.
            query += (" WHERE NOT EXISTS (SELECT 1 FROM media_deletions d "
                      "WHERE d.media_id=m.media_id AND d.relative_path=m.relative_path)")
        for name, size, key in db.execute(query):
            key_match = re.fullmatch(r"import/\d+/(?:full|clip)/([a-f0-9]{64})/(\d+)", key or "")
            expected_hash = key_match.group(1) if key_match else None
            if key_match and int(key_match.group(2)) != size:
                raise ValueError("数据库中的导入任务与文件大小不一致")
            media[MEDIA_PREFIX + validate_media_name(name)] = (size, expected_hash)
    return counts, media


def owned_stage(parent, prefix):
    return Path(tempfile.mkdtemp(dir=str(parent), prefix=prefix))


def remove_stage(stage, parent):
    if not stage.exists():
        return
    if checked_path(stage).parent != checked_path(parent):
        raise ValueError("暂存目录位置异常，已保留：{}".format(stage))
    for directory, folders, files in os.walk(str(stage), followlinks=False):
        for child in folders + files:
            checked_path(Path(directory) / child)
    shutil.rmtree(str(stage))


def create(data_dir, backup_dir):
    data = checked_path(data_dir)
    dest = checked_path(backup_dir)
    source_db = regular_file(data / DB_NAME)
    source_inbox = checked_path(data / INBOX_NAME)
    if contained_in(dest, data / "library") or contained_in(dest, data / "inbox"):
        raise ValueError("快照目录不能位于正在使用的 library 或 inbox 目录内")
    if contained_in(dest, data / NAS_FOLDER):
        raise ValueError("快照目录不能位于正在使用的 NAS 同步目录内")
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    final = dest / ("snapshot-" + stamp.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:10])
    stage = owned_stage(dest, ".pvl-creating-")
    try:
        snapshot_db = stage / DB_NAME
        inbox_state = None
        entries = {}
        # Desktop and inbox transactions never nest in the sync client. Hold the desktop
        # lock first, briefly freeze the inbox for both DB snapshots, then release its lock.
        with freeze_writes(source_db):
            if source_inbox.exists():
                with freeze_writes(regular_file(source_inbox)):
                    copy_database(source_db, snapshot_db)
                    copy_database(source_inbox, stage / INBOX_NAME)
            else:
                copy_database(source_db, snapshot_db)
            counts, media = snapshot_info(snapshot_db)
            entries[DB_NAME] = file_digest(snapshot_db)
            if (stage / INBOX_NAME).exists():
                inbox_state = inbox_info(stage / INBOX_NAME, snapshot_db, counts["last_seq"])
                entries[INBOX_NAME] = file_digest(stage / INBOX_NAME)
            (snapshot_db.parent / "media").mkdir()
            for name, (size, checksum) in media.items():
                entries[name] = copy_file(media_data_path(data, name), stage / name, size, checksum)
        manifest = {"format": FORMAT, "created_utc": stamp.isoformat(),
                    "library": counts, "inbox": inbox_state, "files": entries}
        with (stage / "manifest.json").open("x", encoding="utf-8") as dst:
            json.dump(manifest, dst, ensure_ascii=False, indent=2, sort_keys=True)
            dst.write("\n")
            dst.flush()
            os.fsync(dst.fileno())
        if final.exists():
            raise ValueError("目标快照已存在")
        stage.rename(final)
        return final
    finally:
        remove_stage(stage, dest)


def read_manifest(snapshot):
    file = regular_file(snapshot / "manifest.json")
    with file.open(encoding="utf-8") as src:
        manifest = json.load(src)
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("快照格式不受支持")
    entries = manifest.get("files")
    if not isinstance(entries, dict) or DB_NAME not in entries:
        raise ValueError("缺少数据库校验清单")
    names = set()
    for name, spec in entries.items():
        if name not in (DB_NAME, INBOX_NAME):
            if not name.startswith(MEDIA_PREFIX):
                raise ValueError("快照中包含非媒体路径")
            validate_media_name(name[len(MEDIA_PREFIX):])
        if (name.casefold() in names or not isinstance(spec, dict)
                or type(spec.get("bytes")) is not int or spec["bytes"] <= 0
                or not isinstance(spec.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", spec["sha256"])):
            raise ValueError("快照校验清单无效")
        names.add(name.casefold())
    return manifest


def restore(data_dir, backup_dir):
    root = checked_path(data_dir)
    snapshot = checked_path(backup_dir)
    if contained_in(root, snapshot) or contained_in(snapshot, root):
        raise ValueError("恢复目录不能与快照目录重叠")
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise ValueError("恢复目标必须不存在或为空目录；请选择另一个数据目录")
    if root == root.parent:
        raise ValueError("请选择独立的数据目录")
    manifest = read_manifest(snapshot)
    entries = manifest["files"]
    root.parent.mkdir(parents=True, exist_ok=True)
    stage = owned_stage(root.parent, ".pvl-restoring-")
    try:
        staged_db = stage / DB_NAME
        spec = entries[DB_NAME]
        copy_file(snapshot / DB_NAME, staged_db, spec["bytes"], spec["sha256"])
        counts, media = snapshot_info(staged_db)
        expected = set(media) | {DB_NAME}
        local_inbox = None
        if INBOX_NAME in entries:
            spec = entries[INBOX_NAME]
            copy_file(snapshot / INBOX_NAME, stage / INBOX_NAME, spec["bytes"], spec["sha256"])
            local_inbox = inbox_info(stage / INBOX_NAME, staged_db, counts["last_seq"])
            expected.add(INBOX_NAME)
        if (counts != manifest.get("library") or set(entries) != expected
                or local_inbox != manifest.get("inbox")):
            raise ValueError("快照中的数据库记录与校验清单不符")
        (stage / "library/media").mkdir()
        (stage / "library/pending").mkdir()
        for name, (size, imported_hash) in media.items():
            spec = entries[name]
            if size != spec["bytes"] or (imported_hash and imported_hash != spec["sha256"]):
                raise ValueError("媒体清单与数据库记录不符：{}".format(name))
            copy_file(snapshot / name, media_data_path(stage, name), size, spec["sha256"])
        # Windows cannot replace an existing empty directory. rmdir refuses any directory
        # that acquired contents while verification ran; rollback preserves an empty target.
        exists = checked_path(root).exists()
        if exists:
            root.rmdir()
        try:
            stage.rename(root)
        except OSError:
            if exists:
                root.mkdir(exist_ok=True)
            raise
        return counts
    finally:
        remove_stage(stage, root.parent)


def main():
    parser = argparse.ArgumentParser(description="备份或恢复桌面收藏库、同步游标和已登记媒体。")
    parts = parser.add_subparsers(dest="action", required=True)
    for operation, help_text in (("create", "新建完整快照"), ("restore", "恢复至空目录")):
        sub = parts.add_parser(operation, help=help_text)
        sub.add_argument("--data-dir", required=True, type=Path, help="启动器的数据根目录")
        sub.add_argument("--backup-dir", required=True, type=Path,
                         help="创建时填快照父目录；恢复时填具体快照目录")
    args = parser.parse_args()
    try:
        if args.action == "create":
            result = create(args.data_dir, args.backup_dir)
            print("快照已保存：{}".format(result))
            if (result / INBOX_NAME).is_file():
                print("已包括桌面收藏库、已登记媒体和同机收件箱（含待交付分享、回执）。")
            else:
                print("已包括桌面收藏库和已登记媒体。远端收件箱单独保管。")
            print("配对令牌及尚未完成的媒体导入未纳入快照。")
        else:
            counts = restore(args.data_dir, args.backup_dir)
            print("已恢复 {} 条收藏、{} 次分享，同步游标为 {}。".format(
                counts["items"], counts["submissions"], counts["last_seq"]))
            if (args.data_dir / INBOX_NAME).is_file():
                print("已恢复同机收件箱。启动后会生成新配对令牌，请让手机重新配对。")
            else:
                print("请重新配对原收件箱。若远端已确认位置更靠后，请查找更新快照以找回缺失区间。")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, "操作未完成：{}\n".format(exc))


if __name__ == "__main__":
    main()
