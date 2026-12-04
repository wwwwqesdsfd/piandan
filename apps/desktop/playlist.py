"""Persistent playback order and membership shared by desktop and paired phones."""

from . import library


class PlaylistChanged(ValueError):
    """The submitted order no longer matches the active playlist."""


def initialize(root):
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS playlist_entries ("
                   "position INTEGER PRIMARY KEY CHECK(position > 0), "
                   "item_id INTEGER NOT NULL UNIQUE REFERENCES items(item_id) ON DELETE CASCADE)")
        db.execute("CREATE TABLE IF NOT EXISTS playlist_exclusions ("
                   "item_id INTEGER PRIMARY KEY REFERENCES items(item_id) ON DELETE CASCADE)")
        db.execute("CREATE TABLE IF NOT EXISTS playlist_settings ("
                   "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                   "auto_add INTEGER NOT NULL CHECK(auto_add IN (0,1)))")
        db.execute("INSERT OR IGNORE INTO playlist_settings(singleton,auto_add) VALUES (1,1)")
        _append_defaults(db)


def _missing_ids(db):
    return [row[0] for row in db.execute(
        "SELECT i.item_id FROM active_items i WHERE i.content_type<>'image_text' "
        "AND NOT EXISTS (SELECT 1 FROM playlist_entries p WHERE p.item_id=i.item_id) "
        "AND NOT EXISTS (SELECT 1 FROM playlist_exclusions e WHERE e.item_id=i.item_id) "
        "ORDER BY i.created_at,i.item_id"
    )]


def _auto_add(db):
    return bool(db.execute("SELECT auto_add FROM playlist_settings WHERE singleton=1").fetchone()[0])


def _append_defaults(db):
    new_ids = _missing_ids(db)
    if not new_ids:
        return
    if not _auto_add(db):
        db.executemany("INSERT INTO playlist_exclusions(item_id) VALUES (?)",
                       ((item_id,) for item_id in new_ids))
        return
    tail = db.execute("SELECT coalesce(max(position),0) FROM playlist_entries").fetchone()[0]
    db.executemany("INSERT INTO playlist_entries(position,item_id) VALUES (?,?)",
                   enumerate(new_ids, tail+1))


def _ordered_ids(db):
    return [row[0] for row in db.execute(
        "SELECT p.item_id FROM playlist_entries p JOIN active_items i ON i.item_id=p.item_id "
        "WHERE i.content_type<>'image_text' ORDER BY p.position"
    )]


def _validate_id(item_id):
    if type(item_id) is not int or not 0 < item_id <= 2**63 - 1:
        raise ValueError("播放列表包含无效的收藏编号")


def _snapshot(db):
    return {"item_ids": _ordered_ids(db), "auto_add": _auto_add(db)}


def snapshot(root):
    with library.connection(root) as db:
        db.execute("BEGIN")
        if not _missing_ids(db):
            return _snapshot(db)
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        _append_defaults(db)
        return _snapshot(db)


def state(root):
    return snapshot(root)["item_ids"]


def apply_change(root, data):
    action = data.get("action")
    if action == "set_auto_add":
        return set_auto_add(root, data.get("enabled"))
    if action == "add":
        ids = add(root, data.get("item_id"))
    elif action == "remove":
        ids = remove(root, data.get("item_id"))
    elif action == "reorder":
        ids = reorder(root, data.get("item_ids"), data.get("expected_item_ids"))
    else:
        raise ValueError("无效的播放列表操作")
    return {"item_ids": ids}


def set_auto_add(root, enabled):
    if type(enabled) is not bool:
        raise ValueError("请选择是否将新收藏自动加入播放列表")
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        # Apply the previous preference to every item received before this change.
        _append_defaults(db)
        db.execute("UPDATE playlist_settings SET auto_add=? WHERE singleton=1", (int(enabled),))
        return _snapshot(db)


def add(root, item_id):
    _validate_id(item_id)
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("SELECT content_type FROM active_items WHERE item_id=?", (item_id,)).fetchone()
        if item is None:
            raise KeyError("收藏不存在")
        if item["content_type"] == "image_text":
            raise ValueError("图文收藏不能加入播放列表")
        _append_defaults(db)
        db.execute("DELETE FROM playlist_exclusions WHERE item_id=?", (item_id,))
        db.execute("INSERT INTO playlist_entries(position,item_id) "
                   "VALUES ((SELECT coalesce(max(position),0)+1 FROM playlist_entries),?) "
                   "ON CONFLICT(item_id) DO NOTHING", (item_id,))
        return _ordered_ids(db)


def remove(root, item_id):
    _validate_id(item_id)
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO playlist_exclusions(item_id) "
                   "SELECT item_id FROM active_items WHERE item_id=?", (item_id,))
        db.execute("DELETE FROM playlist_entries WHERE item_id=?", (item_id,))
        _append_defaults(db)
        return _ordered_ids(db)


def _validate_order(item_ids):
    if not isinstance(item_ids, list):
        raise ValueError("请提供播放列表中的收藏编号")
    for item_id in item_ids:
        _validate_id(item_id)
    if len(set(item_ids)) != len(item_ids):
        raise ValueError("播放列表中的收藏编号不能重复")


def reorder(root, item_ids, expected_item_ids=None):
    _validate_order(item_ids)
    if expected_item_ids is not None:
        _validate_order(expected_item_ids)
    with library.connection(root) as db:
        db.execute("BEGIN IMMEDIATE")
        _append_defaults(db)
        current_order = _ordered_ids(db)
        if item_ids == current_order:
            return current_order
        if set(current_order) != set(item_ids) or (expected_item_ids is not None and expected_item_ids != current_order):
            raise PlaylistChanged("播放列表已变化，请刷新后重新排序")
        db.execute("DELETE FROM playlist_entries")
        db.executemany("INSERT INTO playlist_entries(position,item_id) VALUES (?,?)", enumerate(item_ids, 1))
        return item_ids
