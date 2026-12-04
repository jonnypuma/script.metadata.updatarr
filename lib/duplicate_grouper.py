# -*- coding: utf-8 -*-
"""
Detects duplicate movie and TV episode entries and groups them into Kodi Video Versions,
cleaning up orphaned relational links safely after snapshotting touched tables.
Also detects and cleans dangling `videoversion` rows whose `idFile` or `idMedia` no longer exists.
"""
import os
from lib.kodi_compat import log
from lib.backup_manager import BackupManager
from lib.nfo_parser import find_edition_from_nfo, find_folder_edition_from_nfo
from lib.filename_parser import parse_edition_from_filename, parse_quality_from_filename
from lib.path_filter import get_exclusion_tokens, is_path_excluded
from lib.audit_manager import FieldLockManager


ORPHAN_MOVIE_TABLES = (
    "uniqueid",
    "art",
    "actor_link",
    "director_link",
    "writer_link",
    "genre_link",
    "studio_link",
    "country_link",
    "tag_link",
    "rating",
)

ORPHAN_EPISODE_TABLES = (
    "uniqueid",
    "art",
    "actor_link",
    "director_link",
    "writer_link",
    "rating",
)


class DuplicateGroup:
    def __init__(self, key_label, title, primary, secondaries, media_type="movie"):
        self.key_label = key_label      # e.g. "tmdb:550" or "show:1:S01E02"
        self.title = title
        self.primary = primary          # dict with idMovie/idEpisode, idFile, strFilename, strPath, ...
        self.secondaries = secondaries  # list of dicts
        self.media_type = media_type

    def __repr__(self):
        return "<DuplicateGroup [{}] {} '{}' ({} files)>".format(
            self.media_type, self.key_label, self.title, 1 + len(self.secondaries)
        )


def find_duplicate_movies(adapter, settings=None):
    """
    Find movies in the database that share the same TMDB (preferred) or IMDB ID,
    excluding paths configured in `excluded_paths` and locked movie items.
    Returns a list of DuplicateGroup objects.
    """
    sql = """
    SELECT
        m.idMovie,
        m.idFile,
        m.c00 AS title,
        f.strFilename,
        p.strPath,
        f.playCount,
        u.type AS uid_type,
        u.value AS uid_value,
        v.idType AS existing_type_id
    FROM movie m
    JOIN files f ON m.idFile = f.idFile
    JOIN path p ON f.idPath = p.idPath
    JOIN uniqueid u ON u.media_id = m.idMovie AND u.media_type = 'movie' AND u.type IN ('tmdb', 'imdb')
    LEFT JOIN videoversion v ON m.idFile = v.idFile
    WHERE u.value IS NOT NULL AND u.value != ''
    ORDER BY m.idMovie ASC
    """
    rows = adapter.query(sql)
    excl_tokens = get_exclusion_tokens(settings)
    db_key = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "default"
    lock_mgr = FieldLockManager(db_key)

    by_movie = {}
    for r in rows:
        mid = r["idMovie"]
        if excl_tokens and is_path_excluded(r.get("strPath"), precomputed_tokens=excl_tokens):
            continue
        if lock_mgr.is_locked("movie", mid, "version"):
            continue
        if mid not in by_movie:
            by_movie[mid] = dict(r)
            by_movie[mid]["uids"] = {}
        by_movie[mid]["uids"][r["uid_type"].lower()] = r["uid_value"].strip()

    buckets = {}
    for mid, info in by_movie.items():
        uids = info["uids"]
        if "tmdb" in uids and uids["tmdb"]:
            key = "tmdb:" + uids["tmdb"]
        elif "imdb" in uids and uids["imdb"]:
            key = "imdb:" + uids["imdb"]
        else:
            continue
        buckets.setdefault(key, []).append(info)

    groups = []
    for key, entries in buckets.items():
        if len(entries) < 2:
            continue
        unique_movies = {}
        for e in entries:
            unique_movies[e["idMovie"]] = e
        if len(unique_movies) < 2:
            continue

        ordered = sorted(
            unique_movies.values(),
            key=lambda x: (0 if (x.get("playCount") or 0) > 0 else 1, x["idMovie"])
        )
        primary = ordered[0]
        secondaries = ordered[1:]
        groups.append(DuplicateGroup(
            key_label=key,
            title=primary["title"] or "Unknown Movie",
            primary=primary,
            secondaries=secondaries,
            media_type="movie"
        ))

    groups.sort(key=lambda g: g.title.lower())
    return groups


