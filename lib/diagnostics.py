# -*- coding: utf-8 -*-
"""
Library Health, Missing Metadata Diagnostics, and Provider Quota Dashboard
for Metadata Updatarr.
"""
import datetime
from lib.backup_manager import BackupManager
from lib.tmdbhelper_client import TMDbFallbackClient, TMDB_SAFE_RPS, normalize_country_code
from lib.omdb_client import OMDbFallbackClient, OMDB_SAFE_DAILY_LIMIT
from lib.fanart_client import FanartTVClient, FANART_SAFE_RPS
from lib.path_filter import get_exclusion_tokens
from lib.audit_manager import FieldLockManager, AuditManager
from lib.duplicate_grouper import find_orphaned_videoversions
from lib.metadata_updater import get_metadata_scan_cache_stats
from service import load_service_state


def _scalar(adapter, sql, params=None):
    try:
        rows = adapter.query(sql, params) if params else adapter.query(sql)
        if rows:
            val = next(iter(rows[0].values()))
            return int(val or 0)
    except Exception:
        pass
    return 0


def _table_cols(adapter, table_name):
    try:
        if hasattr(adapter, "db_path"):
            return {r["name"] for r in adapter.query("PRAGMA table_info({})".format(table_name)) if r.get("name")}
        return {
            (r.get("Field") or r.get("field"))
            for r in adapter.query("SHOW COLUMNS FROM `{}`".format(table_name))
            if (r.get("Field") or r.get("field"))
        }
    except Exception:
        return set()


