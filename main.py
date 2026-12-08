# -*- coding: utf-8 -*-
"""
Main execution script and GUI controller for script.metadata.updatarr.
"""
import sys
import os

# Add addon directory to sys.path
ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
if ADDON_DIR not in sys.path:
    sys.path.insert(0, ADDON_DIR)

from lib.kodi_compat import (
    is_kodi, get_addon, log, show_notification, show_ok_dialog,
    show_yesno_dialog, show_select_dialog, show_text_dialog, show_input_dialog, ProgressDialog
)
from lib.config import AddonSettings, resolve_database_config, resolve_target_database_configs
from lib.db_adapter import get_adapter_for_config, list_mysql_video_databases
from lib.backup_manager import BackupManager
from lib.version_updater import (
    VersionUpdater, find_normalizable_labels, apply_label_normalization, reset_version_scan_cache
)
from lib.default_version_manager import (
    get_multiversion_items, swap_default_version,
    AUTO_DEFAULT_RULES, preview_auto_default_versions, apply_auto_default_versions
)
from lib.duplicate_grouper import (
    find_duplicate_movies, group_duplicate_movies,
    find_duplicate_episodes, group_duplicate_episodes,
    find_orphaned_videoversions, clean_orphaned_videoversions
)
from lib.artwork_health import (
    scan_broken_artwork, repair_broken_artwork, sync_artwork_repairs_to_secondary
)
from lib.custom_mappings import get_raw_custom_mappings, save_custom_mappings
from lib.metadata_updater import (
    MetadataUpdater, get_metadata_scan_cache_stats, reset_metadata_scan_cache
)
from lib.audit_manager import FieldLockManager, AuditManager
from lib.nfo_exporter import export_library_nfos
from lib.diagnostics import build_diagnostics_report
from lib.path_filter import load_saved_excluded_paths, save_excluded_paths
from lib.run_logger import build_summary_lines, write_run_log, get_log_dir


