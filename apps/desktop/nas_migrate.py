"""Move active videos to the configured NAS sync folder while 片单 is closed."""

import argparse
import hashlib
import os
import sqlite3
import stat
from pathlib import Path

from . import library, media, nas_numbers, nas_storage, nas_sync
from .service import instance_lock


CLEANUP = """CREATE TABLE IF NOT EXISTS nas_move_cleanup (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id),
    legacy_path TEXT NOT NULL,
    nas_path TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL
)"""
MEDIA_ROWS = """
    SELECT m.media_id,m.relative_path,m.byte_size,i.title,j.request_key,d.filename
    FROM media_files m JOIN active_items i ON i.item_id=m.item_id
    LEFT JOIN jobs j ON j.job_id=m.job_id LEFT JOIN nas_deliveries d ON d.media_id=m.media_id
"""


def _legacy_path(root, relative):
    path = Path(relative)
    if (path.anchor or not path.parts or ".." in path.parts or relative.startswith(nas_storage.NAS_PREFIX)
            or any(nas_sync.INVALID_COMPONENT.search(part) for part in path.parts)):
        raise ValueError("原视频路径无效")
    source = root / "media" / path
    if source != library.media_path(root, relative):
        raise ValueError("原视频路径包含链接")
    return source


def _target_path(root, destination, filename):
    if (Path(filename).name != filename or nas_sync.INVALID_COMPONENT.search(filename)
            or Path(filename).suffix.lower() not in media.FORMATS):
        raise ValueError("NAS 同步目录的文件名无效")
    relative = nas_storage.NAS_PREFIX + filename
    target = destination / filename
    if target != library.media_path(root, relative):
        raise ValueError("NAS 同步目录的文件包含链接")
    return relative, target


def _plain_file(path, byte_size):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or nas_sync.is_link(info) or info.st_size != byte_size):
        raise ValueError("视频的类型或大小与入库记录不符")
    return info


def _source_digest(source, row):
    nas_sync.plain_directory(source.parent)
    key = row["request_key"] or ""
    known = nas_sync.IMPORT_KEY.fullmatch(key)
    size = row["byte_size"]
    if known:
        if int(known[2]) != size:
            raise ValueError("视频大小与原导入记录不符")
        nas_sync.verify(source, size, known[1])
        return known[1]
    if key.startswith("import/"):
        raise ValueError("原导入记录中的视频校验信息无效")
    before = nas_sync.stamp(_plain_file(source, size))
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(media.CHUNK), b""):
            digest.update(chunk)
    if nas_sync.stamp(_plain_file(source, size)) != before:
        raise ValueError("原视频在校验时发生变化")
    return digest.hexdigest()


def _move_one(root, sync, media_id, adopt):
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(MEDIA_ROWS + " WHERE m.media_id=?", (media_id,)).fetchone()
        if row is None:
            raise ValueError("收藏已删除或媒体记录不存在")
        if row["relative_path"].startswith(nas_storage.NAS_PREFIX):
            if adopt is not None and row["relative_path"] != nas_storage.NAS_PREFIX + adopt:
                raise ValueError("视频已指向另一个 NAS 同步文件")
            return False
        if adopt is not None and row["filename"] not in (None, adopt):
            raise ValueError("指定文件与既有 NAS 投递记录不一致")
        filename = adopt or row["filename"] or nas_sync.filename_for(
            row["title"], nas_numbers.for_media(db, media_id), row["relative_path"])
        relative, target = _target_path(root, sync.destination, filename)
        if (db.execute("SELECT 1 FROM media_files WHERE relative_path=?", (relative,)).fetchone()
                or db.execute("SELECT 1 FROM nas_deliveries WHERE media_id<>? AND filename=? COLLATE NOCASE",
                              (media_id, filename)).fetchone()):
            raise ValueError("此 NAS 同步文件已登记给另一条视频")
        source = _legacy_path(root, row["relative_path"])
        digest = _source_digest(source, row)
        size = row["byte_size"]
        nas_sync.plain_directory(sync.destination)
        try:
            nas_sync.verify(target, size, digest)
        except FileNotFoundError:
            if adopt is not None:
                raise ValueError("未找到指定接用的 NAS 同步文件") from None
            if source.lstat().st_dev != sync.destination.lstat().st_dev:
                raise ValueError("两个目录需要位于同一个磁盘卷")
            try:
                os.link(source, target)
            except FileExistsError:
                pass
            nas_sync.verify(target, size, digest)
        db.execute("UPDATE media_files SET relative_path=? WHERE media_id=?", (relative, media_id))
        nas_storage.record_delivery(db, media_id, relative, digest)
        db.execute("INSERT INTO nas_move_cleanup VALUES(?,?,?,?,?)",
                   (media_id, row["relative_path"], relative, size, digest))
        return True


