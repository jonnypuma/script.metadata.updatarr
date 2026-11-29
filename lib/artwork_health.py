# -*- coding: utf-8 -*-
"""
Broken / dead (`404` / `410`) remote artwork scanner and repair tool for Metadata Updatarr.
Checks remote HTTP/HTTPS URLs stored in Kodi's `art` table concurrently with safe rate limiting,
resolves fresh replacement artwork from TMDB / Fanart.tv / OMDb, updates `art`, and invalidates
stale entries in Kodi's local `Textures*.db` thumbnail cache.
"""
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from lib.kodi_compat import log
from lib.backup_manager import BackupManager
from lib.tmdbhelper_client import TMDbFallbackClient, RateLimiter
from lib.fanart_client import FanartTVClient
from lib.omdb_client import OMDbFallbackClient, OMDB_SAFE_DAILY_LIMIT
from lib.path_filter import get_exclusion_tokens, is_path_excluded
from lib.audit_manager import FieldLockManager
from lib.texture_cache import invalidate_texture_urls


SUPPORTED_ART_MEDIA_TYPES = ("movie", "tvshow", "season", "episode", "set")
ART_HEAD_RPS = 15
ART_HEAD_WORKERS = 6


def check_artwork_url_status(url, timeout=8, rate_limiter=None):
    """
    Check whether a remote HTTP/HTTPS artwork URL is alive or permanently dead (`404`/`410`).
    Uses `HEAD` first, falling back to `GET` with `Range: bytes=0-0` if `HEAD` returns 400/403/405/501.
    Returns `(is_alive, http_status_or_0)`. Transient 5xx/429/network errors return `(True, code)`
    so temporary server hiccups never overwrite or delete valid artwork!
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return True, 0

    headers = {
        "User-Agent": "MetadataUpdatarr/0.4 (+Kodi)",
        "Accept": "image/*,*/*;q=0.8",
    }

    def _do_req(method, extra_headers=None):
        if rate_limiter is not None:
            rate_limiter.acquire()
        hdrs = dict(headers)
        if extra_headers:
            hdrs.update(extra_headers)
        req = urllib.request.Request(url, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode() or 200
            return int(code)

    try:
        code = _do_req("HEAD")
        return True, code
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return False, int(e.code)
        if e.code in (400, 403, 405, 501):
            try:
                code2 = _do_req("GET", {"Range": "bytes=0-0"})
                return True, code2
            except urllib.error.HTTPError as e2:
                if e2.code in (404, 410):
                    return False, int(e2.code)
                return True, int(e2.code)
            except Exception:
                return True, 0
        return True, int(e.code)
    except Exception:
        return True, 0


def _load_media_context(adapter):
    """Preload titles, paths, unique IDs, and parent relationships for `art` media items."""
    tables = set(adapter.get_tables())
    ctx = {
        "movie": {},
        "tvshow": {},
        "season": {},
        "episode": {},
        "set": {},
        "uids": {},
    }

    if "uniqueid" in tables:
        for r in adapter.query("SELECT media_id, media_type, type, value FROM uniqueid"):
            mtype = (r.get("media_type") or "").strip().lower()
            utype = (r.get("type") or "").strip().lower()
            uval = (r.get("value") or "").strip()
            if mtype and utype and uval:
                ctx["uids"].setdefault((mtype, r["media_id"]), {})[utype] = uval

    if "movie" in tables:
        sql = """
        SELECT m.idMovie, m.c00 AS title, m.idSet, p.strPath
        FROM movie m
        LEFT JOIN files f ON m.idFile = f.idFile
        LEFT JOIN path p ON f.idPath = p.idPath
        """
        for r in adapter.query(sql):
            ctx["movie"][r["idMovie"]] = {
                "label": r.get("title") or "Movie #{}".format(r["idMovie"]),
                "path": r.get("strPath") or "",
                "idSet": r.get("idSet"),
            }

    if "tvshow" in tables:
        show_paths = {}
        if "tvshowlinkpath" in tables and "path" in tables:
            for r in adapter.query(
                "SELECT lp.idShow, p.strPath FROM tvshowlinkpath lp JOIN path p ON lp.idPath = p.idPath"
            ):
                show_paths.setdefault(r["idShow"], r.get("strPath") or "")
        for r in adapter.query("SELECT idShow, c00 AS title FROM tvshow"):
            sid = r["idShow"]
            ctx["tvshow"][sid] = {
                "label": r.get("title") or "TV Show #{}".format(sid),
                "path": show_paths.get(sid, ""),
            }

    season_tbl = "seasons" if "seasons" in tables else ("season" if "season" in tables else None)
    if season_tbl:
        for r in adapter.query("SELECT idSeason, idShow, season, name FROM {}".format(season_tbl)):
            sid = r["idShow"]
            show_info = ctx["tvshow"].get(sid) or {}
            s_num = r.get("season")
            ctx["season"][r["idSeason"]] = {
                "idShow": sid,
                "season": s_num,
                "label": u"{} - Season {}".format(show_info.get("label") or "TV Show", s_num),
                "path": show_info.get("path") or "",
            }

    if "episode" in tables:
        sql = """
        SELECT e.idEpisode, e.idShow, e.c00 AS title, e.c12 AS season_num, e.c13 AS episode_num, p.strPath
        FROM episode e
        LEFT JOIN files f ON e.idFile = f.idFile
        LEFT JOIN path p ON f.idPath = p.idPath
        """
        for r in adapter.query(sql):
            sid = r.get("idShow")
            show_info = ctx["tvshow"].get(sid) or {}
            try:
                ep_code = "S{:02d}E{:02d}".format(int(r.get("season_num") or 0), int(r.get("episode_num") or 0))
            except (TypeError, ValueError):
                ep_code = "S{}E{}".format(r.get("season_num") or 0, r.get("episode_num") or 0)
            ctx["episode"][r["idEpisode"]] = {
                "idShow": sid,
                "season": r.get("season_num"),
                "episode": r.get("episode_num"),
                "label": u"{} - {} - {}".format(
                    show_info.get("label") or "TV Show",
                    ep_code,
                    r.get("title") or "Episode"
                ),
                "path": r.get("strPath") or show_info.get("path") or "",
            }

    if "sets" in tables:
        set_movies = {}
        for mid, minfo in ctx["movie"].items():
            if minfo.get("idSet"):
                set_movies.setdefault(minfo["idSet"], []).append(mid)
        for r in adapter.query("SELECT idSet, strSet FROM sets"):
            set_id = r["idSet"]
            ctx["set"][set_id] = {
                "label": r.get("strSet") or "Set #{}".format(set_id),
                "path": "",
                "movie_ids": set_movies.get(set_id, []),
            }

    return ctx


def _resolve_replacement_art(
    mtype, mid, art_type, dead_url, ctx, tmdb_client, fanart_client, omdb_client, url_checker
):
    """Try TMDB -> Fanart.tv -> OMDb for a live replacement URL different from `dead_url`."""
    candidates = []  # list of (new_url, source_name)
    uids = ctx["uids"].get((mtype, mid)) or {}

    if mtype == "movie":
        tmdb_id = uids.get("tmdb") or ""
        imdb_id = uids.get("imdb") or ""
        if not tmdb_id and imdb_id and tmdb_client and tmdb_client.is_available():
            tmdb_id = tmdb_client.resolve_tmdb_id_from_imdb(imdb_id, media_type="movie")
        if tmdb_id and tmdb_client and tmdb_client.is_available():
            det = tmdb_client.get_movie_details(tmdb_id) or {}
            cand = (det.get("art") or {}).get(art_type)
            if cand:
                candidates.append((cand, "TMDB"))
        if fanart_client and fanart_client.is_available() and (tmdb_id or imdb_id):
            fa = fanart_client.get_movie_art(tmdb_id or imdb_id) or {}
            cand = fa.get(art_type)
            if cand:
                candidates.append((cand, "Fanart.tv"))
        if art_type == "poster" and imdb_id and omdb_client and omdb_client.is_available():
            om = omdb_client.get_by_imdb(imdb_id) or {}
            cand = (om.get("art") or {}).get("poster")
            if cand:
                candidates.append((cand, "OMDb"))

    elif mtype == "tvshow":
        tmdb_id = uids.get("tmdb") or ""
        imdb_id = uids.get("imdb") or ""
        tvdb_id = uids.get("tvdb") or ""
        if not tmdb_id and imdb_id and tmdb_client and tmdb_client.is_available():
            tmdb_id = tmdb_client.resolve_tmdb_id_from_imdb(imdb_id, media_type="tvshow")
        if tmdb_id and tmdb_client and tmdb_client.is_available():
            det = tmdb_client.get_tvshow_details(tmdb_id) or {}
            cand = (det.get("art") or {}).get(art_type)
            if cand:
                candidates.append((cand, "TMDB"))
        if tvdb_id and fanart_client and fanart_client.is_available():
            fa = fanart_client.get_tvshow_art(tvdb_id) or {}
            cand = fa.get(art_type)
            if cand:
                candidates.append((cand, "Fanart.tv"))

    elif mtype == "season":
        sinfo = ctx["season"].get(mid) or {}
        sid = sinfo.get("idShow")
        s_num = sinfo.get("season")
        show_uids = ctx["uids"].get(("tvshow", sid)) or {}
        tmdb_id = show_uids.get("tmdb") or ""
        if not tmdb_id and show_uids.get("imdb") and tmdb_client and tmdb_client.is_available():
            tmdb_id = tmdb_client.resolve_tmdb_id_from_imdb(show_uids["imdb"], media_type="tvshow")
        if tmdb_id and s_num is not None and tmdb_client and tmdb_client.is_available():
            det = tmdb_client.get_season_details(tmdb_id, s_num) or {}
            cand = (det.get("art") or {}).get(art_type)
            if cand:
                candidates.append((cand, "TMDB"))

    elif mtype == "episode":
        einfo = ctx["episode"].get(mid) or {}
        sid = einfo.get("idShow")
        s_num = einfo.get("season")
        e_num = einfo.get("episode")
        show_uids = ctx["uids"].get(("tvshow", sid)) or {}
        tmdb_id = show_uids.get("tmdb") or ""
        if not tmdb_id and show_uids.get("imdb") and tmdb_client and tmdb_client.is_available():
            tmdb_id = tmdb_client.resolve_tmdb_id_from_imdb(show_uids["imdb"], media_type="tvshow")
        if tmdb_id and s_num is not None and e_num is not None and tmdb_client and tmdb_client.is_available():
            det = tmdb_client.get_episode_details(tmdb_id, s_num, e_num) or {}
            cand = (det.get("art") or {}).get(art_type)
            if cand:
                candidates.append((cand, "TMDB"))

    elif mtype == "set":
        set_info = ctx["set"].get(mid) or {}
        coll_id = uids.get("tmdb") or ""
        if not coll_id and tmdb_client and tmdb_client.is_available():
            for member_mid in (set_info.get("movie_ids") or []):
                m_uids = ctx["uids"].get(("movie", member_mid)) or {}
                m_tmdb = m_uids.get("tmdb") or ""
                if not m_tmdb and m_uids.get("imdb"):
                    m_tmdb = tmdb_client.resolve_tmdb_id_from_imdb(m_uids["imdb"], media_type="movie")
                if m_tmdb:
                    mdet = tmdb_client.get_movie_details(m_tmdb) or {}
                    if mdet.get("collection_id"):
                        coll_id = mdet["collection_id"]
                        break
        if coll_id and tmdb_client and tmdb_client.is_available():
            cdet = tmdb_client.get_collection_details(coll_id) or {}
            cand = (cdet.get("art") or {}).get(art_type)
            if cand:
                candidates.append((cand, "TMDB"))

    for cand_url, src in candidates:
        if not cand_url or cand_url == dead_url:
            continue
        alive, _ = url_checker(cand_url)
        if alive:
            return cand_url, src

    return "", ""


def scan_broken_artwork(adapter, settings=None, progress_callback=None, url_checker=None):
    """
    Scan remote HTTP/HTTPS URLs in `art` for dead `404`/`410` links and look up fresh replacements.
    Returns `(broken_items, total_checked_urls)`.
    Each item in `broken_items` is a dict:
      `{"media_id", "media_type", "art_type", "label", "dead_url", "status_code", "new_url", "source"}`
    """
    tables = set(adapter.get_tables())
    if "art" not in tables:
        return [], 0

    rows = adapter.query(
        "SELECT media_id, media_type, type, url FROM art "
        "WHERE url LIKE 'http://%' OR url LIKE 'https://%'"
    )
    if not rows:
        return [], 0

    ctx = _load_media_context(adapter)
    excl_tokens = get_exclusion_tokens(settings)
    db_key = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "default"
    lock_mgr = FieldLockManager(db_key)

    filtered_rows = []
    unique_urls = []
    seen_urls = set()

    for r in rows:
        mtype = (r.get("media_type") or "").strip().lower()
        mid = r.get("media_id")
        art_type = (r.get("type") or "").strip()
        url = (r.get("url") or "").strip()
        if mtype not in SUPPORTED_ART_MEDIA_TYPES or not url or not art_type:
            continue
        if lock_mgr.is_locked(mtype, mid, "art"):
            continue
        item_ctx = (ctx.get(mtype) or {}).get(mid)
        if item_ctx is None:
            continue
        if excl_tokens and is_path_excluded(item_ctx.get("path"), precomputed_tokens=excl_tokens):
            continue
        filtered_rows.append((mid, mtype, art_type, url, item_ctx.get("label") or "{} #{}".format(mtype, mid)))
        if url not in seen_urls:
            seen_urls.add(url)
            unique_urls.append(url)

    if not unique_urls:
        return [], 0

    limiter = RateLimiter(max_requests=ART_HEAD_RPS, window_seconds=1.0)
    checker = url_checker or (lambda u: check_artwork_url_status(u, rate_limiter=limiter))

    dead_url_codes = {}
    total_urls = len(unique_urls)
    checked_done = 0

    with ThreadPoolExecutor(max_workers=ART_HEAD_WORKERS) as pool:
        future_map = {pool.submit(checker, u): u for u in unique_urls}
        for fut in as_completed(future_map):
            u = future_map[fut]
            checked_done += 1
            try:
                alive, code = fut.result()
                if not alive:
                    dead_url_codes[u] = code
            except Exception:
                pass
            if progress_callback and (checked_done % 10 == 0 or checked_done == total_urls):
                if progress_callback(checked_done, total_urls, "Checking artwork URLs ({}/{})".format(checked_done, total_urls)):
                    return [], checked_done

    if not dead_url_codes:
        return [], total_urls

    # Initialize replacement providers lazily
    lang = (getattr(settings, "tmdb_language", None) or getattr(settings, "metadata_language", None) or "en-US") if settings else "en-US"
    fb_lang = (getattr(settings, "tmdb_fallback_language", None) or getattr(settings, "fallback_language", None) or "en-US") if settings else "en-US"
    cert_cc = getattr(settings, "certification_country", "US") if settings else "US"
    tmdb_key = getattr(settings, "tmdb_api_key", "") if settings else ""
    fanart_key = getattr(settings, "fanart_api_key", "") if settings else ""
    omdb_key = getattr(settings, "omdb_api_key", "") if settings else ""
    omdb_limit = getattr(settings, "omdb_daily_limit", OMDB_SAFE_DAILY_LIMIT) if settings else OMDB_SAFE_DAILY_LIMIT

    tmdb_client = TMDbFallbackClient(
        api_key=tmdb_key, language=lang, fallback_language=fb_lang, cert_country=cert_cc
    )
    fanart_client = FanartTVClient(api_key=fanart_key, language=lang)
    omdb_client = OMDbFallbackClient(api_key=omdb_key, daily_limit=omdb_limit, cert_country=cert_cc)

    broken_items = []
    dead_rows = [row for row in filtered_rows if row[3] in dead_url_codes]
    for idx, (mid, mtype, art_type, dead_url, label) in enumerate(dead_rows, 1):
        if progress_callback:
            if progress_callback(idx, len(dead_rows), "Resolving replacement art: {}".format(label)):
                break
        new_url, src = _resolve_replacement_art(
            mtype=mtype,
            mid=mid,
            art_type=art_type,
            dead_url=dead_url,
            ctx=ctx,
            tmdb_client=tmdb_client,
            fanart_client=fanart_client,
            omdb_client=omdb_client,
            url_checker=checker,
        )
        broken_items.append({
            "media_id": mid,
            "media_type": mtype,
            "art_type": art_type,
            "label": label,
            "dead_url": dead_url,
            "status_code": dead_url_codes[dead_url],
            "new_url": new_url,
            "source": src,
        })

    return broken_items, total_urls


def repair_broken_artwork(adapter, broken_items, remove_unresolvable=False, retention=3):
    """
    Apply artwork URL replacements (and optionally remove dead URLs that have no replacement)
    inside a backup-protected transaction, then invalidate stale entries in `Textures*.db`.
    Returns `(replaced_count, removed_count, backup_info)`.
    """
    actionable = [
        it for it in (broken_items or [])
        if it.get("new_url") or remove_unresolvable
    ]
    if not actionable:
        return 0, 0, None

    by_mtype = {}
    for it in actionable:
        if it.get("media_id") is not None and it.get("media_type"):
            by_mtype.setdefault(it["media_type"], set()).add(it["media_id"])
    row_scopes = [
        {"table": "art", "col": "media_id", "media_type": mt, "ids": sorted(mids)}
        for mt, mids in sorted(by_mtype.items())
    ] or None
    backup_info = BackupManager(adapter, retention=retention).create_backup(
        extra_tables=["art"],
        row_scopes=row_scopes
    )

    replaced = 0
    removed = 0
    invalidated_urls = []
    try:
        for it in actionable:
            dead_url = it["dead_url"]
            new_url = it.get("new_url") or ""
            if new_url:
                adapter.execute(
                    "UPDATE art SET url = %s WHERE media_id = %s AND media_type = %s AND type = %s AND url = %s",
                    (new_url, it["media_id"], it["media_type"], it["art_type"], dead_url)
                )
                replaced += 1
                invalidated_urls.append(dead_url)
            elif remove_unresolvable:
                adapter.execute(
                    "DELETE FROM art WHERE media_id = %s AND media_type = %s AND type = %s AND url = %s",
                    (it["media_id"], it["media_type"], it["art_type"], dead_url)
                )
                removed += 1
                invalidated_urls.append(dead_url)

        adapter.commit()
    except Exception as e:
        log("Error repairing broken artwork, rolling back: {}".format(e), "error")
        adapter.rollback()
        raise

    if invalidated_urls:
        invalidate_texture_urls(invalidated_urls)

    log("Broken artwork repair finished: {} replaced, {} dead links removed.".format(replaced, removed))
    return replaced, removed, backup_info
