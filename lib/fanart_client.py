# -*- coding: utf-8 -*-
"""
Optional Fanart.tv client for enriching missing clearlogos, posters, and fanart.
Reads user `fanart_api_key` or TMDbHelper's `fanarttv_clientkey` if configured.
Capped at 19 req/s (20 req/s - 5% safety margin).
"""
import json
import threading
import urllib.request
import urllib.parse
import urllib.error
from lib.kodi_compat import is_kodi, log
from lib.tmdbhelper_client import RateLimiter

FANART_SAFE_RPS = 19
# Public project key pattern; works alongside optional personal client_key
FANART_PROJECT_KEY = "f8c3a50b12e4b019e2d8a642c734f799"


class FanartTVClient:
    def __init__(self, api_key="", language="en"):
        self._explicit_key = (api_key or "").strip()
        self._resolved_key = None
        self.language = (language or "en").split("-")[0].lower()
        self._cache = {}
        self._lock = threading.Lock()
        self._rate_limiter = RateLimiter(max_requests=FANART_SAFE_RPS, window_seconds=1.0)

    def _get_client_key(self):
        if self._explicit_key:
            return self._explicit_key
        if self._resolved_key is not None:
            return self._resolved_key
        key = ""
        if is_kodi():
            try:
                import xbmcaddon
                tmdbh = xbmcaddon.Addon("plugin.video.themoviedb.helper")
                key = (tmdbh.getSetting("fanarttv_clientkey") or "").strip()
            except Exception:
                key = ""
        self._resolved_key = key
        return key

    def is_available(self):
        return bool(self._get_client_key())

    def _pick_best_url(self, items):
        if not items or not isinstance(items, list):
            return ""
        for lang_target in (self.language, "en", "00", ""):
            for it in items:
                if (it.get("lang") or "").lower() == lang_target and it.get("url"):
                    return it["url"]
        return items[0].get("url", "") if items else ""

    def _fetch(self, section, media_id):
        client_key = self._get_client_key()
        if not client_key or not media_id:
            return None
        cache_key = (section, str(media_id))
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]

        url = "https://webservice.fanart.tv/v3/{}/{}?api_key={}&client_key={}".format(
            section,
            urllib.parse.quote(str(media_id)),
            urllib.parse.quote(FANART_PROJECT_KEY),
            urllib.parse.quote(client_key),
        )
        result = None
        try:
            self._rate_limiter.acquire()
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log("Fanart.tv HTTP {}: {}".format(e.code, e.reason), "debug")
        except Exception as e:
            log("Fanart.tv request failed: {}".format(e), "debug")

        with self._lock:
            self._cache[cache_key] = result
        return result

    def _pick_best_season_url(self, items, season_num):
        if not items or not isinstance(items, list):
            return ""
        target = str(int(season_num))
        scoped = [it for it in items if str(it.get("season", "")).strip() == target]
        return self._pick_best_url(scoped)

    def _add_numbered_and_keyart(self, art, posters, backgrounds):
        if posters and isinstance(posters, list):
            textless = next(
                (it.get("url") for it in posters if (it.get("lang") or "").lower() in ("00", "") and it.get("url")),
                ""
            )
            if textless:
                art["keyart"] = textless
        if backgrounds and isinstance(backgrounds, list):
            for idx, bg in enumerate([it.get("url") for it in backgrounds if it.get("url")][:9], 1):
                art["fanart{}".format(idx)] = bg

    def get_movie_art(self, tmdb_or_imdb_id):
        data = self._fetch("movies", tmdb_or_imdb_id)
        if not isinstance(data, dict):
            return {}
        art = {}
        mapping = [
            ("clearlogo", data.get("hdmovielogo") or data.get("movielogo")),
            ("poster", data.get("movieposter")),
            ("fanart", data.get("moviebackground")),
            ("clearart", data.get("hdmovieclearart") or data.get("movieart")),
            ("banner", data.get("moviebanner")),
            ("landscape", data.get("moviethumb")),
            ("discart", data.get("moviedisc")),
        ]
        for art_key, items in mapping:
            url = self._pick_best_url(items)
            if url:
                art[art_key] = url
        self._add_numbered_and_keyart(art, data.get("movieposter"), data.get("moviebackground"))
        return art

    def get_tvshow_art(self, tvdb_id):
        data = self._fetch("tv", tvdb_id)
        if not isinstance(data, dict):
            return {}
        art = {}
        mapping = [
            ("clearlogo", data.get("hdtvlogo") or data.get("clearlogo")),
            ("poster", data.get("tvposter")),
            ("fanart", data.get("showbackground")),
            ("clearart", data.get("hdclearart") or data.get("clearart")),
            ("banner", data.get("tvbanner")),
            ("landscape", data.get("tvthumb")),
            ("characterart", data.get("characterart")),
        ]
        for art_key, items in mapping:
            url = self._pick_best_url(items)
            if url:
                art[art_key] = url
        self._add_numbered_and_keyart(art, data.get("tvposter"), data.get("showbackground"))
        return art

    def get_season_art(self, tvdb_id, season_num):
        """Extract season-level artwork from the cached TV payload (zero extra API calls)."""
        if not tvdb_id or season_num is None:
            return {}
        data = self._fetch("tv", tvdb_id)
        if not isinstance(data, dict):
            return {}
        art = {}
        mapping = [
            ("poster", data.get("seasonposter")),
            ("banner", data.get("seasonbanner")),
            ("landscape", data.get("seasonthumb")),
        ]
        for art_key, items in mapping:
            url = self._pick_best_season_url(items, season_num)
            if url:
                art[art_key] = url
        return art
