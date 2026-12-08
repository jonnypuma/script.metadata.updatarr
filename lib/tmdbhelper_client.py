# -*- coding: utf-8 -*-
"""
Client for fetching fallback metadata (season/movie/show/episode/collection plots,
names, taglines, country-localized certifications, runtime, genres, studios, cast,
directors, writers, and artwork) via installed plugin.video.themoviedb.helper
(TMDbHelper) or an optional TMDB API key.
"""
import json
import os
import re
import sys
import threading
import time
from collections import deque
import urllib.request
import urllib.parse
import urllib.error
from lib.kodi_compat import translate_path, log


TMDB_IMG_BASE = "https://image.tmdb.org/t/p/original"
# TMDB official limit: ~50 req/s -> 50 * 0.95 = 47.5 -> 47 req/s (-5% safety margin)
TMDB_SAFE_RPS = 47

# Regional neighbor fallback priority when target country has no certification yet
REGIONAL_CERT_FALLBACKS = {
    "DK": ["SE", "NO", "FI", "DE", "NL", "GB", "US"],
    "SE": ["DK", "NO", "FI", "DE", "NL", "GB", "US"],
    "NO": ["SE", "DK", "FI", "DE", "NL", "GB", "US"],
    "FI": ["SE", "NO", "DK", "DE", "GB", "US"],
    "NL": ["BE", "DE", "GB", "FR", "US"],
    "BE": ["NL", "FR", "DE", "GB", "US"],
    "DE": ["AT", "NL", "GB", "US"],
    "AT": ["DE", "NL", "GB", "US"],
    "FR": ["BE", "NL", "DE", "GB", "US"],
    "GB": ["AU", "IE", "DE", "NL", "US"],
    "AU": ["GB", "NZ", "US"],
    "CA": ["US", "GB"],
    "US": ["CA", "GB", "AU"],
}

# Approximate minimum viewer age for cross-country fallback conversion
CERT_TO_AGE = {
    # US movie & TV
    "G": 0, "TV-Y": 0, "TV-G": 0,
    "PG": 7, "TV-Y7": 7, "TV-Y7-FV": 7, "TV-PG": 10,
    "PG-13": 13, "TV-14": 14,
    "R": 17, "TV-MA": 17, "NC-17": 18,
    # UK / GB
    "U": 0, "UC": 0, "12A": 12, "12": 12, "15": 15, "18": 18, "R18": 18,
    # DE / AT
    "0": 0, "FSK 0": 0, "6": 6, "FSK 6": 6, "10": 10, "FSK 12": 12, "14": 14, "16": 16, "FSK 16": 16, "FSK 18": 18,
    # NL / BE / DK / SE / NO / FR
    "AL": 0, "ALL": 0, "A": 0, "BTL": 0, "TOUS PUBLICS": 0,
    "7": 7, "9": 9, "11": 11, "13": 13,
    # AU
    "M": 13, "MA": 15, "MA15+": 15, "MA 15+": 15, "R18+": 18, "R 18+": 18, "X18+": 18,
}

# Target country age thresholds -> official local rating label
COUNTRY_AGE_THRESHOLDS = {
    "DK": [(0, "A"), (7, "7"), (11, "11"), (15, "15")],
    "SE": [(0, "Btl"), (7, "7"), (11, "11"), (15, "15")],
    "NO": [(0, "A"), (6, "6"), (9, "9"), (12, "12"), (15, "15"), (18, "18")],
    "FI": [(0, "S"), (7, "7"), (12, "12"), (16, "16"), (18, "18")],
    "NL": [(0, "AL"), (6, "6"), (9, "9"), (12, "12"), (14, "14"), (16, "16"), (18, "18")],
    "BE": [(0, "AL"), (6, "6"), (9, "9"), (12, "12"), (14, "14"), (16, "16"), (18, "18")],
    "DE": [(0, "0"), (6, "6"), (12, "12"), (16, "16"), (18, "18")],
    "AT": [(0, "0"), (6, "6"), (10, "10"), (12, "12"), (14, "14"), (16, "16"), (18, "18")],
    "FR": [(0, "U"), (10, "10"), (12, "12"), (16, "16"), (18, "18")],
    "GB": [(0, "U"), (7, "PG"), (12, "12"), (15, "15"), (18, "18")],
    "AU": [(0, "G"), (7, "PG"), (13, "M"), (15, "MA15+"), (18, "R18+")],
    "US": [(0, "G"), (7, "PG"), (13, "PG-13"), (17, "R"), (18, "NC-17")],
}

