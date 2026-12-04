# -*- coding: utf-8 -*-
"""
Backup and Restore manager for Kodi video library databases (SQLite and MySQL/MariaDB).
Maintains at least 3 backups at all times and supports:
- Full SQLite `.db` snapshots
- Full MariaDB/MySQL `_bak_<ts>` table snapshots (for bulk runs & manual backups)
- Fast MariaDB/MySQL row-scoped differential JSON snapshots (`mysql_diff_*_bak_<ts>.json`)
  when updating < 500 items so incremental runs don't clone 97k-row tables.
"""
import os
import re
import json
from datetime import datetime
from lib.kodi_compat import (
    translate_path, make_dirs, copy_file, delete_file, list_dir, log
)
from lib.db_adapter import SQLiteAdapter, MySQLAdapter

MIN_BACKUPS_RETAINED = 3
FAST_DIFF_MAX_IDS = 500

RESTORABLE_EXTRA_TABLES = (
    "seasons", "movie", "tvshow", "episode", "sets", "uniqueid",
    "files", "bookmark", "streamdetails", "art",
    "director_link", "writer_link", "genre_link", "studio_link",
    "actor_link", "country_link", "tag_link", "rating"
)


class BackupInfo:
    def __init__(self, identifier, timestamp_str, label, extra_info=""):
        self.identifier = identifier  # File path (SQLite), ts token (MySQL full), or 'diff:<path>' (MySQL diff)
        self.timestamp_str = timestamp_str
        self.label = label
        self.extra_info = extra_info

    def __repr__(self):
        return "<BackupInfo {} ({})>".format(self.label, self.identifier)


def _safe_db_token(db_name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(db_name or "MyVideos"))


def _json_default(obj):
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    return str(obj)


BACKUP_TS_RE = r"\d{8}_\d{6}(?:_\d{3}(?:_\d{2})?)?"


