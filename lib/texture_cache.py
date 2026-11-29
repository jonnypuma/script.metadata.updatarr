# -*- coding: utf-8 -*-
"""
Kodi local Texture Cache (`Textures*.db`) invalidation helper.
When Metadata Updatarr replaces an existing artwork URL (such as an auto-generated
`image://video@...` episode thumb or a dead 404 image URL), invalidating the old URL
in `Textures*.db` and removing its cached thumbnail file ensures Kodi immediately
fetches and renders the new artwork.
"""
import os
import re
import sqlite3
from lib.kodi_compat import translate_path, file_exists, list_dir, delete_file, log


def find_latest_textures_db():
    """Find the latest Textures*.db in special://database/ (e.g. Textures13.db, Textures14.db)."""
    db_dir = translate_path("special://database/")
    if not db_dir or not file_exists(db_dir):
        return None
    _, files = list_dir(db_dir)
    pat = re.compile(r"^Textures(\d+)\.db$", re.IGNORECASE)
    candidates = []
    for f in (files or []):
        m = pat.match(f)
        if m:
            candidates.append((int(m.group(1)), os.path.join(db_dir, f)))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def invalidate_texture_urls(urls, textures_db_path=None, thumbnails_dir=None):
    """
    Remove cached entries for `urls` from Kodi's local `Textures*.db` and `Thumbnails/` folder.
    Returns count of invalidated texture rows. Safe no-op if `Textures*.db` is absent or locked.
    """
    clean_urls = sorted({str(u).strip() for u in (urls or []) if str(u).strip()})
    if not clean_urls:
        return 0

    db_path = textures_db_path or find_latest_textures_db()
    if not db_path or not os.path.exists(db_path):
        return 0

    thumbs_root = thumbnails_dir or translate_path("special://thumbnails/")
    removed = 0
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=3.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        for url in clean_urls:
            cur.execute("SELECT id, cachedurl FROM texture WHERE url = ?", (url,))
            rows = cur.fetchall()
            for r in rows:
                tid = r["id"]
                cached_rel = (r["cachedurl"] or "").lstrip("/\\")
                cur.execute("DELETE FROM sizes WHERE idtexture = ?", (tid,))
                cur.execute("DELETE FROM texture WHERE id = ?", (tid,))
                removed += 1
                if cached_rel and thumbs_root:
                    thumb_file = os.path.join(thumbs_root, cached_rel.replace("/", os.sep))
                    try:
                        delete_file(thumb_file)
                    except Exception:
                        pass
        if removed > 0:
            conn.commit()
            log("Invalidated {} stale thumbnail cache entry(s) in {}.".format(
                removed, os.path.basename(db_path)
            ))
    except Exception as e:
        log("Could not invalidate Textures DB cache (non-fatal): {}".format(e), "debug")
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return removed
