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

    def get_movie_art(self, tmdb_or_imdb_id):
        data = self._fetch("movies", tmdb_or_imdb_id)
        if not isinstance(data, dict):
            return {}
        art = {}
        logo = self._pick_best_url(data.get("hdmovielogo") or data.get("movielogo"))
        poster = self._pick_best_url(data.get("movieposter"))
        fanart = self._pick_best_url(data.get("moviebackground"))
        if logo:
            art["clearlogo"] = logo
        if poster:
            art["poster"] = poster
        if fanart:
            art["fanart"] = fanart
        return art

    def get_tvshow_art(self, tvdb_id):
        data = self._fetch("tv", tvdb_id)
        if not isinstance(data, dict):
            return {}
        art = {}
        logo = self._pick_best_url(data.get("hdtvlogo") or data.get("clearlogo"))
        poster = self._pick_best_url(data.get("tvposter"))
        fanart = self._pick_best_url(data.get("showbackground"))
        if logo:
            art["clearlogo"] = logo
        if poster:
            art["poster"] = poster
        if fanart:
            art["fanart"] = fanart
        return art