def _make_ts_token():
    now = datetime.now()
    return "{}_{:03d}".format(now.strftime("%Y%m%d_%H%M%S"), now.microsecond // 1000)


def _unique_file_ts_token(directory, filename_builder):
    base_ts = _make_ts_token()
    ts = base_ts
    seq = 1
    while os.path.exists(os.path.join(directory, filename_builder(ts))):
        ts = "{}_{:02d}".format(base_ts, seq)
        seq += 1
    return ts


def _unique_table_ts_token(existing_tables, prefix="videoversion_bak_"):
    base_ts = _make_ts_token()
    existing_lower = {t.lower() for t in (existing_tables or [])}
    ts = base_ts
    seq = 1
    while (prefix + ts).lower() in existing_lower:
        ts = "{}_{:02d}".format(base_ts, seq)
        seq += 1
    return ts


def _format_ts_display(ts_str):
    try:
        dt = datetime.strptime(ts_str[:15], "%Y%m%d_%H%M%S")
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts_str


class BackupManager:
    def __init__(self, adapter, retention=5):
        self.adapter = adapter
        self.retention = max(MIN_BACKUPS_RETAINED, int(retention))
        self.backup_dir = translate_path("special://profile/addon_data/script.metadata.updatarr/backups/")

    def _ensure_backup_dir(self):
        make_dirs(self.backup_dir)

    def _mysql_db_token(self):
        raw = getattr(self.adapter, "resolved_db_name", None) or getattr(self.adapter, "db_name", None) or "mysql"
        return _safe_db_token(raw)

    # -------------------------------------------------------------
    # SQLite Backup and Restore
    # -------------------------------------------------------------
    def _create_sqlite_backup(self):
        self._ensure_backup_dir()
        db_path = self.adapter.db_path
        if not os.path.exists(db_path):
            raise FileNotFoundError("Active SQLite database file not found at: {}".format(db_path))

        base_name = os.path.basename(db_path)
        name_root, ext = os.path.splitext(base_name)
        ts = _unique_file_ts_token(
            self.backup_dir,
            lambda token: "{}_bak_{}{}".format(name_root, token, ext)
        )
        bak_filename = "{}_bak_{}{}".format(name_root, ts, ext)
        bak_path = os.path.join(self.backup_dir, bak_filename)

        log("Creating SQLite database backup to: {}".format(bak_path))
        copy_file(db_path, bak_path)

        if not os.path.exists(bak_path) or os.path.getsize(bak_path) == 0:
            raise RuntimeError("Backup copy failed or backup file is empty.")

        self._prune_sqlite_backups()
        return BackupInfo(
            identifier=bak_path,
            timestamp_str=ts,
            label="SQLite Backup {}".format(ts),
            extra_info="{} KB".format(os.path.getsize(bak_path) // 1024)
        )

    def _list_sqlite_backups(self):
        self._ensure_backup_dir()
        _, files = list_dir(self.backup_dir)
        pattern = re.compile(r"^(.+)_bak_(" + BACKUP_TS_RE + r")\.db$", re.IGNORECASE)
        backups = []
        for f in files:
            m = pattern.match(f)
            if m:
                ts_str = m.group(2)
                full_path = os.path.join(self.backup_dir, f)
                size_kb = os.path.getsize(full_path) // 1024 if os.path.exists(full_path) else 0
                formatted_date = _format_ts_display(ts_str)

                backups.append(BackupInfo(
                    identifier=full_path,
                    timestamp_str=ts_str,
                    label="{} ({})".format(formatted_date, f),
                    extra_info="{} KB".format(size_kb)
                ))

        backups.sort(key=lambda b: b.timestamp_str, reverse=True)
        return backups

    def _restore_sqlite_backup(self, backup_item):
        target_path = self.adapter.db_path
        src_path = backup_item.identifier

        if not os.path.exists(src_path):
            raise FileNotFoundError("Backup file not found: {}".format(src_path))

        self.adapter.close()

        ts = _make_ts_token()
        emergency_bak = target_path + ".pre_restore_{}.bak".format(ts)
        if os.path.exists(target_path):
            copy_file(target_path, emergency_bak)

        log("Restoring SQLite DB from '{}' to '{}'".format(src_path, target_path))
        copy_file(src_path, target_path)

        self.adapter.connect()
        return True

    def _prune_sqlite_backups(self):
        backups = self._list_sqlite_backups()
        if len(backups) > self.retention:
            to_delete = backups[self.retention:]
            for item in to_delete:
                log("Pruning old SQLite backup (retaining min {}): {}".format(self.retention, item.identifier))
                delete_file(item.identifier)

        _, files = list_dir(self.backup_dir)
        pre_files = sorted([f for f in files if "pre_restore" in f and f.endswith(".bak")], reverse=True)
        if len(pre_files) > 2:
            for old_pre in pre_files[2:]:
                delete_file(os.path.join(self.backup_dir, old_pre))

    # -------------------------------------------------------------
    # MySQL / MariaDB Full & Fast Differential Backup / Restore
    # -------------------------------------------------------------
    def _capture_diff_scopes(self, row_scopes, existing_tables):
        captured = []
        total_rows = 0
        for spec in (row_scopes or []):
            tbl = spec.get("table")
            col = spec.get("col")
            mtype = spec.get("media_type")
            ids = sorted({int(x) for x in (spec.get("ids") or []) if x is not None})
            if not tbl or not col or not ids or tbl not in existing_tables:
                continue
            placeholders = ",".join(["%s"] * len(ids))
            if mtype:
                sql = "SELECT * FROM `{}` WHERE `{}` IN ({}) AND `media_type` = %s".format(tbl, col, placeholders)
                params = tuple(ids) + (str(mtype),)
            else:
                sql = "SELECT * FROM `{}` WHERE `{}` IN ({})".format(tbl, col, placeholders)
                params = tuple(ids)
            rows = self.adapter.query(sql, params)
            total_rows += len(rows)
            captured.append({
                "table": tbl,
                "col": col,
                "media_type": mtype,
                "ids": ids,
                "rows": [dict(r) for r in rows],
            })
        return captured, total_rows

    def _create_mysql_diff_backup(self, row_scopes):
        self._ensure_backup_dir()
        tables = set(self.adapter.get_tables())
        captured, total_rows = self._capture_diff_scopes(row_scopes, tables)
        db_tok = self._mysql_db_token()
        ts = _unique_file_ts_token(
            self.backup_dir,
            lambda token: "mysql_diff_{}_bak_{}.json".format(db_tok, token)
        )
        fname = "mysql_diff_{}_bak_{}.json".format(db_tok, ts)
        fpath = os.path.join(self.backup_dir, fname)

        payload = {
            "format": "updatarr_mysql_diff_v1",
            "db_token": db_tok,
            "timestamp": ts,
            "scopes": captured,
        }
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(payload, f, default=_json_default)

        touched_names = sorted({s["table"] for s in captured})
        log("Created fast MariaDB differential backup ({} rows across {}): {}".format(
            total_rows, ", ".join(touched_names) or "none", fpath
        ))
        self._prune_mysql_backups()
        return BackupInfo(
            identifier="diff:" + fpath,
            timestamp_str=ts,
            label="MariaDB Fast Diff Backup {}".format(ts),
            extra_info="{} rows ({})".format(total_rows, ", ".join(touched_names))
        )

    def _create_mysql_backup(self, extra_tables=None, row_scopes=None):
        if row_scopes:
            total_scoped_ids = sum(len(set(s.get("ids") or [])) for s in row_scopes)
            if 0 < total_scoped_ids <= FAST_DIFF_MAX_IDS:
                return self._create_mysql_diff_backup(row_scopes)

        tables = self.adapter.get_tables()
        ts = _unique_table_ts_token(tables, prefix="videoversion_bak_")

        base_tables = ["videoversion", "videoversiontype"]
        if "seasons" in tables:
            base_tables.append("seasons")
        for et in (extra_tables or []):
            if et in tables and et not in base_tables:
                base_tables.append(et)

        backed_tables = []
        for tbl in base_tables:
            bak_tbl = "{}_bak_{}".format(tbl, ts)
            self.adapter.execute("CREATE TABLE IF NOT EXISTS `{}` LIKE `{}`;".format(bak_tbl, tbl))
            self.adapter.execute("INSERT INTO `{}` SELECT * FROM `{}`;".format(bak_tbl, tbl))
            backed_tables.append(bak_tbl)

        log("Creating MySQL/MariaDB backup tables: {}".format(", ".join(backed_tables)))
        self.adapter.commit()
        self._prune_mysql_backups()

        return BackupInfo(
            identifier=ts,
            timestamp_str=ts,
            label="MariaDB/MySQL Backup {}".format(ts),
            extra_info="Tables: {}".format(", ".join(backed_tables))
        )

    def _list_mysql_backups(self):
        tables = self.adapter.get_tables()
        pattern = re.compile(r"^videoversion_bak_(" + BACKUP_TS_RE + r")$", re.IGNORECASE)
        backups = []

        for tbl in tables:
            m = pattern.match(tbl)
            if m:
                ts_str = m.group(1)
                vt_tbl = "videoversiontype_bak_{}".format(ts_str)
                has_vt = vt_tbl in tables
                formatted_date = _format_ts_display(ts_str)

                counts = self.adapter.query("SELECT COUNT(*) AS c FROM `{}`".format(tbl))
                row_count = counts[0]["c"] if counts else 0

                backups.append(BackupInfo(
                    identifier=ts_str,
                    timestamp_str=ts_str,
                    label="{} [Full] ({} rows)".format(formatted_date, row_count),
                    extra_info="videoversion: {}, videoversiontype: {}".format(
                        tbl, vt_tbl if has_vt else "missing"
                    )
                ))

        # Also list fast differential JSON backups for this database
        self._ensure_backup_dir()
        _, files = list_dir(self.backup_dir)
        db_tok = self._mysql_db_token()
        diff_pat = re.compile(
            r"^mysql_diff_" + re.escape(db_tok) + r"_bak_(" + BACKUP_TS_RE + r")\.json$",
            re.IGNORECASE
        )
        for f in (files or []):
            m = diff_pat.match(f)
            if m:
                ts_str = m.group(1)
                fpath = os.path.join(self.backup_dir, f)
                size_kb = max(1, os.path.getsize(fpath) // 1024) if os.path.exists(fpath) else 0
                formatted_date = _format_ts_display(ts_str)
                backups.append(BackupInfo(
                    identifier="diff:" + fpath,
                    timestamp_str=ts_str,
                    label="{} [Fast Diff]".format(formatted_date),
                    extra_info="{} KB ({})".format(size_kb, f)
                ))

        backups.sort(key=lambda b: b.timestamp_str, reverse=True)
        return backups

    def _restore_mysql_diff_backup(self, json_path):
        if not os.path.exists(json_path):
            raise FileNotFoundError("Differential backup file not found: {}".format(json_path))
        with open(json_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

        scopes = payload.get("scopes") or []
        tables = set(self.adapter.get_tables())

        # Save emergency pre-restore diff snapshot first
        db_tok = self._mysql_db_token()
        pre_ts = _unique_file_ts_token(
            self.backup_dir,
            lambda token: "mysql_diff_{}_pre_restore_{}.json".format(db_tok, token)
        )
        pre_captured, _ = self._capture_diff_scopes(scopes, tables)
        pre_path = os.path.join(
            self.backup_dir, "mysql_diff_{}_pre_restore_{}.json".format(db_tok, pre_ts)
        )
        with open(pre_path, "w", encoding="utf-8") as pf:
            json.dump({"scopes": pre_captured, "timestamp": pre_ts}, pf, default=_json_default)

        try:
            for sc in scopes:
                tbl = sc["table"]
                col = sc["col"]
                mtype = sc.get("media_type")
                ids = [int(x) for x in (sc.get("ids") or [])]
                if not ids or tbl not in tables:
                    continue
                placeholders = ",".join(["%s"] * len(ids))
                if mtype:
                    self.adapter.execute(
                        "DELETE FROM `{}` WHERE `{}` IN ({}) AND `media_type` = %s".format(tbl, col, placeholders),
                        tuple(ids) + (str(mtype),)
                    )
                else:
                    self.adapter.execute(
                        "DELETE FROM `{}` WHERE `{}` IN ({})".format(tbl, col, placeholders),
                        tuple(ids)
                    )
                rows = sc.get("rows") or []
                if rows:
                    cols = list(rows[0].keys())
                    col_list_sql = ", ".join("`{}`".format(c) for c in cols)
                    val_placeholders = ", ".join(["%s"] * len(cols))
                    ins_sql = "INSERT INTO `{}` ({}) VALUES ({})".format(tbl, col_list_sql, val_placeholders)
                    batch_params = [tuple(r.get(c) for c in cols) for r in rows]
                    self.adapter.executemany(ins_sql, batch_params)
            self.adapter.commit()
            return True
        except Exception:
            self.adapter.rollback()
            raise

    def _restore_mysql_backup(self, backup_item):
        ident = str(backup_item.identifier)
        if ident.startswith("diff:"):
            return self._restore_mysql_diff_backup(ident[len("diff:"):])

        ts = ident
        v_bak = "videoversion_bak_{}".format(ts)
        vt_bak = "videoversiontype_bak_{}".format(ts)

        tables = self.adapter.get_tables()
        if v_bak not in tables:
            raise RuntimeError("Backup table '{}' does not exist in database.".format(v_bak))

        pre_ts = _unique_table_ts_token(tables, prefix="videoversion_bak_pre_restore_")
        pre_v = "videoversion_bak_pre_restore_{}".format(pre_ts)
        pre_vt = "videoversiontype_bak_pre_restore_{}".format(pre_ts)
        pre_s = "seasons_bak_pre_restore_{}".format(pre_ts)

        log("Creating safety pre-restore MySQL tables: {} and {}".format(pre_v, pre_vt))
        self.adapter.execute("CREATE TABLE IF NOT EXISTS `{}` LIKE `videoversion`;".format(pre_v))
        self.adapter.execute("INSERT INTO `{}` SELECT * FROM `videoversion`;".format(pre_v))
        self.adapter.execute("CREATE TABLE IF NOT EXISTS `{}` LIKE `videoversiontype`;".format(pre_vt))
        self.adapter.execute("INSERT INTO `{}` SELECT * FROM `videoversiontype`;".format(pre_vt))
        if "seasons" in tables:
            self.adapter.execute("CREATE TABLE IF NOT EXISTS `{}` LIKE `seasons`;".format(pre_s))
            self.adapter.execute("INSERT INTO `{}` SELECT * FROM `seasons`;".format(pre_s))
        self.adapter.commit()

        log("Restoring MySQL tables from {} and {}".format(v_bak, vt_bak))
        self.adapter.execute("DELETE FROM `videoversion`;")
        self.adapter.execute("INSERT INTO `videoversion` SELECT * FROM `{}`;".format(v_bak))

        if vt_bak in tables:
            self.adapter.execute("DELETE FROM `videoversiontype`;")
            self.adapter.execute("INSERT INTO `videoversiontype` SELECT * FROM `{}`;".format(vt_bak))

        for extra_tbl in RESTORABLE_EXTRA_TABLES:
            e_bak = "{}_bak_{}".format(extra_tbl, ts)
            if e_bak in tables and extra_tbl in tables:
                self.adapter.execute("DELETE FROM `{}`;".format(extra_tbl))
                self.adapter.execute("INSERT INTO `{}` SELECT * FROM `{}`;".format(extra_tbl, e_bak))

        self.adapter.commit()
        return True

    def _prune_mysql_backups(self):
        backups = self._list_mysql_backups()
        if len(backups) > self.retention:
            to_delete = backups[self.retention:]
            for item in to_delete:
                ident = str(item.identifier)
                if ident.startswith("diff:"):
                    fpath = ident[len("diff:"):]
                    log("Pruning old MariaDB diff backup (retaining min {}): {}".format(self.retention, fpath))
                    delete_file(fpath)
                else:
                    ts = ident
                    log("Pruning old MySQL backup snapshot (retaining min {}): {}".format(self.retention, ts))
                    try:
                        for tbl in ("videoversion", "videoversiontype") + RESTORABLE_EXTRA_TABLES:
                            self.adapter.execute("DROP TABLE IF EXISTS `{}_bak_{}`;".format(tbl, ts))
                        self.adapter.commit()
                    except Exception as e:
                        log("Error dropping old backup tables: {}".format(e), "warning")

        tables = self.adapter.get_tables()
        pre_v = sorted([t for t in tables if t.startswith("videoversion_bak_pre_restore_")], reverse=True)
        if len(pre_v) > 2:
            for old_pre in pre_v[2:]:
                ts = old_pre[len("videoversion_bak_pre_restore_"):]
                vt = "videoversiontype_bak_pre_restore_{}".format(ts)
                try:
                    self.adapter.execute("DROP TABLE IF EXISTS `{}`;".format(old_pre))
                    self.adapter.execute("DROP TABLE IF EXISTS `{}`;".format(vt))
                    self.adapter.commit()
                except Exception as e:
                    log("Error dropping old pre-restore tables: {}".format(e), "warning")

        self._ensure_backup_dir()
        _, files = list_dir(self.backup_dir)
        pre_diffs = sorted([f for f in (files or []) if "_pre_restore_" in f and f.endswith(".json")], reverse=True)
        if len(pre_diffs) > 2:
            for old_pdf in pre_diffs[2:]:
                delete_file(os.path.join(self.backup_dir, old_pdf))

    # -------------------------------------------------------------
    # Public Unified Interface
    # -------------------------------------------------------------
    def create_backup(self, extra_tables=None, row_scopes=None):
        """Creates a backup snapshot. Ensures at least 3 backups are retained."""
        if isinstance(self.adapter, SQLiteAdapter):
            return self._create_sqlite_backup()
        elif isinstance(self.adapter, MySQLAdapter):
            return self._create_mysql_backup(extra_tables=extra_tables, row_scopes=row_scopes)
        raise ValueError("Unsupported adapter for backup: {}".format(type(self.adapter)))

    def list_backups(self):
        """Returns sorted list of available BackupInfo items."""
        if isinstance(self.adapter, SQLiteAdapter):
            return self._list_sqlite_backups()
        elif isinstance(self.adapter, MySQLAdapter):
            return self._list_mysql_backups()
        return []

    def restore_backup(self, backup_item):
        """Restores a selected BackupInfo item."""
        if isinstance(self.adapter, SQLiteAdapter):
            return self._restore_sqlite_backup(backup_item)
        elif isinstance(self.adapter, MySQLAdapter):
            return self._restore_mysql_backup(backup_item)
        raise ValueError("Unsupported adapter for restore: {}".format(type(self.adapter)))