def _cleanup_one(root, sync, media_id):
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT c.*,m.relative_path,m.byte_size AS current_size FROM nas_move_cleanup c "
            "JOIN media_files m USING(media_id) JOIN active_items i ON i.item_id=m.item_id "
            "WHERE c.media_id=?", (media_id,)).fetchone()
        if row is None:
            return False
        if (row["relative_path"] != row["nas_path"] or row["current_size"] != row["byte_size"]
                or not row["nas_path"].startswith(nas_storage.NAS_PREFIX)):
            raise ValueError("视频登记位置已变化，保留原文件")
        if db.execute("SELECT 1 FROM media_files WHERE relative_path=?", (row["legacy_path"],)).fetchone():
            raise ValueError("原文件正在被其他视频使用")
        size, digest = row["byte_size"], row["sha256"]
        source = _legacy_path(root, row["legacy_path"])
        filename = row["nas_path"][len(nas_storage.NAS_PREFIX):]
        _, target = _target_path(root, sync.destination, filename)
        nas_sync.plain_directory(sync.destination)
        target_stamp = nas_sync.stamp(_plain_file(target, size))
        nas_sync.verify(target, size, digest)
        try:
            nas_sync.plain_directory(source.parent)
            source_stamp = nas_sync.stamp(_plain_file(source, size))
            nas_sync.verify(source, size, digest)
        except FileNotFoundError:
            pass  # An earlier run removed the alias before it committed the cleanup.
        else:
            if (nas_sync.stamp(_plain_file(source, size)) != source_stamp
                    or nas_sync.stamp(_plain_file(target, size)) != target_stamp):
                raise ValueError("待去重的视频发生变化，保留原文件")
            source.unlink()
        db.execute("DELETE FROM nas_move_cleanup WHERE media_id=?", (media_id,))
        return True


def migrate(data_dir, adopt):
    root = Path(data_dir).absolute() / "library"
    nas_sync.plain_directory(root)
    database = (root / "library.sqlite").lstat()
    if not stat.S_ISREG(database.st_mode) or nas_sync.is_link(database):
        raise ValueError("片单收藏库数据库文件无效")
    with instance_lock(root):
        sync = nas_sync.NasSync(root)
        if not sync.status()["enabled"]:
            raise ValueError("请先配置 NAS 同步目录")
        nas_sync.plain_directory(sync.destination)
        with library.connection(root) as db:
            db.execute(CLEANUP)
            ids = [row[0] for row in db.execute(
                "SELECT m.media_id FROM media_files m JOIN active_items i ON i.item_id=m.item_id ORDER BY m.media_id")]
        if not adopt.keys() <= set(ids):
            raise ValueError("指定接用文件对应的视频不在当前收藏库中")
        moved = 0
        for media_id in ids:
            try:
                moved += _move_one(root, sync, media_id, adopt.get(media_id))
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise ValueError("视频 {} 迁移中断。{}".format(media_id, exc)) from exc
        cleaned = 0
        for media_id in ids:
            try:
                cleaned += _cleanup_one(root, sync, media_id)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise ValueError("视频 {} 去重中断。{}".format(media_id, exc)) from exc
        with library.connection(root) as db:
            db.execute("BEGIN IMMEDIATE")
            nas_storage.enable(db, root)
        return {"moved": moved, "cleaned": cleaned}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
        epilog="请先关闭片单桌面和手机收件服务，然后运行此离线迁移。")
    parser.add_argument("--data-dir", type=Path, required=True, help="包含 library 子目录的片单数据目录")
    parser.add_argument("--adopt", action="append", default=[], metavar="MEDIA_ID=文件名",
                        help="接用 NAS 同步目录中已有的同一视频，可重复指定")
    args = parser.parse_args()
    adopt = {}
    for entry in args.adopt:
        key, _, basename = entry.partition("=")
        if not key.isascii() or not key.isdecimal() or not basename or int(key) < 1 or int(key) in adopt:
            parser.error("接用参数需采用 MEDIA_ID=文件名，每条视频只能指定一次")
        adopt[int(key)] = basename
    try:
        result = migrate(args.data_dir, adopt)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, "迁移未完成。{}\n".format(exc))
    print("已完成迁移 {} 条，已清理旧路径 {} 条。".format(result["moved"], result["cleaned"]))


if __name__ == "__main__":
    main()
