# -*- coding: utf-8 -*-
"""
Context menu handler for Metadata Updatarr:
- Video Versions: Swap Default Version & Update Version Names / Tags (movies & episodes)
- Metadata Audit & Ownership: View update sources/history, Revert & Lock updated fields,
  and Lock / Unlock item fields ("Keep Current Values") across movies, TV shows, seasons,
  episodes, and movie sets.
"""
import sys
import os

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
if ADDON_DIR not in sys.path:
    sys.path.insert(0, ADDON_DIR)

from lib.kodi_compat import (
    log, show_notification, show_ok_dialog,
    show_yesno_dialog, show_select_dialog, show_text_dialog, ProgressDialog
)
from lib.config import AddonSettings, resolve_database_config
from lib.db_adapter import get_adapter_for_config
from lib.nfo_parser import find_edition_from_nfo
from lib.filename_parser import parse_edition_from_filename
from lib.backup_manager import BackupManager
from lib.default_version_manager import swap_default_version
from lib.metadata_updater import MetadataUpdater
from lib.audit_manager import FieldLockManager, AuditManager
from lib.nfo_exporter import export_item_nfo
from lib.artwork_health import scan_item_broken_artwork, repair_broken_artwork

try:
    import xbmc
    import xbmcgui
    HAS_XBMC = True
except ImportError:
    HAS_XBMC = False


LOCKABLE_FIELDS_BY_TYPE = {
    "movie": [
        "plot", "tagline", "originaltitle", "premiered", "mpaa", "runtime",
        "genres", "studios", "countries", "tags", "trailer", "set",
        "directors", "writers", "cast", "art", "version"
    ],
    "tvshow": ["plot", "status", "premiered", "mpaa", "genres", "studios", "tags", "cast", "art"],
    "season": ["plot", "name", "art"],
    "episode": ["title", "plot", "runtime", "directors", "writers", "cast", "art", "version"],
    "set": ["overview", "name", "art"],
}


INTEGER_REVERT_COLUMNS = {
    ("movie", "idSet"),
    ("seasons", "season"),
}


def _coerce_revert_value(target_table, col, old_val):
    """Coerce empty/string values cleanly for integer columns so MariaDB strict mode never errors."""
    if (target_table, col) in INTEGER_REVERT_COLUMNS:
        raw = "" if old_val is None else str(old_val).strip()
        if not raw:
            return 0
        try:
            return int(raw)
        except ValueError:
            return 0
    return "" if old_val is None else old_val


def _handle_single_item_artwork_repair(adapter, settings, media_type, id_media, title):
    progress = ProgressDialog("Metadata Updatarr", "Checking artwork for {}...".format(title))

    def on_prog(cur, tot, msg):
        pct = (float(cur) / float(tot)) * 100 if tot > 0 else 0
        progress.update(pct, msg)
        return progress.is_canceled()

    try:
        broken_items, checked_cnt = scan_item_broken_artwork(
            adapter,
            media_type=media_type,
            media_id=id_media,
            settings=settings,
            progress_callback=on_prog,
            include_remote=True,
            include_local=True,
            include_children=(media_type == "tvshow"),
        )
    finally:
        progress.close()

    if not broken_items:
        show_ok_dialog(
            "Artwork Health Check",
            "Checked {} artwork reference(s) for {}:\nNo broken artwork links found!".format(checked_cnt, title)
        )
        return

    resolvable = [it for it in broken_items if it.get("new_url")]
    unresolvable = [it for it in broken_items if not it.get("new_url")]
    lines = [
        "=== Broken Artwork Preview: {} ===".format(title),
        "Checked: {} | Broken: {} | Resolvable: {} | Unresolvable: {}".format(
            checked_cnt, len(broken_items), len(resolvable), len(unresolvable)
        ),
        "--------------------------------------------------",
        ""
    ]
    for it in broken_items:
        code = it["status_code"]
        status_str = "Missing File" if code == "MISSING_FILE" else "HTTP {}".format(code)
        fix_str = "Replace via {} -> {}".format(it["source"], it["new_url"]) if it.get("new_url") else "No replacement found"
        lines.append(u"- [{}] {} ({}) [{}]\n  Broken: {}\n  Action: {}\n".format(
            it["media_type"], it["label"], it["art_type"], status_str, it["dead_url"], fix_str
        ))

    show_text_dialog("Broken Artwork Preview", "\n".join(lines))
    if HAS_XBMC:
        xbmc.sleep(200)

    opts = []
    modes = []
    if resolvable:
        opts.append("Replace {} Broken Art Link(s) Only (Backup First)".format(len(resolvable)))
        modes.append(False)
    if unresolvable:
        opts.append("Replace Resolved ({}) + Remove {} Dead Link(s)".format(len(resolvable), len(unresolvable)))
        modes.append(True)
    opts.append("Cancel")

    c_idx = show_select_dialog("Repair Broken Artwork?", opts)
    if c_idx < 0 or c_idx >= len(modes):
        return

    rep, rem, _ = repair_broken_artwork(
        adapter,
        broken_items=broken_items,
        remove_unresolvable=modes[c_idx],
        retention=settings.backup_retention,
    )
    show_notification("Metadata Updatarr", "Artwork: {} replaced, {} removed".format(rep, rem))
    if HAS_XBMC:
        xbmc.executebuiltin("Container.Refresh")


