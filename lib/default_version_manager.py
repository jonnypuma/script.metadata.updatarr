# -*- coding: utf-8 -*-
"""
Manager for inspecting, swapping, and bulk auto-selecting the default video version
of movies and episodes.
In Kodi, the default version is determined by movie.idFile (+ movie.c22 playable path)
or episode.idFile (+ episode.c18 playable path).
"""
import re
from lib.kodi_compat import log
from lib.backup_manager import BackupManager
from lib.filename_parser import parse_edition_from_filename, parse_quality_from_filename
from lib.path_filter import get_exclusion_tokens, is_path_excluded
from lib.audit_manager import FieldLockManager


AUTO_DEFAULT_RULES = {
    "4k_hdr": "Prefer Highest Quality (4K DV/HDR > 4K > 1080p)",
    "directors_extended": "Prefer Director's / Extended Cut",
    "theatrical": "Prefer Theatrical / Standard Cut",
}


class VersionOption:
    def __init__(self, id_file, filename, path, type_name, is_default, play_count=0, last_played=None):
        self.id_file = id_file
        self.filename = filename
        self.path = path
        self.type_name = type_name or "Standard Edition"
        self.is_default = is_default
        self.play_count = play_count or 0
        self.last_played = last_played

    def __repr__(self):
        star = "* " if self.is_default else "  "
        return "<VersionOption {}{}: {} ({})>".format(star, self.type_name, self.filename, self.id_file)


class MultiVersionItem:
    def __init__(self, id_media, media_type, title, default_file_id, versions=None):
        self.id_media = id_media
        self.media_type = media_type  # 'movie' or 'episode'
        self.title = title
        self.default_file_id = default_file_id
        self.versions = versions or []

    def get_default_version(self):
        for v in self.versions:
            if v.is_default:
                return v
        return None

    def __repr__(self):
        return "<MultiVersionItem [{}] {} ({} versions, default: {})>".format(
            self.media_type, self.title, len(self.versions), self.default_file_id
        )


def _safe_int(val, default=0):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _get_table_columns(adapter, table_name, col_cache=None):
    if col_cache is not None and table_name in col_cache:
        return col_cache[table_name]
    cols = set()
    is_mysql = bool(getattr(adapter, "host", None))
    try:
        if is_mysql:
            rows = adapter.query("SHOW COLUMNS FROM `{}`".format(table_name))
            for r in rows:
                fld = r.get("Field") or r.get("field")
                if fld:
                    cols.add(fld)
        else:
            rows = adapter.query("PRAGMA table_info({})".format(table_name))
            for r in rows:
                fld = r.get("name")
                if fld:
                    cols.add(fld)
    except Exception:
        try:
            rows = adapter.query("PRAGMA table_info({})".format(table_name))
            for r in rows:
                fld = r.get("name")
                if fld:
                    cols.add(fld)
        except Exception:
            pass
    if col_cache is not None:
        col_cache[table_name] = cols
    return cols


def _build_playable_path(str_path, str_filename):
    """Build Kodi's playable file path (movie.c22 / episode.c18) from path + filename."""
    fn = str_filename or ""
    p = str_path or ""
    if not fn:
        return p
    low = fn.lower()
    if low.startswith(("stack://", "videodb://", "plugin://", "smb://", "nfs://", "http://", "https://", "dav://", "davs://")):
        return fn
    if not p:
        return fn
    if fn.startswith(p):
        return fn
    if not p.endswith(("/", "\\")):
        sep = "\\" if ("\\" in p and "/" not in p) else "/"
        p = p + sep
    return p + fn


