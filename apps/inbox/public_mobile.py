"""The explicitly enabled, mobile-only HTTPS entry behind the local Funnel."""

import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlsplit


PORT = 8790
PAIR_SECONDS = 300
STATIC = {"/", "/mobile", "/mobile/", "/mobile/index.html", "/mobile/app.js",
          "/mobile/library.js", "/mobile/style.css", "/mobile/sw.js", "/mobile/manifest.webmanifest",
          "/mobile/icon-192.png", "/mobile/icon-512.png", "/mobile/platforms.svg"}
PAIR_TABLE = "CREATE TABLE IF NOT EXISTS public_phone_pairing (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)"


def validate_origin(value):
    try:
        address = urlsplit(value)
        hostname = address.hostname
        if (address.scheme != "https" or not hostname or "." not in hostname
                or not re.fullmatch(r"[a-z0-9.-]+", hostname)
                or address.netloc.lower() not in (hostname, hostname + ":443")
                or address.path not in ("", "/") or address.fragment or address.query):
            raise ValueError()
        return "https://" + hostname
    except (AttributeError, ValueError, TypeError):
        raise ValueError("公网手机入口需要一个完整的 HTTPS 域名。")


def configured_origin(data):
    try:
        settings = json.loads((data / "public-mobile.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    return validate_origin(settings.get("origin") if isinstance(settings, dict) else None)


def route_allowed(method, path):
    if method in ("GET", "HEAD"):
        return (path in STATIC or path in ("/v1/mobile/items", "/v1/mobile/playlist")
                or bool(re.fullmatch(r"/v1/mobile/(?:covers|nas-play)/[0-9]{1,18}", path)))
    return method == "POST" and (
        path in ("/v1/mobile/session", "/v1/mobile/logout", "/v1/mobile/submissions", "/v1/mobile/playlist")
        or bool(re.fullmatch(r"/v1/mobile/items/[0-9]{1,18}/(?:watch|record)", path)))


def issue_pairing(db_path):
    """Only the local desktop issues these. A QR exposes neither permanent credential."""
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with closing(sqlite3.connect(str(db_path), timeout=5)) as db, db:
        db.execute(PAIR_TABLE)
        db.execute("DELETE FROM public_phone_pairing WHERE expires<=?", (now,))
        db.execute("INSERT INTO public_phone_pairing(digest,expires) VALUES(?,?)", (digest, now+PAIR_SECONDS))
    return token


def consume_pairing(db, headers, now):
    # The deletion and the insertion of the new phone session share one transaction.
    if len(headers) != 1:
        return False
    scheme, _, token = headers[0].partition(" ")
    if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return False
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    cursor = db.execute("DELETE FROM public_phone_pairing WHERE digest=? AND expires>?", (digest, now))
    return cursor.rowcount == 1