def _handle_single_item_metadata_scan(adapter, settings, media_type, id_media, title):
    progress = ProgressDialog("Metadata Updatarr", "Scanning missing metadata for {}...".format(title))
    try:
        updater = MetadataUpdater(adapter, settings)
        changes = updater.scan_single_item(media_type, id_media)
    finally:
        progress.close()

    if not changes:
        show_ok_dialog("Metadata Complete", u"No missing metadata found for:\n{}".format(title))
        return

    preview_lines = [
        u"=== Missing Metadata Found: {} ===".format(title),
        "Updates detected: {}".format(len(changes)),
        "--------------------------------------------------",
        "",
    ]
    for ch in changes:
        preview_lines.append(u"• [{}] {} ({})\n  {}\n".format(
            ch.target_table, ch.media_label, ch.source, ch.summary_parts()
        ))

    show_text_dialog("Item Metadata Preview", "\n".join(preview_lines))
    if HAS_XBMC:
        xbmc.sleep(200)

    choice = show_select_dialog(
        "Apply {} Update(s) to {}?".format(len(changes), title),
        [
            "Apply {} Update(s) (Backup First)".format(len(changes)),
            "Cancel",
        ]
    )
    if choice != 0:
        return

    apply_prog = ProgressDialog("Metadata Updatarr", "Backing up & applying updates...")
    try:
        applied, _ = updater.apply_metadata_changes(changes)
        apply_prog.close()
        show_notification("Metadata Updatarr", "Updated {} item(s)".format(applied))
        if HAS_XBMC:
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        apply_prog.close()
        log("Single-item metadata update failed: {}".format(e), "error")
        show_ok_dialog("Update Failed", "Could not apply metadata updates:\n{}".format(e))


def _fetch_version_rows(adapter, media_type, id_media):
    if media_type == "movie":
        sql = """
        SELECT
            m.idMovie AS idMedia,
            m.c00 AS title,
            m.idFile AS default_file_id,
            f.idFile,
            f.strFilename,
            p.strPath,
            v.idType,
            vt.name AS type_name,
            1 AS in_videoversion
        FROM movie m
        JOIN videoversion v ON m.idMovie = v.idMedia AND v.media_type = 'movie'
        JOIN files f ON v.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversiontype vt ON v.idType = vt.id
        WHERE m.idMovie = %s

        UNION ALL

        SELECT
            m.idMovie AS idMedia,
            m.c00 AS title,
            m.idFile AS default_file_id,
            f.idFile,
            f.strFilename,
            p.strPath,
            NULL AS idType,
            NULL AS type_name,
            0 AS in_videoversion
        FROM movie m
        JOIN files f ON m.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversion v ON m.idFile = v.idFile
        WHERE m.idMovie = %s AND v.idFile IS NULL
        """
    elif media_type == "episode":
        sql = """
        SELECT
            e.idEpisode AS idMedia,
            e.c00 AS title,
            e.idFile AS default_file_id,
            f.idFile,
            f.strFilename,
            p.strPath,
            v.idType,
            vt.name AS type_name,
            1 AS in_videoversion
        FROM episode e
        JOIN videoversion v ON e.idEpisode = v.idMedia AND v.media_type = 'episode'
        JOIN files f ON v.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversiontype vt ON v.idType = vt.id
        WHERE e.idEpisode = %s

        UNION ALL

        SELECT
            e.idEpisode AS idMedia,
            e.c00 AS title,
            e.idFile AS default_file_id,
            f.idFile,
            f.strFilename,
            p.strPath,
            NULL AS idType,
            NULL AS type_name,
            0 AS in_videoversion
        FROM episode e
        JOIN files f ON e.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversion v ON e.idFile = v.idFile
        WHERE e.idEpisode = %s AND v.idFile IS NULL
        """
    else:
        return []
    return adapter.query(sql, (id_media, id_media))