def get_multiversion_items(adapter, media_type=None, settings=None, respect_locks=False):
    """
    Returns all movies and/or episodes that have multiple versions configured.
    When `settings` is passed, items whose default path matches `excluded_paths` are skipped.
    When `respect_locks=True`, items locked for `'version'` or `'*'` are skipped.
    """
    items = []
    excl_tokens = get_exclusion_tokens(settings) if settings is not None else []
    lock_mgr = None
    if respect_locks:
        db_key = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "default"
        lock_mgr = FieldLockManager(db_key)

    # 1. Multi-version Movies
    if media_type in (None, "movie"):
        movie_sql = """
        SELECT 
            m.idMovie AS idMedia,
            'movie' AS media_type,
            m.c00 AS title,
            m.idFile AS default_file_id,
            v.idFile,
            f.strFilename,
            p.strPath,
            v.idType,
            vt.name AS type_name,
            f.playCount,
            f.lastPlayed
        FROM movie m
        JOIN videoversion v ON m.idMovie = v.idMedia AND v.media_type = 'movie'
        JOIN files f ON v.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversiontype vt ON v.idType = vt.id
        WHERE m.idMovie IN (
            SELECT idMedia FROM videoversion WHERE media_type = 'movie' AND itemType = 1 GROUP BY idMedia HAVING COUNT(*) > 1
        )
        ORDER BY m.c00 ASC, v.idFile ASC
        """
        rows = adapter.query(movie_sql)
        items_dict = {}
        item_order = []
        for r in rows:
            mid = r["idMedia"]
            if lock_mgr and lock_mgr.is_locked("movie", mid, "version"):
                continue
            if mid not in items_dict:
                items_dict[mid] = MultiVersionItem(
                    id_media=mid,
                    media_type="movie",
                    title=r["title"] or "Unknown Movie",
                    default_file_id=r["default_file_id"]
                )
                item_order.append(mid)
            is_def = (r["idFile"] == r["default_file_id"])
            items_dict[mid].versions.append(VersionOption(
                id_file=r["idFile"],
                filename=r["strFilename"],
                path=r["strPath"],
                type_name=r["type_name"],
                is_default=is_def,
                play_count=r.get("playCount", 0),
                last_played=r.get("lastPlayed")
            ))

        for mid in item_order:
            itm = items_dict[mid]
            if len(itm.versions) < 2:
                continue
            if excl_tokens and any(is_path_excluded(v.path, precomputed_tokens=excl_tokens) for v in itm.versions):
                continue
            items.append(itm)

    # 2. Multi-version TV Episodes
    if media_type in (None, "episode"):
        episode_sql = """
        SELECT 
            e.idEpisode AS idMedia,
            'episode' AS media_type,
            t.c00 AS show_title,
            e.c12 AS season_num,
            e.c13 AS episode_num,
            e.c00 AS ep_title,
            e.idFile AS default_file_id,
            v.idFile,
            f.strFilename,
            p.strPath,
            v.idType,
            vt.name AS type_name,
            f.playCount,
            f.lastPlayed
        FROM episode e
        JOIN tvshow t ON e.idShow = t.idShow
        JOIN videoversion v ON e.idEpisode = v.idMedia AND v.media_type = 'episode'
        JOIN files f ON v.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN videoversiontype vt ON v.idType = vt.id
        WHERE e.idEpisode IN (
            SELECT idMedia FROM videoversion WHERE media_type = 'episode' AND itemType = 1 GROUP BY idMedia HAVING COUNT(*) > 1
        )
        ORDER BY t.c00 ASC, v.idFile ASC
        """
        try:
            ep_rows = adapter.query(episode_sql)
            ep_dict = {}
            ep_sort_meta = {}
            for r in ep_rows:
                eid = r["idMedia"]
                if lock_mgr and lock_mgr.is_locked("episode", eid, "version"):
                    continue
                if eid not in ep_dict:
                    s_num = r.get("season_num") or "0"
                    e_num = r.get("episode_num") or "0"
                    s_int = _safe_int(s_num, 0)
                    e_int = _safe_int(e_num, 0)
                    try:
                        ep_label = "S{:02d}E{:02d}".format(int(s_num), int(e_num))
                    except ValueError:
                        ep_label = "S{}E{}".format(s_num, e_num)

                    show_title = r.get("show_title") or "Unknown Show"
                    full_title = u"{} - {} - {}".format(
                        show_title,
                        ep_label,
                        r.get("ep_title") or "Episode"
                    )
                    ep_dict[eid] = MultiVersionItem(
                        id_media=eid,
                        media_type="episode",
                        title=full_title,
                        default_file_id=r["default_file_id"]
                    )
                    ep_sort_meta[eid] = (show_title.lower(), s_int, e_int, eid)
                is_def = (r["idFile"] == r["default_file_id"])
                ep_dict[eid].versions.append(VersionOption(
                    id_file=r["idFile"],
                    filename=r["strFilename"],
                    path=r["strPath"],
                    type_name=r["type_name"],
                    is_default=is_def,
                    play_count=r.get("playCount", 0),
                    last_played=r.get("lastPlayed")
                ))

            for eid in sorted(ep_dict.keys(), key=lambda k: ep_sort_meta[k]):
                itm = ep_dict[eid]
                if len(itm.versions) < 2:
                    continue
                if excl_tokens and any(is_path_excluded(v.path, precomputed_tokens=excl_tokens) for v in itm.versions):
                    continue
                items.append(itm)
        except Exception as e:
            log("Note: Could not query multi-version episodes: {}".format(e), "debug")

    return items


