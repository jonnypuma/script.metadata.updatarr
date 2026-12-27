# -*- coding: utf-8 -*-
"""
Background service for script.metadata.updatarr.
Handles scheduled runs (persisted across Kodi restarts for Weekly/Monthly intervals),
video-library scan triggers, startup runs, playback deferral guard, and background run logs.
"""
import sys
import os
import json
import time
import datetime

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
if ADDON_DIR not in sys.path:
    sys.path.insert(0, ADDON_DIR)

from lib.kodi_compat import translate_path, make_dirs, log, show_notification
from lib.config import AddonSettings, resolve_target_database_configs
from lib.db_adapter import get_adapter_for_config
from lib.version_updater import VersionUpdater
from lib.metadata_updater import MetadataUpdater
from lib.default_version_manager import apply_auto_default_versions, AUTO_DEFAULT_RULES
from lib.artwork_health import scan_broken_artwork, repair_broken_artwork, sync_artwork_repairs_to_secondary
from lib.run_logger import write_run_log

try:
    import xbmc
    HAS_XBMC = True
except ImportError:
    HAS_XBMC = False


def get_service_state_path():
    addon_data = translate_path("special://profile/addon_data/script.metadata.updatarr/")
    return os.path.join(addon_data, "service_state.json")


def load_service_state():
    path = get_service_state_path()
    if not os.path.exists(path):
        return {"last_schedule_run": 0.0, "pending_run": False, "last_run_iso": ""}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            "last_schedule_run": float(data.get("last_schedule_run") or 0.0),
            "pending_run": bool(data.get("pending_run", False)),
            "last_run_iso": str(data.get("last_run_iso") or ""),
        }
    except Exception as e:
        log("Could not load service_state.json: {}".format(e), "debug")
        return {"last_schedule_run": 0.0, "pending_run": False, "last_run_iso": ""}