def _handle_swap_default(adapter, settings, rows, media_type, id_media, title):
    ver_options = []
    for r in rows:
        is_def = (r["idFile"] == r["default_file_id"])
        star = "* " if is_def else "  "
        tag = " [ACTIVE DEFAULT]" if is_def else ""
        v_name = r["type_name"] or "Standard Edition"
        ver_options.append(u"{}{}{} ({})".format(star, v_name, tag, r["strFilename"]))

    v_choice = show_select_dialog("Select New Default Version: {}".format(title), ver_options)
    if v_choice < 0 or v_choice >= len(rows):
        return

    chosen_row = rows[v_choice]
    if chosen_row["idFile"] == chosen_row["default_file_id"]:
        show_notification("Metadata Updatarr", "Already the default version.")
        return

    confirm = show_yesno_dialog(
        "Confirm Default Swap",
        u"Set '{}' as the new default for:\n\n{}\n\nFile: {}".format(
            chosen_row["type_name"] or "Selected Version",
            title,
            chosen_row["strFilename"]
        )
    )
    if not confirm:
        return

    swap_default_version(
        adapter,
        id_media=id_media,
        media_type=media_type,
        target_file_id=chosen_row["idFile"],
        sync_watched=settings.sync_watched_on_swap,
        retention=settings.backup_retention
    )
    show_notification("Metadata Updatarr", "Default version updated!")
    if HAS_XBMC:
        xbmc.executebuiltin("Container.Refresh")


def _handle_update_version_tags(adapter, settings, rows, media_type, id_media, title):
    if not rows:
        show_notification("Metadata Updatarr", "No media files found for this item.")
        return

    type_rows = adapter.query("SELECT id, name FROM videoversiontype WHERE itemType = 1 ORDER BY name ASC;")
    type_dict = {r["name"].lower(): r["id"] for r in type_rows if r["name"]}
    max_type_id = max([r["id"] for r in type_rows] + [40400])

    for item in rows:
        filename = item["strFilename"]
        path = item["strPath"]
        in_videoversion = bool(item["in_videoversion"])
        id_file = item["idFile"]

        detected = None
        if settings.scan_nfo:
            detected = find_edition_from_nfo(path, filename)
        if not detected and settings.scan_filenames:
            detected = parse_edition_from_filename(filename)
            if not detected and path:
                detected = parse_edition_from_filename(os.path.basename(path.rstrip("/\\")))

        options = []
        if detected:
            options.append(u"Set to detected: '{}'".format(detected))
        options.append("Choose from existing version types...")
        options.append("Enter custom version name...")

        dlg_title = "Update Version: {} ({})".format(title, filename)
        choice = show_select_dialog(dlg_title, options)
        if choice < 0:
            continue

        target_name = None
        if detected and choice == 0:
            target_name = detected
        elif (detected and choice == 1) or (not detected and choice == 0):
            type_names = [r["name"] for r in type_rows if r["name"]]
            t_choice = show_select_dialog("Select Version Type", type_names)
            if t_choice >= 0:
                target_name = type_names[t_choice]
        elif HAS_XBMC:
            dialog = xbmcgui.Dialog()
            custom_name = dialog.input("Enter version name", defaultt=detected or "")
            if custom_name and custom_name.strip():
                target_name = custom_name.strip()

        if not target_name:
            continue

        norm_target = target_name.strip()
        is_new_type = norm_target.lower() not in type_dict
        if is_new_type:
            target_id = 40801 if max_type_id < 40800 else (max_type_id + 1)
        else:
            target_id = type_dict[norm_target.lower()]

        # Create row-scoped backup BEFORE any DB write so MariaDB DDL cannot implicitly commit inserts
        row_scopes = [{"table": "videoversion", "col": "idFile", "ids": [int(id_file)]}]
        extra_tbls = []
        if is_new_type:
            row_scopes.append({"table": "videoversiontype", "col": "id", "ids": [int(target_id)]})
            extra_tbls.append("videoversiontype")
        mgr = BackupManager(adapter, retention=settings.backup_retention)
        mgr.create_backup(extra_tables=extra_tbls or None, row_scopes=row_scopes)

        try:
            if is_new_type:
                adapter.execute(
                    "INSERT INTO videoversiontype (id, name, owner, itemType) VALUES (%s, %s, 2, 1)",
                    (target_id, norm_target)
                )
            if in_videoversion:
                adapter.execute(
                    "UPDATE videoversion SET idType = %s WHERE idFile = %s AND media_type = %s",
                    (target_id, id_file, media_type)
                )
            else:
                adapter.execute(
                    "INSERT INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (%s, %s, %s, 1, %s)",
                    (id_file, id_media, media_type, target_id)
                )
            adapter.commit()
        except Exception:
            adapter.rollback()
            raise

        if is_new_type:
            max_type_id = target_id
            type_dict[norm_target.lower()] = target_id

        show_notification("Metadata Updatarr", u"Updated to '{}'".format(norm_target))
        if HAS_XBMC:
            xbmc.executebuiltin("Container.Refresh")