def _apply_single_swap(adapter, id_media, media_type, target_file_id, sync_watched, tables_set, col_cache):
    """
    Internal helper to swap a single movie or episode's default file, playable path column
    (movie.c22 / episode.c18), watch count, and active resume bookmark (type=1).
    Does NOT commit; caller manages backup & transaction.
    """
    if media_type == "movie":
        id_col = "idMovie"
        path_col = "c22"
    elif media_type == "episode":
        id_col = "idEpisode"
        path_col = "c18"
    else:
        raise ValueError("Unsupported media_type: {}".format(media_type))

    rows = adapter.query(
        "SELECT idFile FROM {} WHERE {} = %s".format(media_type, id_col),
        (id_media,)
    )
    if not rows:
        return False
    old_file_id = rows[0]["idFile"]
    if old_file_id == target_file_id:
        return False

    # Resolve target playable path (strPath + strFilename)
    playable_path = None
    target_path_rows = adapter.query(
        "SELECT f.strFilename, p.strPath FROM files f JOIN path p ON f.idPath = p.idPath WHERE f.idFile = %s",
        (target_file_id,)
    )
    if target_path_rows:
        playable_path = _build_playable_path(
            target_path_rows[0].get("strPath"),
            target_path_rows[0].get("strFilename")
        )

    table_cols = _get_table_columns(adapter, media_type, col_cache=col_cache)
    if playable_path and path_col in table_cols:
        adapter.execute(
            "UPDATE {} SET idFile = %s, {} = %s WHERE {} = %s".format(media_type, path_col, id_col),
            (target_file_id, playable_path, id_media)
        )
    else:
        adapter.execute(
            "UPDATE {} SET idFile = %s WHERE {} = %s".format(media_type, id_col),
            (target_file_id, id_media)
        )

    # Sync watch status and active resume point if requested
    if sync_watched and old_file_id and old_file_id != target_file_id:
        old_info = adapter.query("SELECT playCount, lastPlayed FROM files WHERE idFile = %s", (old_file_id,))
        target_info = adapter.query("SELECT playCount FROM files WHERE idFile = %s", (target_file_id,))

        if old_info and target_info:
            old_cnt = old_info[0].get("playCount") or 0
            old_lp = old_info[0].get("lastPlayed")
            tgt_cnt = target_info[0].get("playCount") or 0

            if old_cnt > 0 and tgt_cnt == 0:
                log("Syncing watched status from old default ({}) to new default ({})".format(
                    old_file_id, target_file_id
                ))
                adapter.execute(
                    "UPDATE files SET playCount = %s, lastPlayed = %s WHERE idFile = %s",
                    (old_cnt, old_lp, target_file_id)
                )

        if "bookmark" in tables_set:
            old_bm = adapter.query(
                "SELECT timeInSeconds, totalTimeInSeconds, thumbNailImage, player, playerState, type "
                "FROM bookmark WHERE idFile = %s AND type = 1",
                (old_file_id,)
            )
            tgt_bm = adapter.query(
                "SELECT idBookmark FROM bookmark WHERE idFile = %s AND type = 1",
                (target_file_id,)
            )
            if old_bm and not tgt_bm and (old_bm[0].get("timeInSeconds") or 0) > 0:
                bm = old_bm[0]
                max_rows = adapter.query("SELECT COALESCE(MAX(idBookmark), 0) AS m FROM bookmark")
                next_bm_id = int((max_rows[0]["m"] if max_rows else 0) or 0) + 1
                adapter.execute(
                    "INSERT INTO bookmark (idBookmark, idFile, timeInSeconds, totalTimeInSeconds, "
                    "thumbNailImage, player, playerState, type) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)",
                    (
                        next_bm_id,
                        target_file_id,
                        bm.get("timeInSeconds"),
                        bm.get("totalTimeInSeconds"),
                        bm.get("thumbNailImage") or "",
                        bm.get("player") or "VideoPlayer",
                        bm.get("playerState") or "",
                    )
                )
    return True