def find_duplicate_episodes(adapter, settings=None):
    """
    Find separate `episode` rows sharing the same `(idShow, season, episode)` number
    (where season >= 0 and episode >= 1), excluding `excluded_paths` and locked episodes.
    Returns a list of DuplicateGroup objects (`media_type='episode'`).
    """
    sql = """
    SELECT
        e.idEpisode,
        e.idShow,
        e.idFile,
        e.c00 AS ep_title,
        e.c12 AS season_num,
        e.c13 AS episode_num,
        t.c00 AS show_title,
        f.strFilename,
        p.strPath,
        f.playCount,
        v.idType AS existing_type_id
    FROM episode e
    JOIN tvshow t ON e.idShow = t.idShow
    JOIN files f ON e.idFile = f.idFile
    JOIN path p ON f.idPath = p.idPath
    LEFT JOIN videoversion v ON e.idFile = v.idFile
    WHERE e.idShow IS NOT NULL
    ORDER BY e.idEpisode ASC
    """
    rows = adapter.query(sql)
    excl_tokens = get_exclusion_tokens(settings)
    db_key = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "default"
    lock_mgr = FieldLockManager(db_key)

    buckets = {}
    for r in rows:
        eid = r["idEpisode"]
        if excl_tokens and is_path_excluded(r.get("strPath"), precomputed_tokens=excl_tokens):
            continue
        if lock_mgr.is_locked("episode", eid, "version"):
            continue
        try:
            s_int = int(r.get("season_num"))
            e_int = int(r.get("episode_num"))
        except (TypeError, ValueError):
            continue
        if s_int < 0 or e_int < 1:
            continue

        key = "show:{}:S{:02d}E{:02d}".format(r["idShow"], s_int, e_int)
        entry = dict(r)
        entry["_season_int"] = s_int
        entry["_episode_int"] = e_int
        buckets.setdefault(key, {})[eid] = entry

    groups = []
    for key, ep_map in buckets.items():
        if len(ep_map) < 2:
            continue
        ordered = sorted(
            ep_map.values(),
            key=lambda x: (0 if (x.get("playCount") or 0) > 0 else 1, x["idEpisode"])
        )
        primary = ordered[0]
        secondaries = ordered[1:]
        full_title = u"{} - S{:02d}E{:02d} - {}".format(
            primary.get("show_title") or "Unknown Show",
            primary["_season_int"],
            primary["_episode_int"],
            primary.get("ep_title") or "Episode"
        )
        groups.append(DuplicateGroup(
            key_label=key,
            title=full_title,
            primary=primary,
            secondaries=secondaries,
            media_type="episode"
        ))

    groups.sort(key=lambda g: g.title.lower())
    return groups


def _detect_label_for_entry(entry, shared_folders):
    path = entry.get("strPath") or ""
    filename = entry.get("strFilename") or ""
    folder_key = path.rstrip("/\\").lower()
    is_shared = folder_key in shared_folders

    if is_shared:
        label = find_edition_from_nfo(path, filename, allow_folder_nfo=False)
        if not label:
            label = parse_edition_from_filename(filename)
        if not label:
            label = find_folder_edition_from_nfo(path)
    else:
        label = find_edition_from_nfo(path, filename, allow_folder_nfo=True)
        if not label:
            label = parse_edition_from_filename(filename)
        if not label and path:
            label = parse_edition_from_filename(os.path.basename(path.rstrip("/\\")))

    if not label:
        label = parse_quality_from_filename(filename)
    return label or "Standard Edition"


