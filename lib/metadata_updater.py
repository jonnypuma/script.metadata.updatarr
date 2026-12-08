# -*- coding: utf-8 -*-
"""
Comprehensive missing metadata scanner and updater for Kodi:
- Seasons: plot, name, poster artwork
- Movies: plot (c01), tagline (c03), writers (c06 + writer_link), runtime (c11),
          localized certification/MPAA (c12), genres (c14 + genre_link),
          directors (c15 + director_link), studios (c18 + studio_link),
          trailer (c19), countries (c21 + country_link), cast (actor_link),
          auto-linked movie sets (idSet + sets), artwork (poster, fanart, clearlogo),
          persisted resolved tmdb uniqueid, media info (streamdetails)
- Movie Sets: collection overview (strOverview), localized name (strSet), artwork (poster, fanart, clearlogo)
- TV Shows: plot (c01), genres (c08 + genre_link), localized certification/MPAA (c13),
            studios (c14 + studio_link), cast (actor_link), persisted resolved tmdb uniqueid,
            artwork (poster, fanart, clearlogo)
- Episodes: placeholder title replacement (c00), plot (c01), writers (c04 + writer_link),
            runtime (c09), directors (c10 + director_link), cast (actor_link),
            clean episode thumb (art), media info (streamdetails)

Priority: Local .nfo files -> TMDbHelper / TMDB API (primary + fallback language) -> OMDb / Fanart.tv.
Respects library path exclusions (`path_filter.py`) and per-item field locks (`audit_manager.py`).
"""
import os
import re
import html
import json
import time
import threading
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from lib.kodi_compat import log, file_exists, translate_path, make_dirs
from lib.backup_manager import BackupManager
from lib.nfo_parser import get_shared_folder_nfo_files, read_nfo_cached, clear_nfo_cache
from lib.texture_cache import invalidate_texture_urls
from lib.tmdbhelper_client import (
    TMDbFallbackClient,
    is_placeholder_episode_title,
    is_foreign_certification,
    map_foreign_cert_to_country,
    normalize_country_code,
)
from lib.omdb_client import OMDbFallbackClient
from lib.fanart_client import FanartTVClient
from lib.path_filter import get_exclusion_tokens, is_path_excluded
from lib.audit_manager import FieldLockManager, AuditManager
from lib.artwork_health import find_local_artwork_file


def get_metadata_scan_state_path():
    addon_data = translate_path("special://profile/addon_data/script.metadata.updatarr/")
    return os.path.join(addon_data, "metadata_scan_state.json")


def _retry_backoff_seconds_for(attempts):
    att = max(1, int(attempts or 1))
    if att <= 1:
        return 86400
    if att == 2:
        return 7 * 86400
    return 30 * 86400


def get_metadata_scan_cache_stats(db_key, now_ts=None):
    """Return summary counters for `metadata_scan_state.json` (completed vs retry-backoff queue)."""
    if now_ts is None:
        now_ts = int(time.time())
    stats = {
        "total_tracked": 0,
        "completed": 0,
        "retry_queue": 0,
        "due_now": 0,
        "backoff_24h": 0,
        "backoff_7d": 0,
        "backoff_30d": 0,
    }
    path = get_metadata_scan_state_path()
    if not os.path.exists(path):
        return stats
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get(db_key) if isinstance(data, dict) else None
        if isinstance(raw, list):
            stats["total_tracked"] = len(raw)
            stats["completed"] = len(raw)
            return stats
        if not isinstance(raw, dict):
            return stats
        for _k, entry in raw.items():
            stats["total_tracked"] += 1
            if isinstance(entry, dict) and entry.get("unresolved"):
                stats["retry_queue"] += 1
                att = max(1, int(entry.get("attempts") or 1))
                if att <= 1:
                    stats["backoff_24h"] += 1
                elif att == 2:
                    stats["backoff_7d"] += 1
                else:
                    stats["backoff_30d"] += 1
                elapsed = max(0, int(now_ts) - int(entry.get("ts") or 0))
                if elapsed >= _retry_backoff_seconds_for(att):
                    stats["due_now"] += 1
            else:
                stats["completed"] += 1
    except Exception:
        pass
    return stats


def reset_metadata_scan_cache(db_key=None, retry_queue_only=False):
    """
    Reset cached metadata scan state in `metadata_scan_state.json`.
    - `retry_queue_only=True`: clears only unresolved items waiting in exponential retry backoff.
    - `retry_queue_only=False`: clears all tracked metadata scan state for `db_key` (or all DBs).
    Returns the number of cleared entries.
    """
    path = get_metadata_scan_state_path()
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return 0
    except Exception:
        return 0

    cleared = 0
    target_keys = [db_key] if db_key else list(data.keys())
    for k in target_keys:
        raw = data.get(k)
        if raw is None:
            continue
        if retry_queue_only:
            if isinstance(raw, dict):
                kept = {}
                for ik, entry in raw.items():
                    if isinstance(entry, dict) and entry.get("unresolved"):
                        cleared += 1
                    else:
                        kept[ik] = entry
                data[k] = kept
        else:
            if isinstance(raw, (dict, list)):
                cleared += len(raw)
            data.pop(k, None)

    try:
        make_dirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as e:
        log("Could not update metadata_scan_state.json: {}".format(e), "warning")
    return cleared