PLACEHOLDER_EP_RE = re.compile(
    r"^(?:tba|tbd|n/?a|unknown|untitled|"
    r"(?:episode|ep\.?|folge|afsnit|aflevering|avsnitt|episodio|épisode|capítulo|capitulo)\s*#?\s*\d+)$",
    re.IGNORECASE
)


def is_placeholder_episode_title(title):
    t = (title or "").strip()
    if not t:
        return True
    return bool(PLACEHOLDER_EP_RE.match(t))


def normalize_country_code(country):
    c = (country or "US").strip().upper()
    if c == "UK":
        return "GB"
    return c if len(c) == 2 and c.isalpha() else "US"


def format_certification_for_country(cert, country, media_type="movie"):
    """Format a certification label cleanly for the target country."""
    raw = (cert or "").strip()
    if not raw or raw.upper() in ("NR", "NOT RATED", "UNRATED", "NONE", "N/A"):
        return ""
    iso = normalize_country_code(country)
    if iso == "US":
        if media_type == "tvshow":
            return raw if raw.upper().startswith("US:") else "US:" + raw
        return raw if raw.lower().startswith("rated ") else "Rated " + raw
    if iso == "DE":
        clean_num = re.sub(r"^FSK\s*", "", raw, flags=re.IGNORECASE).strip()
        return "FSK " + clean_num
    prefix = "UK" if (country or "").strip().upper() == "UK" or iso == "GB" else iso
    if raw.upper().startswith(prefix + ":"):
        return raw
    # Strip any existing country prefix before applying target prefix
    stripped = re.sub(r"^[A-Z]{2,3}:\s*", "", raw).strip()
    return "{}:{}".format(prefix, stripped)


def map_foreign_cert_to_country(raw_cert, target_iso, media_type="movie", display_country=None):
    """Convert a neighbor country's rating into the target country's scale via approximate age."""
    clean = re.sub(r"^(?:Rated\s+|[A-Z]{2,3}:\s*)", "", (raw_cert or "").strip(), flags=re.IGNORECASE).strip().upper()
    if not clean:
        return ""
    age = CERT_TO_AGE.get(clean)
    if age is None and clean.isdigit():
        age = int(clean)
    if age is None:
        return ""

    if target_iso == "US" and media_type == "tvshow":
        tv_scale = [(0, "TV-G"), (7, "TV-PG"), (14, "TV-14"), (17, "TV-MA")]
        chosen = "TV-G"
        for min_age, lbl in tv_scale:
            if age >= min_age:
                chosen = lbl
        return format_certification_for_country(chosen, display_country or target_iso, media_type="tvshow")

    thresholds = COUNTRY_AGE_THRESHOLDS.get(target_iso)
    if not thresholds:
        return format_certification_for_country(str(age), display_country or target_iso, media_type=media_type)
    chosen = thresholds[0][1]
    for min_age, lbl in thresholds:
        if age >= min_age:
            chosen = lbl
    return format_certification_for_country(chosen, display_country or target_iso, media_type=media_type)


