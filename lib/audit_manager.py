# -*- coding: utf-8 -*-
"""
Per-item field lock and metadata audit manager for Metadata Updatarr.
- `field_locks.json`: Tracks locked items/fields ("Keep this value") so future scans skip them.
- `metadata_audit.json`: Records what fields were updated, from which source, and their previous
  values so users can inspect or revert+lock individual fields via the Kodi context menu.
"""
import os
import json
import threading
from datetime import datetime
from lib.kodi_compat import translate_path, make_dirs, log

_IO_LOCK = threading.Lock()


def _addon_data_dir():
    return translate_path("special://profile/addon_data/script.metadata.updatarr/")


def _item_key(media_type, media_id):
    return "{}:{}".format(str(media_type).strip().lower(), int(media_id))


class FieldLockManager:
    """
    Stores per-database item locks in `field_locks.json`:
    {
      "<db_key>": {
        "movie:50": ["*"],               # entire item locked
        "tvshow:1": ["plot", "mpaa"]     # specific logical fields locked
      }
    }
    Logical field names:
      "*", "version", "plot", "tagline", "title", "name", "runtime",
      "mpaa", "genres", "studios", "cast", "directors", "writers",
      "art", "streamdetails", "overview"
    """
    def __init__(self, db_key="default"):
        self.db_key = db_key or "default"
        self._path = os.path.join(_addon_data_dir(), "field_locks.json")
        self._data = self._load()

    def _load(self):
        if not os.path.exists(self._path):
            return {}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
        except Exception as e:
            log("Could not read field_locks.json: {}".format(e), "debug")
            return {}

    def save(self):
        with _IO_LOCK:
            try:
                make_dirs(os.path.dirname(self._path))
                with open(self._path, "w", encoding="utf-8") as f:
                    json.dump(self._data, f, indent=2)
                return True
            except Exception as e:
                log("Could not save field_locks.json: {}".format(e), "warning")
                return False

    def get_locked_fields(self, media_type, media_id):
        db_map = self._data.get(self.db_key) or {}
        fields = db_map.get(_item_key(media_type, media_id)) or []
        return set(fields)

    def is_locked(self, media_type, media_id, field="*"):
        locked = self.get_locked_fields(media_type, media_id)
        if not locked:
            return False
        if "*" in locked:
            return True
        return field in locked

    def lock_fields(self, media_type, media_id, fields):
        db_map = self._data.setdefault(self.db_key, {})
        key = _item_key(media_type, media_id)
        cur = set(db_map.get(key) or [])
        for f in fields:
            cur.add(str(f).strip().lower())
        if "*" in cur:
            cur = {"*"}
        db_map[key] = sorted(cur)
        self.save()

    def unlock_fields(self, media_type, media_id, fields=None):
        db_map = self._data.get(self.db_key) or {}
        key = _item_key(media_type, media_id)
        if key not in db_map:
            return
        if fields is None or "*" in fields:
            db_map.pop(key, None)
        else:
            cur = set(db_map.get(key) or [])
            cur.discard("*")
            for f in fields:
                cur.discard(str(f).strip().lower())
            if cur:
                db_map[key] = sorted(cur)
            else:
                db_map.pop(key, None)
        self.save()

    def list_all_locks(self):
        """Return sorted list of `(media_type, media_id, locked_fields)` for this database."""
        db_map = self._data.get(self.db_key) or {}
        items = []
        for key, fields in db_map.items():
            if not fields or ":" not in key:
                continue
            mtype, _, mid_str = key.partition(":")
            try:
                mid = int(mid_str)
            except ValueError:
                continue
            items.append((mtype, mid, list(fields)))
        items.sort(key=lambda x: (x[0], x[1]))
        return items

    def clear_all_locks(self):
        """Remove all field locks for this database and return count of cleared items."""
        db_map = self._data.get(self.db_key) or {}
        count = len(db_map)
        if count:
            self._data[self.db_key] = {}
            self.save()
        return count