def save_service_state(last_schedule_run, pending_run=False, last_run_iso=None):
    path = get_service_state_path()
    try:
        make_dirs(os.path.dirname(path))
        if last_run_iso is None:
            prev = load_service_state()
            last_run_iso = prev.get("last_run_iso", "")
        payload = {
            "last_schedule_run": float(last_schedule_run),
            "pending_run": bool(pending_run),
            "last_run_iso": last_run_iso,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return True
    except Exception as e:
        log("Could not save service_state.json: {}".format(e), "debug")
        return False


def is_video_playing():
    if not HAS_XBMC:
        return False
    try:
        return bool(xbmc.Player().isPlayingVideo())
    except Exception:
        return False


def is_schedule_due(last_schedule_run, interval_hours, now_ts=None):
    now_val = float(now_ts if now_ts is not None else time.time())
    interval_sec = max(1, int(interval_hours)) * 3600
    if not last_schedule_run or last_schedule_run <= 0:
        return False
    return (now_val - float(last_schedule_run)) >= interval_sec


def run_silent_update(trigger_reason="Scheduled", monitor=None):
    """Performs an automated background scan and update (across all synced schemas if enabled)."""
    log("Running automated background update (trigger={})...".format(trigger_reason))
    settings = AddonSettings()
    configs = resolve_target_database_configs(settings)

    def _is_aborted():
        return bool(monitor is not None and monitor.abortRequested())

    def _keep_going(*_args):
        return not _is_aborted()

    def _art_cancelled(*_args):
        return _is_aborted()

    total_updated = 0
    bg_art_broken_items = None
    report_lines = [
        "=== Metadata Updatarr: Background Run ({}) ===".format(trigger_reason),
        "Timestamp: {}".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        "Target Schema(s): {}".format(len(configs)),
        "--------------------------------------------------",
    ]

    for idx, config in enumerate(configs):
        if _is_aborted():
            break
        adapter = None
        try:
            adapter = get_adapter_for_config(config)
            adapter.connect()
        except Exception as e:
            log("Background update: database connection failed for {}: {}".format(config, e), "error")
            continue

        try:
            db_label = adapter.get_display_name()
            report_lines.append("Database: {}".format(db_label))

            updater = VersionUpdater(adapter, settings)
            scan_res = updater.scan_for_changes(
                progress_callback=_keep_going,
                preserve_nfo_cache=(idx > 0)
            )
            if _is_aborted():
                break
            changes = scan_res.changes
            if changes:
                res = updater.apply_changes(changes)
                total_updated += res.applied_count
                log("Background update applied on {}: {} version(s) updated.".format(db_label, res.applied_count))
                report_lines.append("  Video Versions updated: {}".format(res.applied_count))
                for ch in changes[:25]:
                    report_lines.append(u"    - [{}] {}: '{}' -> '{}'".format(
                        ch.media_type, ch.title, ch.current_type, ch.target_type
                    ))

            if _is_aborted():
                break
            auto_rule = getattr(settings, "auto_default_version_rule", "none")
            if auto_rule in AUTO_DEFAULT_RULES:
                swapped_cnt, _ = apply_auto_default_versions(
                    adapter,
                    auto_rule,
                    sync_watched=settings.sync_watched_on_swap,
                    retention=settings.backup_retention,
                    settings=settings
                )
                if swapped_cnt > 0:
                    total_updated += swapped_cnt
                    report_lines.append("  Auto-Default Versions swapped ({}): {}".format(auto_rule, swapped_cnt))

            if _is_aborted():
                break
            meta_updater = MetadataUpdater(adapter, settings)
            _, meta_changes = meta_updater.scan_missing_metadata(
                progress_callback=_keep_going,
                include_seasons=True,
                include_movies=getattr(settings, "update_missing_movie_plots", True),
                include_tvshows=getattr(settings, "update_missing_tv_metadata", True),
                include_episodes=getattr(settings, "update_missing_tv_metadata", True),
                include_sets=getattr(settings, "update_missing_set_metadata", True),
                preserve_nfo_cache=True,
            )
            if _is_aborted():
                break
            if meta_changes:
                meta_applied, _ = meta_updater.apply_metadata_changes(meta_changes)
                total_updated += meta_applied
                log("Background update applied on {}: {} missing metadata item(s).".format(db_label, meta_applied))
                report_lines.append("  Missing Metadata updated: {}".format(meta_applied))
                for mch in meta_changes[:25]:
                    report_lines.append(u"    - [{}] {} ({}): {}".format(
                        mch.target_table, mch.media_label, mch.source, mch.summary_parts()
                    ))

            if _is_aborted():
                break
            if getattr(settings, "service_repair_broken_artwork", False):
                if idx == 0:
                    broken_items, _ = scan_broken_artwork(
                        adapter,
                        settings=settings,
                        progress_callback=_art_cancelled,
                        include_remote=True,
                        include_local=True,
                    )
                    if _is_aborted():
                        break
                    bg_art_broken_items = broken_items
                    if broken_items:
                        rep_cnt, _, _ = repair_broken_artwork(
                            adapter,
                            broken_items=broken_items,
                            remove_unresolvable=False,
                            retention=settings.backup_retention,
                        )
                        if rep_cnt > 0:
                            total_updated += rep_cnt
                            report_lines.append("  Broken Artwork replaced: {}".format(rep_cnt))
                elif bg_art_broken_items:
                    rep_cnt, _ = sync_artwork_repairs_to_secondary(
                        adapter,
                        broken_items=bg_art_broken_items,
                        remove_unresolvable=False,
                        retention=settings.backup_retention,
                    )
                    if rep_cnt > 0:
                        total_updated += rep_cnt
                        report_lines.append("  Broken Artwork replaced (secondary): {}".format(rep_cnt))
        except Exception as e:
            log("Background update failed on {} with exception: {}".format(config, e), "error")
        finally:
            if adapter:
                adapter.close()

    if total_updated > 0:
        write_run_log(report_lines)
        if settings.notify_on_update and not is_video_playing():
            show_notification(
                "Metadata Updatarr",
                "Updated {} metadata/version item(s)".format(total_updated)
            )
        if HAS_XBMC and not is_video_playing():
            xbmc.executebuiltin("Container.Refresh")
    return total_updated


if HAS_XBMC:
    class UpdatarrMonitor(xbmc.Monitor):
        def __init__(self):
            super().__init__()
            self.scan_triggered = False

        def onScanFinished(self, library):
            if library == "video":
                log("Video library scan finished detected by service.")
                self.scan_triggered = True


def service_main():
    log("Metadata Updatarr service started.")
    if not HAS_XBMC:
        log("Not running inside Kodi, service exiting.", "debug")
        return

    monitor = UpdatarrMonitor()
    settings = AddonSettings()
    state = load_service_state()
    last_schedule_run = state["last_schedule_run"]
    pending_run = state["pending_run"]
    pending_reason = "Deferred"

    if last_schedule_run <= 0:
        last_schedule_run = time.time()
        save_service_state(last_schedule_run, pending_run=False)

    # Startup run if enabled
    if settings.schedule_enabled and settings.run_on_startup:
        if not monitor.waitForAbort(15):
            if is_video_playing():
                pending_run = True
                pending_reason = "Startup (deferred during playback)"
                save_service_state(last_schedule_run, pending_run=True)
            else:
                run_silent_update(trigger_reason="Startup", monitor=monitor)
                last_schedule_run = time.time()
                save_service_state(
                    last_schedule_run,
                    pending_run=False,
                    last_run_iso=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )

    # Main loop (checks every 10 seconds)
    while not monitor.abortRequested():
        if monitor.waitForAbort(10):
            break

        settings = AddonSettings()
        if not settings.schedule_enabled:
            monitor.scan_triggered = False
            continue

        # 1. Check library scan trigger
        if monitor.scan_triggered:
            monitor.scan_triggered = False
            if settings.run_on_scan:
                if not monitor.waitForAbort(5):
                    pending_run = True
                    pending_reason = "After Library Scan"

        # 2. Check persisted periodic schedule interval (survives restarts for Weekly/Monthly!)
        if not pending_run and is_schedule_due(last_schedule_run, settings.schedule_interval):
            pending_run = True
            pending_reason = "Scheduled ({}h)".format(settings.schedule_interval)

        # 3. Execute pending run only when no video is playing
        if pending_run:
            if is_video_playing():
                save_service_state(last_schedule_run, pending_run=True)
                continue
            run_silent_update(trigger_reason=pending_reason, monitor=monitor)
            last_schedule_run = time.time()
            pending_run = False
            save_service_state(
                last_schedule_run,
                pending_run=False,
                last_run_iso=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

    log("Metadata Updatarr service stopped.")


if __name__ == "__main__":
    service_main()