def _handle_view_audit(audit_mgr, lock_mgr, media_type, id_media, title):
    entry = audit_mgr.get_item_audit(media_type, id_media)
    locked = sorted(lock_mgr.get_locked_fields(media_type, id_media))
    lines = [
        "=== Metadata Updatarr Audit: {} ===".format(title),
        "Item: {} #{}".format(media_type, id_media),
        "Locked fields: {}".format(", ".join(locked) if locked else "None"),
        "--------------------------------------------------",
    ]
    if not entry:
        lines.append("")
        lines.append("No metadata updates have been recorded by Metadata Updatarr for this item yet.")
    else:
        lines.append("Last updated: {}".format(entry.get("updated_at") or "Unknown"))
        lines.append("Provider source(s): {}".format(entry.get("source") or "Unknown"))
        lines.append("")
        fields = entry.get("fields") or {}
        if fields:
            lines.append("Updated fields:")
            for col, info in fields.items():
                fname = info.get("friendly") or col
                old_v = info.get("old") or "(empty)"
                new_v = info.get("new") or "(empty)"
                src = info.get("source") or entry.get("source") or ""
                lines.append(u"• {} [{}] (via {}):".format(fname, col, src))
                lines.append(u"  Old: {}".format(old_v))
                lines.append(u"  New: {}".format(new_v))
                lines.append("")
        extras = entry.get("extras") or []
        if extras:
            lines.append("Additional linked records added: {}".format(", ".join(extras)))
    show_text_dialog("Metadata Updatarr Audit", "\n".join(lines))


def _handle_revert_and_lock(adapter, settings, audit_mgr, lock_mgr, media_type, id_media, title):
    entry = audit_mgr.get_item_audit(media_type, id_media)
    fields = (entry or {}).get("fields") or {}
    if not entry or not fields:
        show_ok_dialog("Revert Field", "No reversible field updates are recorded for this item.")
        return

    cols = list(fields.keys())
    options = ["Revert ALL updated fields & lock item ({} field(s))".format(len(cols))]
    for col in cols:
        info = fields[col]
        fname = info.get("friendly") or col
        old_preview = (info.get("old") or "(empty)").replace("\n", " ")[:40]
        options.append(u"Revert '{}' -> '{}' (and lock)".format(fname, old_preview))

    idx = show_select_dialog("Revert & Lock: {}".format(title), options)
    if idx < 0:
        return

    target_table = entry["target_table"]
    id_col = entry["id_col"]
    mgr = BackupManager(adapter, retention=settings.backup_retention)
    mgr.create_backup(
        extra_tables=[target_table],
        row_scopes=[{"table": target_table, "col": id_col, "ids": [int(id_media)]}]
    )

    try:
        if idx == 0:
            set_clauses = ["{} = %s".format(c) for c in cols]
            params = [_coerce_revert_value(target_table, c, fields[c].get("old", "")) for c in cols] + [id_media]
            adapter.execute(
                "UPDATE {} SET {} WHERE {} = %s".format(target_table, ", ".join(set_clauses), id_col),
                tuple(params)
            )
            adapter.commit()
            lock_fields_to_add = [fields[c].get("friendly", c) for c in cols]
            lock_mgr.lock_fields(media_type, id_media, lock_fields_to_add)
            for c in cols:
                audit_mgr.remove_reverted_field(media_type, id_media, c)
            show_notification("Metadata Updatarr", "Reverted & locked {} field(s)".format(len(cols)))
        else:
            chosen_col = cols[idx - 1]
            info = fields[chosen_col]
            fname = info.get("friendly", chosen_col)
            reverted_val = _coerce_revert_value(target_table, chosen_col, info.get("old", ""))
            adapter.execute(
                "UPDATE {} SET {} = %s WHERE {} = %s".format(target_table, chosen_col, id_col),
                (reverted_val, id_media)
            )
            adapter.commit()
            lock_mgr.lock_fields(media_type, id_media, [fname])
            audit_mgr.remove_reverted_field(media_type, id_media, chosen_col)
            show_notification("Metadata Updatarr", "Reverted & locked '{}'".format(fname))
    except Exception:
        adapter.rollback()
        raise

    if HAS_XBMC:
        xbmc.executebuiltin("Container.Refresh")