def swap_default_version(adapter, id_media, media_type, target_file_id, sync_watched=True, retention=3):
    """
    Swaps the default version (idFile + playable path column c22/c18) for a movie or episode.
    Creates a row-scoped backup snapshot before writing, and optionally syncs watch status
    and active resume bookmarks to the new default file.
    """
    if media_type not in ("movie", "episode"):
        raise ValueError("Unsupported media_type: {}".format(media_type))

    log("Swapping default version for {} ID {} -> target idFile: {}".format(
        media_type, id_media, target_file_id
    ))

    id_col = "idMovie" if media_type == "movie" else "idEpisode"
    cur_rows = adapter.query("SELECT idFile FROM {} WHERE {} = %s".format(media_type, id_col), (id_media,))
    old_file_id = cur_rows[0]["idFile"] if cur_rows else None
    file_ids = [fid for fid in (old_file_id, target_file_id) if fid is not None]

    tables_set = set(adapter.get_tables())
    extra_tables = [t for t in (media_type, "files", "bookmark") if t in tables_set]
    row_scopes = [
        {"table": media_type, "col": id_col, "ids": [id_media]},
        {"table": "files", "col": "idFile", "ids": file_ids},
    ]
    if "bookmark" in tables_set and file_ids:
        row_scopes.append({"table": "bookmark", "col": "idFile", "ids": file_ids})

    mgr = BackupManager(adapter, retention=retention)
    backup_info = mgr.create_backup(extra_tables=extra_tables, row_scopes=row_scopes)

    try:
        col_cache = {}
        _apply_single_swap(
            adapter,
            id_media=id_media,
            media_type=media_type,
            target_file_id=target_file_id,
            sync_watched=sync_watched,
            tables_set=tables_set,
            col_cache=col_cache
        )
        adapter.commit()
        log("Successfully swapped default version for {} {} to idFile {}".format(media_type, id_media, target_file_id))
        return True, backup_info
    except Exception as e:
        log("Error swapping default version, rolling back: {}".format(e), "error")
        adapter.rollback()
        raise


def _score_quality(version_opt):
    """Return numeric video quality score from type_name + filename + folder."""
    combined = "{} {} {}".format(
        version_opt.type_name or "",
        version_opt.filename or "",
        version_opt.path or ""
    )
    badge = parse_quality_from_filename(version_opt.filename or "") or parse_quality_from_filename(combined) or ""
    badge_up = badge.upper()

    if badge_up.startswith("4K"):
        base = 60
        if "DV/HDR10+" in badge_up:
            base = 90
        elif "DV/HDR" in badge_up:
            base = 85
        elif "DV" in badge_up:
            base = 80
        elif "HDR10+" in badge_up:
            base = 75
        elif "HDR" in badge_up:
            base = 70
    elif badge_up.startswith("1080P"):
        base = 40
        if "DV" in badge_up:
            base += 6
        elif "HDR" in badge_up:
            base += 4
    elif badge_up.startswith("720P"):
        base = 25
    elif badge_up.startswith("SD"):
        base = 10
    else:
        base = 30

    low = combined.lower()
    if re.search(r"\bremux\b", low):
        base += 3
    elif re.search(r"\b(bluray|blu-ray|uhd)\b", low):
        base += 1
    return base


def _classify_cut(version_opt):
    """Classify a VersionOption into 'extended', 'theatrical', or 'other'."""
    tname = (version_opt.type_name or "").strip()
    fn_ed = parse_edition_from_filename(version_opt.filename or "") or ""
    combined = "{} {}".format(tname, fn_ed).lower()

    other_keywords = (
        "workprint", "fan edit", "despecialized", "colorized",
        "black and white", "tv cut", "television cut", "broadcast cut", "open matte"
    )
    if any(k in combined for k in other_keywords):
        return "other"

    extended_keywords = (
        "director", "extended", "final cut", "ultimate", "unrated", "uncut",
        "imax", "criterion", "special edition", "collector", "complete edition",
        "super duper", "restored", "remastered", "anniversary"
    )
    if any(k in combined for k in extended_keywords):
        return "extended"

    if "theatrical" in combined or "standard edition" in combined or not tname:
        return "theatrical"

    return "theatrical"