def _group_duplicate_items(adapter, groups, media_type, id_col, orphan_tables, retention=3):
    if not groups:
        return 0, 0, None

    tables = set(adapter.get_tables())
    rel_tables = [t for t in orphan_tables if t in tables]
    extra_backup_tables = [media_type] + rel_tables

    all_media_ids = []
    sec_media_ids = []
    all_file_ids = []
    for g in groups:
        all_media_ids.append(g.primary[id_col])
        all_file_ids.append(g.primary["idFile"])
        for sec in g.secondaries:
            all_media_ids.append(sec[id_col])
            sec_media_ids.append(sec[id_col])
            all_file_ids.append(sec["idFile"])

    row_scopes = [
        {"table": media_type, "col": id_col, "ids": all_media_ids},
        {"table": "videoversion", "col": "idFile", "ids": all_file_ids},
    ]
    for rt in rel_tables:
        row_scopes.append({"table": rt, "col": "media_id", "media_type": media_type, "ids": sec_media_ids})

    backup_info = BackupManager(adapter, retention=retention).create_backup(
        extra_tables=extra_backup_tables,
        row_scopes=row_scopes
    )

    try:
        type_rows = adapter.query("SELECT id, name FROM videoversiontype WHERE itemType = 1")
        type_dict = {r["name"].lower(): r["id"] for r in type_rows if r.get("name")}
        max_id = max([r["id"] for r in type_rows] + [40400])

        def resolve_type_id(name):
            nonlocal max_id
            key = name.lower()
            if key in type_dict:
                return type_dict[key]
            next_id = 40801 if max_id < 40800 else (max_id + 1)
            adapter.execute(
                "INSERT INTO videoversiontype (id, name, owner, itemType) VALUES (%s, %s, 2, 1)",
                (next_id, name)
            )
            type_dict[key] = next_id
            max_id = next_id
            return next_id

        folder_counts = {}
        for g in groups:
            for e in [g.primary] + g.secondaries:
                fk = (e.get("strPath") or "").rstrip("/\\").lower()
                if fk:
                    folder_counts[fk] = folder_counts.get(fk, 0) + 1
        shared_folders = {k for k, v in folder_counts.items() if v > 1}

        existing_vv = {r["idFile"] for r in adapter.query("SELECT idFile FROM videoversion")}

        merged_items = 0
        merged_files = 0

        for g in groups:
            primary_id = g.primary[id_col]
            if g.primary["idFile"] not in existing_vv:
                p_label = _detect_label_for_entry(g.primary, shared_folders)
                p_type_id = resolve_type_id(p_label)
                adapter.execute(
                    "INSERT INTO videoversion (idFile, idMedia, media_type, itemType, idType) "
                    "VALUES (%s, %s, %s, 1, %s)",
                    (g.primary["idFile"], primary_id, media_type, p_type_id)
                )
                existing_vv.add(g.primary["idFile"])

            for sec in g.secondaries:
                sec_id = sec[id_col]
                sec_file = sec["idFile"]

                if sec_file != g.primary["idFile"]:
                    if sec_file in existing_vv:
                        if sec.get("existing_type_id") and sec["existing_type_id"] != 40400:
                            adapter.execute(
                                "UPDATE videoversion SET idMedia = %s, media_type = %s, itemType = 1 WHERE idFile = %s",
                                (primary_id, media_type, sec_file)
                            )
                        else:
                            s_label = _detect_label_for_entry(sec, shared_folders)
                            s_type_id = resolve_type_id(s_label)
                            adapter.execute(
                                "UPDATE videoversion SET idMedia = %s, media_type = %s, itemType = 1, idType = %s WHERE idFile = %s",
                                (primary_id, media_type, s_type_id, sec_file)
                            )
                    else:
                        s_label = _detect_label_for_entry(sec, shared_folders)
                        s_type_id = resolve_type_id(s_label)
                        adapter.execute(
                            "INSERT INTO videoversion (idFile, idMedia, media_type, itemType, idType) "
                            "VALUES (%s, %s, %s, 1, %s)",
                            (sec_file, primary_id, media_type, s_type_id)
                        )
                        existing_vv.add(sec_file)

                for rel_tbl in rel_tables:
                    adapter.execute(
                        "DELETE FROM {} WHERE media_id = %s AND media_type = %s".format(rel_tbl),
                        (sec_id, media_type)
                    )
                adapter.execute(
                    "DELETE FROM {} WHERE {} = %s".format(media_type, id_col),
                    (sec_id,)
                )
                merged_files += 1

            merged_items += 1

        adapter.commit()
        log("Grouped {} duplicate {}s ({} extra files merged into versions).".format(
            merged_items, media_type, merged_files
        ))
        return merged_items, merged_files, backup_info
    except Exception as e:
        log("Error grouping duplicate {}s, rolling back: {}".format(media_type, e), "error")
        adapter.rollback()
        raise


def group_duplicate_movies(adapter, groups, retention=3):
    """
    Merge each movie DuplicateGroup into a single primary movie with multiple videoversion rows.
    Returns (merged_movies_count, merged_files_count, backup_info).
    """
    return _group_duplicate_items(
        adapter,
        groups=groups,
        media_type="movie",
        id_col="idMovie",
        orphan_tables=ORPHAN_MOVIE_TABLES,
        retention=retention
    )


