"""Stream saved media to authenticated phone clients and the local desktop player."""

import os
import re

from . import library, media


def byte_bounds(header, length):
    if not header:
        return 0, length - 1
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()) or any(len(g) > 20 for g in match.groups()):
        raise ValueError("字节范围无效")
    left, right = match.groups()
    if left:
        first = int(left)
        last = min(length - 1, int(right)) if right else length - 1
    else:
        first = max(0, length - int(right))
        last = length - 1
    if first > last or first >= length:
        raise ValueError("超出文件范围")
    return first, last


class MediaStreamMixin:
    def copy(self, stream, length):
        remaining = length
        while remaining:
            chunk = stream.read(min(remaining, media.CHUNK))
            if not chunk:
                return
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def stream_video(self, target):
        try:
            source = target.open("rb")
        except FileNotFoundError:
            raise KeyError("文件缺失，可从收藏重新导入")
        with source:
            size = os.fstat(source.fileno()).st_size
            header = self.headers.get("Range")
            try:
                first, last = byte_bounds(header, size)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */{}".format(size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206 if header else 200)
            self.send_header("Content-Type", media.FORMATS.get(target.suffix.lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(last - first + 1))
            if header:
                self.send_header("Content-Range", "bytes {}-{}/{}".format(first, last, size))
            self.end_headers()
            if self.command != "HEAD":
                source.seek(first)
                self.copy(source, last - first + 1)


def play_file(handler, root, media_id):
    with library.connection(root) as db:
        row = db.execute("SELECT m.relative_path FROM media_files m JOIN active_items i ON i.item_id=m.item_id "
                         "WHERE m.media_id=?", (media_id,)).fetchone()
    if not row:
        raise KeyError("媒体记录不存在")
    return handler.stream_video(library.media_path(root, row[0]))