def _sync_extra_version_schemas(settings, extra_configs, force_full=False):
    """Apply video version updates to secondary MariaDB schemas when multi-schema sync is enabled."""
    synced_msgs = []
    for cfg in extra_configs:
        adapter = None
        try:
            adapter = get_adapter_for_config(cfg)
            adapter.connect()
            db_lbl = adapter.get_display_name()
            upd = VersionUpdater(adapter, settings)
            sres = upd.scan_for_changes(force_full=force_full, preserve_nfo_cache=True)
            if sres.changes:
                ares = upd.apply_changes(sres.changes)
                synced_msgs.append("{}: {} updated".format(db_lbl, ares.applied_count))
            else:
                synced_msgs.append("{}: up to date".format(db_lbl))
        except Exception as e:
            log("Secondary schema version sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if adapter:
                adapter.close()
    return synced_msgs


def run_scan_and_update(dry_run=False, force_full=False, preserve_nfo_cache=False):
    settings = AddonSettings()
    configs = resolve_target_database_configs(settings) if not dry_run else [resolve_database_config(settings)]
    config = configs[0]
    extra_configs = configs[1:]
    log("Resolved DB configuration: {}".format(config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog(
            "Connection Error",
            "Could not connect to Kodi video database:\n{}\n\nPlease check addon settings.".format(e)
        )
        return

    targets = []
    if settings.scan_movies:
        targets.append("Movies")
    if settings.scan_episodes:
        targets.append("TV")
    targets_label = " + ".join(targets) if targets else "None"

    db_label = adapter.get_display_name()
    mode_label = "Dry Run: " if dry_run else ""
    progress = ProgressDialog(
        "Metadata Updatarr",
        "{}Scanning {} [{}]...".format(mode_label, db_label, targets_label)
    )
    updater = VersionUpdater(adapter, settings)

    def on_progress(current, total, title, found_count=0):
        pct = (float(current) / float(total)) * 100 if total > 0 else 0
        progress.update(
            pct,
            "{}Scanning {} [{}] ({}/{}) | Found: {}".format(
                mode_label, db_label, targets_label, current, total, found_count
            ),
            title
        )
        return not progress.is_canceled()

    try:
        scan_res = updater.scan_for_changes(
            progress_callback=on_progress,
            force_full=force_full,
            preserve_nfo_cache=preserve_nfo_cache
        )
    finally:
        progress.close()

    changes = scan_res.changes
    if not changes:
        extra_note = ""
        if extra_configs and not dry_run:
            extra_res = _sync_extra_version_schemas(settings, extra_configs, force_full=force_full)
            if extra_res:
                extra_note = "\n\nSecondary schemas:\n" + "\n".join(extra_res)
        show_ok_dialog(
            "Scan Complete",
            "Your video versions are already up to date! No changes needed.{}".format(extra_note)
        )
        adapter.close()
        return

    # Build summary lines for display
    summary_lines = [
        "Found {} version update(s) to apply:".format(len(changes)),
        ""
    ]
    for ch in changes[:10]:
        tag = "[Movie]" if ch.media_type == "movie" else "[Episode]"
        summary_lines.append(u"• {} {}: '{}' -> '{}'".format(
            tag, ch.title, ch.current_type, ch.target_type
        ))
    if len(changes) > 10:
        summary_lines.append("... and {} more.".format(len(changes) - 10))

    if dry_run:
        full_report = build_summary_lines(
            config=config,
            total_scanned=scan_res.total_scanned,
            changes=changes,
            is_dry_run=True
        )
        show_text_dialog("Dry Run Preview", "\n".join(full_report))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        dry_choice = show_select_dialog(
            "Dry Run Complete ({} updates found)".format(len(changes)),
            [
                "Apply {} Changes to {}".format(len(changes), db_label),
                "Close without Applying"
            ]
        )
        if dry_choice != 0:
            adapter.close()
            return
    else:
        # Real run: confirm with user first
        confirm_msg = "{}\n\nA backup will be created before any changes are written. Proceed with updating the database?".format(
            "\n".join(summary_lines)
        )
        if not show_yesno_dialog("Confirm Database Update", confirm_msg):
            adapter.close()
            return

    # Apply updates with progress dialog
    apply_progress = ProgressDialog(
        "Metadata Updatarr",
        "Creating backup & updating {}...".format(db_label)
    )

    def on_apply_progress(current, total, title):
        pct = (float(current) / float(total)) * 100 if total > 0 else 0
        apply_progress.update(
            pct,
            "Updating {} ({}/{})...".format(db_label, current, total),
            title
        )
        return not apply_progress.is_canceled()

    try:
        res = updater.apply_changes(changes, progress_callback=on_apply_progress)
        apply_progress.close()

        summary_report = build_summary_lines(
            config=config,
            total_scanned=scan_res.total_scanned,
            changes=changes,
            applied_count=res.applied_count,
            new_types=res.new_types_created,
            backup_info=res.backup_info
        )
        log_path = write_run_log(summary_report)
        if log_path:
            summary_report = build_summary_lines(
                config=config,
                total_scanned=scan_res.total_scanned,
                changes=changes,
                applied_count=res.applied_count,
                new_types=res.new_types_created,
                backup_info=res.backup_info,
                log_path=log_path
            )

        show_text_dialog("Update Summary", "\n".join(summary_report))
        show_notification("Metadata Updatarr", "Updated {} versions".format(res.applied_count))
        if extra_configs:
            _sync_extra_version_schemas(settings, extra_configs, force_full=force_full)
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        apply_progress.close()
        log("Error during update: {}".format(e), "error")
        err_report = build_summary_lines(
            config=config,
            total_scanned=scan_res.total_scanned,
            changes=changes,
            applied_count=0,
            error_msg=str(e)
        )
        log_path = write_run_log(err_report)
        err_msg = "An error occurred during database update:\n{}".format(e)
        if log_path:
            err_msg += "\n\nLog saved to:\n{}".format(log_path)
        show_ok_dialog("Update Failed", err_msg)
    finally:
        adapter.close()


def run_manual_backup():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    log("Resolved DB configuration for manual backup: {}".format(config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database for backup:\n{}".format(e))
        return

    progress = ProgressDialog("Metadata Updatarr", "Creating database backup...")
    try:
        mgr = BackupManager(adapter, retention=settings.backup_retention)
        bak_info = mgr.create_backup()
        progress.close()
        show_ok_dialog(
            "Backup Successful",
            "Database backup created successfully!\n\nIdentifier: {}\nDetails: {}".format(
                bak_info.label, bak_info.extra_info
            )
        )
        show_notification("Metadata Updatarr", "Backup created")
    except Exception as e:
        progress.close()
        log("Error during backup: {}".format(e), "error")
        show_ok_dialog("Backup Failed", "Failed to create database backup:\n{}".format(e))
    finally:
        adapter.close()


def run_restore():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    log("Resolving DB for restore: {}".format(config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database for restore:\n{}".format(e))
        return

    mgr = BackupManager(adapter, retention=settings.backup_retention)
    backups = mgr.list_backups()

    if not backups:
        adapter.close()
        show_ok_dialog("Restore Backup", "No database backups were found.")
        return

    menu_items = []
    for b in backups:
        menu_items.append("{} | {}".format(b.label, b.extra_info))

    idx = show_select_dialog("Select a Backup to Restore", menu_items)
    if idx < 0 or idx >= len(backups):
        adapter.close()
        return

    selected_backup = backups[idx]
    confirm_text = "Are you sure you want to restore the database to:\n\n{}\n\n(A safety pre-restore backup will be created automatically before restoring)".format(
        selected_backup.label
    )
    if not show_yesno_dialog("Confirm Restore", confirm_text):
        adapter.close()
        return

    progress = ProgressDialog("Restoring Backup", "Restoring video version database...")
    try:
        mgr.restore_backup(selected_backup)
        progress.close()
        show_ok_dialog(
            "Restore Complete",
            "Database has been successfully restored to:\n{}".format(selected_backup.label)
        )
        show_notification("Metadata Updatarr", "Restore complete")
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        progress.close()
        log("Error during restore: {}".format(e), "error")
        show_ok_dialog("Restore Failed", "Failed to restore backup:\n{}".format(e))
    finally:
        adapter.close()


def run_manage_default_versions():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    log("Resolving DB for manage default versions: {}".format(config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    try:
        while True:
            # Fetch all multi-version items
            items = get_multiversion_items(adapter)
            if not items:
                show_ok_dialog("Default Versions", "No multi-version movies or episodes found in the database.")
                break

            display_items = []
            for it in items:
                tag = "[Movie]" if it.media_type == "movie" else "[TV]"
                def_ver = it.get_default_version()
                def_name = def_ver.type_name if def_ver else "Unknown"
                display_items.append(u"{} {}  (Default: {})".format(tag, it.title, def_name))

            selected_idx = show_select_dialog("Select Title to Manage Versions", display_items)
            if selected_idx < 0 or selected_idx >= len(items):
                break

            chosen_item = items[selected_idx]

            # Show versions for chosen item
            ver_labels = []
            for v in chosen_item.versions:
                star = "* " if v.is_default else "  "
                status = " [ACTIVE DEFAULT]" if v.is_default else ""
                ver_labels.append(u"{}{}{} ({})".format(star, v.type_name, status, v.filename))

            v_idx = show_select_dialog(
                u"Select Default Version for: {}".format(chosen_item.title),
                ver_labels
            )
            if v_idx < 0 or v_idx >= len(chosen_item.versions):
                continue

            chosen_ver = chosen_item.versions[v_idx]
            if chosen_ver.is_default:
                show_notification("Metadata Updatarr", "'{}' is already the default version.".format(chosen_ver.type_name))
                continue

            confirm_msg = u"Set '{}' as the new default version for:\n\n{}\n\nFile: {}\n\n(A database backup will be created before updating)".format(
                chosen_ver.type_name, chosen_item.title, chosen_ver.filename
            )
            if not show_yesno_dialog("Confirm Default Version Change", confirm_msg):
                continue

            try:
                swap_default_version(
                    adapter,
                    id_media=chosen_item.id_media,
                    media_type=chosen_item.media_type,
                    target_file_id=chosen_ver.id_file,
                    sync_watched=settings.sync_watched_on_swap,
                    retention=settings.backup_retention
                )
                show_ok_dialog(
                    "Default Version Updated",
                    u"Successfully set default version to:\n'{}'\n\nTitle: {}".format(
                        chosen_ver.type_name, chosen_item.title
                    )
                )
                show_notification("Metadata Updatarr", u"Default set to '{}'".format(chosen_ver.type_name))
                if is_kodi():
                    import xbmc
                    xbmc.executebuiltin("Container.Refresh")
            except Exception as e:
                log("Error swapping default version: {}".format(e), "error")
                show_ok_dialog("Update Failed", "Could not swap default version:\n{}".format(e))

    finally:
        adapter.close()


def _sync_extra_normalize_schemas(settings, extra_configs):
    synced_msgs = []
    for cfg in extra_configs:
        sec_adapter = None
        try:
            sec_adapter = get_adapter_for_config(cfg)
            sec_adapter.connect()
            db_lbl = sec_adapter.get_display_name()
            sec_map = find_normalizable_labels(sec_adapter)
            if sec_map:
                upd_rows, rem_types, _ = apply_label_normalization(
                    sec_adapter, sec_map, retention=settings.backup_retention
                )
                synced_msgs.append("{}: {} row(s) normalized, {} orphan type(s) removed".format(db_lbl, upd_rows, rem_types))
            else:
                synced_msgs.append("{}: already normalized".format(db_lbl))
        except Exception as e:
            log("Secondary schema normalize sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if sec_adapter:
                sec_adapter.close()
    return synced_msgs


def run_normalize_db_labels():
    settings = AddonSettings()
    configs = resolve_target_database_configs(settings)
    config = configs[0]
    extra_configs = configs[1:]
    log("Resolving DB for normalizing version labels: {}".format(config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    try:
        mappings = find_normalizable_labels(adapter)
        if not mappings:
            extra_note = ""
            if extra_configs:
                extra_res = _sync_extra_normalize_schemas(settings, extra_configs)
                if extra_res:
                    extra_note = "\n\nSecondary schemas:\n" + "\n".join(extra_res)
            show_ok_dialog(
                "Normalize Version Labels",
                "All version labels in {} are already normalized!{}".format(db_label, extra_note)
            )
            return

        total_rows = sum(m[3] for m in mappings)
        preview_lines = [
            "=== Normalize Version Labels: {} ===".format(db_label),
            "Label groups to normalize: {}".format(len(mappings)),
            "Total video version rows affected: {}".format(total_rows),
            "--------------------------------------------------",
            ""
        ]
        for old_id, old_name, target_name, cnt in mappings:
            preview_lines.append(u"• '{}' (ID: {}, {} item(s)) -> '{}'".format(
                old_name, old_id, cnt, target_name
            ))

        show_text_dialog("Normalize Version Labels Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        choice = show_select_dialog(
            "Apply Label Normalization ({} rows)?".format(total_rows),
            [
                "Apply Normalization to {}".format(db_label),
                "Cancel"
            ]
        )
        if choice != 0:
            return

        updated_rows, removed_types, backup_info = apply_label_normalization(
            adapter, mappings, retention=settings.backup_retention
        )
        extra_msgs = _sync_extra_normalize_schemas(settings, extra_configs) if extra_configs else []

        report_lines = [
            "=== Normalize Version Labels: Complete ===",
            "Database: {}".format(db_label),
            "Rows updated: {}".format(updated_rows),
            "Orphaned custom types removed: {}".format(removed_types),
            "Backup: {}".format(backup_info.label if backup_info else "None"),
        ]
        if extra_msgs:
            report_lines.append("Secondary schemas: " + "; ".join(extra_msgs))
        report_lines.extend([
            "--------------------------------------------------",
            ""
        ] + [
            u"• '{}' -> '{}' ({} item(s))".format(old_name, target_name, cnt)
            for _oid, old_name, target_name, cnt in mappings
        ])
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(5, "Log file: {}".format(log_path))

        show_text_dialog("Normalization Complete", "\n".join(report_lines))
        show_notification("Metadata Updatarr", "Normalized {} version row(s)".format(updated_rows))
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        log("Error normalizing DB labels: {}".format(e), "error")
        show_ok_dialog("Normalization Failed", "An error occurred while normalizing labels:\n{}".format(e))
    finally:
        adapter.close()


def _sync_extra_auto_default_schemas(settings, extra_configs, rule_key, media_scope):
    synced_msgs = []
    for cfg in extra_configs:
        sec_adapter = None
        try:
            sec_adapter = get_adapter_for_config(cfg)
            sec_adapter.connect()
            db_lbl = sec_adapter.get_display_name()
            swapped_cnt, _ = apply_auto_default_versions(
                sec_adapter,
                rule=rule_key,
                media_type=media_scope,
                sync_watched=settings.sync_watched_on_swap,
                retention=settings.backup_retention,
                settings=settings
            )
            synced_msgs.append("{}: {} swapped".format(db_lbl, swapped_cnt))
        except Exception as e:
            log("Secondary schema auto-default sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if sec_adapter:
                sec_adapter.close()
    return synced_msgs


def run_auto_default_versions():
    settings = AddonSettings()
    rule_items = [
        ("4k_hdr", AUTO_DEFAULT_RULES["4k_hdr"]),
        ("directors_extended", AUTO_DEFAULT_RULES["directors_extended"]),
        ("theatrical", AUTO_DEFAULT_RULES["theatrical"]),
    ]
    r_idx = show_select_dialog(
        "Select Preferred Default Version Rule",
        [lbl for _, lbl in rule_items]
    )
    if r_idx < 0 or r_idx >= len(rule_items):
        return
    rule_key, rule_label = rule_items[r_idx]

    scope_opts = [
        (None, "Movies & TV Episodes"),
        ("movie", "Movies Only"),
        ("episode", "TV Episodes Only"),
    ]
    s_idx = show_select_dialog("Select Media Scope", [lbl for _, lbl in scope_opts])
    if s_idx < 0 or s_idx >= len(scope_opts):
        return
    media_scope, scope_label = scope_opts[s_idx]

    configs = resolve_target_database_configs(settings)
    config = configs[0]
    extra_configs = configs[1:]
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    try:
        planned = preview_auto_default_versions(
            adapter, rule=rule_key, media_type=media_scope, settings=settings
        )
        if not planned:
            extra_note = ""
            if extra_configs:
                extra_res = _sync_extra_auto_default_schemas(settings, extra_configs, rule_key, media_scope)
                if extra_res:
                    extra_note = "\n\nSecondary schemas:\n" + "\n".join(extra_res)
            show_ok_dialog(
                "Auto-Select Default Versions",
                "All multi-version items in {} [{}] already match '{}'!{}".format(
                    db_label, scope_label, rule_label, extra_note
                )
            )
            return

        preview_lines = [
            "=== Auto-Select Default Versions Preview ===",
            "Database: {}".format(db_label),
            "Rule: {}".format(rule_label),
            "Scope: {}".format(scope_label),
            "Items to swap: {}".format(len(planned)),
            "--------------------------------------------------",
            ""
        ]
        for p in planned:
            old_v = p["old_version"]
            new_v = p["new_version"]
            old_lbl = "{} ({})".format(old_v.type_name, old_v.filename) if old_v else "idFile {}".format(p["old_file_id"])
            new_lbl = "{} ({})".format(new_v.type_name, new_v.filename)
            tag = "[Movie]" if p["media_type"] == "movie" else "[TV]"
            preview_lines.append(u"- {} {}\n  Current: {}\n  New Default: {}\n".format(
                tag, p["title"], old_lbl, new_lbl
            ))

        show_text_dialog("Auto-Select Default Versions Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        choice = show_select_dialog(
            "Swap {} Default Version(s)?".format(len(planned)),
            [
                "Apply {} Default Swap(s) to {} (Backup First)".format(len(planned), db_label),
                "Cancel"
            ]
        )
        if choice != 0:
            return

        swapped_cnt, backup_info = apply_auto_default_versions(
            adapter,
            rule=rule_key,
            media_type=media_scope,
            sync_watched=settings.sync_watched_on_swap,
            retention=settings.backup_retention,
            settings=settings,
            planned=planned
        )
        extra_msgs = (
            _sync_extra_auto_default_schemas(settings, extra_configs, rule_key, media_scope)
            if extra_configs else []
        )
        report_lines = [
            "=== Auto-Select Default Versions: Complete ===",
            "Database: {}".format(db_label),
            "Rule: {}".format(rule_label),
            "Defaults swapped: {}".format(swapped_cnt),
            "Backup: {}".format(backup_info.label if backup_info else "None"),
        ]
        if extra_msgs:
            report_lines.append("Secondary schemas: " + "; ".join(extra_msgs))
        report_lines.extend([
            "--------------------------------------------------",
            ""
        ] + preview_lines[7:])
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(5, "Log file: {}".format(log_path))

        show_text_dialog("Auto-Select Default Versions Summary", "\n".join(report_lines))
        show_notification("Metadata Updatarr", "Swapped {} default version(s)".format(swapped_cnt))
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        log("Error auto-selecting default versions: {}".format(e), "error")
        show_ok_dialog("Update Failed", "Could not auto-select default versions:\n{}".format(e))
    finally:
        adapter.close()


def _sync_extra_duplicates_schemas(settings, extra_configs, mode_key):
    synced_msgs = []
    for cfg in extra_configs:
        sec_adapter = None
        try:
            sec_adapter = get_adapter_for_config(cfg)
            sec_adapter.connect()
            db_lbl = sec_adapter.get_display_name()
            mm = em = oc = 0
            if mode_key in ("movies", "all"):
                mg = find_duplicate_movies(sec_adapter, settings=settings)
                if mg:
                    mm, _, _ = group_duplicate_movies(sec_adapter, mg, retention=settings.backup_retention)
            if mode_key in ("episodes", "all"):
                eg = find_duplicate_episodes(sec_adapter, settings=settings)
                if eg:
                    em, _, _ = group_duplicate_episodes(sec_adapter, eg, retention=settings.backup_retention)
            if mode_key in ("orphans", "all"):
                orps = find_orphaned_videoversions(sec_adapter)
                if orps:
                    oc, _ = clean_orphaned_videoversions(sec_adapter, orps, retention=settings.backup_retention)
            synced_msgs.append("{}: {}M/{}E merged, {} orphans cleaned".format(db_lbl, mm, em, oc))
        except Exception as e:
            log("Secondary schema duplicates sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if sec_adapter:
                sec_adapter.close()
    return synced_msgs


def run_group_duplicates():
    settings = AddonSettings()
    mode_opts = [
        ("movies", "Group Duplicate Movies (Same TMDB/IMDB ID)"),
        ("episodes", "Group Duplicate TV Episodes (Same Show + SxxExx)"),
        ("orphans", "Clean Orphaned Video Version Links"),
        ("all", "Scan All (Movies + TV Episodes + Orphaned Links)"),
    ]
    m_idx = show_select_dialog(
        "Group Duplicates & Clean Orphan Versions",
        [lbl for _, lbl in mode_opts]
    )
    if m_idx < 0 or m_idx >= len(mode_opts):
        return
    mode_key, mode_lbl = mode_opts[m_idx]

    configs = resolve_target_database_configs(settings)
    config = configs[0]
    extra_configs = configs[1:]
    log("Resolving DB for {}: {}".format(mode_lbl, config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    try:
        movie_groups = find_duplicate_movies(adapter, settings=settings) if mode_key in ("movies", "all") else []
        ep_groups = find_duplicate_episodes(adapter, settings=settings) if mode_key in ("episodes", "all") else []
        orphans = find_orphaned_videoversions(adapter) if mode_key in ("orphans", "all") else []

        if not movie_groups and not ep_groups and not orphans:
            extra_note = ""
            if extra_configs:
                extra_res = _sync_extra_duplicates_schemas(settings, extra_configs, mode_key)
                if extra_res:
                    extra_note = "\n\nSecondary schemas:\n" + "\n".join(extra_res)
            show_ok_dialog(
                "No Issues Found",
                "No duplicate entries or orphaned version links found in {} [{}]!{}".format(
                    db_label, mode_lbl, extra_note
                )
            )
            return

        preview_lines = [
            "=== Group Duplicates & Clean Orphans Preview: {} ===".format(db_label),
            "Duplicate movie groups: {}".format(len(movie_groups)),
            "Duplicate episode groups: {}".format(len(ep_groups)),
            "Orphaned videoversion rows: {}".format(len(orphans)),
            "--------------------------------------------------",
            ""
        ]
        for g in movie_groups:
            preview_lines.append(u"[Movie] {} [{}] ({} files)".format(
                g.title, g.key_label, 1 + len(g.secondaries)
            ))
            preview_lines.append(u"  Primary: {}".format(g.primary["strFilename"]))
            for s in g.secondaries:
                preview_lines.append(u"  + Merge: {}".format(s["strFilename"]))
            preview_lines.append("")

        for g in ep_groups:
            preview_lines.append(u"[Episode] {} ({} files)".format(
                g.title, 1 + len(g.secondaries)
            ))
            preview_lines.append(u"  Primary: {}".format(g.primary["strFilename"]))
            for s in g.secondaries:
                preview_lines.append(u"  + Merge: {}".format(s["strFilename"]))
            preview_lines.append("")

        for o in orphans:
            preview_lines.append(u"[Orphan] {}:{} idFile={} ('{}') -> {}".format(
                o["media_type"], o["idMedia"], o["idFile"], o["type_name"], o["reason"]
            ))

        show_text_dialog("Duplicates & Orphans Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        total_actions = len(movie_groups) + len(ep_groups) + len(orphans)
        choice = show_select_dialog(
            "Apply {} Cleanup/Merge Item(s)?".format(total_actions),
            [
                "Apply Changes to {} (Backup First)".format(db_label),
                "Cancel"
            ]
        )
        if choice != 0:
            return

        m_merged = e_merged = o_cleaned = 0
        bak_labels = []
        if movie_groups:
            m_merged, _, b1 = group_duplicate_movies(adapter, movie_groups, retention=settings.backup_retention)
            if b1:
                bak_labels.append(b1.label)
        if ep_groups:
            e_merged, _, b2 = group_duplicate_episodes(adapter, ep_groups, retention=settings.backup_retention)
            if b2:
                bak_labels.append(b2.label)
        if orphans:
            # Re-query orphans in case duplicate merge already cleaned any
            fresh_orphans = find_orphaned_videoversions(adapter)
            if fresh_orphans:
                o_cleaned, b3 = clean_orphaned_videoversions(adapter, fresh_orphans, retention=settings.backup_retention)
                if b3:
                    bak_labels.append(b3.label)

        extra_msgs = (
            _sync_extra_duplicates_schemas(settings, extra_configs, mode_key)
            if extra_configs else []
        )

        report_lines = [
            "=== Group Duplicates & Clean Orphans: Complete ===",
            "Database: {}".format(db_label),
            "Movie groups merged: {}".format(m_merged),
            "Episode groups merged: {}".format(e_merged),
            "Orphaned version rows deleted: {}".format(o_cleaned),
            "Backup(s): {}".format(", ".join(bak_labels) if bak_labels else "None"),
        ]
        if extra_msgs:
            report_lines.append("Secondary schemas: " + "; ".join(extra_msgs))
        report_lines.extend([
            "--------------------------------------------------",
            ""
        ] + preview_lines[6:])
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(6, "Log file: {}".format(log_path))

        show_text_dialog("Duplicates & Orphans Summary", "\n".join(report_lines))
        show_notification(
            "Metadata Updatarr",
            "Merged {}M/{}E, cleaned {} orphans".format(m_merged, e_merged, o_cleaned)
        )
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        log("Error grouping duplicates / cleaning orphans: {}".format(e), "error")
        show_ok_dialog("Operation Failed", "An error occurred:\n{}".format(e))
    finally:
        adapter.close()


def run_switch_database():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    if config.db_type != "mysql":
        show_ok_dialog("Switch Database", "Database switching is only available for MariaDB/MySQL setups.")
        return

    try:
        dbs = list_mysql_video_databases(
            config.host, config.port, config.user, config.password, base_name=config.name
        )
    except Exception as e:
        show_ok_dialog("Connection Error", "Could not list databases on {}:\n{}".format(config.host, e))
        return

    if not dbs:
        show_ok_dialog("Switch Database", "No Kodi video databases found on {}.".format(config.host))
        return

    current_override = getattr(settings, "db_name_override", "") or ""
    options = ["Auto-detect (by running Kodi version)" + (" [ACTIVE]" if not current_override else "")]
    for db in dbs:
        tag = " [ACTIVE]" if current_override == db else ""
        options.append("{}{}".format(db, tag))

    idx = show_select_dialog("Select Target Database ({})".format(config.host), options)
    if idx < 0:
        return

    addon = get_addon()
    if not addon:
        return

    if idx == 0:
        addon.setSetting("db_auto_detect", "true")
        addon.setSetting("db_name_override", "")
        show_notification("Metadata Updatarr", "Database set to Auto-detect")
    else:
        chosen_db = dbs[idx - 1]
        addon.setSetting("db_auto_detect", "true")
        addon.setSetting("db_name_override", chosen_db)
        show_notification("Metadata Updatarr", "Target DB set to {}".format(chosen_db))


def run_view_logs():
    log_dir = get_log_dir()
    if not os.path.exists(log_dir):
        show_ok_dialog("Run Logs", "No run logs found yet.")
        return

    files = [
        f for f in os.listdir(log_dir)
        if f.startswith("updatarr_") and f.endswith(".log")
    ]
    files.sort(reverse=True)
    if not files:
        show_ok_dialog("Run Logs", "No run logs found yet.")
        return

    idx = show_select_dialog("Select a Run Log to View", files[:20])
    if idx < 0 or idx >= len(files):
        return

    chosen_path = os.path.join(log_dir, files[idx])
    try:
        with open(chosen_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        show_text_dialog(files[idx], content)
    except Exception as e:
        show_ok_dialog("Error", "Could not read log file:\n{}".format(e))


def _sync_extra_metadata_schemas(
    settings, extra_configs, include_seasons, include_movies, include_tvshows, include_episodes, include_sets, force_full
):
    """Apply missing metadata updates to secondary MariaDB schemas when multi-schema sync is enabled."""
    synced_msgs = []
    for cfg in extra_configs:
        adapter = None
        try:
            adapter = get_adapter_for_config(cfg)
            adapter.connect()
            db_lbl = adapter.get_display_name()
            upd = MetadataUpdater(adapter, settings)
            _, mchanges = upd.scan_missing_metadata(
                include_seasons=include_seasons,
                include_movies=include_movies,
                include_tvshows=include_tvshows,
                include_episodes=include_episodes,
                include_sets=include_sets,
                force_full=force_full,
                preserve_nfo_cache=True
            )
            if mchanges:
                mapplied, _ = upd.apply_metadata_changes(mchanges)
                synced_msgs.append("{}: {} updated".format(db_lbl, mapplied))
            else:
                synced_msgs.append("{}: up to date".format(db_lbl))
        except Exception as e:
            log("Secondary schema metadata sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if adapter:
                adapter.close()
    return synced_msgs


def run_missing_metadata_scan(dry_run=False, scope=None, force_full=False, preserve_nfo_cache=False):
    settings = AddonSettings()

    if scope is None:
        scope_options = [
            "Seasons Only (Plots, Names & Art - Fast)",
            "Movies Only (Metadata, Crew, Art & Media Info)",
            "Movie Sets Only (Collection Plots & Art)",
            "TV Shows Only (Plots, Local Age Ratings, Genres, Studios, Cast & Art)",
            "Episodes Only (Titles, Plots, Runtime, Crew, Stills & Media Info)",
            "All Missing Metadata (Incremental)",
            "All Missing Metadata (Full Rescan)"
        ]
        s_idx = show_select_dialog(
            "Select Missing Metadata Scope{}".format(" (Dry Run)" if dry_run else ""),
            scope_options
        )
        if s_idx < 0:
            return
        scope_map = {
            0: ("seasons", False),
            1: ("movies", False),
            2: ("sets", False),
            3: ("tvshows", False),
            4: ("episodes", False),
            5: ("all", False),
            6: ("all", True),
        }
        scope, force_full = scope_map[s_idx]

    include_seasons = scope in ("all", "seasons")
    include_movies = scope in ("all", "movies") and (scope == "movies" or getattr(settings, "update_missing_movie_plots", True))
    include_sets = scope in ("all", "sets") and (scope == "sets" or getattr(settings, "update_missing_set_metadata", True))
    include_tvshows = scope in ("all", "tvshows") and (scope == "tvshows" or getattr(settings, "update_missing_tv_metadata", True))
    include_episodes = scope in ("all", "episodes") and (scope == "episodes" or getattr(settings, "update_missing_tv_metadata", True))

    configs = resolve_target_database_configs(settings) if not dry_run else [resolve_database_config(settings)]
    config = configs[0]
    extra_configs = configs[1:]
    log("Resolved DB configuration for missing metadata (scope={}): {}".format(scope, config))

    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Failed to connect to database: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    mode_label = "Dry Run: " if dry_run else ""
    progress = ProgressDialog(
        "Metadata Updatarr",
        "{}Scanning {} [{}]...".format(mode_label, db_label, scope)
    )
    updater = MetadataUpdater(adapter, settings)

    def on_progress(current, total, title, found_count=0):
        pct = (float(current) / float(total)) * 100 if total > 0 else 0
        progress.update(
            pct,
            "{}Metadata [{}] {} ({}/{}) | Found: {}".format(mode_label, scope, db_label, current, total, found_count),
            title
        )
        return not progress.is_canceled()

    try:
        total_scanned, changes = updater.scan_missing_metadata(
            progress_callback=on_progress,
            include_seasons=include_seasons,
            include_movies=include_movies,
            include_tvshows=include_tvshows,
            include_episodes=include_episodes,
            include_sets=include_sets,
            force_full=force_full,
            preserve_nfo_cache=preserve_nfo_cache
        )
    finally:
        progress.close()

    if not changes:
        adapter.close()
        extra_note = ""
        if extra_configs and not dry_run:
            extra_res = _sync_extra_metadata_schemas(
                settings, extra_configs, include_seasons, include_movies, include_tvshows, include_episodes, include_sets, force_full
            )
            if extra_res:
                extra_note = "\n\nSecondary schemas:\n" + "\n".join(extra_res)
        show_ok_dialog("Missing Metadata", "No missing metadata found in {}!{}".format(db_label, extra_note))
        return

    preview_lines = [
        "=== Missing Metadata {}: {} ===".format("Preview" if dry_run else "Changes", db_label),
        "Items checked: {}".format(total_scanned),
        "Updates found: {}".format(len(changes)),
        "--------------------------------------------------",
        ""
    ]
    for ch in changes:
        preview_lines.append(u"• [{}] {} ({})\n  {}\n".format(
            ch.target_table, ch.media_label, ch.source, ch.summary_parts()
        ))

    if dry_run:
        show_text_dialog("Missing Metadata Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)
        choice = show_select_dialog(
            "Missing Metadata ({} updates found)".format(len(changes)),
            [
                "Apply {} Metadata Updates to {}".format(len(changes), db_label),
                "Close without Applying"
            ]
        )
        if choice != 0:
            adapter.close()
            return
    else:
        choice = show_select_dialog(
            "Apply {} Missing Metadata Updates?".format(len(changes)),
            [
                "Apply {} Updates to {} (Backup First)".format(len(changes), db_label),
                "Cancel"
            ]
        )
        if choice != 0:
            adapter.close()
            return

    apply_progress = ProgressDialog("Metadata Updatarr", "Backing up & updating {}...".format(db_label))

    def on_apply(current, total, label):
        pct = (float(current) / float(total)) * 100 if total > 0 else 0
        apply_progress.update(pct, "Updating metadata ({}/{})...".format(current, total), label)
        return not apply_progress.is_canceled()

    try:
        applied, backup_info = updater.apply_metadata_changes(changes, progress_callback=on_apply)
        apply_progress.close()

        report_lines = [
            "=== Missing Metadata Update Summary ===",
            "Database: {}".format(db_label),
            "Updates applied: {}".format(applied),
            "Backup: {}".format(backup_info.label if backup_info else "None"),
            "--------------------------------------------------",
            ""
        ] + preview_lines[5:]
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(4, "Log file: {}".format(log_path))

        show_text_dialog("Metadata Update Summary", "\n".join(report_lines))
        show_notification("Metadata Updatarr", "Updated {} metadata item(s)".format(applied))
        if extra_configs:
            _sync_extra_metadata_schemas(
                settings, extra_configs, include_seasons, include_movies, include_tvshows, include_episodes, include_sets, force_full
            )
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        apply_progress.close()
        log("Error updating missing metadata: {}".format(e), "error")
        show_ok_dialog("Update Failed", "An error occurred:\n{}".format(e))
    finally:
        adapter.close()


def run_all_updatarr():
    run_scan_and_update(dry_run=False, force_full=False, preserve_nfo_cache=False)
    run_missing_metadata_scan(dry_run=False, scope="all", force_full=False, preserve_nfo_cache=True)
    run_repair_broken_artwork()


def run_test_db_connection():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    log("Testing DB connection: {}".format(config))
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
        db_label = adapter.get_display_name()
        tables = set(adapter.get_tables())
        movie_cnt = adapter.query("SELECT COUNT(*) AS c FROM movie")[0]["c"] if "movie" in tables else 0
        show_cnt = adapter.query("SELECT COUNT(*) AS c FROM tvshow")[0]["c"] if "tvshow" in tables else 0
        season_cnt = adapter.query("SELECT COUNT(*) AS c FROM seasons WHERE season >= 0")[0]["c"] if "seasons" in tables else 0
        ver_str = "SQLite"
        if config.db_type == "mysql":
            try:
                vrow = adapter.query("SELECT VERSION() AS v")
                ver_str = "MariaDB / MySQL {}".format(vrow[0]["v"]) if vrow else "MariaDB / MySQL"
            except Exception:
                ver_str = "MariaDB / MySQL"
        adapter.close()
        show_ok_dialog(
            "Connection Successful",
            "Connected to: {}\nEngine: {}\nMovies: {} | TV Shows: {} | Seasons: {}".format(
                db_label, ver_str, movie_cnt, show_cnt, season_cnt
            )
        )
    except Exception as e:
        log("DB connection test failed: {}".format(e), "error")
        show_ok_dialog(
            "Connection Failed",
            "Could not connect using current settings:\n{}\n\nTarget: {}".format(e, config)
        )


def run_manage_excluded_paths():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    root_candidates = []
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
        rows = adapter.query(
            "SELECT DISTINCT p.strPath FROM path p "
            "WHERE p.idParentPath IS NULL OR p.idParentPath = 0 ORDER BY p.strPath ASC"
        )
        if not rows:
            rows = adapter.query("SELECT DISTINCT strPath FROM path ORDER BY strPath ASC LIMIT 50")
        root_candidates = [r["strPath"].strip() for r in rows if r.get("strPath")]
        adapter.close()
    except Exception as e:
        log("Could not load root paths from DB: {}".format(e), "debug")

    while True:
        saved = load_saved_excluded_paths()
        saved_norm = {s.replace("\\", "/").rstrip("/").lower(): s for s in saved}
        all_paths = list(root_candidates)
        for s in saved:
            k = s.replace("\\", "/").rstrip("/").lower()
            if all(p.replace("\\", "/").rstrip("/").lower() != k for p in all_paths):
                all_paths.append(s)

        options = ["+ Add custom excluded path or folder name..."]
        if saved:
            options.append("Clear all saved exclusions ({})".format(len(saved)))
        base_offset = len(options)

        for p in all_paths:
            pk = p.replace("\\", "/").rstrip("/").lower()
            tag = "[EXCLUDED] " if pk in saved_norm else "[INCLUDED] "
            options.append(tag + p)

        idx = show_select_dialog("Manage Excluded Library Paths", options)
        if idx < 0:
            break
        if idx == 0:
            if is_kodi():
                import xbmcgui
                custom = xbmcgui.Dialog().input("Enter path prefix or folder name to exclude")
                if custom and custom.strip():
                    saved.append(custom.strip())
                    save_excluded_paths(saved)
                    show_notification("Metadata Updatarr", "Excluded: {}".format(custom.strip()))
            else:
                break
        elif saved and idx == 1:
            if show_yesno_dialog("Clear Exclusions", "Remove all {} saved path exclusions?".format(len(saved))):
                save_excluded_paths([])
                show_notification("Metadata Updatarr", "Cleared saved path exclusions")
        else:
            chosen = all_paths[idx - base_offset]
            ck = chosen.replace("\\", "/").rstrip("/").lower()
            if ck in saved_norm:
                new_saved = [s for s in saved if s.replace("\\", "/").rstrip("/").lower() != ck]
                save_excluded_paths(new_saved)
                show_notification("Metadata Updatarr", "Included: {}".format(chosen))
            else:
                saved.append(chosen)
                save_excluded_paths(saved)
                show_notification("Metadata Updatarr", "Excluded: {}".format(chosen))


def _sync_extra_artwork_schemas(settings, extra_configs, broken_items, remove_dead):
    synced_msgs = []
    for cfg in extra_configs:
        sec_adapter = None
        try:
            sec_adapter = get_adapter_for_config(cfg)
            sec_adapter.connect()
            db_lbl = sec_adapter.get_display_name()
            rep, rem = sync_artwork_repairs_to_secondary(
                sec_adapter,
                broken_items=broken_items,
                remove_unresolvable=remove_dead,
                retention=settings.backup_retention
            )
            synced_msgs.append("{}: {} replaced, {} removed".format(db_lbl, rep, rem))
        except Exception as e:
            log("Secondary schema artwork sync error on {}: {}".format(cfg, e), "warning")
            synced_msgs.append("{}: error ({})".format(cfg.name, e))
        finally:
            if sec_adapter:
                sec_adapter.close()
    return synced_msgs


def run_repair_broken_artwork():
    settings = AddonSettings()
    scan_modes = [
        (True, False, "Remote HTTP/HTTPS Artwork URLs Only (404/410)"),
        (False, True, "Local / SMB Artwork Files Only (Missing Files)"),
        (True, True, "Both Remote URLs & Local / SMB Artwork Files"),
    ]
    sm_idx = show_select_dialog(
        "Select Artwork Health Scan Mode",
        [lbl for _, _, lbl in scan_modes]
    )
    if sm_idx < 0 or sm_idx >= len(scan_modes):
        return
    inc_remote, inc_local, mode_lbl = scan_modes[sm_idx]

    configs = resolve_target_database_configs(settings)
    config = configs[0]
    extra_configs = configs[1:]
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Broken art scan DB connection failed: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    progress = ProgressDialog("Metadata Updatarr", "Scanning artwork in {}...".format(db_label))

    def on_art_progress(cur, tot, msg):
        pct = (float(cur) / float(tot)) * 100 if tot > 0 else 0
        progress.update(pct, msg)
        return progress.is_canceled()

    try:
        broken_items, checked_urls = scan_broken_artwork(
            adapter,
            settings=settings,
            progress_callback=on_art_progress,
            include_remote=inc_remote,
            include_local=inc_local
        )
        progress.close()

        if not broken_items:
            show_ok_dialog(
                "Artwork Health Check",
                "Checked {} artwork reference(s) in {} [{}]:\nNo broken artwork links found!".format(
                    checked_urls, db_label, mode_lbl
                )
            )
            return

        resolvable = [it for it in broken_items if it.get("new_url")]
        unresolvable = [it for it in broken_items if not it.get("new_url")]

        preview_lines = [
            "=== Broken Artwork Scan: {} ===".format(db_label),
            "Mode: {}".format(mode_lbl),
            "Artwork entries checked: {}".format(checked_urls),
            "Broken artwork entries found: {}".format(len(broken_items)),
            "Live replacements found: {}".format(len(resolvable)),
            "Unresolvable broken links: {}".format(len(unresolvable)),
            "--------------------------------------------------",
            ""
        ]
        for it in broken_items:
            code = it["status_code"]
            status_str = "Missing File" if code == "MISSING_FILE" else "HTTP {}".format(code)
            if it.get("new_url"):
                fix_str = "Replace via {} -> {}".format(it["source"], it["new_url"])
            else:
                fix_str = "No replacement found"
            preview_lines.append(u"- [{}] {} ({}) [{}]\n  Broken: {}\n  Action: {}\n".format(
                it["media_type"], it["label"], it["art_type"], status_str, it["dead_url"], fix_str
            ))

        show_text_dialog("Broken Artwork Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        action_opts = []
        action_modes = []
        if resolvable:
            action_opts.append("Replace {} Broken Art Link(s) Only (Backup First)".format(len(resolvable)))
            action_modes.append(False)
        if unresolvable:
            action_opts.append(
                "Replace Resolved ({}) + Remove {} Dead Unresolvable Link(s)".format(
                    len(resolvable), len(unresolvable)
                )
            )
            action_modes.append(True)
        action_opts.append("Cancel")

        c_idx = show_select_dialog("Repair Broken Artwork?", action_opts)
        if c_idx < 0 or c_idx >= len(action_modes):
            return

        remove_dead = action_modes[c_idx]
        replaced_cnt, removed_cnt, backup_info = repair_broken_artwork(
            adapter,
            broken_items=broken_items,
            remove_unresolvable=remove_dead,
            retention=settings.backup_retention
        )
        extra_msgs = (
            _sync_extra_artwork_schemas(settings, extra_configs, broken_items, remove_dead)
            if extra_configs else []
        )

        report_lines = [
            "=== Broken Artwork Repair Summary ===",
            "Database: {}".format(db_label),
            "Artwork links replaced: {}".format(replaced_cnt),
            "Dead links removed: {}".format(removed_cnt),
            "Backup: {}".format(backup_info.label if backup_info else "None"),
        ]
        if extra_msgs:
            report_lines.append("Secondary schemas: " + "; ".join(extra_msgs))
        report_lines.extend([
            "--------------------------------------------------",
            ""
        ] + preview_lines[8:])
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(5, "Log file: {}".format(log_path))

        show_text_dialog("Artwork Repair Summary", "\n".join(report_lines))
        show_notification(
            "Metadata Updatarr",
            "Repaired {} art link(s), removed {} dead".format(replaced_cnt, removed_cnt)
        )
        if is_kodi():
            import xbmc
            xbmc.executebuiltin("Container.Refresh")
    except Exception as e:
        progress.close()
        log("Error scanning/repairing broken artwork: {}".format(e), "error")
        show_ok_dialog("Artwork Repair Error", "An error occurred:\n{}".format(e))
    finally:
        adapter.close()


def _resolve_item_title(adapter, tables, media_type, media_id):
    try:
        if media_type == "movie" and "movie" in tables:
            r = adapter.query("SELECT c00 FROM movie WHERE idMovie = %s", (media_id,))
            if r and r[0].get("c00"):
                return r[0]["c00"]
        elif media_type == "tvshow" and "tvshow" in tables:
            r = adapter.query("SELECT c00 FROM tvshow WHERE idShow = %s", (media_id,))
            if r and r[0].get("c00"):
                return r[0]["c00"]
        elif media_type == "episode" and "episode" in tables:
            r = adapter.query("SELECT c00, c12, c13 FROM episode WHERE idEpisode = %s", (media_id,))
            if r:
                return u"S{}E{} - {}".format(r[0].get("c12") or "0", r[0].get("c13") or "0", r[0].get("c00") or "Episode")
        elif media_type == "season" and "seasons" in tables:
            r = adapter.query("SELECT season, name FROM seasons WHERE idSeason = %s", (media_id,))
            if r:
                return r[0].get("name") or "Season {}".format(r[0].get("season"))
        elif media_type == "set" and "sets" in tables:
            r = adapter.query("SELECT strSet FROM sets WHERE idSet = %s", (media_id,))
            if r and r[0].get("strSet"):
                return r[0]["strSet"]
    except Exception:
        pass
    return "{} #{}".format(media_type, media_id)


def run_manage_locks_and_audit():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Locks/audit DB connection failed: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    tables = set(adapter.get_tables())
    try:
        lock_mgr = FieldLockManager(db_label)
        audit_mgr = AuditManager(db_label)

        while True:
            locked_items = lock_mgr.list_all_locks()
            recent_audits = audit_mgr.list_recent_audits(limit=50)
            top_opts = [
                "Manage Locked Items ({} locked)".format(len(locked_items)),
                "Browse Recent Audit History ({} shown)".format(len(recent_audits)),
            ]
            if locked_items:
                top_opts.append("Bulk Unlock ALL Items ({})".format(len(locked_items)))
            if recent_audits:
                top_opts.append("Clear Audit History for {}".format(db_label))

            top_idx = show_select_dialog("Locked Items & Audit History ({})".format(db_label), top_opts)
            if top_idx < 0:
                break

            if top_idx == 0:
                if not locked_items:
                    show_ok_dialog("Locked Items", "No items are currently locked in {}.".format(db_label))
                    continue
                while True:
                    locked_items = lock_mgr.list_all_locks()
                    if not locked_items:
                        break
                    l_opts = ["Unlock ALL {} Item(s)".format(len(locked_items))]
                    for mt, mid, flds in locked_items:
                        lbl = _resolve_item_title(adapter, tables, mt, mid)
                        f_str = "ENTIRE ITEM" if "*" in flds else ", ".join(flds)
                        l_opts.append(u"[{}] {} ({})".format(mt, lbl, f_str))
                    l_idx = show_select_dialog("Select Locked Item to Unlock", l_opts)
                    if l_idx < 0:
                        break
                    if l_idx == 0:
                        if show_yesno_dialog("Bulk Unlock", "Unlock all {} locked item(s)?".format(len(locked_items))):
                            cleared = lock_mgr.clear_all_locks()
                            show_notification("Metadata Updatarr", "Unlocked {} item(s)".format(cleared))
                            break
                    else:
                        mt, mid, flds = locked_items[l_idx - 1]
                        lbl = _resolve_item_title(adapter, tables, mt, mid)
                        if show_yesno_dialog("Unlock Item", u"Unlock all locked fields for:\n[{}] {}?".format(mt, lbl)):
                            lock_mgr.unlock_fields(mt, mid, None)
                            show_notification("Metadata Updatarr", u"Unlocked {}".format(lbl))

            elif top_idx == 1:
                if not recent_audits:
                    show_ok_dialog("Audit History", "No metadata audit history recorded yet for {}.".format(db_label))
                    continue
                while True:
                    a_opts = []
                    for _key, entry in recent_audits:
                        a_opts.append(u"{} | [{}] {} ({})".format(
                            entry.get("updated_at") or "?",
                            entry.get("target_table") or "?",
                            entry.get("label") or "Item",
                            entry.get("source") or "?"
                        ))
                    a_idx = show_select_dialog("Recent Metadata Audit History", a_opts)
                    if a_idx < 0 or a_idx >= len(recent_audits):
                        break
                    item_key, entry = recent_audits[a_idx]
                    lines = [
                        u"=== Audit Entry: {} ===".format(entry.get("label") or item_key),
                        "Key: {} | Table: {}".format(item_key, entry.get("target_table") or ""),
                        "Updated: {}".format(entry.get("updated_at") or ""),
                        "Source(s): {}".format(entry.get("source") or ""),
                        "--------------------------------------------------",
                        ""
                    ]
                    for col, info in (entry.get("fields") or {}).items():
                        lines.append(u"- {} [{}] ({}):".format(info.get("friendly") or col, col, info.get("source") or ""))
                        lines.append(u"  Old: {}".format(info.get("old") or "(empty)"))
                        lines.append(u"  New: {}".format(info.get("new") or "(empty)"))
                        lines.append("")
                    extras = entry.get("extras") or []
                    if extras:
                        lines.append("Linked records / repairs: " + ", ".join(extras))
                    show_text_dialog("Audit Entry Details", "\n".join(lines))

            elif locked_items and top_idx == 2:
                if show_yesno_dialog("Bulk Unlock", "Remove ALL {} item locks for {}?".format(len(locked_items), db_label)):
                    cleared = lock_mgr.clear_all_locks()
                    show_notification("Metadata Updatarr", "Unlocked {} item(s)".format(cleared))

            else:
                if show_yesno_dialog("Clear Audit History", "Clear all audit history for {}? (Locks are preserved)".format(db_label)):
                    cleared = audit_mgr.clear_audit_history()
                    show_notification("Metadata Updatarr", "Cleared {} audit record(s)".format(cleared))
    finally:
        adapter.close()


def run_reset_scan_caches():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    db_label = None
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
        db_label = adapter.get_display_name()
        adapter.close()
    except Exception:
        db_label = config.name

    stats = get_metadata_scan_cache_stats(db_label)
    options = [
        "Reset Metadata Retry Backoff Queue Only ({} waiting item(s))".format(stats["retry_queue"]),
        "Reset Metadata Incremental Scan Cache ({} tracked item(s))".format(stats["total_tracked"]),
        "Reset Video Versions Incremental Scan Cache ({})".format(db_label),
        "Reset ALL Scan & Retry Caches (All Databases)",
        "Cancel"
    ]
    idx = show_select_dialog("Reset Scan & Retry Cache", options)
    if idx < 0 or idx >= 4:
        return

    if idx == 0:
        n = reset_metadata_scan_cache(db_key=db_label, retry_queue_only=True)
        show_ok_dialog("Retry Cache Cleared", "Cleared {} item(s) from the metadata retry backoff queue.\nThey will be retried on the next scan.".format(n))
    elif idx == 1:
        n = reset_metadata_scan_cache(db_key=db_label, retry_queue_only=False)
        show_ok_dialog("Metadata Cache Cleared", "Cleared {} cached metadata scan entry(s) for {}.".format(n, db_label))
    elif idx == 2:
        n = reset_version_scan_cache(db_key=db_label)
        show_ok_dialog("Versions Cache Cleared", "Cleared {} cached version file ID(s) for {}.".format(n, db_label))
    elif idx == 3:
        if show_yesno_dialog("Reset All Caches", "Reset BOTH Video Versions and Missing Metadata scan/retry caches for ALL databases?"):
            n1 = reset_metadata_scan_cache(db_key=None, retry_queue_only=False)
            n2 = reset_version_scan_cache(db_key=None)
            show_ok_dialog("All Caches Cleared", "Cleared {} metadata entries and {} version entries.".format(n1, n2))


def run_export_nfos():
    settings = AddonSettings()
    scope_opts = [
        ("audited", "Items Enriched by Metadata Updatarr (Audited History - Fast)"),
        ("movies", "All Movies in Library"),
        ("tvshows", "All TV Shows in Library (tvshow.nfo)"),
        ("episodes", "All TV Episodes in Library"),
    ]
    s_idx = show_select_dialog("Select Scope for Sidecar .nfo Export", [lbl for _, lbl in scope_opts])
    if s_idx < 0 or s_idx >= len(scope_opts):
        return
    scope_key, scope_lbl = scope_opts[s_idx]

    mode_opts = [
        (False, "Fill Missing Tags in .nfo Only (Preserves Existing Tags - Recommended)"),
        (True, "Overwrite Metadata Tags in .nfo from Kodi DB (Preserves Custom Tags)"),
    ]
    m_idx = show_select_dialog("Select .nfo Write Mode", [lbl for _, lbl in mode_opts])
    if m_idx < 0 or m_idx >= len(mode_opts):
        return
    overwrite_tags, mode_lbl = mode_opts[m_idx]

    config = resolve_database_config(settings)
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("NFO export DB connection failed: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    db_label = adapter.get_display_name()
    progress = ProgressDialog("Metadata Updatarr", "Previewing sidecar .nfo export [{}]...".format(scope_key))
    w_prog = None

    def on_prog(cur, tot, lbl):
        pct = (float(cur) / float(tot)) * 100 if tot > 0 else 0
        progress.update(pct, "Checking .nfo files ({}/{})...".format(cur, tot), lbl)
        return not progress.is_canceled()

    try:
        preview_results, total_checked = export_library_nfos(
            adapter,
            settings=settings,
            scope=scope_key,
            overwrite_existing_tags=overwrite_tags,
            dry_run=True,
            progress_callback=on_prog
        )
        progress.close()

        writable = [r for r in preview_results if r["status"] == "written"]
        if not writable:
            show_ok_dialog(
                "Sidecar .nfo Export",
                "Checked {} item(s) [{}]:\nAll sidecar .nfo files are already up to date!".format(
                    total_checked, scope_lbl
                )
            )
            return

        preview_lines = [
            "=== Sidecar .nfo Export Preview: {} ===".format(db_label),
            "Scope: {}".format(scope_lbl),
            "Mode: {}".format(mode_lbl),
            "Items checked: {} | .nfo files to update/create: {}".format(total_checked, len(writable)),
            "--------------------------------------------------",
            ""
        ]
        for r in writable[:100]:
            preview_lines.append(u"- [{}] {}\n  File: {}\n  Tags: {}\n".format(
                r.get("media_type", ""), r.get("label", ""), r["path"], ", ".join(r["fields_written"])
            ))
        if len(writable) > 100:
            preview_lines.append("... and {} more .nfo files.".format(len(writable) - 100))

        show_text_dialog("Sidecar .nfo Export Preview", "\n".join(preview_lines))
        if is_kodi():
            import xbmc
            xbmc.sleep(200)

        c_idx = show_select_dialog(
            "Write {} Sidecar .nfo File(s)?".format(len(writable)),
            [
                "Write {} Sidecar .nfo File(s) Now".format(len(writable)),
                "Cancel"
            ]
        )
        if c_idx != 0:
            return

        w_prog = ProgressDialog("Metadata Updatarr", "Writing sidecar .nfo files...")

        def on_write_prog(cur, tot, lbl):
            pct = (float(cur) / float(tot)) * 100 if tot > 0 else 0
            w_prog.update(pct, "Writing .nfo files ({}/{})...".format(cur, tot), lbl)
            return not w_prog.is_canceled()

        write_results, _ = export_library_nfos(
            adapter,
            settings=settings,
            scope=scope_key,
            overwrite_existing_tags=overwrite_tags,
            dry_run=False,
            progress_callback=on_write_prog
        )
        w_prog.close()

        ok_written = [r for r in write_results if r["status"] == "written"]
        errored = [r for r in write_results if r["status"] == "error"]
        report_lines = [
            "=== Sidecar .nfo Export Complete ===",
            "Database: {}".format(db_label),
            "Scope: {}".format(scope_lbl),
            "Files written: {} | Errors: {}".format(len(ok_written), len(errored)),
            "--------------------------------------------------",
            ""
        ]
        for r in ok_written[:100]:
            report_lines.append(u"- {} ({})".format(r["path"], ", ".join(r["fields_written"])))
        for r in errored[:50]:
            report_lines.append(u"- [ERROR] {}: {}".format(r["path"], r.get("error", "")))
        log_path = write_run_log(report_lines)
        if log_path:
            report_lines.insert(4, "Log file: {}".format(log_path))

        show_text_dialog("Sidecar .nfo Export Summary", "\n".join(report_lines))
        show_notification("Metadata Updatarr", "Exported {} .nfo file(s)".format(len(ok_written)))
    except Exception as e:
        progress.close()
        if w_prog:
            w_prog.close()
        log("Error exporting sidecar NFOs: {}".format(e), "error")
        show_ok_dialog("Export Error", "An error occurred during .nfo export:\n{}".format(e))
    finally:
        adapter.close()


def run_manage_custom_mappings():
    """Interactive GUI editor for `custom_mappings.json` (`rename` and `ignore` rules)."""
    while True:
        raw = get_raw_custom_mappings()
        renames = dict(raw.get("rename") or {})
        ignores = list(raw.get("ignore") or [])

        options = [
            "+ Add Rename Rule (Raw Edition -> Display Name)...",
            "+ Add Ignored Edition Token...",
        ]
        entries = []
        for k in sorted(renames.keys(), key=lambda s: s.lower()):
            options.append("[RENAME] '{}' -> '{}'".format(k, renames[k]))
            entries.append(("rename", k))
        for tok in sorted(ignores, key=lambda s: s.lower()):
            options.append("[IGNORE] '{}'".format(tok))
            entries.append(("ignore", tok))

        has_clear = bool(entries)
        if has_clear:
            options.append("Clear All Custom Mappings ({})".format(len(entries)))

        idx = show_select_dialog("Manage Custom Version Mappings", options)
        if idx < 0:
            break

        if idx == 0:
            src_tok = (show_input_dialog("Enter raw edition text to match (e.g. Hybrid)") or "").strip()
            if not src_tok:
                continue
            dst_lbl = (show_input_dialog("Enter target version label for '{}'".format(src_tok)) or "").strip()
            if not dst_lbl:
                continue
            renames[src_tok] = dst_lbl
            save_custom_mappings(renames, ignores)
            show_notification("Metadata Updatarr", "Mapped '{}' -> '{}'".format(src_tok, dst_lbl))
        elif idx == 1:
            ig_tok = (show_input_dialog("Enter edition token to ignore (e.g. Proper)") or "").strip()
            if not ig_tok:
                continue
            if all(x.lower() != ig_tok.lower() for x in ignores):
                ignores.append(ig_tok)
            save_custom_mappings(renames, ignores)
            show_notification("Metadata Updatarr", "Ignored token: '{}'".format(ig_tok))
        elif has_clear and idx == len(options) - 1:
            if show_yesno_dialog("Clear Custom Mappings", "Remove all {} custom version rules?".format(len(entries))):
                save_custom_mappings({}, [])
                show_notification("Metadata Updatarr", "Cleared custom mappings")
        else:
            kind, key = entries[idx - 2]
            if kind == "rename":
                act = show_select_dialog(
                    "Rule: '{}' -> '{}'".format(key, renames[key]),
                    ["Edit Target Label", "Delete Rule", "Cancel"]
                )
                if act == 0:
                    new_lbl = (show_input_dialog("New target label for '{}'".format(key), renames[key]) or "").strip()
                    if new_lbl:
                        renames[key] = new_lbl
                        save_custom_mappings(renames, ignores)
                        show_notification("Metadata Updatarr", "Updated '{}'".format(key))
                elif act == 1:
                    renames.pop(key, None)
                    save_custom_mappings(renames, ignores)
                    show_notification("Metadata Updatarr", "Deleted rule '{}'".format(key))
            else:
                if show_yesno_dialog("Delete Ignored Token", "Stop ignoring '{}'?".format(key)):
                    ignores = [x for x in ignores if x != key]
                    save_custom_mappings(renames, ignores)
                    show_notification("Metadata Updatarr", "Removed '{}'".format(key))


def run_library_diagnostics():
    settings = AddonSettings()
    config = resolve_database_config(settings)
    try:
        adapter = get_adapter_for_config(config)
        adapter.connect()
    except Exception as e:
        log("Diagnostics DB connection failed: {}".format(e), "error")
        show_ok_dialog("Connection Error", "Could not connect to database:\n{}".format(e))
        return

    progress = ProgressDialog("Metadata Updatarr", "Analyzing library health & quotas...")
    try:
        lines = build_diagnostics_report(adapter, settings)
        progress.close()
        show_text_dialog("Library Health & Quota Dashboard", "\n".join(lines))
    except Exception as e:
        progress.close()
        log("Error generating diagnostics report: {}".format(e), "error")
        show_ok_dialog("Diagnostics Error", "Could not generate report:\n{}".format(e))
    finally:
        adapter.close()


def open_settings():
    addon = get_addon()
    if addon:
        addon.openSettings()


def main():
    args = sys.argv[1:] if len(sys.argv) > 1 else []

    if "--all" in args or "action=all" in args:
        run_all_updatarr()
        return
    elif "--scan" in args or "action=scan" in args:
        run_scan_and_update(dry_run=False)
        return
    elif "--full-scan" in args or "action=fullscan" in args:
        run_scan_and_update(dry_run=False, force_full=True)
        return
    elif "--dry-run" in args or "action=dryrun" in args:
        run_scan_and_update(dry_run=True)
        return
    elif "--metadata" in args or "action=metadata" in args:
        run_missing_metadata_scan(dry_run=False)
        return
    elif "--metadata-dry-run" in args or "action=metadatadryrun" in args:
        run_missing_metadata_scan(dry_run=True)
        return
    elif "--defaults" in args or "action=defaults" in args:
        run_manage_default_versions()
        return
    elif "--auto-defaults" in args or "action=autodefaults" in args:
        run_auto_default_versions()
        return
    elif "--normalize" in args or "action=normalize" in args:
        run_normalize_db_labels()
        return
    elif "--group-duplicates" in args or "action=groupduplicates" in args:
        run_group_duplicates()
        return
    elif "--repair-art" in args or "action=repairart" in args:
        run_repair_broken_artwork()
        return
    elif "--export-nfo" in args or "action=exportnfo" in args:
        run_export_nfos()
        return
    elif "--locks" in args or "action=locks" in args:
        run_manage_locks_and_audit()
        return
    elif "--reset-cache" in args or "action=resetcache" in args:
        run_reset_scan_caches()
        return
    elif "--mappings" in args or "action=mappings" in args:
        run_manage_custom_mappings()
        return
    elif "--switch-db" in args or "action=switchdb" in args:
        run_switch_database()
        return
    elif "--logs" in args or "action=logs" in args:
        run_view_logs()
        return
    elif "--backup" in args or "action=backup" in args:
        run_manual_backup()
        return
    elif "--restore" in args or "action=restore" in args:
        run_restore()
        return
    elif "--test-db" in args or "action=testdb" in args:
        run_test_db_connection()
        return
    elif "--excluded-paths" in args or "action=excludedpaths" in args:
        run_manage_excluded_paths()
        return
    elif "--status" in args or "action=status" in args:
        run_library_diagnostics()
        return

    # Interactive GUI Menu
    menu_options = [
        "Run All (Video Versions + Missing Metadata + Artwork Repair)",
        "Video Versions: Scan & Update (Incremental)",
        "Video Versions: Full Rescan & Update",
        "Video Versions: Dry Run (Preview Changes)",
        "Video Versions: Manage Default Versions",
        "Video Versions: Auto-Select Preferred Defaults",
        "Video Versions: Normalize Labels in DB",
        "Video Versions: Group Duplicates & Clean Orphans",
        "Missing Metadata: Scan & Update",
        "Missing Metadata: Dry Run (Preview)",
        "Artwork: Scan & Repair Broken (404 / Missing) Links",
        "Metadata: Export Enriched Metadata to .nfo Files",
        "Library Health & Quota Dashboard",
        "Manage Locked Items & Audit History",
        "Manage Custom Version Mappings",
        "Manage Excluded Library Paths",
        "Reset Incremental Scan & Retry Cache",
        "Switch Target Database",
        "View Run Logs",
        "Create Database Backup",
        "Restore Database Backup",
        "Settings"
    ]

    choice = show_select_dialog("Metadata Updatarr", menu_options)
    if choice == 0:
        run_all_updatarr()
    elif choice == 1:
        run_scan_and_update(dry_run=False, force_full=False)
    elif choice == 2:
        run_scan_and_update(dry_run=False, force_full=True)
    elif choice == 3:
        run_scan_and_update(dry_run=True, force_full=True)
    elif choice == 4:
        run_manage_default_versions()
    elif choice == 5:
        run_auto_default_versions()
    elif choice == 6:
        run_normalize_db_labels()
    elif choice == 7:
        run_group_duplicates()
    elif choice == 8:
        run_missing_metadata_scan(dry_run=False)
    elif choice == 9:
        run_missing_metadata_scan(dry_run=True)
    elif choice == 10:
        run_repair_broken_artwork()
    elif choice == 11:
        run_export_nfos()
    elif choice == 12:
        run_library_diagnostics()
    elif choice == 13:
        run_manage_locks_and_audit()
    elif choice == 14:
        run_manage_custom_mappings()
    elif choice == 15:
        run_manage_excluded_paths()
    elif choice == 16:
        run_reset_scan_caches()
    elif choice == 17:
        run_switch_database()
    elif choice == 18:
        run_view_logs()
    elif choice == 19:
        run_manual_backup()
    elif choice == 20:
        run_restore()
    elif choice == 21:
        open_settings()


if __name__ == "__main__":
    main()