def group_duplicate_episodes(adapter, groups, retention=3):
    """
    Merge each episode DuplicateGroup into a single primary episode with multiple videoversion rows.
    Returns (merged_episodes_count, merged_files_count, backup_info).
    """
    return _group_duplicate_items(
        adapter,
        groups=groups,
        media_type="episode",
        id_col="idEpisode",
        orphan_tables=ORPHAN_EPISODE_TABLES,
        retention=retention
    )


def find_orphaned_videoversions(adapter):
    """
    Detect dangling `videoversion` rows whose `idFile` is missing from `files`, or whose
    `idMedia` no longer exists in `movie` / `episode`.
    Returns list of dicts with `idFile`, `idMedia`, `media_type`, `type_name`, `reason`.
    """
    tables = set(adapter.get_tables())
    if "videoversion" not in tables:
        return []

    has_vt = "videoversiontype" in tables
    has_files = "files" in tables
    has_movie = "movie" in tables
    has_episode = "episode" in tables

    sql = """
    SELECT
        v.idFile,
        v.idMedia,
        v.media_type,
        v.idType,
        {vt_col},
        {file_col},
        {movie_col},
        {ep_col}
    FROM videoversion v
    {vt_join}
    {file_join}
    {movie_join}
    {ep_join}
    ORDER BY v.media_type ASC, v.idMedia ASC, v.idFile ASC
    """.format(
        vt_col="vt.name AS type_name" if has_vt else "NULL AS type_name",
        file_col="f.idFile AS existing_file_id" if has_files else "v.idFile AS existing_file_id",
        movie_col="m.idMovie AS existing_movie_id" if has_movie else "v.idMedia AS existing_movie_id",
        ep_col="e.idEpisode AS existing_episode_id" if has_episode else "v.idMedia AS existing_episode_id",
        vt_join="LEFT JOIN videoversiontype vt ON v.idType = vt.id" if has_vt else "",
        file_join="LEFT JOIN files f ON v.idFile = f.idFile" if has_files else "",
        movie_join="LEFT JOIN movie m ON v.media_type = 'movie' AND v.idMedia = m.idMovie" if has_movie else "",
        ep_join="LEFT JOIN episode e ON v.media_type = 'episode' AND v.idMedia = e.idEpisode" if has_episode else "",
    )
    rows = adapter.query(sql)
    orphans = []
    for r in rows:
        mtype = (r.get("media_type") or "").strip().lower()
        reasons = []
        if r.get("existing_file_id") is None:
            reasons.append("missing file (idFile={})".format(r.get("idFile")))
        if mtype == "movie" and r.get("existing_movie_id") is None:
            reasons.append("missing movie (idMovie={})".format(r.get("idMedia")))
        elif mtype == "episode" and r.get("existing_episode_id") is None:
            reasons.append("missing episode (idEpisode={})".format(r.get("idMedia")))

        if reasons:
            orphans.append({
                "idFile": r.get("idFile"),
                "idMedia": r.get("idMedia"),
                "media_type": r.get("media_type") or "",
                "type_name": r.get("type_name") or "Standard Edition",
                "reason": ", ".join(reasons),
            })
    return orphans


def clean_orphaned_videoversions(adapter, orphans=None, retention=3):
    """
    Delete dangling `videoversion` rows safely after creating a backup snapshot.
    Returns `(deleted_count, backup_info)`.
    """
    if orphans is None:
        orphans = find_orphaned_videoversions(adapter)
    if not orphans:
        return 0, None

    file_ids = [o["idFile"] for o in orphans if o.get("idFile") is not None]
    row_scopes = [{"table": "videoversion", "col": "idFile", "ids": file_ids}] if file_ids else None
    backup_info = BackupManager(adapter, retention=retention).create_backup(row_scopes=row_scopes)

    deleted = 0
    try:
        for o in orphans:
            adapter.execute(
                "DELETE FROM videoversion WHERE idFile = %s AND idMedia = %s AND media_type = %s",
                (o["idFile"], o["idMedia"], o["media_type"])
            )
            deleted += 1
        adapter.commit()
        log("Cleaned {} orphaned videoversion rows.".format(deleted))
        return deleted, backup_info
    except Exception as e:
        log("Error cleaning orphaned videoversions, rolling back: {}".format(e), "error")
        adapter.rollback()
        raise
