# -*- coding: utf-8 -*-
"""
Library path / source exclusion helper for Metadata Updatarr.
Allows users to exclude specific folders or sources (e.g. Home Videos, Sports, Anime)
via settings (`excluded_paths`) and/or `excluded_paths.json` in addon_data.
"""
import os
import re
import json
from lib.kodi_compat import translate_path, make_dirs, log


def _norm_path(p):
    if not p:
        return ""
    return p.strip().replace("\\", "/").rstrip("/").lower()


def get_excluded_paths_file():
    addon_data = translate_path("special://profile/addon_data/script.metadata.updatarr/")
    return os.path.join(addon_data, "excluded_paths.json")


def load_saved_excluded_paths():
    path = get_excluded_paths_file()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except Exception as e:
        log("Could not read excluded_paths.json: {}".format(e), "debug")
    return []


def save_excluded_paths(paths_list):
    path = get_excluded_paths_file()
    try:
        make_dirs(os.path.dirname(path))
        cleaned = []
        seen = set()
        for p in paths_list:
            s = str(p).strip()
            k = _norm_path(s)
            if s and k not in seen:
                cleaned.append(s)
                seen.add(k)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2)
        return True
    except Exception as e:
        log("Could not save excluded_paths.json: {}".format(e), "warning")
        return False


def get_exclusion_tokens(settings=None):
    """Combine semicolon/pipe/newline-separated setting tokens + saved excluded_paths.json."""
    tokens = []
    raw_setting = getattr(settings, "excluded_paths", "") if settings is not None else ""
    if raw_setting:
        for part in re.split(r"[;|\n]+", raw_setting):
            norm = _norm_path(part)
            if norm:
                tokens.append(norm)

    for saved in load_saved_excluded_paths():
        norm = _norm_path(saved)
        if norm and norm not in tokens:
            tokens.append(norm)
    return tokens


def is_path_excluded(media_path, settings=None, precomputed_tokens=None):
    """
    Return True if `media_path` matches any configured exclusion prefix or folder segment.
    """
    if not media_path:
        return False
    tokens = precomputed_tokens if precomputed_tokens is not None else get_exclusion_tokens(settings)
    if not tokens:
        return False

    norm = _norm_path(media_path)
    segments = [seg for seg in norm.split("/") if seg]

    for tok in tokens:
        if "/" in tok or ":" in tok:
            # Path prefix or substring match on boundary
            if norm == tok or norm.startswith(tok + "/") or ("/" + tok + "/") in ("/" + norm + "/"):
                return True
        else:
            # Folder name match (exact folder segment)
            if tok in segments:
                return True
    return False