def build_diagnostics_report(adapter, settings):
    """Return a list of formatted diagnostic lines for the active Kodi video database."""
    db_label = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "Database"
    tables = set(adapter.get_tables())

    engine_str = "SQLite"
    if not hasattr(adapter, "db_path"):
        try:
            vrow = adapter.query("SELECT VERSION() AS v")
            engine_str = "MariaDB / MySQL {}".format(vrow[0]["v"]) if vrow else "MariaDB / MySQL"
        except Exception:
            engine_str = "MariaDB / MySQL"

    backups = BackupManager(adapter, retention=getattr(settings, "backup_retention", 3)).list_backups()

    lines = [
        "=== Metadata Updatarr: Library Health & Quota Dashboard ===",
        "Generated: {}".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        "Database: {} ({})".format(db_label, engine_str),
        "Retained backups: {} (min retention: {})".format(len(backups), getattr(settings, "backup_retention", 3)),
        "--------------------------------------------------",
        "",
        "[1] Library Totals & Video Versions",
    ]

    total_movies = _scalar(adapter, "SELECT COUNT(*) AS c FROM movie") if "movie" in tables else 0
    total_sets = _scalar(adapter, "SELECT COUNT(*) AS c FROM sets") if "sets" in tables else 0
    total_shows = _scalar(adapter, "SELECT COUNT(*) AS c FROM tvshow") if "tvshow" in tables else 0
    total_seasons = _scalar(adapter, "SELECT COUNT(*) AS c FROM seasons WHERE season >= 0") if "seasons" in tables else 0
    total_episodes = _scalar(adapter, "SELECT COUNT(*) AS c FROM episode") if "episode" in tables else 0
    total_vv = _scalar(adapter, "SELECT COUNT(*) AS c FROM videoversion") if "videoversion" in tables else 0
    custom_vt = _scalar(adapter, "SELECT COUNT(*) AS c FROM videoversiontype WHERE id >= 40801") if "videoversiontype" in tables else 0
    orphan_vv = len(find_orphaned_videoversions(adapter)) if "videoversion" in tables else 0

    lines.append("  Movies: {} | Movie Sets: {}".format(total_movies, total_sets))
    lines.append("  TV Shows: {} | Seasons: {} | Episodes: {}".format(total_shows, total_seasons, total_episodes))
    lines.append("  Video Version links: {} | Custom Version labels: {} | Orphaned Version links: {}".format(
        total_vv, custom_vt, orphan_vv
    ))
    lines.append("")
    lines.append("[2] Missing Metadata & Artwork Gaps")

    cert_country = getattr(settings, "certification_country", "US") or "US"
    cert_iso = normalize_country_code(cert_country)

    if "movie" in tables:
        mcols = _table_cols(adapter, "movie")
        miss_m_plot = _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c01 IS NULL OR TRIM(c01) = ''")
        miss_m_tag = _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c03 IS NULL OR TRIM(c03) = ''")
        miss_m_mpaa = _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c12 IS NULL OR TRIM(c12) = ''")
        miss_m_crew = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c06 IS NULL OR TRIM(c06) = '' OR c15 IS NULL OR TRIM(c15) = ''")
            if ("c06" in mcols and "c15" in mcols) else 0
        )
        miss_m_trl = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c19 IS NULL OR TRIM(c19) = ''")
            if "c19" in mcols else 0
        )
        miss_m_cnt = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE c21 IS NULL OR TRIM(c21) = ''")
            if "c21" in mcols else 0
        )
        miss_m_set = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE idSet IS NULL OR idSet = 0")
            if "idSet" in mcols else 0
        )
        miss_m_sd = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie m LEFT JOIN (SELECT DISTINCT idFile FROM streamdetails) sd ON m.idFile = sd.idFile WHERE sd.idFile IS NULL")
            if "streamdetails" in tables else 0
        )
        miss_m_logo = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie m LEFT JOIN (SELECT DISTINCT media_id FROM art WHERE media_type='movie' AND type='clearlogo' AND url != '') a ON m.idMovie = a.media_id WHERE a.media_id IS NULL")
            if "art" in tables else 0
        )
        miss_m_prem = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM movie WHERE premiered IS NULL OR TRIM(premiered) = ''")
            if "premiered" in mcols else 0
        )
        lines.append("  Movies missing -> Plot: {}, Tagline: {}, Age Rating: {}, Crew: {}, Premiered: {}".format(
            miss_m_plot, miss_m_tag, miss_m_mpaa, miss_m_crew, miss_m_prem
        ))
        lines.append("  Movies missing -> Trailer: {}, Country: {}, Clearlogo: {}, StreamDetails: {}, Unassigned to Set: {}".format(
            miss_m_trl, miss_m_cnt, miss_m_logo, miss_m_sd, miss_m_set
        ))
        if cert_iso != "US":
            prefix = "FSK " if cert_iso == "DE" else (("UK:" if cert_country.upper() == "UK" or cert_iso == "GB" else cert_iso + ":"))
            foreign_m = _scalar(
                adapter,
                "SELECT COUNT(*) AS c FROM movie WHERE c12 IS NOT NULL AND TRIM(c12) != '' AND UPPER(c12) NOT LIKE %s",
                (prefix.upper() + "%",)
            )
            lines.append("  Movies with non-{} age ratings: {}".format(cert_country, foreign_m))

    if "sets" in tables:
        scols = _table_cols(adapter, "sets")
        if "strOverview" in scols:
            miss_s_ov = _scalar(adapter, "SELECT COUNT(*) AS c FROM sets WHERE strOverview IS NULL OR TRIM(strOverview) = ''")
            lines.append("  Movie Sets missing -> Overview: {}".format(miss_s_ov))

    if "tvshow" in tables:
        tvcols = _table_cols(adapter, "tvshow")
        miss_tv_plot = _scalar(adapter, "SELECT COUNT(*) AS c FROM tvshow WHERE c01 IS NULL OR TRIM(c01) = ''")
        miss_tv_mpaa = _scalar(adapter, "SELECT COUNT(*) AS c FROM tvshow WHERE c13 IS NULL OR TRIM(c13) = ''")
        miss_tv_status = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM tvshow WHERE c15 IS NULL OR TRIM(c15) = ''")
            if "c15" in tvcols else 0
        )
        miss_tv_prem = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM tvshow WHERE c05 IS NULL OR TRIM(c05) = ''")
            if "c05" in tvcols else 0
        )
        lines.append("  TV Shows missing -> Plot: {}, Age Rating: {}, Status: {}, Premiered: {}".format(
            miss_tv_plot, miss_tv_mpaa, miss_tv_status, miss_tv_prem
        ))

    if "seasons" in tables:
        miss_sea_plot = _scalar(adapter, "SELECT COUNT(*) AS c FROM seasons WHERE season >= 1 AND (plot IS NULL OR TRIM(plot) = '')")
        miss_sea_name = _scalar(adapter, "SELECT COUNT(*) AS c FROM seasons WHERE season >= 1 AND (name IS NULL OR TRIM(name) = '')")
        lines.append("  Seasons (S1+) missing -> Plot: {}, Name: {}".format(miss_sea_plot, miss_sea_name))

    if "episode" in tables:
        miss_ep_plot = _scalar(adapter, "SELECT COUNT(*) AS c FROM episode WHERE c01 IS NULL OR TRIM(c01) = ''")
        miss_ep_rt = _scalar(adapter, "SELECT COUNT(*) AS c FROM episode WHERE c09 IS NULL OR TRIM(c09) = '' OR c09 = '0'")
        ph_ep_title = _scalar(
            adapter,
            "SELECT COUNT(*) AS c FROM episode WHERE c00 IS NULL OR TRIM(c00) = '' "
            "OR UPPER(TRIM(c00)) IN ('TBA','TBD','UNTITLED') OR c00 LIKE 'Episode %' OR c00 LIKE 'Ep %'"
        )
        miss_ep_sd = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM episode e LEFT JOIN (SELECT DISTINCT idFile FROM streamdetails) sd ON e.idFile = sd.idFile WHERE sd.idFile IS NULL")
            if "streamdetails" in tables else 0
        )
        auto_thumbs = (
            _scalar(adapter, "SELECT COUNT(*) AS c FROM art WHERE media_type='episode' AND type='thumb' AND url LIKE 'image://video@%'")
            if "art" in tables else 0
        )
        lines.append("  Episodes missing -> Plot: {}, Runtime: {}, Placeholder Titles: {}, StreamDetails: {}".format(
            miss_ep_plot, miss_ep_rt, ph_ep_title, miss_ep_sd
        ))
        if "art" in tables:
            lines.append("  Episodes with auto-generated video frame thumbs: {}".format(auto_thumbs))

    lines.append("")
    lines.append("[3] Providers, Rate Limits & Quotas")
    tmdb = TMDbFallbackClient(
        api_key=getattr(settings, "tmdb_api_key", ""),
        language=getattr(settings, "tmdb_language", "en-US"),
        fallback_language=getattr(settings, "tmdb_fallback_language", "en-US"),
        cert_country=cert_country,
    )
    tmdb_mode = "Direct API Key" if tmdb.api_key else ("TMDbHelper" if tmdb.is_available() else "Unavailable")
    lines.append("  TMDB: {} | Safe Cap: {} req/s | Lang: {} (fallback: {}) | Cert Country: {}".format(
        tmdb_mode,
        TMDB_SAFE_RPS,
        getattr(settings, "tmdb_language", "en-US"),
        getattr(settings, "tmdb_fallback_language", "") or "None",
        cert_country,
    ))

    omdb = OMDbFallbackClient(api_key=getattr(settings, "omdb_api_key", ""), cert_country=cert_country)
    if omdb.is_available():
        rem = omdb.get_remaining_daily_quota()
        lines.append("  OMDb: Configured | Remaining Daily Quota: {} / {} requests today".format(
            rem, OMDB_SAFE_DAILY_LIMIT
        ))
    else:
        lines.append("  OMDb: Not configured (optional)")

    fanart = FanartTVClient(api_key=getattr(settings, "fanart_api_key", ""))
    lines.append("  Fanart.tv: {} | Safe Cap: {} req/s".format(
        "Configured" if fanart.is_available() else "Not configured (optional)",
        FANART_SAFE_RPS,
    ))

    lines.append("")
    lines.append("[4] User Locks, Path Exclusions & Background Schedule")
    lock_mgr = FieldLockManager(db_label)
    audit_mgr = AuditManager(db_label)
    locked_cnt = len((lock_mgr._data.get(db_label) or {}))
    audited_cnt = len((audit_mgr._data.get(db_label) or {}))
    excl = get_exclusion_tokens(settings)
    lines.append("  Locked items: {} | Audited items with history: {}".format(locked_cnt, audited_cnt))
    cache_stats = get_metadata_scan_cache_stats(db_label)
    lines.append(
        "  Metadata scan cache: {} completed | {} in retry backoff ({} due now; 24h: {}, 7d: {}, 30d: {})".format(
            cache_stats["completed"],
            cache_stats["retry_queue"],
            cache_stats["due_now"],
            cache_stats["backoff_24h"],
            cache_stats["backoff_7d"],
            cache_stats["backoff_30d"],
        )
    )
    lines.append("  Excluded path filters ({}): {}".format(len(excl), "; ".join(excl) if excl else "None"))

    svc_state = load_service_state()
    if getattr(settings, "schedule_enabled", False):
        interval_h = int(getattr(settings, "schedule_interval", 24) or 24)
        last_ts = svc_state.get("last_schedule_run") or 0.0
        last_str = svc_state.get("last_run_iso") or (
            datetime.datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M:%S") if last_ts > 0 else "Never"
        )
        next_str = (
            datetime.datetime.fromtimestamp(last_ts + interval_h * 3600).strftime("%Y-%m-%d %H:%M:%S")
            if last_ts > 0 else "Pending"
        )
        lines.append("  Schedule: Enabled (every {}h) | Last run: {} | Next due: {}".format(
            interval_h, last_str, next_str
        ))
    else:
        lines.append("  Schedule: Disabled")

    return lines