def _handle_export_nfo(adapter, media_type, id_media, title):
    mode = show_select_dialog(
        "Export Metadata to Sidecar .nfo: {}".format(title),
        [
            "Fill Missing Tags in .nfo Only (Preserves Existing Tags)",
            "Overwrite Metadata Tags in .nfo from Kodi DB (Preserves Custom Tags)",
            "Cancel",
        ]
    )
    if mode not in (0, 1):
        return
    overwrite = (mode == 1)
    res = export_item_nfo(adapter, media_type, id_media, overwrite_existing_tags=overwrite, dry_run=False)
    if res["status"] == "written":
        show_ok_dialog(
            "Sidecar .nfo Updated",
            u"Updated: {}\n\nFields written: {}".format(res["path"], ", ".join(res["fields_written"]))
        )
        show_notification("Metadata Updatarr", "Exported metadata to .nfo")
    elif res["status"] == "unchanged":
        show_ok_dialog("Sidecar .nfo Up to Date", u"No new fields needed to be written to:\n{}".format(res["path"]))
    elif res["status"] == "error":
        show_ok_dialog("Export Failed", u"Could not write {}:\n{}".format(res["path"], res["error"]))
    else:
        show_ok_dialog("Export Skipped", "No writable file path was found for this item.")


def _handle_lock_menu(lock_mgr, media_type, id_media, title):
    avail_fields = LOCKABLE_FIELDS_BY_TYPE.get(media_type, ["plot", "art"])
    while True:
        locked = lock_mgr.get_locked_fields(media_type, id_media)
        all_locked = "*" in locked
        options = [
            "{} Lock ENTIRE item (Keep all current values)".format("[LOCKED]" if all_locked else "[UNLOCKED]"),
            "Unlock ALL fields on this item",
        ]
        for f in avail_fields:
            is_l = all_locked or (f in locked)
            options.append("{} Field: {}".format("[LOCKED]" if is_l else "[UNLOCKED]", f))

        idx = show_select_dialog("Keep / Lock Values: {}".format(title), options)
        if idx < 0:
            break
        if idx == 0:
            if all_locked:
                lock_mgr.unlock_fields(media_type, id_media, ["*"])
                show_notification("Metadata Updatarr", "Item unlocked")
            else:
                lock_mgr.lock_fields(media_type, id_media, ["*"])
                show_notification("Metadata Updatarr", "Entire item locked")
        elif idx == 1:
            lock_mgr.unlock_fields(media_type, id_media, None)
            show_notification("Metadata Updatarr", "Cleared all locks for item")
        else:
            chosen_f = avail_fields[idx - 2]
            if all_locked:
                # Convert full lock into all other fields except chosen_f
                remaining = [af for af in avail_fields if af != chosen_f]
                lock_mgr.unlock_fields(media_type, id_media, None)
                if remaining:
                    lock_mgr.lock_fields(media_type, id_media, remaining)
                show_notification("Metadata Updatarr", "Unlocked '{}'".format(chosen_f))
            elif chosen_f in locked:
                lock_mgr.unlock_fields(media_type, id_media, [chosen_f])
                show_notification("Metadata Updatarr", "Unlocked '{}'".format(chosen_f))
            else:
                lock_mgr.lock_fields(media_type, id_media, [chosen_f])
                show_notification("Metadata Updatarr", "Locked '{}'".format(chosen_f))