class MetadataChange:
    def __init__(
        self,
        target_table,
        id_col,
        id_val,
        media_label,
        fields=None,
        old_fields=None,
        genres=None,
        studios=None,
        countries=None,
        tags=None,
        cast=None,
        directors=None,
        writers=None,
        art=None,
        streams=None,
        uniqueids=None,
        assign_set=None,
        set_candidate=None,
        id_file=None,
        media_type=None,
        source="NFO"
    ):
        self.target_table = target_table  # 'seasons', 'movie', 'tvshow', 'episode', 'sets'
        self.id_col = id_col              # 'idSeason', 'idMovie', 'idShow', 'idEpisode', 'idSet'
        self.id_val = id_val
        self.media_label = media_label
        self.fields = fields or {}        # dict of col -> new_value
        self.old_fields = old_fields or {}
        self.genres = genres or []
        self.studios = studios or []
        self.countries = countries or []
        self.tags = tags or []
        self.cast = cast or []            # list of {"name", "role", "order", "thumb"}
        self.directors = directors or []  # list of {"name", "thumb"}
        self.writers = writers or []      # list of {"name", "thumb"}
        self.art = art or {}              # dict of art_type -> url
        self.streams = streams or []      # list of stream dicts for streamdetails
        self.uniqueids = uniqueids or []  # list of (media_id, media_type, uid_type, uid_val)
        self.assign_set = assign_set      # approved {"name", "overview", "art", "existing_id"}
        self.set_candidate = set_candidate
        self.id_file = id_file
        if media_type:
            self.media_type = media_type
        else:
            self.media_type = {
                "movie": "movie",
                "tvshow": "tvshow",
                "episode": "episode",
                "seasons": "season",
                "sets": "set",
            }.get(target_table, target_table)
        self.source = source

    def has_effective_changes(self):
        return bool(
            self.fields or self.genres or self.studios or self.countries or self.tags
            or self.cast or self.directors or self.writers or self.art
            or self.streams or self.uniqueids or self.assign_set
        )

    def _friendly_col(self, col):
        if self.target_table == "movie":
            return {
                "c01": "plot", "c03": "tagline", "c06": "writers", "c11": "runtime",
                "c12": "mpaa", "c14": "genres", "c15": "directors", "c16": "originaltitle",
                "c18": "studios", "c19": "trailer", "c21": "countries",
                "premiered": "premiered", "idSet": "set"
            }.get(col, col)
        if self.target_table == "tvshow":
            return {
                "c01": "plot", "c05": "premiered", "c08": "genres",
                "c13": "mpaa", "c14": "studios", "c15": "status"
            }.get(col, col)
        if self.target_table == "episode":
            return {"c00": "title", "c01": "plot", "c04": "writers", "c09": "runtime", "c10": "directors"}.get(col, col)
        if self.target_table == "sets":
            return {"strSet": "name", "strOverview": "overview"}.get(col, col)
        return col

    def summary_parts(self):
        parts = []
        for col, val in self.fields.items():
            label = self._friendly_col(col)
            sval = str(val).replace("\n", " ").strip()
            if label == "runtime" and sval.isdigit() and int(sval) > 0:
                sval = "{} min ({}s)".format(int(sval) // 60, sval)
            elif len(sval) > 80:
                sval = sval[:77] + "..."
            parts.append(u"{}: '{}'".format(label, sval))
        if self.assign_set and self.assign_set.get("name"):
            parts.append(u"set: '{}'".format(self.assign_set["name"]))
        if self.genres and "c14" not in self.fields and "c08" not in self.fields:
            parts.append(u"genres: '{}'".format(" / ".join(self.genres)))
        if self.studios and "c18" not in self.fields and "c14" not in self.fields:
            parts.append(u"studios: '{}'".format(" / ".join(self.studios)))
        if self.countries and "c21" not in self.fields:
            parts.append(u"countries: '{}'".format(" / ".join(self.countries)))
        if self.tags:
            parts.append(u"tags({}): {}".format(len(self.tags), ", ".join(self.tags[:4])))
        if self.directors and "c15" not in self.fields and "c10" not in self.fields:
            parts.append(u"directors: '{}'".format(", ".join(d["name"] for d in self.directors[:3])))
        if self.writers and "c06" not in self.fields and "c04" not in self.fields:
            parts.append(u"writers: '{}'".format(", ".join(w["name"] for w in self.writers[:3])))
        if self.cast:
            names = ", ".join(c["name"] for c in self.cast[:3])
            more = ", +{}".format(len(self.cast) - 3) if len(self.cast) > 3 else ""
            parts.append(u"cast({}): {}{}".format(len(self.cast), names, more))
        if self.art:
            parts.append("art({})".format(", ".join(sorted(self.art.keys()))))
        if self.uniqueids:
            parts.append("uniqueid({})".format(", ".join("{}:{}".format(t, v) for _, _, t, v in self.uniqueids)))
        if self.streams:
            parts.append("streamdetails({})".format(len(self.streams)))
        return ", ".join(parts)

    def __repr__(self):
        return "<MetadataChange [{}] {} ({}) via {}>".format(
            self.target_table, self.media_label, self.summary_parts(), self.source
        )


def _clean_text(val):
    if not val:
        return ""
    text = html.unescape(val.strip())
    return re.sub(r"[ \t]+", " ", text).strip()


def _normalize_trailer_url(raw_url):
    val = _clean_text(raw_url)
    if not val:
        return ""
    if val.startswith("plugin://"):
        return val
    # Convert standard YouTube links to Kodi YouTube plugin URLs
    m = re.search(r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/embed/)([A-Za-z0-9_-]{6,})", val)
    if m:
        return "plugin://plugin.video.youtube/play/?video_id={}".format(m.group(1))
    if "hd-trailers" in val or val.startswith(("http://", "https://")):
        return val
    return ""


def _norm_lookup_key(name):
    """Fold diacritics/accents and case so 'Sinéad' matches MariaDB's accent-insensitive unique index."""
    if not name:
        return ""
    nfkd = unicodedata.normalize("NFKD", name.strip())
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _safe_int(val, default=0):
    try:
        return int(float(str(val).strip()))
    except Exception:
        return default


def _safe_float(val, default=0.0):
    try:
        return float(str(val).strip())
    except Exception:
        return default


def _parse_nfo_fields(xml_content):
    """Extract metadata, crew, countries, tags, status/dates, trailer, set info, artwork, streamdetails, and seasons from NFO XML."""
    result = {
        "plot": "",
        "tagline": "",
        "title": "",
        "original_title": "",
        "premiered": "",
        "status": "",
        "mpaa": "",
        "runtime_sec": "",
        "trailer": "",
        "genres": [],
        "studios": [],
        "countries": [],
        "tags": [],
        "cast": [],
        "directors": [],
        "writers": [],
        "set_name": "",
        "set_overview": "",
        "art": {},
        "streams": [],
        "named_seasons": {},
        "season_plots": {},
    }
    if not xml_content or not xml_content.strip():
        return result
    try:
        root = ET.fromstring(xml_content)
        tag_root = (root.tag or "").lower()
        result["plot"] = _clean_text(root.findtext("plot") or root.findtext("overview") or root.findtext("outline"))
        result["tagline"] = _clean_text(root.findtext("tagline"))
        result["title"] = _clean_text(root.findtext("title"))
        result["original_title"] = _clean_text(root.findtext("originaltitle"))
        result["premiered"] = _clean_text(root.findtext("premiered") or root.findtext("aired"))
        result["status"] = _clean_text(root.findtext("status"))
        result["mpaa"] = _clean_text(root.findtext("mpaa"))
        result["trailer"] = _normalize_trailer_url(root.findtext("trailer"))

        rt_raw = _clean_text(root.findtext("runtime"))
        if rt_raw and rt_raw.isdigit():
            mins = int(rt_raw)
            if mins > 0:
                result["runtime_sec"] = str(mins * 60)

        for g in root.findall("genre"):
            if g.text:
                for part in g.text.split("/"):
                    gp = _clean_text(part)
                    if gp and gp not in result["genres"]:
                        result["genres"].append(gp)

        for st in root.findall("studio"):
            if st.text:
                for part in st.text.split("/"):
                    sp = _clean_text(part)
                    if sp and sp not in result["studios"]:
                        result["studios"].append(sp)

        for co in root.findall("country"):
            if co.text:
                for part in co.text.split("/"):
                    cp = _clean_text(part)
                    if cp and cp not in result["countries"]:
                        result["countries"].append(cp)

        seen_tags = set()
        for tg in root.findall("tag"):
            if tg.text:
                tp = _clean_text(tg.text)
                if tp and tp.lower() not in seen_tags:
                    seen_tags.add(tp.lower())
                    result["tags"].append(tp)

        seen_dir = set()
        for d in root.findall("director"):
            if d.text:
                for part in d.text.split("/"):
                    dn = _clean_text(part)
                    if dn and dn.lower() not in seen_dir:
                        seen_dir.add(dn.lower())
                        result["directors"].append({"name": dn, "thumb": ""})

        seen_wri = set()
        for wtag in ("credits", "writer"):
            for w in root.findall(wtag):
                if w.text:
                    for part in w.text.split("/"):
                        wn = re.sub(r"\s*\([^)]*\)", "", _clean_text(part)).strip()
                        if wn and wn.lower() not in seen_wri:
                            seen_wri.add(wn.lower())
                            result["writers"].append({"name": wn, "thumb": ""})

        set_el = root.find("set")
        if set_el is not None:
            sname = _clean_text(set_el.findtext("name")) or _clean_text(set_el.text)
            sover = _clean_text(set_el.findtext("overview"))
            result["set_name"] = sname
            result["set_overview"] = sover

        # Artwork tags (<thumb> and <fanart><thumb>)
        for th in root.findall("thumb"):
            url = _clean_text(th.text)
            if not url or not url.startswith(("http://", "https://")):
                continue
            aspect = (th.get("aspect") or "").strip().lower()
            if tag_root == "episodedetails":
                if "thumb" not in result["art"]:
                    result["art"]["thumb"] = url
            elif aspect in ("poster", "") and "poster" not in result["art"]:
                result["art"]["poster"] = url
            elif aspect in ("clearlogo", "fanart", "clearart", "banner", "landscape", "discart", "characterart"):
                if aspect not in result["art"]:
                    result["art"][aspect] = url

        fanart_el = root.find("fanart")
        if fanart_el is not None and "fanart" not in result["art"]:
            for fth in fanart_el.findall("thumb"):
                furl = _clean_text(fth.text)
                if furl.startswith(("http://", "https://")):
                    result["art"]["fanart"] = furl
                    break

        for idx, act in enumerate(root.findall("actor")):
            aname = _clean_text(act.findtext("name"))
            if not aname:
                continue
            arole = _clean_text(act.findtext("role"))
            aorder = _safe_int(act.findtext("order"), idx)
            athumb = _clean_text(act.findtext("thumb"))
            result["cast"].append({"name": aname, "role": arole, "order": aorder, "thumb": athumb})

        # <fileinfo><streamdetails>
        sd = root.find("./fileinfo/streamdetails")
        if sd is not None:
            for v in sd.findall("video"):
                dur = _safe_int(v.findtext("durationinseconds"), 0)
                if dur > 0 and not result["runtime_sec"]:
                    result["runtime_sec"] = str(dur)
                codec = _clean_text(v.findtext("codec"))
                width = _safe_int(v.findtext("width"), 0)
                height = _safe_int(v.findtext("height"), 0)
                if codec or width or height or dur:
                    result["streams"].append({
                        "iStreamType": 0,
                        "strVideoCodec": codec,
                        "fVideoAspect": _safe_float(v.findtext("aspect"), 0.0),
                        "iVideoWidth": width,
                        "iVideoHeight": height,
                        "iVideoDuration": dur,
                        "strStereoMode": _clean_text(v.findtext("stereomode")),
                        "strVideoLanguage": _clean_text(v.findtext("language")),
                        "strHdrType": _clean_text(v.findtext("hdrtype")),
                    })
            for a in sd.findall("audio"):
                codec = _clean_text(a.findtext("codec"))
                ch = _safe_int(a.findtext("channels"), 0)
                lang = _clean_text(a.findtext("language"))
                if codec or ch or lang:
                    result["streams"].append({
                        "iStreamType": 1,
                        "strAudioCodec": codec,
                        "iAudioChannels": ch,
                        "strAudioLanguage": lang,
                    })
            for sub in sd.findall("subtitle"):
                lang = _clean_text(sub.findtext("language"))
                if lang:
                    result["streams"].append({
                        "iStreamType": 2,
                        "strSubtitleLanguage": lang,
                    })

        for ns in root.findall("namedseason"):
            num = ns.get("number")
            if num is not None and ns.text:
                try:
                    result["named_seasons"][int(num)] = _clean_text(ns.text)
                except ValueError:
                    pass

        for st in root.findall("season"):
            num = st.get("number")
            if num is not None:
                try:
                    s_num = int(num)
                    s_plot = _clean_text(st.findtext("plot"))
                    s_name = _clean_text(st.findtext("name") or st.findtext("title"))
                    if s_plot or s_name:
                        result["season_plots"][s_num] = {"plot": s_plot, "name": s_name}
                except ValueError:
                    pass
    except Exception as e:
        log("XML parse fallback in metadata NFO: {}".format(e), "debug")
        m_plot = re.search(r"<plot>\s*(.*?)\s*</plot>", xml_content, re.IGNORECASE | re.DOTALL)
        if m_plot:
            result["plot"] = _clean_text(m_plot.group(1))
        m_tag = re.search(r"<tagline>\s*(.*?)\s*</tagline>", xml_content, re.IGNORECASE | re.DOTALL)
        if m_tag:
            result["tagline"] = _clean_text(m_tag.group(1))
    return result


class MetadataUpdater:
    def __init__(self, adapter, settings):
        self.adapter = adapter
        self.settings = settings
        self.backup_mgr = BackupManager(self.adapter, retention=self.settings.backup_retention)
        cert_country = getattr(settings, "certification_country", "US") or "US"
        primary_lang = getattr(settings, "tmdb_language", "en-US") or "en-US"
        fallback_lang = getattr(settings, "tmdb_fallback_language", "en-US")
        self.tmdb = TMDbFallbackClient(
            api_key=getattr(settings, "tmdb_api_key", ""),
            language=primary_lang,
            fallback_language=fallback_lang,
            cert_country=cert_country,
        )
        self.omdb = OMDbFallbackClient(
            api_key=getattr(settings, "omdb_api_key", ""),
            cert_country=cert_country,
        )
        self.fanart = FanartTVClient(
            api_key=getattr(settings, "fanart_api_key", ""),
            language=primary_lang,
        )
        self._tvshow_nfo_cache = {}
        self._art_dir_cache = {}
        self._existing_art_map = {}
        self._unresolved_item_keys = set()
        self._lock_mgr = None
        self._cache_lock = threading.Lock()

    def _fill_local_artwork(self, mtype, folder, missing_art, art, stem="", season=None):
        if not folder or not missing_art:
            return False
        added = False
        for at in missing_art:
            if at in art:
                continue
            with self._cache_lock:
                local_path = find_local_artwork_file(
                    mtype=mtype,
                    folder=folder,
                    art_type=at,
                    stem=stem,
                    season=season,
                    dir_cache=self._art_dir_cache,
                )
            if local_path:
                art[at] = local_path
                added = True
        return added

    def _mark_unresolved(self, item_key):
        with self._cache_lock:
            self._unresolved_item_keys.add(item_key)

    def _db_key(self):
        return self.adapter.get_display_name() if hasattr(self.adapter, "get_display_name") else "default"

    def _is_field_locked(self, media_type, media_id, field):
        if self._lock_mgr is None:
            return False
        return self._lock_mgr.is_locked(media_type, media_id, field)

    def _missing_art_types(self, media_type, media_id, desired_types):
        if not getattr(self.settings, "update_missing_artwork", True):
            return []
        if not self._existing_art_map and not getattr(self, "_has_art_table", False):
            return []
        if self._is_field_locked(media_type, media_id, "art"):
            return []
        cur_art = self._existing_art_map.get((media_type, int(media_id))) or {}
        missing = []
        replace_auto_ep = getattr(self.settings, "replace_autogenerated_episode_thumbs", False)
        for t in desired_types:
            val = (cur_art.get(t) or "").strip()
            if not val:
                missing.append(t)
            elif media_type == "episode" and t == "thumb" and replace_auto_ep and val.startswith("image://video@"):
                missing.append(t)
        return missing

    def _get_folder_nfo_map(self, base_folder):
        """Delegate to shared NFO directory cache (`lib.nfo_parser`) so VersionUpdater & MetadataUpdater share 1 SMB listing."""
        return get_shared_folder_nfo_files(base_folder)

    def _read_nfo_in_folder(self, base_folder, candidate_names):
        base = base_folder.rstrip("/\\") + "/"
        nfo_map = self._get_folder_nfo_map(base)
        for fname in candidate_names:
            actual = nfo_map.get(fname.lower()) if nfo_map is not None else fname
            if nfo_map is not None and not actual:
                continue
            full_path = base + actual
            try:
                if nfo_map is not None or file_exists(full_path):
                    return _parse_nfo_fields(read_nfo_cached(full_path))
            except Exception:
                pass
        return _parse_nfo_fields("")

    def _read_tvshow_nfo(self, show_path):
        if not show_path:
            return _parse_nfo_fields("")
        base = show_path.rstrip("/\\") + "/"
        with self._cache_lock:
            if base in self._tvshow_nfo_cache:
                return self._tvshow_nfo_cache[base]
        parsed = self._read_nfo_in_folder(base, ["tvshow.nfo"])
        with self._cache_lock:
            self._tvshow_nfo_cache[base] = parsed
        return parsed

    def _read_season_nfo(self, show_path, season_num):
        if not show_path:
            return _parse_nfo_fields("")
        candidates = (
            ["season-specials.nfo", "season00.nfo"]
            if season_num == 0
            else ["season{:02d}.nfo".format(season_num), "season{}.nfo".format(season_num)]
        )
        return self._read_nfo_in_folder(show_path, candidates)

    def _resolve_tmdb_id(self, tmdb_id, imdb_id, media_type):
        """Return `(resolved_tmdb_id, was_newly_resolved_from_imdb)`."""
        tid = (tmdb_id or "").strip()
        if tid:
            return tid, False
        iid = (imdb_id or "").strip()
        if iid and self.tmdb.is_available():
            found = self.tmdb.resolve_tmdb_id_from_imdb(iid, media_type=media_type)
            if found:
                return found, True
        return "", False

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------
    def _get_table_set(self):
        return set(self.adapter.get_tables())

    def _desired_art_types(self, media_type):
        ext = bool(getattr(self.settings, "update_extended_artwork", False))
        if media_type == "movie":
            return (
                ("poster", "fanart", "clearlogo", "clearart", "banner", "landscape", "discart")
                if ext else ("poster", "fanart", "clearlogo")
            )
        if media_type == "tvshow":
            return (
                ("poster", "fanart", "clearlogo", "clearart", "banner", "landscape", "characterart")
                if ext else ("poster", "fanart", "clearlogo")
            )
        if media_type == "season":
            return ("poster", "banner", "landscape") if ext else ("poster",)
        if media_type == "set":
            return ("poster", "fanart", "clearlogo")
        if media_type == "episode":
            return ("thumb",)
        return ()

    def _preload_art_map(self, tables, media_types=None):
        self._has_art_table = "art" in tables
        self._existing_art_map = {}
        if not self._has_art_table or not getattr(self.settings, "update_missing_artwork", True):
            return
        try:
            scoped_types = sorted({str(mt).strip().lower() for mt in (media_types or []) if mt})
            if scoped_types:
                ph = ",".join(["%s"] * len(scoped_types))
                rows = self.adapter.query(
                    "SELECT media_id, media_type, type, url FROM art WHERE media_type IN ({})".format(ph),
                    tuple(scoped_types)
                )
            else:
                rows = self.adapter.query("SELECT media_id, media_type, type, url FROM art")
            for r in rows:
                mtype = (r.get("media_type") or "").strip().lower()
                mid = _safe_int(r.get("media_id"), 0)
                atype = (r.get("type") or "").strip().lower()
                if mtype and mid and atype:
                    self._existing_art_map.setdefault((mtype, mid), {})[atype] = r.get("url") or ""
        except Exception as e:
            log("Could not preload art table: {}".format(e), "debug")

    def _fetch_seasons_needing_metadata(self, tables, filter_id_season=None, filter_id_show=None):
        only_missing = getattr(self.settings, "only_missing_season_plots", True) and (filter_id_season is None)
        include_specials = getattr(self.settings, "include_specials", False) or (filter_id_season is not None)
        min_season = 0 if include_specials else 1
        art_cond = ""
        art_join = ""
        if "art" in tables and getattr(self.settings, "update_missing_artwork", True):
            desired_sea_art = self._desired_art_types("season")
            art_in = ",".join("'{}'".format(a) for a in desired_sea_art)
            art_join = (
                "LEFT JOIN (SELECT media_id, COUNT(DISTINCT type) AS art_cnt FROM art "
                "WHERE media_type = 'season' AND type IN ({}) AND url != '' GROUP BY media_id) sa "
                "ON s.idSeason = sa.media_id"
            ).format(art_in)
            art_cond = " OR COALESCE(sa.art_cnt, 0) < {}".format(len(desired_sea_art))

        where_parts = ["s.season >= %s"]
        params = [min_season]
        if filter_id_season is not None:
            where_parts.append("s.idSeason = %s")
            params.append(int(filter_id_season))
        elif filter_id_show is not None:
            where_parts.append("s.idShow = %s")
            params.append(int(filter_id_show))
        if only_missing:
            where_parts.append("(s.plot IS NULL OR TRIM(s.plot) = '' OR s.name IS NULL OR TRIM(s.name) = ''{})".format(art_cond))

        sql = """
        SELECT
            s.idSeason, s.idShow, s.season, s.name AS cur_name, s.plot AS cur_plot,
            t.c00 AS show_title, u.value AS tmdb_id, ui.value AS imdb_id, utv.value AS tvdb_id, MIN(p.strPath) AS show_path
        FROM seasons s
        JOIN tvshow t ON s.idShow = t.idShow
        LEFT JOIN uniqueid u ON u.media_id = t.idShow AND u.media_type = 'tvshow' AND u.type = 'tmdb'
        LEFT JOIN uniqueid ui ON ui.media_id = t.idShow AND ui.media_type = 'tvshow' AND ui.type = 'imdb'
        LEFT JOIN uniqueid utv ON utv.media_id = t.idShow AND utv.media_type = 'tvshow' AND utv.type = 'tvdb'
        LEFT JOIN tvshowlinkpath tlp ON tlp.idShow = t.idShow
        LEFT JOIN path p ON tlp.idPath = p.idPath
        {art_join}
        WHERE {where_sql}
        GROUP BY s.idSeason, s.idShow, s.season, s.name, s.plot, t.c00, u.value, ui.value, utv.value
        ORDER BY t.c00 ASC, s.season ASC
        """.format(art_join=art_join, where_sql=" AND ".join(where_parts))
        try:
            return self.adapter.query(sql, tuple(params))
        except Exception:
            sql_simple = """
            SELECT
                s.idSeason, s.idShow, s.season, s.name AS cur_name, s.plot AS cur_plot,
                t.c00 AS show_title, u.value AS tmdb_id, ui.value AS imdb_id, '' AS tvdb_id, '' AS show_path
            FROM seasons s
            JOIN tvshow t ON s.idShow = t.idShow
            LEFT JOIN uniqueid u ON u.media_id = t.idShow AND u.media_type = 'tvshow' AND u.type = 'tmdb'
            LEFT JOIN uniqueid ui ON ui.media_id = t.idShow AND ui.media_type = 'tvshow' AND ui.type = 'imdb'
            WHERE s.season >= %s
            ORDER BY t.c00 ASC, s.season ASC
            """
            return self.adapter.query(sql_simple, (min_season,))

    def _get_table_columns(self, table_name):
        try:
            if hasattr(self.adapter, "db_path"):
                rows = self.adapter.query("PRAGMA table_info({})".format(table_name))
                return {r["name"] for r in rows if r.get("name")}
            rows = self.adapter.query("SHOW COLUMNS FROM `{}`".format(table_name))
            return {r.get("Field") or r.get("field") for r in rows if (r.get("Field") or r.get("field"))}
        except Exception:
            return set()

    def _fetch_movies_missing_metadata(self, tables, filter_id_movie=None):
        movie_cols = self._get_table_columns("movie")
        has_crew_cols = ("c06" in movie_cols and "c15" in movie_cols) and getattr(self.settings, "update_missing_crew", True)
        has_orig_col = ("c16" in movie_cols) and getattr(self.settings, "update_missing_tv_status_and_dates", True)
        has_prem_col = ("premiered" in movie_cols) and getattr(self.settings, "update_missing_tv_status_and_dates", True)
        has_trailer_col = ("c19" in movie_cols) and getattr(self.settings, "update_missing_trailers", True)
        has_country_col = ("c21" in movie_cols) and getattr(self.settings, "update_missing_countries", True)
        has_set_col = ("idSet" in movie_cols) and ("sets" in tables) and getattr(self.settings, "auto_create_movie_sets", True)
        has_sd = "streamdetails" in tables
        has_al = "actor_link" in tables
        has_tl = ("tag" in tables and "tag_link" in tables) and getattr(self.settings, "update_missing_tags", False)
        has_art = "art" in tables and getattr(self.settings, "update_missing_artwork", True)
        replace_foreign = getattr(self.settings, "replace_foreign_certifications", False)
        desired_movie_art = self._desired_art_types("movie")

        sd_join = "LEFT JOIN (SELECT DISTINCT idFile FROM streamdetails) sd ON m.idFile = sd.idFile" if has_sd else ""
        al_join = "LEFT JOIN (SELECT DISTINCT media_id FROM actor_link WHERE media_type = 'movie') al ON m.idMovie = al.media_id" if has_al else ""
        tl_join = "LEFT JOIN (SELECT DISTINCT media_id FROM tag_link WHERE media_type = 'movie') tl ON m.idMovie = tl.media_id" if has_tl else ""
        art_in = ",".join("'{}'".format(a) for a in desired_movie_art)
        art_join = (
            "LEFT JOIN (SELECT media_id, COUNT(DISTINCT type) AS art_cnt FROM art "
            "WHERE media_type = 'movie' AND type IN ({}) AND url != '' GROUP BY media_id) ma "
            "ON m.idMovie = ma.media_id"
        ).format(art_in) if has_art else ""

        extra_conds = []
        if has_sd and getattr(self.settings, "update_missing_streamdetails", True):
            extra_conds.append("sd.idFile IS NULL")
        if has_al:
            extra_conds.append("al.media_id IS NULL")
        if has_tl:
            extra_conds.append("tl.media_id IS NULL")
        if has_crew_cols:
            extra_conds.append("m.c06 IS NULL OR TRIM(m.c06) = '' OR m.c15 IS NULL OR TRIM(m.c15) = ''")
        if has_orig_col:
            extra_conds.append("m.c16 IS NULL OR TRIM(m.c16) = ''")
        if has_prem_col:
            extra_conds.append("m.premiered IS NULL OR TRIM(m.premiered) = ''")
        if has_trailer_col:
            extra_conds.append("m.c19 IS NULL OR TRIM(m.c19) = ''")
        if has_country_col:
            extra_conds.append("m.c21 IS NULL OR TRIM(m.c21) = ''")
        if has_set_col:
            extra_conds.append("m.idSet IS NULL OR m.idSet = 0")
        if has_art:
            extra_conds.append("COALESCE(ma.art_cnt, 0) < {}".format(len(desired_movie_art)))
        if replace_foreign:
            extra_conds.append("m.c12 IS NOT NULL")
        extra_sql = (" OR " + " OR ".join("({})".format(c) for c in extra_conds)) if extra_conds else ""

        opt_sels = []
        if "c06" in movie_cols and "c15" in movie_cols:
            opt_sels.append("m.c06 AS cur_writers, m.c15 AS cur_directors")
        if "c16" in movie_cols:
            opt_sels.append("m.c16 AS cur_original_title")
        if "premiered" in movie_cols:
            opt_sels.append("m.premiered AS cur_premiered")
        if "c19" in movie_cols:
            opt_sels.append("m.c19 AS cur_trailer")
        if "c21" in movie_cols:
            opt_sels.append("m.c21 AS cur_countries")
        if "idSet" in movie_cols:
            opt_sels.append("m.idSet AS cur_id_set")
        opt_sel_sql = (", " + ", ".join(opt_sels)) if opt_sels else ""

        if filter_id_movie is not None:
            where_clause = "m.idMovie = %s"
            params = (int(filter_id_movie),)
        else:
            where_clause = """(
                m.c01 IS NULL OR TRIM(m.c01) = ''
                OR m.c03 IS NULL OR TRIM(m.c03) = ''
                OR m.c11 IS NULL OR TRIM(m.c11) = '' OR m.c11 = '0'
                OR m.c12 IS NULL OR TRIM(m.c12) = ''
                OR m.c14 IS NULL OR TRIM(m.c14) = ''
                OR m.c18 IS NULL OR TRIM(m.c18) = ''
                {extra_sql}
            )""".format(extra_sql=extra_sql)
            params = None

        sql = """
        SELECT
            m.idMovie, m.idFile, m.c00 AS title,
            m.c01 AS cur_plot, m.c03 AS cur_tagline, m.c11 AS cur_runtime,
            m.c12 AS cur_mpaa, m.c14 AS cur_genres, m.c18 AS cur_studios
            {opt_sel_sql},
            f.strFilename, p.strPath, u.value AS tmdb_id, ui.value AS imdb_id,
            {sd_sel} AS has_sd, {al_sel} AS has_al, {tl_sel} AS has_tl
        FROM movie m
        JOIN files f ON m.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN uniqueid u ON u.media_id = m.idMovie AND u.media_type = 'movie' AND u.type = 'tmdb'
        LEFT JOIN uniqueid ui ON ui.media_id = m.idMovie AND ui.media_type = 'movie' AND ui.type = 'imdb'
        {sd_join}
        {al_join}
        {tl_join}
        {art_join}
        WHERE {where_clause}
        ORDER BY m.c00 ASC
        """.format(
            opt_sel_sql=opt_sel_sql,
            sd_sel="CASE WHEN sd.idFile IS NOT NULL THEN 1 ELSE 0 END" if has_sd else "1",
            al_sel="CASE WHEN al.media_id IS NOT NULL THEN 1 ELSE 0 END" if has_al else "1",
            tl_sel="CASE WHEN tl.media_id IS NOT NULL THEN 1 ELSE 0 END" if has_tl else "1",
            sd_join=sd_join,
            al_join=al_join,
            tl_join=tl_join,
            art_join=art_join,
            where_clause=where_clause,
        )
        rows = self.adapter.query(sql, params) if params else self.adapter.query(sql)
        for r in rows:
            r["_has_crew_cols"] = ("c06" in movie_cols and "c15" in movie_cols)
            r["_has_orig_col"] = ("c16" in movie_cols)
            r["_has_prem_col"] = ("premiered" in movie_cols)
            r["_has_trailer_col"] = ("c19" in movie_cols)
            r["_has_country_col"] = ("c21" in movie_cols)
            r["_has_set_col"] = has_set_col
            r["_has_tl"] = has_tl
        return rows

    def _fetch_sets_missing_metadata(self, tables, filter_id_set=None):
        if "sets" not in tables or "movie" not in tables:
            return []
        movie_cols = self._get_table_columns("movie")
        if "idSet" not in movie_cols:
            return []
        set_cols = self._get_table_columns("sets")
        if "strOverview" not in set_cols:
            return []

        has_art = "art" in tables and getattr(self.settings, "update_missing_artwork", True)
        art_join = (
            "LEFT JOIN (SELECT media_id, COUNT(DISTINCT type) AS art_cnt FROM art "
            "WHERE media_type = 'set' AND type IN ('poster','fanart','clearlogo') AND url != '' GROUP BY media_id) sa "
            "ON s.idSet = sa.media_id"
        ) if has_art else ""
        art_cond = " OR COALESCE(sa.art_cnt, 0) < 3" if has_art else ""

        if filter_id_set is not None:
            where_clause = "s.idSet = %s"
            params = (int(filter_id_set),)
        else:
            where_clause = """(
                s.strOverview IS NULL OR TRIM(s.strOverview) = ''
                OR s.strSet IS NULL OR TRIM(s.strSet) = ''
                {art_cond}
            )""".format(art_cond=art_cond)
            params = None

        sql = """
        SELECT
            s.idSet, s.strSet AS cur_name, s.strOverview AS cur_overview,
            MIN(m.idMovie) AS sample_movie_id
        FROM sets s
        JOIN movie m ON m.idSet = s.idSet
        {art_join}
        WHERE {where_clause}
        GROUP BY s.idSet, s.strSet, s.strOverview
        ORDER BY s.strSet ASC
        """.format(art_join=art_join, where_clause=where_clause)
        sets_rows = self.adapter.query(sql, params) if params else self.adapter.query(sql)
        if not sets_rows:
            return []

        set_ids = [r["idSet"] for r in sets_rows]
        placeholders = ",".join(["%s"] * len(set_ids))
        mem_sql = """
        SELECT
            m.idSet, m.idMovie, f.strFilename, p.strPath,
            u.value AS tmdb_id, ui.value AS imdb_id
        FROM movie m
        JOIN files f ON m.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN uniqueid u ON u.media_id = m.idMovie AND u.media_type = 'movie' AND u.type = 'tmdb'
        LEFT JOIN uniqueid ui ON ui.media_id = m.idMovie AND ui.media_type = 'movie' AND ui.type = 'imdb'
        WHERE m.idSet IN ({})
        ORDER BY m.idMovie ASC
        """.format(placeholders)
        members_by_set = {}
        for mr in self.adapter.query(mem_sql, tuple(set_ids)):
            members_by_set.setdefault(mr["idSet"], []).append(mr)
        for sr in sets_rows:
            sr["members"] = members_by_set.get(sr["idSet"], [])
        return sets_rows

    def _fetch_tvshows_missing_metadata(self, tables, filter_id_show=None):
        tv_cols = self._get_table_columns("tvshow")
        has_prem_col = ("c05" in tv_cols) and getattr(self.settings, "update_missing_tv_status_and_dates", True)
        has_status_col = ("c15" in tv_cols) and getattr(self.settings, "update_missing_tv_status_and_dates", True)
        has_al = "actor_link" in tables
        has_tl = ("tag" in tables and "tag_link" in tables) and getattr(self.settings, "update_missing_tags", False)
        has_art = "art" in tables and getattr(self.settings, "update_missing_artwork", True)
        replace_foreign = getattr(self.settings, "replace_foreign_certifications", False)
        desired_tv_art = self._desired_art_types("tvshow")

        al_join = "LEFT JOIN (SELECT DISTINCT media_id FROM actor_link WHERE media_type = 'tvshow') al ON t.idShow = al.media_id" if has_al else ""
        tl_join = "LEFT JOIN (SELECT DISTINCT media_id FROM tag_link WHERE media_type = 'tvshow') tl ON t.idShow = tl.media_id" if has_tl else ""
        art_in = ",".join("'{}'".format(a) for a in desired_tv_art)
        art_join = (
            "LEFT JOIN (SELECT media_id, COUNT(DISTINCT type) AS art_cnt FROM art "
            "WHERE media_type = 'tvshow' AND type IN ({}) AND url != '' GROUP BY media_id) ta "
            "ON t.idShow = ta.media_id"
        ).format(art_in) if has_art else ""

        extra_conds = []
        if has_al:
            extra_conds.append("al.media_id IS NULL")
        if has_tl:
            extra_conds.append("tl.media_id IS NULL")
        if has_prem_col:
            extra_conds.append("t.c05 IS NULL OR TRIM(t.c05) = ''")
        if has_status_col:
            extra_conds.append("t.c15 IS NULL OR TRIM(t.c15) = ''")
        if has_art:
            extra_conds.append("COALESCE(ta.art_cnt, 0) < {}".format(len(desired_tv_art)))
        if replace_foreign:
            extra_conds.append("t.c13 IS NOT NULL")
        extra_sql = (" OR " + " OR ".join("({})".format(c) for c in extra_conds)) if extra_conds else ""

        opt_sels = []
        opt_grps = []
        if "c05" in tv_cols:
            opt_sels.append("t.c05 AS cur_premiered")
            opt_grps.append("t.c05")
        if "c15" in tv_cols:
            opt_sels.append("t.c15 AS cur_status")
            opt_grps.append("t.c15")
        opt_sel_sql = (", " + ", ".join(opt_sels)) if opt_sels else ""
        opt_grp_sql = (", " + ", ".join(opt_grps)) if opt_grps else ""

        if filter_id_show is not None:
            where_clause = "t.idShow = %s"
            params = (int(filter_id_show),)
        else:
            where_clause = """(
                t.c01 IS NULL OR TRIM(t.c01) = ''
                OR t.c08 IS NULL OR TRIM(t.c08) = ''
                OR t.c13 IS NULL OR TRIM(t.c13) = ''
                OR t.c14 IS NULL OR TRIM(t.c14) = ''
                {extra_sql}
            )""".format(extra_sql=extra_sql)
            params = None

        sql = """
        SELECT
            t.idShow, t.c00 AS title,
            t.c01 AS cur_plot, t.c08 AS cur_genres, t.c13 AS cur_mpaa, t.c14 AS cur_studios
            {opt_sel_sql},
            u.value AS tmdb_id, ui.value AS imdb_id, utv.value AS tvdb_id, MIN(p.strPath) AS show_path,
            {al_sel} AS has_al, {tl_sel} AS has_tl
        FROM tvshow t
        LEFT JOIN uniqueid u ON u.media_id = t.idShow AND u.media_type = 'tvshow' AND u.type = 'tmdb'
        LEFT JOIN uniqueid ui ON ui.media_id = t.idShow AND ui.media_type = 'tvshow' AND ui.type = 'imdb'
        LEFT JOIN uniqueid utv ON utv.media_id = t.idShow AND utv.media_type = 'tvshow' AND utv.type = 'tvdb'
        LEFT JOIN tvshowlinkpath tlp ON tlp.idShow = t.idShow
        LEFT JOIN path p ON tlp.idPath = p.idPath
        {al_join}
        {tl_join}
        {art_join}
        WHERE {where_clause}
        GROUP BY t.idShow, t.c00, t.c01, t.c08, t.c13, t.c14{opt_grp_sql}, u.value, ui.value, utv.value {al_grp} {tl_grp}
        ORDER BY t.c00 ASC
        """.format(
            opt_sel_sql=opt_sel_sql,
            opt_grp_sql=opt_grp_sql,
            al_sel="CASE WHEN al.media_id IS NOT NULL THEN 1 ELSE 0 END" if has_al else "1",
            tl_sel="CASE WHEN tl.media_id IS NOT NULL THEN 1 ELSE 0 END" if has_tl else "1",
            al_join=al_join,
            tl_join=tl_join,
            art_join=art_join,
            where_clause=where_clause,
            al_grp=", al.media_id" if has_al else "",
            tl_grp=", tl.media_id" if has_tl else "",
        )
        rows = self.adapter.query(sql, params) if params else self.adapter.query(sql)
        for r in rows:
            r["_has_prem_col"] = ("c05" in tv_cols)
            r["_has_status_col"] = ("c15" in tv_cols)
            r["_has_tl"] = has_tl
        return rows

    def _fetch_episodes_missing_metadata(self, tables, filter_id_episode=None, filter_id_show=None):
        ep_cols = self._get_table_columns("episode")
        has_crew_cols = ("c04" in ep_cols and "c10" in ep_cols) and getattr(self.settings, "update_missing_crew", True)
        has_sd = "streamdetails" in tables
        has_al = ("actor_link" in tables) and getattr(self.settings, "update_episode_guest_cast", True)
        has_art = "art" in tables and getattr(self.settings, "update_missing_artwork", True)
        replace_auto_ep = getattr(self.settings, "replace_autogenerated_episode_thumbs", False)
        fix_titles = getattr(self.settings, "update_placeholder_episode_titles", True)

        sd_join = "LEFT JOIN (SELECT DISTINCT idFile FROM streamdetails) sd ON e.idFile = sd.idFile" if has_sd else ""
        al_join = "LEFT JOIN (SELECT DISTINCT media_id FROM actor_link WHERE media_type = 'episode') al ON e.idEpisode = al.media_id" if has_al else ""
        art_join = (
            "LEFT JOIN (SELECT media_id, MAX(url) AS thumb_url FROM art "
            "WHERE media_type = 'episode' AND type = 'thumb' GROUP BY media_id) ea "
            "ON e.idEpisode = ea.media_id"
        ) if has_art else ""

        extra_conds = []
        if has_sd and getattr(self.settings, "update_missing_streamdetails", True):
            extra_conds.append("sd.idFile IS NULL")
        if has_al:
            extra_conds.append("al.media_id IS NULL")
        if fix_titles:
            extra_conds.append(
                "e.c00 IS NULL OR TRIM(e.c00) = '' OR UPPER(TRIM(e.c00)) IN ('TBA','TBD','UNTITLED') "
                "OR e.c00 LIKE 'Episode %' OR e.c00 LIKE 'Ep %' OR e.c00 LIKE 'Ep.%' "
                "OR e.c00 LIKE 'Folge %' OR e.c00 LIKE 'Afsnit %' OR e.c00 LIKE 'Aflevering %'"
            )
        if has_crew_cols:
            extra_conds.append("e.c04 IS NULL OR TRIM(e.c04) = '' OR e.c10 IS NULL OR TRIM(e.c10) = ''")
        if has_art:
            if replace_auto_ep:
                extra_conds.append("ea.thumb_url IS NULL OR ea.thumb_url = '' OR ea.thumb_url LIKE 'image://video@%'")
            else:
                extra_conds.append("ea.thumb_url IS NULL OR ea.thumb_url = ''")

        extra_sql = (" OR " + " OR ".join("({})".format(c) for c in extra_conds)) if extra_conds else ""
        crew_sel = ", e.c04 AS cur_writers, e.c10 AS cur_directors" if ("c04" in ep_cols and "c10" in ep_cols) else ""

        if filter_id_episode is not None:
            where_clause = "e.idEpisode = %s"
            params = (int(filter_id_episode),)
        elif filter_id_show is not None:
            where_clause = "e.idShow = %s"
            params = (int(filter_id_show),)
        else:
            where_clause = """(
                e.c01 IS NULL OR TRIM(e.c01) = ''
                OR e.c09 IS NULL OR TRIM(e.c09) = '' OR e.c09 = '0'
                {extra_sql}
            )""".format(extra_sql=extra_sql)
            params = None

        sql = """
        SELECT
            e.idEpisode, e.idFile, e.idShow, e.c00 AS ep_title, e.c01 AS cur_plot, e.c09 AS cur_runtime,
            e.c12 AS season_num, e.c13 AS episode_num {crew_sel},
            t.c00 AS show_title, f.strFilename, p.strPath, u.value AS show_tmdb_id, ui.value AS show_imdb_id,
            {sd_sel} AS has_sd, {al_sel} AS has_al
        FROM episode e
        JOIN tvshow t ON e.idShow = t.idShow
        JOIN files f ON e.idFile = f.idFile
        JOIN path p ON f.idPath = p.idPath
        LEFT JOIN uniqueid u ON u.media_id = t.idShow AND u.media_type = 'tvshow' AND u.type = 'tmdb'
        LEFT JOIN uniqueid ui ON ui.media_id = t.idShow AND ui.media_type = 'tvshow' AND ui.type = 'imdb'
        {sd_join}
        {al_join}
        {art_join}
        WHERE {where_clause}
        ORDER BY t.c00 ASC, e.idEpisode ASC
        """.format(
            crew_sel=crew_sel,
            sd_sel="CASE WHEN sd.idFile IS NOT NULL THEN 1 ELSE 0 END" if has_sd else "1",
            al_sel="CASE WHEN al.media_id IS NOT NULL THEN 1 ELSE 0 END" if has_al else "1",
            sd_join=sd_join,
            al_join=al_join,
            art_join=art_join,
            where_clause=where_clause,
        )
        rows = self.adapter.query(sql, params) if params else self.adapter.query(sql)
        for r in rows:
            r["_has_crew_cols"] = ("c04" in ep_cols and "c10" in ep_cols)
        return rows

    # ------------------------------------------------------------------
    # Inspectors
    # ------------------------------------------------------------------
    def _inspect_season(self, row):
        id_season = row["idSeason"]
        if self._is_field_locked("season", id_season, "*"):
            return None

        season_num = int(row["season"])
        cur_plot = (row.get("cur_plot") or "").strip()
        cur_name = (row.get("cur_name") or "").strip()
        show_path = row.get("show_path") or ""
        tmdb_id = (row.get("tmdb_id") or "").strip()
        update_names = getattr(self.settings, "update_season_names", True)
        only_missing = getattr(self.settings, "only_missing_season_plots", True)

        need_plot = ((not cur_plot) or (not only_missing)) and not self._is_field_locked("season", id_season, "plot")
        is_generic_name = (not cur_name) or cur_name.lower() == "season {}".format(season_num)
        need_name = update_names and (is_generic_name or not only_missing) and not self._is_field_locked("season", id_season, "name")
        missing_art = self._missing_art_types("season", id_season, self._desired_art_types("season"))

        if not (need_plot or need_name or missing_art):
            return None

        new_plot, new_name, art, uniqueids, sources = "", "", {}, [], []
        if getattr(self.settings, "season_scan_nfo", True) and show_path:
            s_nfo = self._read_season_nfo(show_path, season_num)
            tv_nfo = self._read_tvshow_nfo(show_path)
            if need_plot:
                new_plot = s_nfo.get("plot") or tv_nfo["season_plots"].get(season_num, {}).get("plot", "")
            if need_name:
                new_name = (
                    s_nfo.get("title")
                    or tv_nfo["named_seasons"].get(season_num, "")
                    or tv_nfo["season_plots"].get(season_num, {}).get("name", "")
                )
            for at in missing_art:
                if s_nfo["art"].get(at):
                    art[at] = s_nfo["art"][at]
            if new_plot or new_name or art:
                sources.append("NFO")
        if show_path and self._fill_local_artwork("season", show_path, missing_art, art, season=season_num):
            if "Local File" not in sources:
                sources.append("Local File")

        if getattr(self.settings, "season_scan_tmdb", True):
            still_plot = need_plot and not new_plot
            still_name = need_name and not new_name
            still_art = [at for at in missing_art if at not in art]
            if (still_plot or still_name or ("poster" in still_art)) and self.tmdb.is_available():
                resolved_tmdb, newly_resolved = self._resolve_tmdb_id(tmdb_id, row.get("imdb_id"), "tvshow")
                if newly_resolved and row.get("idShow"):
                    uniqueids.append((int(row["idShow"]), "tvshow", "tmdb", resolved_tmdb))
                if resolved_tmdb:
                    td = self.tmdb.get_season_details(resolved_tmdb, season_num)
                    if td:
                        added_tmdb = False
                        if still_plot and td.get("plot"):
                            new_plot = td["plot"]
                            added_tmdb = True
                        if still_name and td.get("name"):
                            new_name = td["name"]
                            added_tmdb = True
                        for at in still_art:
                            if (td.get("art") or {}).get(at):
                                art[at] = td["art"][at]
                                added_tmdb = True
                        if added_tmdb or newly_resolved:
                            sources.append("TMDbHelper")

        still_art = [at for at in missing_art if at not in art]
        tvdb_id = (row.get("tvdb_id") or "").strip()
        if still_art and tvdb_id and self.fanart.is_available():
            fa_s = self.fanart.get_season_art(tvdb_id, season_num)
            added_fa = False
            for at in still_art:
                if fa_s.get(at):
                    art[at] = fa_s[at]
                    added_fa = True
            if added_fa:
                sources.append("Fanart.tv")

        fields, old_fields = {}, {}
        if need_plot and new_plot and new_plot != cur_plot:
            fields["plot"] = new_plot
            old_fields["plot"] = cur_plot
        if need_name and new_name and new_name != cur_name:
            fields["name"] = new_name
            old_fields["name"] = cur_name

        if (
            (need_plot and "plot" not in fields)
            or (need_name and "name" not in fields)
            or ("poster" in missing_art and "poster" not in art)
        ):
            self._mark_unresolved("season:{}".format(id_season))

        if not (fields or art or uniqueids):
            return None

        return MetadataChange(
            target_table="seasons",
            id_col="idSeason",
            id_val=id_season,
            media_label=u"{} - Season {}".format(row.get("show_title") or "Show", season_num),
            fields=fields,
            old_fields=old_fields,
            art=art,
            uniqueids=uniqueids,
            media_type="season",
            source="+".join(dict.fromkeys(sources)) or "NFO"
        )

    def _inspect_movie_metadata(self, row):
        id_movie = row["idMovie"]
        if self._is_field_locked("movie", id_movie, "*"):
            return None

        cur_plot = (row.get("cur_plot") or "").strip()
        cur_tagline = (row.get("cur_tagline") or "").strip()
        cur_orig_title = (row.get("cur_original_title") or "").strip()
        cur_premiered = (row.get("cur_premiered") or "").strip()
        cur_rt = (row.get("cur_runtime") or "").strip()
        cur_mpaa = (row.get("cur_mpaa") or "").strip()
        cur_genres = (row.get("cur_genres") or "").strip()
        cur_studios = (row.get("cur_studios") or "").strip()
        cur_directors = (row.get("cur_directors") or "").strip()
        cur_writers = (row.get("cur_writers") or "").strip()
        cur_trailer = (row.get("cur_trailer") or "").strip()
        cur_countries = (row.get("cur_countries") or "").strip()
        cur_id_set = _safe_int(row.get("cur_id_set"), 0)
        cur_imdb_id = (row.get("imdb_id") or "").strip()

        cert_country = getattr(self.settings, "certification_country", "US") or "US"
        replace_foreign = getattr(self.settings, "replace_foreign_certifications", False)
        fill_dates = getattr(self.settings, "update_missing_tv_status_and_dates", True)
        has_crew_cols = bool(row.get("_has_crew_cols")) and getattr(self.settings, "update_missing_crew", True)
        has_orig_col = bool(row.get("_has_orig_col")) and fill_dates
        has_prem_col = bool(row.get("_has_prem_col")) and fill_dates
        has_trailer_col = bool(row.get("_has_trailer_col")) and getattr(self.settings, "update_missing_trailers", True)
        has_country_col = bool(row.get("_has_country_col")) and getattr(self.settings, "update_missing_countries", True)
        has_set_col = bool(row.get("_has_set_col")) and getattr(self.settings, "auto_create_movie_sets", True)

        need_plot = (not cur_plot) and not self._is_field_locked("movie", id_movie, "plot")
        need_tagline = (not cur_tagline) and not self._is_field_locked("movie", id_movie, "tagline")
        need_orig = has_orig_col and (not cur_orig_title) and not self._is_field_locked("movie", id_movie, "originaltitle")
        need_premiered = has_prem_col and (not cur_premiered) and not self._is_field_locked("movie", id_movie, "premiered")
        need_runtime = (not cur_rt or cur_rt == "0") and not self._is_field_locked("movie", id_movie, "runtime")
        need_mpaa = (
            (not cur_mpaa) or (replace_foreign and is_foreign_certification(cur_mpaa, cert_country))
        ) and not self._is_field_locked("movie", id_movie, "mpaa")
        need_genres = (not cur_genres) and not self._is_field_locked("movie", id_movie, "genres")
        need_studios = (not cur_studios) and not self._is_field_locked("movie", id_movie, "studios")
        need_directors = has_crew_cols and (not cur_directors) and not self._is_field_locked("movie", id_movie, "directors")
        need_writers = has_crew_cols and (not cur_writers) and not self._is_field_locked("movie", id_movie, "writers")
        need_trailer = has_trailer_col and (not cur_trailer) and not self._is_field_locked("movie", id_movie, "trailer")
        need_countries = has_country_col and (not cur_countries) and not self._is_field_locked("movie", id_movie, "countries")
        need_set = has_set_col and (cur_id_set <= 0) and not self._is_field_locked("movie", id_movie, "set")
        need_cast = (not bool(row.get("has_al", 1))) and not self._is_field_locked("movie", id_movie, "cast")
        need_tags = (
            bool(row.get("_has_tl"))
            and (not bool(row.get("has_tl", 1)))
            and getattr(self.settings, "update_missing_tags", False)
            and not self._is_field_locked("movie", id_movie, "tags")
        )
        need_sd = (
            (not bool(row.get("has_sd", 1)))
            and getattr(self.settings, "update_missing_streamdetails", True)
            and not self._is_field_locked("movie", id_movie, "streamdetails")
        )
        missing_art = self._missing_art_types("movie", id_movie, self._desired_art_types("movie"))

        if not any((
            need_plot, need_tagline, need_orig, need_premiered, need_runtime, need_mpaa, need_genres, need_studios,
            need_directors, need_writers, need_trailer, need_countries, need_set,
            need_cast, need_tags, need_sd, missing_art
        )):
            return None

        path = (row.get("strPath") or "").rstrip("/\\") + "/"
        fname = row.get("strFilename") or ""
        tmdb_id = (row.get("tmdb_id") or "").strip()

        nfo_data = _parse_nfo_fields("")
        sources = []
        if getattr(self.settings, "season_scan_nfo", True) and path:
            base_name = os.path.splitext(fname)[0]
            nfo_data = self._read_nfo_in_folder(path, [base_name + ".nfo", "movie.nfo"])

        fields, old_fields, art = {}, {}, {}
        genres, studios, countries, tags, cast, directors, writers, streams, uniqueids = [], [], [], [], [], [], [], [], []
        set_candidate = None
        nfo_foreign_mpaa = ""
        effective_imdb_id = cur_imdb_id

        if need_plot and nfo_data["plot"]:
            fields["c01"] = nfo_data["plot"]
            old_fields["c01"] = cur_plot
        if need_tagline and nfo_data["tagline"]:
            fields["c03"] = nfo_data["tagline"]
            old_fields["c03"] = cur_tagline
        if need_orig and nfo_data["original_title"]:
            fields["c16"] = nfo_data["original_title"]
            old_fields["c16"] = cur_orig_title
        if need_premiered and nfo_data["premiered"]:
            fields["premiered"] = nfo_data["premiered"]
            old_fields["premiered"] = cur_premiered
        if need_runtime and nfo_data["runtime_sec"]:
            fields["c11"] = nfo_data["runtime_sec"]
            old_fields["c11"] = cur_rt
        if need_mpaa and nfo_data["mpaa"]:
            if replace_foreign and is_foreign_certification(nfo_data["mpaa"], cert_country):
                nfo_foreign_mpaa = nfo_data["mpaa"]
            elif nfo_data["mpaa"] != cur_mpaa:
                fields["c12"] = nfo_data["mpaa"]
                old_fields["c12"] = cur_mpaa
        if need_genres and nfo_data["genres"]:
            genres = nfo_data["genres"]
            fields["c14"] = " / ".join(genres)
            old_fields["c14"] = cur_genres
        if need_studios and nfo_data["studios"]:
            studios = nfo_data["studios"]
            fields["c18"] = " / ".join(studios)
            old_fields["c18"] = cur_studios
        if need_countries and nfo_data["countries"]:
            countries = nfo_data["countries"]
            fields["c21"] = " / ".join(countries)
            old_fields["c21"] = cur_countries
        if need_tags and nfo_data["tags"]:
            tags = nfo_data["tags"]
        if need_trailer and nfo_data["trailer"]:
            fields["c19"] = nfo_data["trailer"]
            old_fields["c19"] = cur_trailer
        if need_directors and nfo_data["directors"]:
            directors = nfo_data["directors"]
            fields["c15"] = " / ".join(d["name"] for d in directors)
            old_fields["c15"] = cur_directors
        if need_writers and nfo_data["writers"]:
            writers = nfo_data["writers"]
            fields["c06"] = " / ".join(w["name"] for w in writers)
            old_fields["c06"] = cur_writers
        if need_set and nfo_data["set_name"]:
            set_candidate = {
                "name": nfo_data["set_name"],
                "overview": nfo_data.get("set_overview", ""),
                "collection_id": "",
                "source": "NFO",
            }
        if need_cast and nfo_data["cast"]:
            cast = nfo_data["cast"]
        for at in missing_art:
            if nfo_data["art"].get(at):
                art[at] = nfo_data["art"][at]
        if need_sd and nfo_data["streams"]:
            streams = nfo_data["streams"]

        if fields or cast or directors or writers or countries or tags or art or streams or set_candidate:
            sources.append("NFO")
        movie_stem = os.path.splitext((row.get("strFilename") or "").strip())[0]
        if self._fill_local_artwork("movie", row.get("strPath") or "", missing_art, art, stem=movie_stem):
            sources.append("Local File")

        resolved_tmdb = ""
        core_missing_art = [at for at in missing_art if at in ("poster", "fanart", "clearlogo")]
        still_needs_tmdb = (
            (need_plot and "c01" not in fields)
            or (need_tagline and "c03" not in fields)
            or (need_orig and "c16" not in fields)
            or (need_premiered and "premiered" not in fields)
            or (need_runtime and "c11" not in fields)
            or (need_mpaa and "c12" not in fields)
            or (need_genres and not genres)
            or (need_studios and not studios)
            or (need_countries and not countries)
            or (need_tags and not tags)
            or (need_trailer and "c19" not in fields)
            or (need_directors and not directors)
            or (need_writers and not writers)
            or (need_set and not set_candidate)
            or (need_cast and not cast)
            or any(at not in art for at in core_missing_art)
        )
        if still_needs_tmdb and getattr(self.settings, "season_scan_tmdb", True) and self.tmdb.is_available():
            resolved_tmdb, newly_resolved = self._resolve_tmdb_id(tmdb_id, effective_imdb_id, "movie")
            if newly_resolved:
                uniqueids.append((id_movie, "movie", "tmdb", resolved_tmdb))
            td = self.tmdb.get_movie_details(resolved_tmdb) if resolved_tmdb else None
            if td:
                added_tmdb = False
                if td.get("imdb_id") and not effective_imdb_id:
                    effective_imdb_id = td["imdb_id"]
                    uniqueids.append((id_movie, "movie", "imdb", effective_imdb_id))
                    added_tmdb = True
                if need_plot and "c01" not in fields and td.get("plot"):
                    fields["c01"] = td["plot"]
                    old_fields["c01"] = cur_plot
                    added_tmdb = True
                if need_tagline and "c03" not in fields and td.get("tagline"):
                    fields["c03"] = td["tagline"]
                    old_fields["c03"] = cur_tagline
                    added_tmdb = True
                if need_orig and "c16" not in fields and td.get("original_title"):
                    fields["c16"] = td["original_title"]
                    old_fields["c16"] = cur_orig_title
                    added_tmdb = True
                if need_premiered and "premiered" not in fields and td.get("premiered"):
                    fields["premiered"] = td["premiered"]
                    old_fields["premiered"] = cur_premiered
                    added_tmdb = True
                if need_runtime and "c11" not in fields and td.get("runtime_sec"):
                    fields["c11"] = td["runtime_sec"]
                    old_fields["c11"] = cur_rt
                    added_tmdb = True
                if need_mpaa and "c12" not in fields and td.get("mpaa") and td["mpaa"] != cur_mpaa:
                    fields["c12"] = td["mpaa"]
                    old_fields["c12"] = cur_mpaa
                    added_tmdb = True
                if need_genres and not genres and td.get("genres"):
                    genres = td["genres"]
                    fields["c14"] = " / ".join(genres)
                    old_fields["c14"] = cur_genres
                    added_tmdb = True
                if need_studios and not studios and td.get("studios"):
                    studios = td["studios"]
                    fields["c18"] = " / ".join(studios)
                    old_fields["c18"] = cur_studios
                    added_tmdb = True
                if need_countries and not countries and td.get("countries"):
                    countries = td["countries"]
                    fields["c21"] = " / ".join(countries)
                    old_fields["c21"] = cur_countries
                    added_tmdb = True
                if need_tags and not tags and td.get("tags"):
                    tags = td["tags"]
                    added_tmdb = True
                if need_trailer and "c19" not in fields and td.get("trailer"):
                    fields["c19"] = td["trailer"]
                    old_fields["c19"] = cur_trailer
                    added_tmdb = True
                if need_directors and not directors and td.get("directors"):
                    directors = td["directors"]
                    fields["c15"] = " / ".join(d["name"] for d in directors)
                    old_fields["c15"] = cur_directors
                    added_tmdb = True
                if need_writers and not writers and td.get("writers"):
                    writers = td["writers"]
                    fields["c06"] = " / ".join(w["name"] for w in writers)
                    old_fields["c06"] = cur_writers
                    added_tmdb = True
                if need_set and not set_candidate and td.get("collection_name"):
                    set_candidate = {
                        "name": td["collection_name"],
                        "overview": "",
                        "collection_id": td.get("collection_id", ""),
                        "source": "TMDbHelper",
                    }
                    added_tmdb = True
                if need_cast and not cast and td.get("cast"):
                    cast = td["cast"]
                    added_tmdb = True
                for at in missing_art:
                    if at not in art and (td.get("art") or {}).get(at):
                        art[at] = td["art"][at]
                        added_tmdb = True
                if added_tmdb or newly_resolved:
                    sources.append("TMDbHelper")

        # 3. OMDb tertiary fallback (capped at 950/day)
        still_needs_omdb = (
            (need_plot and "c01" not in fields)
            or (need_runtime and "c11" not in fields)
            or (need_mpaa and "c12" not in fields)
            or (need_genres and not genres)
            or (need_countries and not countries)
            or (need_directors and not directors)
            or (need_writers and not writers)
            or (need_cast and not cast)
            or ("poster" in missing_art and "poster" not in art)
        )
        if still_needs_omdb and getattr(self.settings, "omdb_fallback_enabled", True) and self.omdb.is_available():
            od = self.omdb.get_by_imdb(effective_imdb_id) or self.omdb.get_by_title(row.get("title"), "movie")
            if od:
                added_omdb = False
                if need_plot and "c01" not in fields and od.get("plot"):
                    fields["c01"] = od["plot"]
                    old_fields["c01"] = cur_plot
                    added_omdb = True
                if need_runtime and "c11" not in fields and od.get("runtime_sec"):
                    fields["c11"] = od["runtime_sec"]
                    old_fields["c11"] = cur_rt
                    added_omdb = True
                if need_mpaa and "c12" not in fields and od.get("mpaa") and od["mpaa"] != cur_mpaa:
                    fields["c12"] = od["mpaa"]
                    old_fields["c12"] = cur_mpaa
                    added_omdb = True
                if need_genres and not genres and od.get("genres"):
                    genres = od["genres"]
                    fields["c14"] = " / ".join(genres)
                    old_fields["c14"] = cur_genres
                    added_omdb = True
                if need_countries and not countries and od.get("countries"):
                    countries = od["countries"]
                    fields["c21"] = " / ".join(countries)
                    old_fields["c21"] = cur_countries
                    added_omdb = True
                if need_directors and not directors and od.get("directors"):
                    directors = od["directors"]
                    fields["c15"] = " / ".join(d["name"] for d in directors)
                    old_fields["c15"] = cur_directors
                    added_omdb = True
                if need_writers and not writers and od.get("writers"):
                    writers = od["writers"]
                    fields["c06"] = " / ".join(w["name"] for w in writers)
                    old_fields["c06"] = cur_writers
                    added_omdb = True
                if need_cast and not cast and od.get("cast"):
                    cast = od["cast"]
                    added_omdb = True
                if "poster" in missing_art and "poster" not in art and (od.get("art") or {}).get("poster"):
                    art["poster"] = od["art"]["poster"]
                    added_omdb = True
                if added_omdb:
                    sources.append("OMDb")

        # Fallback conversion of existing or NFO foreign MPAA if online providers had none
        if need_mpaa and "c12" not in fields and replace_foreign:
            src_foreign = nfo_foreign_mpaa or cur_mpaa
            mapped = map_foreign_cert_to_country(
                src_foreign, normalize_country_code(cert_country), media_type="movie", display_country=cert_country
            )
            if mapped and mapped != cur_mpaa:
                fields["c12"] = mapped
                old_fields["c12"] = cur_mpaa
                if "NFO" not in sources and "TMDbHelper" not in sources:
                    sources.append("LocalCertMap")

        # 4. Optional Fanart.tv fallback for missing & extended artwork (0 extra API calls per movie)
        still_art = [at for at in missing_art if at not in art]
        if still_art and self.fanart.is_available():
            fa_id = resolved_tmdb or tmdb_id or effective_imdb_id
            if fa_id:
                fa = self.fanart.get_movie_art(fa_id)
                added_fa = False
                for at in still_art:
                    if fa.get(at):
                        art[at] = fa[at]
                        added_fa = True
                if added_fa:
                    sources.append("Fanart.tv")

        if (
            (need_plot and "c01" not in fields)
            or (need_runtime and "c11" not in fields)
            or (need_mpaa and "c12" not in fields)
            or (need_genres and not genres)
            or any(at not in art for at in core_missing_art)
        ):
            self._mark_unresolved("movie:{}".format(id_movie))

        if not (
            fields or genres or studios or countries or tags or cast or directors
            or writers or art or streams or uniqueids or set_candidate
        ):
            return None

        return MetadataChange(
            target_table="movie",
            id_col="idMovie",
            id_val=id_movie,
            media_label=row.get("title") or fname,
            fields=fields,
            old_fields=old_fields,
            genres=genres,
            studios=studios,
            countries=countries,
            tags=tags,
            cast=cast,
            directors=directors,
            writers=writers,
            art=art,
            streams=streams,
            uniqueids=uniqueids,
            set_candidate=set_candidate,
            id_file=row.get("idFile"),
            media_type="movie",
            source="+".join(dict.fromkeys(sources)) or "NFO"
        )

    def _inspect_set_metadata(self, row):
        id_set = row["idSet"]
        if self._is_field_locked("set", id_set, "*"):
            return None

        cur_name = (row.get("cur_name") or "").strip()
        cur_overview = (row.get("cur_overview") or "").strip()
        need_overview = (not cur_overview) and not self._is_field_locked("set", id_set, "overview")
        need_name = (not cur_name) and not self._is_field_locked("set", id_set, "name")
        missing_art = self._missing_art_types("set", id_set, ("poster", "fanart", "clearlogo"))

        if not (need_overview or need_name or missing_art):
            return None

        fields, old_fields, art, uniqueids, sources = {}, {}, {}, [], []
        members = row.get("members") or []

        # 1. Check member movie NFOs for <set><overview> / <set><name>
        if getattr(self.settings, "season_scan_nfo", True):
            for mem in members:
                mpath = (mem.get("strPath") or "").rstrip("/\\") + "/"
                mfname = mem.get("strFilename") or ""
                if not mpath:
                    continue
                base_name = os.path.splitext(mfname)[0]
                nfo = self._read_nfo_in_folder(mpath, [base_name + ".nfo", "movie.nfo"])
                if need_overview and "strOverview" not in fields and nfo.get("set_overview"):
                    fields["strOverview"] = nfo["set_overview"]
                    old_fields["strOverview"] = cur_overview
                if need_name and "strSet" not in fields and nfo.get("set_name"):
                    fields["strSet"] = nfo["set_name"]
                    old_fields["strSet"] = cur_name
                if ("strOverview" in fields or not need_overview) and ("strSet" in fields or not need_name):
                    break
            if fields:
                sources.append("NFO")

        # 2. Fallback to TMDB collection endpoint via member movie's belongs_to_collection
        still_needs_tmdb = (
            (need_overview and "strOverview" not in fields)
            or (need_name and "strSet" not in fields)
            or any(at not in art for at in missing_art)
        )
        if still_needs_tmdb and getattr(self.settings, "season_scan_tmdb", True) and self.tmdb.is_available():
            coll_id = ""
            for mem in members:
                rtmdb, newly_resolved = self._resolve_tmdb_id(mem.get("tmdb_id"), mem.get("imdb_id"), "movie")
                if newly_resolved and mem.get("idMovie"):
                    uniqueids.append((int(mem["idMovie"]), "movie", "tmdb", rtmdb))
                if rtmdb:
                    md = self.tmdb.get_movie_details(rtmdb)
                    if md and md.get("collection_id"):
                        coll_id = md["collection_id"]
                        break
            if coll_id:
                cd = self.tmdb.get_collection_details(coll_id)
                if cd:
                    added_tmdb = False
                    if need_overview and "strOverview" not in fields and cd.get("overview"):
                        fields["strOverview"] = cd["overview"]
                        old_fields["strOverview"] = cur_overview
                        added_tmdb = True
                    if need_name and "strSet" not in fields and cd.get("name"):
                        fields["strSet"] = cd["name"]
                        old_fields["strSet"] = cur_name
                        added_tmdb = True
                    for at in missing_art:
                        if at not in art and (cd.get("art") or {}).get(at):
                            art[at] = cd["art"][at]
                            added_tmdb = True
                    if added_tmdb or uniqueids:
                        sources.append("TMDbHelper")

        if (
            (need_overview and "strOverview" not in fields)
            or (need_name and "strSet" not in fields)
            or any(at not in art for at in missing_art)
        ):
            self._mark_unresolved("set:{}".format(id_set))

        if not (fields or art or uniqueids):
            return None

        return MetadataChange(
            target_table="sets",
            id_col="idSet",
            id_val=id_set,
            media_label=cur_name or fields.get("strSet") or "Movie Set #{}".format(id_set),
            fields=fields,
            old_fields=old_fields,
            art=art,
            uniqueids=uniqueids,
            media_type="set",
            source="+".join(dict.fromkeys(sources)) or "NFO"
        )

    def _inspect_tvshow_metadata(self, row):
        id_show = row["idShow"]
        if self._is_field_locked("tvshow", id_show, "*"):
            return None

        cur_plot = (row.get("cur_plot") or "").strip()
        cur_premiered = (row.get("cur_premiered") or "").strip()
        cur_status = (row.get("cur_status") or "").strip()
        cur_genres = (row.get("cur_genres") or "").strip()
        cur_mpaa = (row.get("cur_mpaa") or "").strip()
        cur_studios = (row.get("cur_studios") or "").strip()
        cur_imdb_id = (row.get("imdb_id") or "").strip()
        cur_tvdb_id = (row.get("tvdb_id") or "").strip()
        cert_country = getattr(self.settings, "certification_country", "US") or "US"
        replace_foreign = getattr(self.settings, "replace_foreign_certifications", False)
        fill_dates = getattr(self.settings, "update_missing_tv_status_and_dates", True)

        need_plot = (not cur_plot) and not self._is_field_locked("tvshow", id_show, "plot")
        need_premiered = bool(row.get("_has_prem_col")) and fill_dates and (not cur_premiered) and not self._is_field_locked("tvshow", id_show, "premiered")
        need_status = bool(row.get("_has_status_col")) and fill_dates and (not cur_status) and not self._is_field_locked("tvshow", id_show, "status")
        need_genres = (not cur_genres) and not self._is_field_locked("tvshow", id_show, "genres")
        need_mpaa = (
            (not cur_mpaa) or (replace_foreign and is_foreign_certification(cur_mpaa, cert_country))
        ) and not self._is_field_locked("tvshow", id_show, "mpaa")
        need_studios = (not cur_studios) and not self._is_field_locked("tvshow", id_show, "studios")
        need_cast = (not bool(row.get("has_al", 1))) and not self._is_field_locked("tvshow", id_show, "cast")
        need_tags = (
            bool(row.get("_has_tl"))
            and (not bool(row.get("has_tl", 1)))
            and getattr(self.settings, "update_missing_tags", False)
            and not self._is_field_locked("tvshow", id_show, "tags")
        )
        missing_art = self._missing_art_types("tvshow", id_show, self._desired_art_types("tvshow"))

        if not any((
            need_plot, need_premiered, need_status, need_genres, need_mpaa,
            need_studios, need_cast, need_tags, missing_art
        )):
            return None

        show_path = row.get("show_path") or ""
        tmdb_id = (row.get("tmdb_id") or "").strip()
        nfo_data = self._read_tvshow_nfo(show_path) if (getattr(self.settings, "season_scan_nfo", True) and show_path) else _parse_nfo_fields("")

        fields, old_fields, art = {}, {}, {}
        genres, studios, tags, cast, uniqueids, sources = [], [], [], [], [], []
        nfo_foreign_mpaa = ""
        effective_imdb_id = cur_imdb_id
        effective_tvdb_id = cur_tvdb_id

        if need_plot and nfo_data["plot"]:
            fields["c01"] = nfo_data["plot"]
            old_fields["c01"] = cur_plot
        if need_premiered and nfo_data["premiered"]:
            fields["c05"] = nfo_data["premiered"]
            old_fields["c05"] = cur_premiered
        if need_status and nfo_data["status"]:
            fields["c15"] = nfo_data["status"]
            old_fields["c15"] = cur_status
        if need_genres and nfo_data["genres"]:
            genres = nfo_data["genres"]
            fields["c08"] = " / ".join(genres)
            old_fields["c08"] = cur_genres
        if need_mpaa and nfo_data["mpaa"]:
            if replace_foreign and is_foreign_certification(nfo_data["mpaa"], cert_country):
                nfo_foreign_mpaa = nfo_data["mpaa"]
            elif nfo_data["mpaa"] != cur_mpaa:
                fields["c13"] = nfo_data["mpaa"]
                old_fields["c13"] = cur_mpaa
        if need_studios and nfo_data["studios"]:
            studios = nfo_data["studios"]
            fields["c14"] = " / ".join(studios)
            old_fields["c14"] = cur_studios
        if need_tags and nfo_data["tags"]:
            tags = nfo_data["tags"]
        if need_cast and nfo_data["cast"]:
            cast = nfo_data["cast"]
        for at in missing_art:
            if nfo_data["art"].get(at):
                art[at] = nfo_data["art"][at]
        if fields or cast or tags or art:
            sources.append("NFO")
        if self._fill_local_artwork("tvshow", row.get("strPath") or "", missing_art, art):
            sources.append("Local File")

        core_missing_art = [at for at in missing_art if at in ("poster", "fanart", "clearlogo")]
        need_tvdb_for_fanart = bool(
            [at for at in missing_art if at not in art] and not effective_tvdb_id and self.fanart.is_available()
        )
        still_needs_tmdb = (
            (need_plot and "c01" not in fields)
            or (need_premiered and "c05" not in fields)
            or (need_status and "c15" not in fields)
            or (need_genres and not genres)
            or (need_mpaa and "c13" not in fields)
            or (need_studios and not studios)
            or (need_tags and not tags)
            or (need_cast and not cast)
            or any(at not in art for at in core_missing_art)
            or need_tvdb_for_fanart
        )
        if still_needs_tmdb and getattr(self.settings, "season_scan_tmdb", True) and self.tmdb.is_available():
            resolved_tmdb, newly_resolved = self._resolve_tmdb_id(tmdb_id, effective_imdb_id, "tvshow")
            if newly_resolved:
                uniqueids.append((id_show, "tvshow", "tmdb", resolved_tmdb))
            td = self.tmdb.get_tvshow_details(resolved_tmdb) if resolved_tmdb else None
            if td:
                added = False
                if td.get("imdb_id") and not effective_imdb_id:
                    effective_imdb_id = td["imdb_id"]
                    uniqueids.append((id_show, "tvshow", "imdb", effective_imdb_id))
                    added = True
                if td.get("tvdb_id") and not effective_tvdb_id:
                    effective_tvdb_id = td["tvdb_id"]
                    uniqueids.append((id_show, "tvshow", "tvdb", effective_tvdb_id))
                    added = True
                if need_plot and "c01" not in fields and td.get("plot"):
                    fields["c01"] = td["plot"]
                    old_fields["c01"] = cur_plot
                    added = True
                if need_premiered and "c05" not in fields and td.get("premiered"):
                    fields["c05"] = td["premiered"]
                    old_fields["c05"] = cur_premiered
                    added = True
                if need_status and "c15" not in fields and td.get("status"):
                    fields["c15"] = td["status"]
                    old_fields["c15"] = cur_status
                    added = True
                if need_genres and not genres and td.get("genres"):
                    genres = td["genres"]
                    fields["c08"] = " / ".join(genres)
                    old_fields["c08"] = cur_genres
                    added = True
                if need_mpaa and "c13" not in fields and td.get("mpaa") and td["mpaa"] != cur_mpaa:
                    fields["c13"] = td["mpaa"]
                    old_fields["c13"] = cur_mpaa
                    added = True
                if need_studios and not studios and td.get("studios"):
                    studios = td["studios"]
                    fields["c14"] = " / ".join(studios)
                    old_fields["c14"] = cur_studios
                    added = True
                if need_tags and not tags and td.get("tags"):
                    tags = td["tags"]
                    added = True
                if need_cast and not cast and td.get("cast"):
                    cast = td["cast"]
                    added = True
                for at in missing_art:
                    if at not in art and (td.get("art") or {}).get(at):
                        art[at] = td["art"][at]
                        added = True
                if added or newly_resolved:
                    sources.append("TMDbHelper")

        if need_mpaa and "c13" not in fields and replace_foreign:
            src_foreign = nfo_foreign_mpaa or cur_mpaa
            mapped = map_foreign_cert_to_country(
                src_foreign, normalize_country_code(cert_country), media_type="tvshow", display_country=cert_country
            )
            if mapped and mapped != cur_mpaa:
                fields["c13"] = mapped
                old_fields["c13"] = cur_mpaa
                if "NFO" not in sources and "TMDbHelper" not in sources:
                    sources.append("LocalCertMap")

        still_art = [at for at in missing_art if at not in art]
        if still_art and self.fanart.is_available() and effective_tvdb_id:
            fa = self.fanart.get_tvshow_art(effective_tvdb_id)
            added_fa = False
            for at in still_art:
                if fa.get(at):
                    art[at] = fa[at]
                    added_fa = True
            if added_fa:
                sources.append("Fanart.tv")

        if (
            (need_plot and "c01" not in fields)
            or (need_genres and not genres)
            or (need_mpaa and "c13" not in fields)
            or any(at not in art for at in core_missing_art)
        ):
            self._mark_unresolved("tvshow:{}".format(id_show))

        if not (fields or genres or studios or tags or cast or art or uniqueids):
            return None

        return MetadataChange(
            target_table="tvshow",
            id_col="idShow",
            id_val=id_show,
            media_label=row.get("title") or "TV Show",
            fields=fields,
            old_fields=old_fields,
            genres=genres,
            studios=studios,
            tags=tags,
            cast=cast,
            art=art,
            uniqueids=uniqueids,
            media_type="tvshow",
            source="+".join(dict.fromkeys(sources)) or "NFO"
        )

    def _inspect_episode_metadata(self, row):
        id_ep = row["idEpisode"]
        if self._is_field_locked("episode", id_ep, "*"):
            return None

        cur_title = (row.get("ep_title") or "").strip()
        cur_plot = (row.get("cur_plot") or "").strip()
        cur_rt = (row.get("cur_runtime") or "").strip()
        cur_directors = (row.get("cur_directors") or "").strip()
        cur_writers = (row.get("cur_writers") or "").strip()
        has_crew_cols = bool(row.get("_has_crew_cols")) and getattr(self.settings, "update_missing_crew", True)

        need_title = (
            getattr(self.settings, "update_placeholder_episode_titles", True)
            and is_placeholder_episode_title(cur_title)
            and not self._is_field_locked("episode", id_ep, "title")
        )
        need_plot = (not cur_plot) and not self._is_field_locked("episode", id_ep, "plot")
        need_runtime = (not cur_rt or cur_rt == "0") and not self._is_field_locked("episode", id_ep, "runtime")
        need_directors = has_crew_cols and (not cur_directors) and not self._is_field_locked("episode", id_ep, "directors")
        need_writers = has_crew_cols and (not cur_writers) and not self._is_field_locked("episode", id_ep, "writers")
        need_cast = (
            getattr(self.settings, "update_episode_guest_cast", True)
            and (not bool(row.get("has_al", 1)))
            and not self._is_field_locked("episode", id_ep, "cast")
        )
        need_sd = (
            (not bool(row.get("has_sd", 1)))
            and getattr(self.settings, "update_missing_streamdetails", True)
            and not self._is_field_locked("episode", id_ep, "streamdetails")
        )
        missing_art = self._missing_art_types("episode", id_ep, ("thumb",))

        if not any((need_title, need_plot, need_runtime, need_directors, need_writers, need_cast, need_sd, missing_art)):
            return None

        path = (row.get("strPath") or "").rstrip("/\\") + "/"
        fname = row.get("strFilename") or ""
        tmdb_id = (row.get("show_tmdb_id") or "").strip()
        s_num = _safe_int(row.get("season_num"), -1)
        e_num = _safe_int(row.get("episode_num"), -1)

        nfo_data = _parse_nfo_fields("")
        if getattr(self.settings, "season_scan_nfo", True) and path and fname:
            base_name = os.path.splitext(fname)[0]
            nfo_data = self._read_nfo_in_folder(path, [base_name + ".nfo"])

        fields, old_fields, art = {}, {}, {}
        cast, directors, writers, streams, uniqueids, sources = [], [], [], [], [], []

        if need_title and nfo_data["title"] and not is_placeholder_episode_title(nfo_data["title"]) and nfo_data["title"] != cur_title:
            fields["c00"] = nfo_data["title"]
            old_fields["c00"] = cur_title
        if need_plot and nfo_data["plot"]:
            fields["c01"] = nfo_data["plot"]
            old_fields["c01"] = cur_plot
        if need_runtime and nfo_data["runtime_sec"]:
            fields["c09"] = nfo_data["runtime_sec"]
            old_fields["c09"] = cur_rt
        if need_directors and nfo_data["directors"]:
            directors = nfo_data["directors"]
            fields["c10"] = " / ".join(d["name"] for d in directors)
            old_fields["c10"] = cur_directors
        if need_writers and nfo_data["writers"]:
            writers = nfo_data["writers"]
            fields["c04"] = " / ".join(w["name"] for w in writers)
            old_fields["c04"] = cur_writers
        if need_cast and nfo_data["cast"]:
            cast = nfo_data["cast"]
        for at in missing_art:
            if nfo_data["art"].get(at):
                art[at] = nfo_data["art"][at]
        if need_sd and nfo_data["streams"]:
            streams = nfo_data["streams"]
        if fields or cast or directors or writers or art or streams:
            sources.append("NFO")
        ep_stem = os.path.splitext((row.get("strFilename") or "").strip())[0]
        if self._fill_local_artwork("episode", row.get("strPath") or "", missing_art, art, stem=ep_stem):
            sources.append("Local File")

        still_needs_tmdb = (
            (need_title and "c00" not in fields)
            or (need_plot and "c01" not in fields)
            or (need_runtime and "c09" not in fields)
            or (need_directors and not directors)
            or (need_writers and not writers)
            or (need_cast and not cast)
            or any(at not in art for at in missing_art)
        )
        if still_needs_tmdb and getattr(self.settings, "season_scan_tmdb", True) and s_num >= 0 and e_num >= 0 and self.tmdb.is_available():
            resolved_tmdb, newly_resolved = self._resolve_tmdb_id(tmdb_id, row.get("show_imdb_id"), "tvshow")
            if newly_resolved and row.get("idShow"):
                uniqueids.append((int(row["idShow"]), "tvshow", "tmdb", resolved_tmdb))
            td = self.tmdb.get_episode_details(resolved_tmdb, s_num, e_num) if resolved_tmdb else None
            if td:
                added = False
                if need_title and "c00" not in fields and td.get("title") and td["title"] != cur_title:
                    fields["c00"] = td["title"]
                    old_fields["c00"] = cur_title
                    added = True
                if need_plot and "c01" not in fields and td.get("plot"):
                    fields["c01"] = td["plot"]
                    old_fields["c01"] = cur_plot
                    added = True
                if need_runtime and "c09" not in fields and td.get("runtime_sec"):
                    fields["c09"] = td["runtime_sec"]
                    old_fields["c09"] = cur_rt
                    added = True
                if need_directors and not directors and td.get("directors"):
                    directors = td["directors"]
                    fields["c10"] = " / ".join(d["name"] for d in directors)
                    old_fields["c10"] = cur_directors
                    added = True
                if need_writers and not writers and td.get("writers"):
                    writers = td["writers"]
                    fields["c04"] = " / ".join(w["name"] for w in writers)
                    old_fields["c04"] = cur_writers
                    added = True
                if need_cast and not cast and td.get("cast"):
                    cast = td["cast"]
                    added = True
                for at in missing_art:
                    if at not in art and (td.get("art") or {}).get(at):
                        art[at] = td["art"][at]
                        added = True
                if added or newly_resolved:
                    sources.append("TMDbHelper")

        if (
            (need_title and "c00" not in fields)
            or (need_plot and "c01" not in fields)
            or (need_runtime and "c09" not in fields)
            or any(at not in art for at in missing_art)
        ):
            self._mark_unresolved("episode:{}".format(id_ep))

        if not (fields or cast or directors or writers or art or streams or uniqueids):
            return None

        display_ep_title = fields.get("c00") or cur_title or fname
        label = u"{} - S{:02d}E{:02d} - {}".format(
            row.get("show_title") or "Show", max(0, s_num), max(0, e_num), display_ep_title
        )
        return MetadataChange(
            target_table="episode",
            id_col="idEpisode",
            id_val=id_ep,
            media_label=label,
            fields=fields,
            old_fields=old_fields,
            cast=cast,
            directors=directors,
            writers=writers,
            art=art,
            streams=streams,
            uniqueids=uniqueids,
            id_file=row.get("idFile"),
            media_type="episode",
            source="+".join(dict.fromkeys(sources)) or "NFO"
        )

    def _resolve_auto_movie_sets(self, changes, tables):
        """
        Validate `set_candidate` entries on Movie changes against existing `sets` rows
        and the `movie_sets_min_two` rule (2+ owned movies required to create a brand-new set).
        """
        cand_changes = [ch for ch in changes if ch.target_table == "movie" and ch.set_candidate]
        if not cand_changes or "sets" not in tables:
            return [ch for ch in changes if ch.has_effective_changes()]

        min_two = getattr(self.settings, "movie_sets_min_two", True)
        existing_sets = {}  # norm_name -> {"idSet": int, "strSet": str, "strOverview": str}
        for sr in self.adapter.query("SELECT idSet, strSet, strOverview FROM sets"):
            if sr.get("strSet"):
                existing_sets[_norm_lookup_key(sr["strSet"])] = sr

        # Group candidate movies by collection_id (if available) or normalized set name
        groups = {}
        for ch in cand_changes:
            sc = ch.set_candidate
            cid = (sc.get("collection_id") or "").strip()
            gkey = ("cid:" + cid) if cid else ("name:" + _norm_lookup_key(sc["name"]))
            groups.setdefault(gkey, []).append(ch)

        for gkey, group_chs in groups.items():
            sample_sc = group_chs[0].set_candidate
            cid = (sample_sc.get("collection_id") or "").strip()
            set_name = sample_sc["name"]
            set_overview = sample_sc.get("overview", "")
            set_art = {}

            # Fetch localized collection name/overview/art if TMDB collection_id is known
            if cid and getattr(self.settings, "season_scan_tmdb", True) and self.tmdb.is_available():
                cd = self.tmdb.get_collection_details(cid)
                if cd:
                    if cd.get("name"):
                        set_name = cd["name"]
                    if cd.get("overview") and not set_overview:
                        set_overview = cd["overview"]
                    set_art = cd.get("art") or {}

            existing = existing_sets.get(_norm_lookup_key(set_name))
            # Approve if set already exists in Kodi DB, OR min_two is False, OR we own >=2 movies in group
            if existing or (not min_two) or len(group_chs) >= 2:
                for ch in group_chs:
                    ch.assign_set = {
                        "existing_id": existing["idSet"] if existing else None,
                        "name": existing["strSet"] if existing else set_name,
                        "overview": set_overview,
                        "art": set_art,
                    }
                    ch.old_fields["idSet"] = "0"

        return [ch for ch in changes if ch.has_effective_changes()]

    # ------------------------------------------------------------------
    # Orchestration & Single-Item Scanner
    # ------------------------------------------------------------------
    def _get_meta_state_path(self):
        return get_metadata_scan_state_path()

    @staticmethod
    def _retry_backoff_seconds(attempts):
        """Exponential backoff TTL for items with unfillable metadata gaps: 24h -> 7d -> 30d."""
        return _retry_backoff_seconds_for(attempts)

    def _load_meta_scan_state(self, db_key, now_ts=None):
        """
        Load per-DB metadata scan state from `metadata_scan_state.json`.
        Supports both legacy `list` format and v0.4.0 `dict` format:
          `{item_key: {"ts": int, "attempts": int, "unresolved": bool}}`
        """
        if now_ts is None:
            now_ts = int(time.time())
        path = self._get_meta_state_path()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get(db_key)
            if isinstance(raw, list):
                return {
                    str(k): {"ts": int(now_ts), "attempts": 1, "unresolved": False}
                    for k in raw if k
                }
            if isinstance(raw, dict):
                normalized = {}
                for k, v in raw.items():
                    if isinstance(v, dict):
                        normalized[str(k)] = {
                            "ts": int(v.get("ts") or 0),
                            "attempts": max(1, int(v.get("attempts") or 1)),
                            "unresolved": bool(v.get("unresolved", False)),
                        }
                    else:
                        normalized[str(k)] = {"ts": int(now_ts), "attempts": 1, "unresolved": False}
                return normalized
        except Exception:
            pass
        return {}

    def _save_meta_scan_state(self, db_key, state_dict):
        path = self._get_meta_state_path()
        try:
            make_dirs(os.path.dirname(path))
            data = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
            data[db_key] = {k: state_dict[k] for k in sorted(state_dict.keys())}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception as e:
            log("Could not save metadata_scan_state.json: {}".format(e), "debug")

    def _should_skip_scanned_item(self, item_key, state_map, now_ts):
        entry = state_map.get(item_key)
        if not entry:
            return False
        if not entry.get("unresolved", False):
            return True
        elapsed = max(0, int(now_ts) - int(entry.get("ts") or 0))
        return elapsed < self._retry_backoff_seconds(entry.get("attempts", 1))

    def _load_meta_scanned_keys(self, db_key, now_ts=None):
        """Compatibility helper returning keys currently skipped by incremental backoff."""
        if now_ts is None:
            now_ts = int(time.time())
        state_map = self._load_meta_scan_state(db_key, now_ts=now_ts)
        return {k for k in state_map if self._should_skip_scanned_item(k, state_map, now_ts)}

    def _save_meta_scanned_keys(self, db_key, keys_set):
        now_ts = int(time.time())
        state_map = {str(k): {"ts": now_ts, "attempts": 1, "unresolved": False} for k in keys_set}
        self._save_meta_scan_state(db_key, state_map)

    def _work_item_key(self, kind, row):
        if kind == "season":
            return "season:{}".format(row["idSeason"])
        if kind == "movie":
            return "movie:{}".format(row["idMovie"])
        if kind == "set":
            return "set:{}".format(row["idSet"])
        if kind == "tvshow":
            return "tvshow:{}".format(row["idShow"])
        return "episode:{}".format(row["idEpisode"])

    def _work_item_excluded(self, kind, row, excl_tokens):
        if not excl_tokens:
            return False
        if kind in ("season", "tvshow"):
            return is_path_excluded(row.get("show_path"), precomputed_tokens=excl_tokens)
        if kind == "set":
            members = row.get("members") or []
            return bool(members) and all(
                is_path_excluded(m.get("strPath"), precomputed_tokens=excl_tokens) for m in members
            )
        return is_path_excluded(row.get("strPath"), precomputed_tokens=excl_tokens)

    def scan_single_item(self, media_type, media_id):
        """
        Scan missing metadata for a single library item (or a TV show + its seasons & episodes)
        for instant context-menu enrichment.
        """
        with self._cache_lock:
            self._tvshow_nfo_cache.clear()
            self._unresolved_item_keys.clear()

        self._lock_mgr = FieldLockManager(self._db_key())
        tables = self._get_table_set()
        mtype = (media_type or "").strip().lower()
        art_scope = ("tvshow", "season", "episode") if mtype == "tvshow" else (mtype,)
        self._preload_art_map(tables, media_types=art_scope)
        mid = int(media_id)
        changes = []

        if mtype == "movie" and "movie" in tables:
            for r in self._fetch_movies_missing_metadata(tables, filter_id_movie=mid):
                ch = self._inspect_movie_metadata(r)
                if ch:
                    changes.append(ch)
            # For explicit single-movie context scan, allow linking to existing or new set if enabled
            changes = self._resolve_auto_movie_sets(changes, tables)
        elif mtype == "tvshow" and "tvshow" in tables:
            for r in self._fetch_tvshows_missing_metadata(tables, filter_id_show=mid):
                ch = self._inspect_tvshow_metadata(r)
                if ch:
                    changes.append(ch)
            if "seasons" in tables:
                for r in self._fetch_seasons_needing_metadata(tables, filter_id_show=mid):
                    ch = self._inspect_season(r)
                    if ch:
                        changes.append(ch)
            if "episode" in tables:
                for r in self._fetch_episodes_missing_metadata(tables, filter_id_show=mid):
                    ch = self._inspect_episode_metadata(r)
                    if ch:
                        changes.append(ch)
        elif mtype == "season" and "seasons" in tables:
            for r in self._fetch_seasons_needing_metadata(tables, filter_id_season=mid):
                ch = self._inspect_season(r)
                if ch:
                    changes.append(ch)
        elif mtype == "episode" and "episode" in tables:
            for r in self._fetch_episodes_missing_metadata(tables, filter_id_episode=mid):
                ch = self._inspect_episode_metadata(r)
                if ch:
                    changes.append(ch)
        elif mtype == "set" and "sets" in tables:
            for r in self._fetch_sets_missing_metadata(tables, filter_id_set=mid):
                ch = self._inspect_set_metadata(r)
                if ch:
                    changes.append(ch)

        return changes

    def scan_missing_metadata(
        self,
        progress_callback=None,
        include_seasons=True,
        include_movies=True,
        include_tvshows=True,
        include_episodes=True,
        include_sets=True,
        force_full=False,
        preserve_nfo_cache=False,
        now_ts=None
    ):
        """Scan for missing season, movie, set, TV show, and episode metadata + art + streamdetails."""
        clear_nfo_cache(keep_shared=preserve_nfo_cache)
        with self._cache_lock:
            self._tvshow_nfo_cache.clear()
            self._unresolved_item_keys.clear()

        if now_ts is None:
            now_ts = int(time.time())

        db_key = self._db_key()
        self._lock_mgr = FieldLockManager(db_key)
        excl_tokens = get_exclusion_tokens(self.settings)

        tables = self._get_table_set()
        art_scopes = []
        if include_seasons and "seasons" in tables:
            art_scopes.append("season")
        if include_tvshows and "tvshow" in tables:
            art_scopes.append("tvshow")
        if include_movies and "movie" in tables:
            art_scopes.append("movie")
        if include_sets and "sets" in tables and getattr(self.settings, "update_missing_set_metadata", True):
            art_scopes.append("set")
        if include_episodes and "episode" in tables:
            art_scopes.append("episode")
        self._preload_art_map(tables, media_types=art_scopes)
        raw_work = []

        if include_seasons and "seasons" in tables:
            for r in self._fetch_seasons_needing_metadata(tables):
                if not self._work_item_excluded("season", r, excl_tokens):
                    raw_work.append(("season", r))

        if include_tvshows and "tvshow" in tables:
            try:
                for r in self._fetch_tvshows_missing_metadata(tables):
                    if not self._work_item_excluded("tvshow", r, excl_tokens):
                        raw_work.append(("tvshow", r))
            except Exception as e:
                log("TV show metadata query note: {}".format(e), "debug")

        if include_movies and "movie" in tables:
            try:
                for r in self._fetch_movies_missing_metadata(tables):
                    if not self._work_item_excluded("movie", r, excl_tokens):
                        raw_work.append(("movie", r))
            except Exception as e:
                log("Movie metadata query note: {}".format(e), "debug")

        if include_sets and "sets" in tables and getattr(self.settings, "update_missing_set_metadata", True):
            try:
                for r in self._fetch_sets_missing_metadata(tables):
                    if not self._work_item_excluded("set", r, excl_tokens):
                        raw_work.append(("set", r))
            except Exception as e:
                log("Movie set metadata query note: {}".format(e), "debug")

        if include_episodes and "episode" in tables:
            try:
                for r in self._fetch_episodes_missing_metadata(tables):
                    if not self._work_item_excluded("episode", r, excl_tokens):
                        raw_work.append(("episode", r))
            except Exception as e:
                log("Episode metadata query note: {}".format(e), "debug")

        use_inc = getattr(self.settings, "incremental_scan", True) and not force_full
        state_map = self._load_meta_scan_state(db_key, now_ts=now_ts)

        if use_inc and state_map:
            work = [
                (k, r) for (k, r) in raw_work
                if not self._should_skip_scanned_item(self._work_item_key(k, r), state_map, now_ts)
            ]
            log("Incremental metadata scan: {} new/retryable of {} candidates (skipped {}).".format(
                len(work), len(raw_work), len(raw_work) - len(work)
            ))
        else:
            work = raw_work

        total = len(work)
        changes = []
        if total == 0:
            return 0, []

        inspectors = {
            "season": self._inspect_season,
            "movie": self._inspect_movie_metadata,
            "set": self._inspect_set_metadata,
            "tvshow": self._inspect_tvshow_metadata,
            "episode": self._inspect_episode_metadata,
        }

        newly_scanned = set()
        cancelled = False
        batch_size = 25
        with ThreadPoolExecutor(max_workers=4) as executor:
            processed = 0
            for start in range(0, total, batch_size):
                batch = work[start:start + batch_size]
                futures = {executor.submit(inspectors[kind], row): (kind, row) for kind, row in batch}
                for fut in as_completed(futures):
                    kind, row = futures[fut]
                    processed += 1
                    newly_scanned.add(self._work_item_key(kind, row))
                    try:
                        ch = fut.result()
                        if ch:
                            changes.append(ch)
                    except Exception as e:
                        log("Metadata inspect error: {}".format(e), "debug")

                if progress_callback:
                    _, last_row = batch[-1]
                    lbl = (
                        last_row.get("show_title")
                        or last_row.get("title")
                        or last_row.get("cur_name")
                        or last_row.get("ep_title")
                        or ""
                    )
                    if progress_callback(processed, total, lbl, len(changes)) is False:
                        cancelled = True
                        break

        changes = self._resolve_auto_movie_sets(changes, tables)

        if not cancelled and work:
            for k in newly_scanned:
                is_unres = k in self._unresolved_item_keys
                prev = state_map.get(k)
                if is_unres:
                    prev_att = int(prev.get("attempts", 0)) if (prev and prev.get("unresolved")) else 0
                    state_map[k] = {"ts": int(now_ts), "attempts": prev_att + 1, "unresolved": True}
                else:
                    state_map[k] = {"ts": int(now_ts), "attempts": 1, "unresolved": False}
            self._save_meta_scan_state(db_key, state_map)

        if progress_callback:
            progress_callback(total, total, "Metadata scan complete", len(changes))
        return total, changes

    def _build_metadata_row_scopes(self, changes):
        """Build row-scoped differential backup specs for touched tables (< 500 items)."""
        # If new Movie Sets may be created (`existing_id` is None), let MariaDB take a full backup of `sets`
        # unless only existing sets are touched.
        if any(ch.assign_set and not ch.assign_set.get("existing_id") for ch in changes):
            return None

        scopes = []
        by_target = {}
        by_mtype = {}
        file_ids = set()
        uid_by_mtype = {}
        set_ids = set()

        for ch in changes:
            if ch.id_val is not None:
                by_target.setdefault((ch.target_table, ch.id_col), set()).add(int(ch.id_val))
                if ch.media_type:
                    by_mtype.setdefault(ch.media_type, set()).add(int(ch.id_val))
            if ch.streams and ch.id_file is not None:
                file_ids.add(int(ch.id_file))
            for umid, umtype, _ut, _uv in (ch.uniqueids or []):
                if umid is not None and umtype:
                    uid_by_mtype.setdefault(umtype, set()).add(int(umid))
            if ch.assign_set and ch.assign_set.get("existing_id"):
                sid = int(ch.assign_set["existing_id"])
                set_ids.add(sid)
                if ch.assign_set.get("art"):
                    by_mtype.setdefault("set", set()).add(sid)

        for (tbl, col), ids in sorted(by_target.items()):
            scopes.append({"table": tbl, "col": col, "ids": sorted(ids)})
        if set_ids:
            scopes.append({"table": "sets", "col": "idSet", "ids": sorted(set_ids)})
        if file_ids:
            scopes.append({"table": "streamdetails", "col": "idFile", "ids": sorted(file_ids)})

        link_checks = [
            ("art", any((ch.art or (ch.assign_set and ch.assign_set.get("art"))) for ch in changes)),
            ("genre_link", any(ch.genres for ch in changes)),
            ("studio_link", any(ch.studios for ch in changes)),
            ("country_link", any(ch.countries for ch in changes)),
            ("tag_link", any(ch.tags for ch in changes)),
            ("actor_link", any(ch.cast for ch in changes)),
            ("director_link", any(ch.directors for ch in changes)),
            ("writer_link", any(ch.writers for ch in changes)),
        ]
        for ltbl, active in link_checks:
            if active:
                for mt, mids in sorted(by_mtype.items()):
                    scopes.append({"table": ltbl, "col": "media_id", "media_type": mt, "ids": sorted(mids)})

        for mt, umids in sorted(uid_by_mtype.items()):
            scopes.append({"table": "uniqueid", "col": "media_id", "media_type": mt, "ids": sorted(umids)})

        return scopes or None

    def _query_scoped_by_mtype(self, table_name, cols_sql, by_mtype, chunk_size=500):
        """Query only rows for specific `(media_type, media_id)` sets instead of pulling full tables."""
        rows_out = []
        for mtype, id_set in sorted((by_mtype or {}).items()):
            ids = sorted({int(x) for x in id_set if x is not None})
            if not ids:
                continue
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i:i + chunk_size]
                ph = ",".join(["%s"] * len(chunk))
                sql = "SELECT {} FROM {} WHERE media_type = %s AND media_id IN ({})".format(
                    cols_sql, table_name, ph
                )
                rows_out.extend(self.adapter.query(sql, (mtype,) + tuple(chunk)))
        return rows_out

    def apply_metadata_changes(self, changes, progress_callback=None):
        """Take a backup of touched tables/rows, apply MetadataChange updates, record audit, and invalidate overwritten textures."""
        if not changes:
            return 0, None

        touched = {ch.target_table for ch in changes}
        if any(ch.streams for ch in changes):
            touched.add("streamdetails")
        if any((ch.art or (ch.assign_set and ch.assign_set.get("art"))) for ch in changes):
            touched.add("art")
        if any(ch.genres for ch in changes):
            touched.add("genre_link")
        if any(ch.studios for ch in changes):
            touched.add("studio_link")
        if any(ch.tags for ch in changes):
            touched.add("tag_link")
        if any(ch.cast for ch in changes):
            touched.add("actor_link")
        if any(ch.directors for ch in changes):
            touched.add("director_link")
        if any(ch.writers for ch in changes):
            touched.add("writer_link")
        if any(ch.countries for ch in changes):
            touched.add("country_link")
        if any(ch.uniqueids for ch in changes):
            touched.add("uniqueid")
        if any(ch.assign_set for ch in changes):
            touched.add("sets")

        row_scopes = self._build_metadata_row_scopes(changes)
        backup_info = self.backup_mgr.create_backup(extra_tables=sorted(touched), row_scopes=row_scopes)
        tables = self._get_table_set()
        audit_mgr = AuditManager(self._db_key())

        def _collect_mtype_ids(predicate):
            mapping = {}
            for ch in changes:
                if predicate(ch) and ch.id_val is not None and ch.media_type:
                    mapping.setdefault(ch.media_type, set()).add(int(ch.id_val))
            return mapping

        # Preload lookup caches AND row-scoped existing links (avoids full-table scans on MariaDB!)
        genre_cache = {}
        existing_genre_links = set()
        genre_scope = _collect_mtype_ids(lambda c: bool(c.genres))
        if genre_scope and "genre" in tables and "genre_link" in tables:
            for r in self.adapter.query("SELECT genre_id, name FROM genre"):
                if r.get("name"):
                    genre_cache[_norm_lookup_key(r["name"])] = r["genre_id"]
            for r in self._query_scoped_by_mtype("genre_link", "genre_id, media_id, media_type", genre_scope):
                existing_genre_links.add((r["genre_id"], r["media_id"], r["media_type"]))

        studio_cache = {}
        existing_studio_links = set()
        studio_scope = _collect_mtype_ids(lambda c: bool(c.studios))
        if studio_scope and "studio" in tables and "studio_link" in tables:
            for r in self.adapter.query("SELECT studio_id, name FROM studio"):
                if r.get("name"):
                    studio_cache[_norm_lookup_key(r["name"])] = r["studio_id"]
            for r in self._query_scoped_by_mtype("studio_link", "studio_id, media_id, media_type", studio_scope):
                existing_studio_links.add((r["studio_id"], r["media_id"], r["media_type"]))

        country_cache = {}
        existing_country_links = set()
        country_scope = _collect_mtype_ids(lambda c: bool(c.countries))
        if country_scope and "country" in tables and "country_link" in tables:
            for r in self.adapter.query("SELECT country_id, name FROM country"):
                if r.get("name"):
                    country_cache[_norm_lookup_key(r["name"])] = r["country_id"]
            for r in self._query_scoped_by_mtype("country_link", "country_id, media_id, media_type", country_scope):
                existing_country_links.add((r["country_id"], r["media_id"], r["media_type"]))

        tag_cache = {}
        existing_tag_links = set()
        tag_scope = _collect_mtype_ids(lambda c: bool(c.tags))
        if tag_scope and "tag" in tables and "tag_link" in tables:
            for r in self.adapter.query("SELECT tag_id, name FROM tag"):
                if r.get("name"):
                    tag_cache[_norm_lookup_key(r["name"])] = r["tag_id"]
            for r in self._query_scoped_by_mtype("tag_link", "tag_id, media_id, media_type", tag_scope):
                existing_tag_links.add((r["tag_id"], r["media_id"], r["media_type"]))

        actor_cache = {}
        existing_actor_links = set()
        existing_director_links = set()
        existing_writer_links = set()
        cast_scope = _collect_mtype_ids(lambda c: bool(c.cast))
        dir_scope = _collect_mtype_ids(lambda c: bool(c.directors))
        wri_scope = _collect_mtype_ids(lambda c: bool(c.writers))
        need_people = bool(cast_scope or dir_scope or wri_scope)
        if "actor" in tables and need_people:
            for r in self.adapter.query("SELECT actor_id, name FROM actor"):
                if r.get("name"):
                    actor_cache[_norm_lookup_key(r["name"])] = r["actor_id"]
            if "actor_link" in tables and cast_scope:
                for r in self._query_scoped_by_mtype("actor_link", "actor_id, media_id, media_type", cast_scope):
                    existing_actor_links.add((r["actor_id"], r["media_id"], r["media_type"]))
            if "director_link" in tables and dir_scope:
                for r in self._query_scoped_by_mtype("director_link", "actor_id, media_id, media_type", dir_scope):
                    existing_director_links.add((r["actor_id"], r["media_id"], r["media_type"]))
            if "writer_link" in tables and wri_scope:
                for r in self._query_scoped_by_mtype("writer_link", "actor_id, media_id, media_type", wri_scope):
                    existing_writer_links.add((r["actor_id"], r["media_id"], r["media_type"]))

        existing_art_urls = {}
        art_scope = _collect_mtype_ids(lambda c: bool(c.art))
        for ch in changes:
            if ch.assign_set and ch.assign_set.get("art") and ch.assign_set.get("existing_id"):
                art_scope.setdefault("set", set()).add(int(ch.assign_set["existing_id"]))
        if "art" in tables and art_scope:
            for r in self._query_scoped_by_mtype("art", "media_id, media_type, type, url", art_scope):
                existing_art_urls[(
                    _safe_int(r.get("media_id"), 0),
                    (r.get("media_type") or "").strip().lower(),
                    (r.get("type") or "").strip().lower(),
                )] = (r.get("url") or "").strip()

        existing_uniqueids = set()
        max_uniqueid_pk = 0
        uid_cols = set()
        uid_scope = {}
        for ch in changes:
            for umid, umtype, _ut, _uv in (ch.uniqueids or []):
                if umid is not None and umtype:
                    uid_scope.setdefault(umtype, set()).add(int(umid))
        if "uniqueid" in tables and uid_scope:
            uid_cols = self._get_table_columns("uniqueid")
            if "uniqueid_id" in uid_cols:
                mrow = self.adapter.query("SELECT COALESCE(MAX(uniqueid_id), 0) AS m FROM uniqueid")
                if mrow:
                    max_uniqueid_pk = _safe_int(mrow[0].get("m"), 0)
            for r in self._query_scoped_by_mtype("uniqueid", "media_id, media_type, type", uid_scope):
                existing_uniqueids.add((
                    _safe_int(r.get("media_id"), 0),
                    (r.get("media_type") or "").strip().lower(),
                    (r.get("type") or "").strip().lower(),
                ))

        set_cache = {}
        set_cols = set()
        max_set_pk = 0
        if "sets" in tables and any(ch.assign_set for ch in changes):
            set_cols = self._get_table_columns("sets")
            for sr in self.adapter.query("SELECT idSet, strSet, strOverview FROM sets"):
                sid = _safe_int(sr.get("idSet"), 0)
                if sid > max_set_pk:
                    max_set_pk = sid
                if sr.get("strSet"):
                    set_cache[_norm_lookup_key(sr["strSet"])] = {
                        "idSet": sid,
                        "strOverview": (sr.get("strOverview") or "").strip(),
                    }

        def _get_or_insert_entity(cache, table, id_col, insert_sql, insert_params, name_val):
            k = _norm_lookup_key(name_val)
            eid = cache.get(k)
            if eid:
                return eid
            try:
                eid = self.adapter.execute(insert_sql, insert_params)
            except Exception:
                rows = self.adapter.query(
                    "SELECT {} AS eid FROM {} WHERE name = %s LIMIT 1".format(id_col, table),
                    (name_val,)
                )
                if rows:
                    eid = rows[0]["eid"]
                else:
                    raise
            cache[k] = eid
            return eid

        applied = 0
        total = len(changes)
        genre_link_batch = []
        studio_link_batch = []
        country_link_batch = []
        tag_link_batch = []
        actor_link_batch = []
        director_link_batch = []
        writer_link_batch = []
        art_insert_batch = []
        replaced_art_urls = []
        sd_video_batch = []
        sd_audio_batch = []
        sd_sub_batch = []

        try:
            for idx, ch in enumerate(changes):
                if progress_callback and idx % 10 == 0:
                    if progress_callback(idx, total, ch.media_label) is False:
                        self.adapter.rollback()
                        raise RuntimeError("Metadata update cancelled by user.")

                # Handle auto-creation/assignment of Movie Set before updating `movie` row
                if ch.assign_set and ch.target_table == "movie" and "sets" in tables:
                    sinfo = ch.assign_set
                    sk = _norm_lookup_key(sinfo["name"])
                    cached_set = set_cache.get(sk)
                    if cached_set:
                        target_set_id = cached_set["idSet"]
                        if sinfo.get("overview") and not cached_set["strOverview"]:
                            self.adapter.execute(
                                "UPDATE sets SET strOverview = %s WHERE idSet = %s",
                                (sinfo["overview"], target_set_id)
                            )
                            cached_set["strOverview"] = sinfo["overview"]
                    else:
                        if "strOriginalSet" in set_cols:
                            target_set_id = self.adapter.execute(
                                "INSERT INTO sets (strSet, strOverview, strOriginalSet) VALUES (%s, %s, %s)",
                                (sinfo["name"], sinfo.get("overview", ""), sinfo["name"])
                            )
                        else:
                            target_set_id = self.adapter.execute(
                                "INSERT INTO sets (strSet, strOverview) VALUES (%s, %s)",
                                (sinfo["name"], sinfo.get("overview", ""))
                            )
                        chk = self.adapter.query("SELECT idSet FROM sets WHERE strSet = %s LIMIT 1", (sinfo["name"],))
                        if chk and chk[0].get("idSet") is not None:
                            target_set_id = int(chk[0]["idSet"])
                        else:
                            target_set_id = max_set_pk + 1
                            self.adapter.execute(
                                "UPDATE sets SET idSet = %s WHERE strSet = %s AND idSet IS NULL",
                                (target_set_id, sinfo["name"])
                            )
                        max_set_pk = max(max_set_pk, int(target_set_id))
                        set_cache[sk] = {"idSet": int(target_set_id), "strOverview": sinfo.get("overview", "")}

                    ch.fields["idSet"] = int(target_set_id)
                    if "art" in tables and sinfo.get("art"):
                        for satype, saurl in sinfo["art"].items():
                            sakey = (int(target_set_id), "set", satype.lower())
                            if sakey not in existing_art_urls:
                                art_insert_batch.append((int(target_set_id), "set", satype, saurl))
                                existing_art_urls[sakey] = saurl

                if ch.fields:
                    set_clauses = ["{} = %s".format(col) for col in ch.fields.keys()]
                    params = list(ch.fields.values()) + [ch.id_val]
                    sql = "UPDATE {} SET {} WHERE {} = %s".format(
                        ch.target_table, ", ".join(set_clauses), ch.id_col
                    )
                    self.adapter.execute(sql, tuple(params))

                if ch.genres and "genre" in tables and "genre_link" in tables:
                    for gname in ch.genres:
                        gid = _get_or_insert_entity(
                            genre_cache, "genre", "genre_id",
                            "INSERT INTO genre (name) VALUES (%s)", (gname,), gname
                        )
                        lkey = (gid, ch.id_val, ch.media_type)
                        if lkey not in existing_genre_links:
                            genre_link_batch.append(lkey)
                            existing_genre_links.add(lkey)

                if ch.studios and "studio" in tables and "studio_link" in tables:
                    for sname in ch.studios:
                        sid = _get_or_insert_entity(
                            studio_cache, "studio", "studio_id",
                            "INSERT INTO studio (name) VALUES (%s)", (sname,), sname
                        )
                        lkey = (sid, ch.id_val, ch.media_type)
                        if lkey not in existing_studio_links:
                            studio_link_batch.append(lkey)
                            existing_studio_links.add(lkey)

                if ch.countries and "country" in tables and "country_link" in tables:
                    for cname in ch.countries:
                        cid = _get_or_insert_entity(
                            country_cache, "country", "country_id",
                            "INSERT INTO country (name) VALUES (%s)", (cname,), cname
                        )
                        lkey = (cid, ch.id_val, ch.media_type)
                        if lkey not in existing_country_links:
                            country_link_batch.append(lkey)
                            existing_country_links.add(lkey)

                if ch.tags and "tag" in tables and "tag_link" in tables:
                    for tname in ch.tags:
                        tid = _get_or_insert_entity(
                            tag_cache, "tag", "tag_id",
                            "INSERT INTO tag (name) VALUES (%s)", (tname,), tname
                        )
                        lkey = (tid, ch.id_val, ch.media_type)
                        if lkey not in existing_tag_links:
                            tag_link_batch.append(lkey)
                            existing_tag_links.add(lkey)

                if ch.cast and "actor" in tables and "actor_link" in tables:
                    for act in ch.cast:
                        aname = act["name"]
                        art_xml = '<thumb>{}</thumb>'.format(act["thumb"]) if act.get("thumb") else ""
                        aid = _get_or_insert_entity(
                            actor_cache, "actor", "actor_id",
                            "INSERT INTO actor (name, art_urls) VALUES (%s, %s)", (aname, art_xml), aname
                        )
                        lkey = (aid, ch.id_val, ch.media_type)
                        if lkey not in existing_actor_links:
                            actor_link_batch.append((
                                aid, ch.id_val, ch.media_type, act.get("role", ""), act.get("order", 0)
                            ))
                            existing_actor_links.add(lkey)

                if ch.directors and "actor" in tables and "director_link" in tables:
                    for d in ch.directors:
                        dname = d["name"]
                        art_xml = '<thumb>{}</thumb>'.format(d["thumb"]) if d.get("thumb") else ""
                        aid = _get_or_insert_entity(
                            actor_cache, "actor", "actor_id",
                            "INSERT INTO actor (name, art_urls) VALUES (%s, %s)", (dname, art_xml), dname
                        )
                        lkey = (aid, ch.id_val, ch.media_type)
                        if lkey not in existing_director_links:
                            director_link_batch.append(lkey)
                            existing_director_links.add(lkey)

                if ch.writers and "actor" in tables and "writer_link" in tables:
                    for w in ch.writers:
                        wname = w["name"]
                        art_xml = '<thumb>{}</thumb>'.format(w["thumb"]) if w.get("thumb") else ""
                        aid = _get_or_insert_entity(
                            actor_cache, "actor", "actor_id",
                            "INSERT INTO actor (name, art_urls) VALUES (%s, %s)", (wname, art_xml), wname
                        )
                        lkey = (aid, ch.id_val, ch.media_type)
                        if lkey not in existing_writer_links:
                            writer_link_batch.append(lkey)
                            existing_writer_links.add(lkey)

                if ch.art and "art" in tables:
                    for atype, aurl in ch.art.items():
                        akey = (int(ch.id_val), ch.media_type.lower(), atype.lower())
                        if akey in existing_art_urls:
                            old_url = existing_art_urls[akey]
                            self.adapter.execute(
                                "UPDATE art SET url = %s WHERE media_id = %s AND media_type = %s AND type = %s",
                                (aurl, ch.id_val, ch.media_type, atype)
                            )
                            existing_art_urls[akey] = aurl
                            if old_url and old_url != aurl:
                                replaced_art_urls.append(old_url)
                        else:
                            art_insert_batch.append((ch.id_val, ch.media_type, atype, aurl))
                            existing_art_urls[akey] = aurl

                if ch.uniqueids and "uniqueid" in tables:
                    for umid, umtype, utype, uval in ch.uniqueids:
                        ukey = (int(umid), umtype.lower(), utype.lower())
                        if ukey not in existing_uniqueids and uval:
                            try:
                                self.adapter.execute(
                                    "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (%s, %s, %s, %s)",
                                    (int(umid), umtype, str(uval), utype)
                                )
                            except Exception:
                                # Fallback for SQLite schemas where uniqueid_id INT PRIMARY KEY lacks AUTOINCREMENT
                                max_uniqueid_pk += 1
                                self.adapter.execute(
                                    "INSERT INTO uniqueid (uniqueid_id, media_id, media_type, value, type) VALUES (%s, %s, %s, %s, %s)",
                                    (max_uniqueid_pk, int(umid), umtype, str(uval), utype)
                                )
                            existing_uniqueids.add(ukey)

                if ch.streams and ch.id_file and "streamdetails" in tables:
                    for st in ch.streams:
                        st_type = st["iStreamType"]
                        if st_type == 0:
                            sd_video_batch.append((
                                ch.id_file,
                                st.get("strVideoCodec", ""),
                                st.get("fVideoAspect", 0.0),
                                st.get("iVideoWidth", 0),
                                st.get("iVideoHeight", 0),
                                st.get("iVideoDuration", 0),
                                st.get("strStereoMode", ""),
                                st.get("strVideoLanguage", ""),
                                st.get("strHdrType", ""),
                            ))
                        elif st_type == 1:
                            sd_audio_batch.append((
                                ch.id_file,
                                st.get("strAudioCodec", ""),
                                st.get("iAudioChannels", 0),
                                st.get("strAudioLanguage", ""),
                            ))
                        elif st_type == 2:
                            sd_sub_batch.append((ch.id_file, st.get("strSubtitleLanguage", "")))

                # Record audit entry for context-menu inspection & revert
                field_diffs = {}
                for col, new_v in ch.fields.items():
                    field_diffs[col] = {
                        "friendly": ch._friendly_col(col),
                        "old": str(ch.old_fields.get(col, "")),
                        "new": str(new_v),
                    }
                extras = []
                if ch.cast:
                    extras.append("cast({})".format(len(ch.cast)))
                if ch.directors:
                    extras.append("directors({})".format(len(ch.directors)))
                if ch.writers:
                    extras.append("writers({})".format(len(ch.writers)))
                if ch.countries:
                    extras.append("countries({})".format(len(ch.countries)))
                if ch.tags:
                    extras.append("tags({})".format(len(ch.tags)))
                if ch.art:
                    extras.append("art({})".format(", ".join(sorted(ch.art.keys()))))
                if ch.uniqueids:
                    extras.append("uniqueid({})".format(len(ch.uniqueids)))
                if ch.streams:
                    extras.append("streamdetails({})".format(len(ch.streams)))
                audit_mgr.record_change(
                    media_type=ch.media_type,
                    media_id=ch.id_val,
                    target_table=ch.target_table,
                    id_col=ch.id_col,
                    label=ch.media_label,
                    source=ch.source,
                    field_diffs=field_diffs,
                    extras=extras,
                )

                applied += 1

            # Flush batched link, art & streamdetails inserts
            if genre_link_batch:
                self.adapter.executemany(
                    "INSERT INTO genre_link (genre_id, media_id, media_type) VALUES (%s, %s, %s)",
                    genre_link_batch
                )
            if studio_link_batch:
                self.adapter.executemany(
                    "INSERT INTO studio_link (studio_id, media_id, media_type) VALUES (%s, %s, %s)",
                    studio_link_batch
                )
            if country_link_batch:
                self.adapter.executemany(
                    "INSERT INTO country_link (country_id, media_id, media_type) VALUES (%s, %s, %s)",
                    country_link_batch
                )
            if tag_link_batch:
                self.adapter.executemany(
                    "INSERT INTO tag_link (tag_id, media_id, media_type) VALUES (%s, %s, %s)",
                    tag_link_batch
                )
            if actor_link_batch:
                self.adapter.executemany(
                    "INSERT INTO actor_link (actor_id, media_id, media_type, role, cast_order) VALUES (%s, %s, %s, %s, %s)",
                    actor_link_batch
                )
            if director_link_batch:
                self.adapter.executemany(
                    "INSERT INTO director_link (actor_id, media_id, media_type) VALUES (%s, %s, %s)",
                    director_link_batch
                )
            if writer_link_batch:
                self.adapter.executemany(
                    "INSERT INTO writer_link (actor_id, media_id, media_type) VALUES (%s, %s, %s)",
                    writer_link_batch
                )
            if art_insert_batch:
                self.adapter.executemany(
                    "INSERT INTO art (media_id, media_type, type, url) VALUES (%s, %s, %s, %s)",
                    art_insert_batch
                )
            if sd_video_batch:
                self.adapter.executemany(
                    """INSERT INTO streamdetails
                       (idFile, iStreamType, strVideoCodec, fVideoAspect, iVideoWidth, iVideoHeight,
                        iVideoDuration, strStereoMode, strVideoLanguage, strHdrType)
                       VALUES (%s, 0, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    sd_video_batch
                )
            if sd_audio_batch:
                self.adapter.executemany(
                    """INSERT INTO streamdetails
                       (idFile, iStreamType, strAudioCodec, iAudioChannels, strAudioLanguage)
                       VALUES (%s, 1, %s, %s, %s)""",
                    sd_audio_batch
                )
            if sd_sub_batch:
                self.adapter.executemany(
                    "INSERT INTO streamdetails (idFile, iStreamType, strSubtitleLanguage) VALUES (%s, 2, %s)",
                    sd_sub_batch
                )

            self.adapter.commit()
            audit_mgr.save()
            if replaced_art_urls:
                invalidate_texture_urls(replaced_art_urls)
            log("Applied {} missing metadata updates.".format(applied))
            return applied, backup_info
        except Exception as e:
            log("Error applying metadata updates, rolling back: {}".format(e), "error")
            self.adapter.rollback()
            raise