class AuditManager:
    """
    Stores per-item metadata update audit trail in `metadata_audit.json`:
    {
      "<db_key>": {
        "movie:50": {
          "target_table": "movie",
          "id_col": "idMovie",
          "id_val": 50,
          "label": "Alien",
          "updated_at": "2026-11-28 23:15:00",
          "source": "NFO+TMDbHelper",
          "fields": {
            "c01": {"friendly": "plot", "old": "", "new": "In space...", "source": "NFO"}
          },
          "extras": ["cast(10)", "art(poster, clearlogo)"]
        }
      }
    }
    """
    MAX_ITEMS_PER_DB = 5000

    def __init__(self, db_key="default"):
        self.db_key = db_key or "default"
        self._path = os.path.join(_addon_data_dir(), "metadata_audit.json")
        self._data = self._load()

    def _load(self):
        if not os.path.exists(self._path):
            return {}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
        except Exception as e:
            log("Could not read metadata_audit.json: {}".format(e), "debug")
            return {}

    def save(self):
        with _IO_LOCK:
            try:
                make_dirs(os.path.dirname(self._path))
                db_map = self._data.get(self.db_key) or {}
                if len(db_map) > self.MAX_ITEMS_PER_DB:
                    # Keep most recently updated entries
                    sorted_items = sorted(
                        db_map.items(),
                        key=lambda kv: (kv[1].get("updated_at") or ""),
                        reverse=True
                    )[:self.MAX_ITEMS_PER_DB]
                    self._data[self.db_key] = dict(sorted_items)
                with open(self._path, "w", encoding="utf-8") as f:
                    json.dump(self._data, f, indent=2)
                return True
            except Exception as e:
                log("Could not save metadata_audit.json: {}".format(e), "warning")
                return False

    def record_change(self, media_type, media_id, target_table, id_col, label, source, field_diffs, extras=None):
        """
        `field_diffs`: dict of `{col: {"friendly": str, "old": str, "new": str}}`
        """
        db_map = self._data.setdefault(self.db_key, {})
        key = _item_key(media_type, media_id)
        existing = db_map.get(key) or {}
        merged_fields = dict(existing.get("fields") or {})
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for col, diff in (field_diffs or {}).items():
            prev_entry = merged_fields.get(col)
            # Preserve the original pre-Updatarr value if updated multiple times
            orig_old = prev_entry["old"] if (prev_entry and "old" in prev_entry) else diff.get("old", "")
            merged_fields[col] = {
                "friendly": diff.get("friendly", col),
                "old": orig_old,
                "new": diff.get("new", ""),
                "source": source,
                "updated_at": ts,
            }

        prev_extras = list(existing.get("extras") or [])
        for ex in (extras or []):
            if ex not in prev_extras:
                prev_extras.append(ex)

        db_map[key] = {
            "target_table": target_table,
            "id_col": id_col,
            "id_val": int(media_id),
            "label": label,
            "updated_at": ts,
            "source": source,
            "fields": merged_fields,
            "extras": prev_extras[-15:],
        }

    def get_item_audit(self, media_type, media_id):
        db_map = self._data.get(self.db_key) or {}
        return db_map.get(_item_key(media_type, media_id))

    def remove_reverted_field(self, media_type, media_id, col):
        db_map = self._data.get(self.db_key) or {}
        key = _item_key(media_type, media_id)
        entry = db_map.get(key)
        if not entry:
            return
        fields = entry.get("fields") or {}
        fields.pop(col, None)
        if not fields and not entry.get("extras"):
            db_map.pop(key, None)
        self.save()

    def list_recent_audits(self, limit=50):
        """Return recent `(item_key, entry_dict)` pairs sorted newest-first."""
        db_map = self._data.get(self.db_key) or {}
        sorted_items = sorted(
            db_map.items(),
            key=lambda kv: (kv[1].get("updated_at") or ""),
            reverse=True
        )
        return sorted_items[:limit] if limit else sorted_items

    def clear_audit_history(self):
        """Clear audit history for this database and return count of cleared entries."""
        db_map = self._data.get(self.db_key) or {}
        count = len(db_map)
        if count:
            self._data[self.db_key] = {}
            self.save()
        return count