def score_version_for_rule(version_opt, rule):
    """Return a comparable tuple score for `version_opt` under `rule`."""
    q_score = _score_quality(version_opt)
    cut_cat = _classify_cut(version_opt)
    keep_cur = 1 if version_opt.is_default else 0
    neg_id = -int(version_opt.id_file or 0)

    if rule == "4k_hdr":
        cut_tie = 2 if cut_cat == "theatrical" else (1 if cut_cat == "extended" else 0)
        return (q_score, cut_tie, keep_cur, neg_id)
    if rule == "directors_extended":
        cut_rank = 3 if cut_cat == "extended" else (2 if cut_cat == "theatrical" else 1)
        return (cut_rank, q_score, keep_cur, neg_id)
    if rule == "theatrical":
        cut_rank = 3 if cut_cat == "theatrical" else (2 if cut_cat == "extended" else 1)
        return (cut_rank, q_score, keep_cur, neg_id)

    raise ValueError("Unsupported auto-default rule: {}".format(rule))


def preview_auto_default_versions(adapter, rule, media_type=None, settings=None):
    """
    Evaluate all multi-version items against `rule` and return planned default swaps
    (skipping excluded paths and locked items).
    """
    if rule not in AUTO_DEFAULT_RULES:
        raise ValueError("Unknown auto-default rule: {}".format(rule))

    items = get_multiversion_items(adapter, media_type=media_type, settings=settings, respect_locks=True)
    planned = []
    for item in items:
        if len(item.versions) < 2:
            continue
        best_ver = max(item.versions, key=lambda v: score_version_for_rule(v, rule))
        if best_ver.id_file != item.default_file_id:
            cur_def = item.get_default_version()
            planned.append({
                "item": item,
                "id_media": item.id_media,
                "media_type": item.media_type,
                "title": item.title,
                "old_file_id": item.default_file_id,
                "new_file_id": best_ver.id_file,
                "old_version": cur_def,
                "new_version": best_ver,
            })
    return planned


def apply_auto_default_versions(adapter, rule, media_type=None, sync_watched=True, retention=3, settings=None, planned=None):
    """
    Batch-apply auto-selected default versions inside a single backup + transaction.
    Returns `(swapped_count, backup_info)`.
    """
    if planned is None:
        planned = preview_auto_default_versions(adapter, rule, media_type=media_type, settings=settings)
    if not planned:
        return 0, None

    movie_ids = [p["id_media"] for p in planned if p["media_type"] == "movie"]
    ep_ids = [p["id_media"] for p in planned if p["media_type"] == "episode"]
    file_ids = []
    for p in planned:
        if p.get("old_file_id"):
            file_ids.append(p["old_file_id"])
        if p.get("new_file_id"):
            file_ids.append(p["new_file_id"])
    file_ids = sorted(set(file_ids))

    tables_set = set(adapter.get_tables())
    extra_tables = []
    row_scopes = []
    if movie_ids and "movie" in tables_set:
        extra_tables.append("movie")
        row_scopes.append({"table": "movie", "col": "idMovie", "ids": movie_ids})
    if ep_ids and "episode" in tables_set:
        extra_tables.append("episode")
        row_scopes.append({"table": "episode", "col": "idEpisode", "ids": ep_ids})
    if file_ids and "files" in tables_set:
        extra_tables.append("files")
        row_scopes.append({"table": "files", "col": "idFile", "ids": file_ids})
    if file_ids and "bookmark" in tables_set:
        extra_tables.append("bookmark")
        row_scopes.append({"table": "bookmark", "col": "idFile", "ids": file_ids})

    backup_info = BackupManager(adapter, retention=retention).create_backup(
        extra_tables=extra_tables,
        row_scopes=row_scopes
    )

    swapped = 0
    col_cache = {}
    try:
        for p in planned:
            did_swap = _apply_single_swap(
                adapter,
                id_media=p["id_media"],
                media_type=p["media_type"],
                target_file_id=p["new_file_id"],
                sync_watched=sync_watched,
                tables_set=tables_set,
                col_cache=col_cache
            )
            if did_swap:
                swapped += 1
        adapter.commit()
        log("Bulk auto-default rule '{}' swapped {} items.".format(rule, swapped))
        return swapped, backup_info
    except Exception as e:
        log("Error applying bulk auto-default versions, rolling back: {}".format(e), "error")
        adapter.rollback()
        raise
