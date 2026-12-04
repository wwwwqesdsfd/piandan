"""Keep a small content fingerprint so verified NAS playback needs no local video."""

import hashlib
import re
import time
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from . import library


class ShareUnavailable(RuntimeError):
    pass


SCHEMA = """CREATE TABLE IF NOT EXISTS nas_playback_proofs (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(media_id) ON DELETE CASCADE,
    sample_sha256 BLOB NOT NULL CHECK(length(sample_sha256)=32))"""


@dataclass
class Source:
    relative: str
    size: int
    sample: bytes
    original_sha256: str

    @property
    def name(self):
        return Path(self.relative).name

    @property
    def sample_range(self):
        start = min(self.size // 2, 4096)
        return start, min(4096, self.size - start)


def source(root, media_id):
    with library.connection(root) as db:
        row = db.execute("SELECT m.relative_path,m.byte_size FROM media_files m JOIN active_items i "
                         "ON i.item_id=m.item_id WHERE m.media_id=?", (media_id,)).fetchone()
        if row is None:
            raise KeyError("收藏已移除")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                           "AND name IN ('nas_playback_proofs','nas_deliveries')")}
        sample = db.execute("SELECT sample_sha256 FROM nas_playback_proofs WHERE media_id=?", (media_id,)).fetchone() \
            if "nas_playback_proofs" in tables else None
        delivery = db.execute("SELECT sha256 FROM nas_deliveries WHERE media_id=? AND delivered=1", (media_id,)).fetchone() \
            if "nas_deliveries" in tables else None
    expected = delivery[0] if delivery and re.fullmatch(r"[0-9a-f]{64}", delivery[0] or "") else None
    result = Source(row[0], row[1], sample[0] if sample else None, expected)
    if result.sample:
        return result
    try:
        path = library.media_path(root, result.relative)
        if path.is_file() and path.stat().st_size == result.size:
            with path.open("rb") as file:
                # A legacy delivery can still have its staging copy. Its original hash
                # proves which sample to keep before this temporary copy is released.
                if expected:
                    digest = hashlib.sha256()
                    for block in iter(lambda: file.read(1024 * 1024), b""):
                        digest.update(block)
                    if digest.hexdigest() != expected:
                        return result
                start, length = result.sample_range
                file.seek(start)
                content = file.read(length)
                if len(content) == length:
                    result.sample = hashlib.sha256(content).digest()
    except (ValueError, OSError):
        pass
    if not result.sample and not expected:
        raise ShareUnavailable("这条旧收藏缺少视频校验记录，请重新关联原文件后验证绿联分享。")
    return result


def save(db, media_id, source):
    db.execute(SCHEMA)
    db.execute("INSERT OR IGNORE INTO nas_playback_proofs VALUES(?,?)", (media_id, source.sample))


def _read_range(opener, url, size, offset, length):
    bounds = "{}-{}".format(offset, offset + length - 1)
    request = Request(url, headers={"Range": "bytes=" + bounds, "Accept-Encoding": "identity"})
    for attempt in range(3):
        try:
            with opener.open(request, timeout=30) as reply:
                # Classic UGOS responds with 200 for ranges that start at zero.
                expected = "bytes {}/{}".format(bounds, size)
                if (reply.status != 206 and not (offset == 0 and reply.status == 200)) or (
                        reply.headers.get("Content-Range", "").lower() != expected):
                    raise ShareUnavailable("绿联视频大小不匹配，或暂时无法读取这段视频。")
                data = reply.read(length + 1)
                if len(data) == length:
                    return data
        except HTTPError as exc:
            if exc.code not in (408, 425, 429) and not 500 <= exc.code < 600:
                raise
            exc.close()
        except (OSError, IncompleteRead):
            pass
        if attempt < 2:
            time.sleep(0.4 * (attempt + 1))
    raise ShareUnavailable("从绿联读取视频时连接中断，请稍后重新点播放。")


def _check_original(opener, url, source, sample):
    """Migrate a legacy delivery whose only original proof is a full-file hash."""
    start, length = source.sample_range
    digest = hashlib.sha256()
    covered = bytearray()
    offset = 0
    while offset < source.size:
        chunk = _read_range(opener, url, source.size, offset, min(4 * 1024 * 1024, source.size - offset))
        end = offset + len(chunk)
        if offset < start + length and end > start:
            covered.extend(chunk[max(0, start - offset):start + length - offset])
        digest.update(chunk)
        offset = end
    if digest.hexdigest() != source.original_sha256 or covered != sample:
        raise ShareUnavailable("绿联视频与片单保存时的校验记录不一致，请核对 NAS 上的文件。")


def verify(url, source):
    from .sync import NoRedirect
    # Classic UGOS reliably returns 206 for a nonzero range. This also checks seeking.
    start, length = source.sample_range
    opener = build_opener(NoRedirect())
    sample = _read_range(opener, url, source.size, start, length)
    digest = hashlib.sha256(sample).digest()
    if source.sample:
        if digest != source.sample:
            raise ShareUnavailable("绿联视频内容与收藏不匹配，请核对 NAS 上的文件。")
    else:
        _check_original(opener, url, source, sample)
        source.sample = digest