def run_context_update():
    if not HAS_XBMC:
        log("Context menu can only be run inside Kodi.", "warning")
        return

    db_id_str = xbmc.getInfoLabel("ListItem.DBID")
    raw_type = (xbmc.getInfoLabel("ListItem.DBType") or "").strip().lower()
    title = xbmc.getInfoLabel("ListItem.Title") or xbmc.getInfoLabel("ListItem.Label") or "Selected Item"

    if not db_id_str or not db_id_str.isdigit():
        show_notification("Metadata Updatarr", "Could not identify selected library item.")
        return

    id_media = int(db_id_str)
    media_type = raw_type if raw_type in ("movie", "tvshow", "season", "episode", "set") else "movie"

    settings = AddonSettings()
    config = resolve_database_config(settings)

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Context menu DB error: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    try:
        db_key = adapter.get_display_name()
        lock_mgr = FieldLockManager(db_key)
        audit_mgr = AuditManager(db_key)

        rows = _fetch_version_rows(adapter, media_type, id_media) if media_type in ("movie", "episode") else []
        args = sys.argv[1:] if len(sys.argv) > 1 else []
        if any("swap" in a.lower() or "default" in a.lower() for a in args) and len(rows) > 1:
            _handle_swap_default(adapter, settings, rows, media_type, id_media, title)
            return

        actions = []
        scan_lbl = (
            "Scan & Fill Missing Metadata (Show + Seasons + Episodes)"
            if media_type == "tvshow"
            else "Scan & Fill Missing Metadata Now"
        )
        actions.append(("scan_meta", scan_lbl))
        actions.append(("repair_art", "Repair Broken Artwork (404 / Missing Files)"))

        if media_type in ("movie", "episode"):
            if len(rows) > 1:
                cur_def = next((r for r in rows if r["idFile"] == r["default_file_id"]), None)
                cur_def_name = cur_def["type_name"] if (cur_def and cur_def["type_name"]) else "Default"
                actions.append(("swap", "Swap Default Version (Active: {})".format(cur_def_name)))
            if rows:
                actions.append(("version", "Update Video Version Name / Tag"))

        audit_entry = audit_mgr.get_item_audit(media_type, id_media)
        locked_set = lock_mgr.get_locked_fields(media_type, id_media)
        lock_badge = " [LOCKED]" if locked_set else ""

        actions.append(("audit", "View Metadata Audit & Sources"))
        if audit_entry and audit_entry.get("fields"):
            actions.append(("revert", "Revert & Lock Updated Field..."))
        actions.append(("lock", "Keep / Lock Item Fields{}".format(lock_badge)))
        if media_type in ("movie", "tvshow", "episode"):
            actions.append(("export_nfo", "Export / Sync Metadata to Sidecar .nfo"))

        choice = show_select_dialog("Metadata Updatarr: {}".format(title), [lbl for _, lbl in actions])
        if choice < 0 or choice >= len(actions):
            return

        act_key = actions[choice][0]
        if act_key == "scan_meta":
            _handle_single_item_metadata_scan(adapter, settings, media_type, id_media, title)
        elif act_key == "repair_art":
            _handle_single_item_artwork_repair(adapter, settings, media_type, id_media, title)
        elif act_key == "swap":
            _handle_swap_default(adapter, settings, rows, media_type, id_media, title)
        elif act_key == "version":
            _handle_update_version_tags(adapter, settings, rows, media_type, id_media, title)
        elif act_key == "audit":
            _handle_view_audit(audit_mgr, lock_mgr, media_type, id_media, title)
        elif act_key == "revert":
            _handle_revert_and_lock(adapter, settings, audit_mgr, lock_mgr, media_type, id_media, title)
        elif act_key == "lock":
            _handle_lock_menu(lock_mgr, media_type, id_media, title)
        elif act_key == "export_nfo":
            _handle_export_nfo(adapter, media_type, id_media, title)

    except Exception as e:
        log("Context menu update error: {}".format(e), "error")
        show_ok_dialog("Error", "Operation failed:\n{}".format(e))
    finally:
        adapter.close()


if __name__ == "__main__":
    run_context_update()