def is_foreign_certification(cur_mpaa, country):
    """Return True if `cur_mpaa` is non-empty and belongs to a different country's rating format."""
    val = (cur_mpaa or "").strip()
    if not val:
        return False
    iso = normalize_country_code(country)
    upper = val.upper()
    if iso == "US":
        if upper.startswith(("Rated ".upper(), "US:")):
            return False
        if upper in ("G", "PG", "PG-13", "R", "NC-17", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA"):
            return False
        return True
    if iso == "DE":
        return not upper.startswith(("FSK ", "DE:"))
    expected_prefixes = ("UK:", "GB:") if iso == "GB" else (iso + ":",)
    return not upper.startswith(expected_prefixes)


class RateLimiter:
    """Thread-safe rolling-window rate limiter."""

    def __init__(self, max_requests=TMDB_SAFE_RPS, window_seconds=1.0):
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = float(window_seconds)
        self._timestamps = deque()
        self._lock = threading.Lock()

    def acquire(self):
        while True:
            with self._lock:
                now = time.monotonic()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return
                sleep_for = (self._timestamps[0] + self.window_seconds) - now
            if sleep_for > 0:
                time.sleep(min(sleep_for, self.window_seconds))


class TMDbFallbackClient:
    def __init__(
        self,
        api_key="",
        language="en-US",
        fallback_language="en-US",
        cert_country="US",
        max_rps=TMDB_SAFE_RPS
    ):
        self.api_key = (api_key or "").strip()
        self.language = (language or "en-US").strip()
        self.fallback_language = (fallback_language or "").strip()
        self.cert_country = (cert_country or "US").strip().upper()
        self._tmdbhelper_api = None
        self._tmdbhelper_checked = False
        self._cache = {}
        self._lock = threading.Lock()
        self._rate_limiter = RateLimiter(max_requests=max_rps, window_seconds=1.0)

    def _has_distinct_fallback_lang(self):
        return bool(self.fallback_language) and self.fallback_language.lower() != self.language.lower()

    def _image_lang_param(self):
        langs = []
        for l in (self.language, self.fallback_language, "en"):
            if l:
                short = l.split("-")[0].lower()
                if short and short not in langs:
                    langs.append(short)
        langs.append("null")
        return ",".join(langs)

    def _init_tmdbhelper(self):
        with self._lock:
            if self._tmdbhelper_checked:
                return self._tmdbhelper_api
            self._tmdbhelper_checked = True
            try:
                res_path = translate_path(
                    "special://home/addons/plugin.video.themoviedb.helper/resources"
                )
                if res_path and os.path.isdir(res_path):
                    if res_path not in sys.path:
                        sys.path.append(res_path)
                    from tmdbhelper.lib.api.tmdb.api import TMDb
                    self._tmdbhelper_api = TMDb()
                    log("Initialized TMDbHelper fallback API client.")
            except Exception as e:
                log("TMDbHelper Python API unavailable ({}); checking API key fallback.".format(e), "debug")
                self._tmdbhelper_api = None
            return self._tmdbhelper_api

    def is_available(self):
        return bool(self.api_key) or (self._init_tmdbhelper() is not None)

    def _request_json(self, endpoint, language_override=None):
        eff_lang = (language_override or self.language or "en-US").strip()
        cache_key = (endpoint, eff_lang) if language_override else endpoint
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]

        data_result = None
        if self.api_key:
            sep = "&" if "?" in endpoint else "?"
            url = "https://api.themoviedb.org/3/{}{}api_key={}&language={}".format(
                endpoint.lstrip("/"),
                sep,
                urllib.parse.quote(self.api_key),
                urllib.parse.quote(eff_lang)
            )
            for attempt in range(3):
                try:
                    self._rate_limiter.acquire()
                    req = urllib.request.Request(url, headers={"Accept": "application/json"})
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        data_result = json.loads(resp.read().decode("utf-8"))
                        break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt < 2:
                        retry_after = e.headers.get("Retry-After") if e.headers else None
                        try:
                            delay = float(retry_after) if retry_after else (1.5 * (2 ** attempt))
                        except ValueError:
                            delay = 1.5 * (2 ** attempt)
                        log("TMDB rate limited (429), retrying in {:.1f}s...".format(delay), "debug")
                        time.sleep(min(delay, 10.0))
                        continue
                    log("TMDB HTTP {} for {}: {}".format(e.code, endpoint, e.reason), "debug")
                    break
                except Exception as e:
                    log("TMDB request failed for {}: {}".format(endpoint, e), "debug")
                    break

        if data_result is None:
            tmdb_helper = self._init_tmdbhelper()
            if tmdb_helper is not None:
                try:
                    self._rate_limiter.acquire()
                    base_ep, _, qs = endpoint.lstrip("/").partition("?")
                    kwargs = {"language": eff_lang}
                    if qs:
                        for k, vals in urllib.parse.parse_qs(qs).items():
                            if vals:
                                kwargs[k] = vals[0]
                    data = tmdb_helper.get_request_sc(base_ep, **kwargs)
                    if isinstance(data, dict):
                        data_result = data
                except Exception as e:
                    log("TMDbHelper request failed for {}: {}".format(endpoint, e), "debug")

        with self._lock:
            self._cache[cache_key] = data_result
        return data_result

    def _pick_with_fallback(self, primary_val, data, trans_field, base_endpoint=None, reject_placeholder_ep=False):
        """Return `primary_val` if valid, otherwise check appended `translations` or fallback language call."""
        val = (primary_val or "").strip()
        if val and not (reject_placeholder_ep and is_placeholder_episode_title(val)):
            return val
        if not self._has_distinct_fallback_lang():
            return val

        fb_full = self.fallback_language.lower()
        fb_lang, _, fb_reg = fb_full.partition("-")
        translations = ((data or {}).get("translations") or {}).get("translations") or []
        if translations:
            best_partial = ""
            for tr in translations:
                iso_639 = (tr.get("iso_639_1") or "").lower()
                iso_3166 = (tr.get("iso_3166_1") or "").lower()
                tdata = tr.get("data") or {}
                cand = (tdata.get(trans_field) or "").strip()
                if not cand or (reject_placeholder_ep and is_placeholder_episode_title(cand)):
                    continue
                if fb_reg and iso_639 == fb_lang and iso_3166 == fb_reg:
                    return cand
                if iso_639 == fb_lang and not best_partial:
                    best_partial = cand
            if best_partial:
                return best_partial
        elif base_endpoint:
            fb_data = self._request_json(base_endpoint, language_override=self.fallback_language)
            if isinstance(fb_data, dict):
                cand = (fb_data.get(trans_field) or "").strip()
                if cand and not (reject_placeholder_ep and is_placeholder_episode_title(cand)):
                    return cand
        return val

    def resolve_tmdb_id_from_imdb(self, imdb_id, media_type="movie"):
        """Resolve a TMDB ID from an IMDB ID (e.g. tt0137523) via /find."""
        imdb_id = (imdb_id or "").strip()
        if not imdb_id:
            return ""
        data = self._request_json("find/{}?external_source=imdb_id".format(imdb_id))
        if not isinstance(data, dict):
            return ""
        key = "movie_results" if media_type == "movie" else "tv_results"
        results = data.get(key) or []
        if results and results[0].get("id"):
            return str(results[0]["id"])
        return ""

    def _extract_cast(self, credits_dict, limit=15):
        cast_list = []
        for idx, c in enumerate((credits_dict or {}).get("cast") or []):
            name = (c.get("name") or "").strip()
            if not name:
                continue
            thumb = (TMDB_IMG_BASE + c["profile_path"]) if c.get("profile_path") else ""
            cast_list.append({
                "name": name,
                "role": (c.get("character") or "").strip(),
                "order": c.get("order") if c.get("order") is not None else idx,
                "thumb": thumb,
            })
            if len(cast_list) >= limit:
                break
        return cast_list

    def _extract_crew(self, crew_list, limit=10):
        directors = []
        writers = []
        seen_dir = set()
        seen_wri = set()
        writer_jobs = {"writer", "screenplay", "story", "teleplay", "characters", "adaptation"}
        for member in (crew_list or []):
            name = (member.get("name") or "").strip()
            if not name:
                continue
            job = (member.get("job") or "").strip().lower()
            dept = (member.get("department") or "").strip().lower()
            thumb = (TMDB_IMG_BASE + member["profile_path"]) if member.get("profile_path") else ""
            key = name.lower()
            if job == "director" and key not in seen_dir and len(directors) < limit:
                seen_dir.add(key)
                directors.append({"name": name, "thumb": thumb})
            elif (job in writer_jobs or dept == "writing") and key not in seen_wri and len(writers) < limit:
                seen_wri.add(key)
                writers.append({"name": name, "thumb": thumb})
        return directors, writers

    def _extract_artwork(self, data, media_type="movie"):
        art = {}
        if not isinstance(data, dict):
            return art
        images = data.get("images") or {}
        if media_type == "episode":
            still = data.get("still_path")
            if not still and images.get("stills"):
                still = images["stills"][0].get("file_path")
            if still:
                art["thumb"] = TMDB_IMG_BASE + still
            return art

        poster = data.get("poster_path")
        posters_list = images.get("posters") or []
        if not poster and posters_list:
            poster = posters_list[0].get("file_path")
        if poster:
            art["poster"] = TMDB_IMG_BASE + poster

        textless_poster = next(
            (p.get("file_path") for p in posters_list if not p.get("iso_639_1") and p.get("file_path")),
            None
        )
        if textless_poster:
            art["keyart"] = TMDB_IMG_BASE + textless_poster

        backdrop = data.get("backdrop_path")
        backdrops_list = images.get("backdrops") or []
        if not backdrop and backdrops_list:
            backdrop = backdrops_list[0].get("file_path")
        if backdrop:
            art["fanart"] = TMDB_IMG_BASE + backdrop

        for idx, bd in enumerate(
            [b.get("file_path") for b in backdrops_list if b.get("file_path")][:9], 1
        ):
            art["fanart{}".format(idx)] = TMDB_IMG_BASE + bd

        logos = images.get("logos") or []
        if logos:
            pref_langs = [
                self.language.split("-")[0].lower(),
                self.fallback_language.split("-")[0].lower() if self.fallback_language else "",
                "en",
                None,
                ""
            ]
            chosen_logo = None
            for pl in pref_langs:
                for lg in logos:
                    fp = lg.get("file_path") or ""
                    if not fp or fp.endswith(".svg"):
                        continue
                    if (lg.get("iso_639_1") or "") == (pl or ""):
                        chosen_logo = fp
                        break
                if chosen_logo:
                    break
            if not chosen_logo:
                chosen_logo = next((lg.get("file_path") for lg in logos if lg.get("file_path")), None)
            if chosen_logo:
                art["clearlogo"] = TMDB_IMG_BASE + chosen_logo
        return art

    def _extract_movie_mpaa(self, data):
        target_iso = normalize_country_code(self.cert_country)
        by_country = {}
        for entry in (data.get("release_dates") or {}).get("results") or []:
            cc = (entry.get("iso_3166_1") or "").upper()
            if not cc:
                continue
            # Prefer theatrical (3), digital (4), physical (5) over premiere (1)
            rds = sorted(
                entry.get("release_dates") or [],
                key=lambda r: 0 if r.get("type") in (3, 4, 5) else 1
            )
            for rd in rds:
                cert = (rd.get("certification") or "").strip()
                if cert and cert.upper() not in ("NR", "NOT RATED", "UNRATED"):
                    by_country[cc] = cert
                    break

        if target_iso in by_country:
            return format_certification_for_country(by_country[target_iso], self.cert_country, media_type="movie")

        for fb_cc in REGIONAL_CERT_FALLBACKS.get(target_iso, ["US", "GB"]):
            if fb_cc in by_country:
                mapped = map_foreign_cert_to_country(
                    by_country[fb_cc], target_iso, media_type="movie", display_country=self.cert_country
                )
                if mapped:
                    return mapped
        return ""

    def _extract_tv_mpaa(self, data):
        target_iso = normalize_country_code(self.cert_country)
        by_country = {}
        for entry in (data.get("content_ratings") or {}).get("results") or []:
            cc = (entry.get("iso_3166_1") or "").upper()
            rating = (entry.get("rating") or "").strip()
            if cc and rating and rating.upper() not in ("NR", "NOT RATED", "UNRATED"):
                by_country[cc] = rating

        if target_iso in by_country:
            return format_certification_for_country(by_country[target_iso], self.cert_country, media_type="tvshow")

        for fb_cc in REGIONAL_CERT_FALLBACKS.get(target_iso, ["US", "GB"]):
            if fb_cc in by_country:
                mapped = map_foreign_cert_to_country(
                    by_country[fb_cc], target_iso, media_type="tvshow", display_country=self.cert_country
                )
                if mapped:
                    return mapped
        return ""

    def _extract_trailer_url(self, data):
        videos = ((data or {}).get("videos") or {}).get("results") or []
        if not videos:
            return ""
        yt = [
            v for v in videos
            if (v.get("site") or "").strip().lower() == "youtube" and (v.get("key") or "").strip()
        ]
        if not yt:
            return ""

        pref_langs = []
        for l in (self.language, self.fallback_language, "en"):
            if l:
                short = l.split("-")[0].lower()
                if short and short not in pref_langs:
                    pref_langs.append(short)

        def _score(v):
            vtype = (v.get("type") or "").strip().lower()
            type_rank = 0 if vtype == "trailer" else (1 if vtype == "teaser" else 2)
            official_rank = 0 if v.get("official") else 1
            vlang = (v.get("iso_639_1") or "").strip().lower()
            lang_rank = pref_langs.index(vlang) if vlang in pref_langs else len(pref_langs)
            return (type_rank, official_rank, lang_rank)

        yt.sort(key=_score)
        best_key = yt[0]["key"].strip()
        return "plugin://plugin.video.youtube/play/?video_id={}".format(best_key)

    def _parse_episode_dict(self, ep_data):
        if not isinstance(ep_data, dict):
            return None
        runtime_min = ep_data.get("runtime") or 0
        crew_src = (ep_data.get("crew") or []) + ((ep_data.get("credits") or {}).get("crew") or [])
        directors, writers = self._extract_crew(crew_src)
        guest_stars = ep_data.get("guest_stars") or ((ep_data.get("credits") or {}).get("guest_stars") or [])
        raw_name = (ep_data.get("name") or "").strip()
        return {
            "title": "" if is_placeholder_episode_title(raw_name) else raw_name,
            "plot": (ep_data.get("overview") or "").strip(),
            "runtime_sec": str(int(runtime_min) * 60) if runtime_min else "",
            "cast": self._extract_cast({"cast": guest_stars}, limit=10),
            "directors": directors,
            "writers": writers,
            "art": self._extract_artwork(ep_data, media_type="episode"),
        }

    def _get_season_raw(self, tmdb_id, season_num):
        base_ep = "tv/{}/season/{}".format(tmdb_id, int(season_num))
        ep = "{}?append_to_response=credits,images,translations&include_image_language={}".format(
            base_ep, self._image_lang_param()
        )
        return base_ep, self._request_json(ep)

    def get_season_details(self, tmdb_id, season_num):
        if not tmdb_id or season_num is None:
            return None
        base_ep, data = self._get_season_raw(tmdb_id, season_num)
        if not isinstance(data, dict):
            return None
        name = self._pick_with_fallback(data.get("name"), data, "name", base_endpoint=base_ep)
        plot = self._pick_with_fallback(data.get("overview"), data, "overview", base_endpoint=base_ep)
        return {
            "name": name,
            "plot": plot,
            "art": self._extract_artwork(data, media_type="season"),
        }

    def _extract_keywords(self, data, limit=10):
        kw_block = (data or {}).get("keywords") or {}
        raw_list = kw_block.get("keywords") or kw_block.get("results") or []
        out = []
        seen = set()
        for item in raw_list:
            name = (item.get("name") or "").strip() if isinstance(item, dict) else ""
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
                if len(out) >= limit:
                    break
        return out

    def get_movie_details(self, tmdb_id):
        if not tmdb_id:
            return None
        base_ep = "movie/{}".format(tmdb_id)
        ep = "{}?append_to_response=credits,release_dates,images,translations,videos,external_ids,keywords&include_image_language={}".format(
            base_ep, self._image_lang_param()
        )
        data = self._request_json(ep)
        if not isinstance(data, dict):
            return None
        runtime_min = data.get("runtime") or 0
        genres = [g["name"].strip() for g in (data.get("genres") or []) if g.get("name")]
        studios = [p["name"].strip() for p in (data.get("production_companies") or []) if p.get("name")]
        countries = [c["name"].strip() for c in (data.get("production_countries") or []) if c.get("name")]
        credits = data.get("credits") or {}
        directors, writers = self._extract_crew(credits.get("crew"))
        coll = data.get("belongs_to_collection") or {}
        ext_ids = data.get("external_ids") or {}
        imdb_id = (data.get("imdb_id") or ext_ids.get("imdb_id") or "").strip()
        return {
            "plot": self._pick_with_fallback(data.get("overview"), data, "overview", base_endpoint=base_ep),
            "tagline": self._pick_with_fallback(data.get("tagline"), data, "tagline", base_endpoint=base_ep),
            "original_title": (data.get("original_title") or "").strip(),
            "premiered": (data.get("release_date") or "").strip(),
            "runtime_sec": str(int(runtime_min) * 60) if runtime_min else "",
            "mpaa": self._extract_movie_mpaa(data),
            "genres": genres,
            "studios": studios,
            "countries": countries,
            "tags": self._extract_keywords(data),
            "trailer": self._extract_trailer_url(data),
            "cast": self._extract_cast(credits),
            "directors": directors,
            "writers": writers,
            "art": self._extract_artwork(data, media_type="movie"),
            "collection_id": str(coll["id"]) if coll.get("id") else "",
            "collection_name": (coll.get("name") or "").strip(),
            "imdb_id": imdb_id,
        }

    def get_collection_details(self, collection_id):
        if not collection_id:
            return None
        base_ep = "collection/{}".format(collection_id)
        ep = "{}?append_to_response=images,translations&include_image_language={}".format(
            base_ep, self._image_lang_param()
        )
        data = self._request_json(ep)
        if not isinstance(data, dict):
            return None
        return {
            "name": self._pick_with_fallback(data.get("name"), data, "name", base_endpoint=base_ep),
            "overview": self._pick_with_fallback(data.get("overview"), data, "overview", base_endpoint=base_ep),
            "art": self._extract_artwork(data, media_type="set"),
        }

    def get_tvshow_details(self, tmdb_id):
        if not tmdb_id:
            return None
        base_ep = "tv/{}".format(tmdb_id)
        ep = "{}?append_to_response=credits,content_ratings,images,translations,external_ids,keywords&include_image_language={}".format(
            base_ep, self._image_lang_param()
        )
        data = self._request_json(ep)
        if not isinstance(data, dict):
            return None
        genres = [g["name"].strip() for g in (data.get("genres") or []) if g.get("name")]
        studios = [n["name"].strip() for n in (data.get("networks") or []) if n.get("name")]
        if not studios:
            studios = [p["name"].strip() for p in (data.get("production_companies") or []) if p.get("name")]
        ext_ids = data.get("external_ids") or {}
        imdb_id = (ext_ids.get("imdb_id") or "").strip()
        raw_tvdb = ext_ids.get("tvdb_id")
        tvdb_id = str(raw_tvdb).strip() if raw_tvdb not in (None, "", 0, "0") else ""
        return {
            "plot": self._pick_with_fallback(data.get("overview"), data, "overview", base_endpoint=base_ep),
            "mpaa": self._extract_tv_mpaa(data),
            "status": (data.get("status") or "").strip(),
            "premiered": (data.get("first_air_date") or "").strip(),
            "genres": genres,
            "studios": studios,
            "tags": self._extract_keywords(data),
            "cast": self._extract_cast(data.get("credits")),
            "art": self._extract_artwork(data, media_type="tvshow"),
            "imdb_id": imdb_id,
            "tvdb_id": tvdb_id,
        }

    def get_episode_details(self, show_tmdb_id, season_num, episode_num):
        if not show_tmdb_id or season_num is None or episode_num is None:
            return None
        s_int = int(season_num)
        e_int = int(episode_num)

        # 1. Batch optimization: pull episode from cached season payload (1 request per season!)
        _, season_data = self._get_season_raw(show_tmdb_id, s_int)
        if isinstance(season_data, dict) and isinstance(season_data.get("episodes"), list):
            matched_ep = next(
                (ep for ep in season_data["episodes"] if ep.get("episode_number") == e_int),
                None
            )
            if matched_ep is not None:
                parsed = self._parse_episode_dict(matched_ep)
                # Only hit individual episode endpoint if fallback language is needed for missing text
                needs_fb = self._has_distinct_fallback_lang() and (
                    not parsed.get("plot") or not parsed.get("title")
                )
                if not needs_fb:
                    return parsed

        # 2. Individual episode fallback (when episodes array absent or per-episode translation needed)
        base_ep = "tv/{}/season/{}/episode/{}".format(show_tmdb_id, s_int, e_int)
        ep = "{}?append_to_response=credits,images,translations&include_image_language={}".format(
            base_ep, self._image_lang_param()
        )
        data = self._request_json(ep)
        if not isinstance(data, dict):
            return None
        parsed = self._parse_episode_dict(data)
        title = self._pick_with_fallback(
            data.get("name"), data, "name", base_endpoint=base_ep, reject_placeholder_ep=True
        )
        parsed["title"] = "" if is_placeholder_episode_title(title) else title
        parsed["plot"] = self._pick_with_fallback(data.get("overview"), data, "overview", base_endpoint=base_ep)
        return parsed
