# -*- coding: utf-8 -*-
"""
Safe sidecar `.nfo` writer / exporter for Metadata Updatarr.
Updates existing XML sidecar `.nfo` files in-place (or creates clean new ones) with
enriched metadata from Kodi's video database without wiping custom user tags such as
`<playcount>`, `<watched>`, `<dateadded>`, `<edition>`, `<videoassettitle>`, or `<fileinfo>`.
"""
import os
import xml.etree.ElementTree as ET
from lib.kodi_compat import file_exists, read_text_file, write_text_file, log
from lib.nfo_parser import clear_nfo_cache
from lib.path_filter import get_exclusion_tokens, is_path_excluded
from lib.audit_manager import AuditManager


def _indent_xml(elem, level=0):
    """Pretty-print ElementTree in-place (compatible with Python 3.8+)."""
    if hasattr(ET, "indent"):
        ET.indent(elem, space="  ")
        return
    i = "\n" + level * "  "
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = i + "  "
        if not elem.tail or not elem.tail.strip():
            elem.tail = i
        for child in elem:
            _indent_xml(child, level + 1)
        if not child.tail or not child.tail.strip():
            child.tail = i
    else:
        if level and (not elem.tail or not elem.tail.strip()):
            elem.tail = i


def _set_scalar_tag(root, tag_name, value, overwrite=False):
    val = str(value or "").strip()
    if not val:
        return False
    el = root.find(tag_name)
    if el is not None:
        cur = (el.text or "").strip()
        if cur and not overwrite:
            return False
        if cur == val:
            return False
        el.text = val
        return True
    new_el = ET.SubElement(root, tag_name)
    new_el.text = val
    return True


def _set_list_tags(root, tag_name, values, overwrite=False):
    clean_vals = [str(v).strip() for v in (values or []) if str(v).strip()]
    if not clean_vals:
        return False
    existing = root.findall(tag_name)
    existing_texts = [(el.text or "").strip() for el in existing if (el.text or "").strip()]
    if existing_texts and not overwrite:
        return False
    if existing_texts == clean_vals:
        return False
    for el in existing:
        root.remove(el)
    for v in clean_vals:
        sub = ET.SubElement(root, tag_name)
        sub.text = v
    return True


def update_nfo_xml(existing_xml, root_tag, data, overwrite_existing_tags=False):
    """
    Merge `data` dict into `existing_xml` (or a fresh `<root_tag>` document) while preserving
    any untouched user XML elements. Returns `(xml_string, list_of_written_field_names)`.
    """
    root = None
    if existing_xml and existing_xml.strip():
        try:
            root = ET.fromstring(existing_xml)
        except Exception as e:
            log("Existing NFO XML malformed ({}); skipping destructive overwrite.".format(e), "warning")
            return None, []
    if root is None:
        root = ET.Element(root_tag)

    written = []

    scalar_map = [
        ("title", "title"),
        ("originaltitle", "originaltitle"),
        ("plot", "plot"),
        ("tagline", "tagline"),
        ("mpaa", "mpaa"),
        ("premiered", "premiered"),
        ("aired", "aired"),
        ("status", "status"),
        ("runtime_min", "runtime"),
        ("trailer", "trailer"),
    ]
    for data_key, tag_name in scalar_map:
        if data.get(data_key):
            if _set_scalar_tag(root, tag_name, data[data_key], overwrite=overwrite_existing_tags):
                written.append(tag_name)

    # Movie set block <set><name>...</name><overview>...</overview></set>
    if data.get("set_name"):
        set_el = root.find("set")
        if set_el is None:
            set_el = ET.SubElement(root, "set")
            n_el = ET.SubElement(set_el, "name")
            n_el.text = data["set_name"]
            if data.get("set_overview"):
                o_el = ET.SubElement(set_el, "overview")
                o_el.text = data["set_overview"]
            written.append("set")
        else:
            changed_set = False
            n_el = set_el.find("name")
            if n_el is None:
                cur_txt = (set_el.text or "").strip()
                if not cur_txt or overwrite_existing_tags:
                    set_el.text = None
                    n_el = ET.SubElement(set_el, "name")
                    n_el.text = data["set_name"]
                    changed_set = True
            elif (not (n_el.text or "").strip() or overwrite_existing_tags) and (n_el.text or "").strip() != data["set_name"]:
                n_el.text = data["set_name"]
                changed_set = True
            if data.get("set_overview"):
                o_el = set_el.find("overview")
                if o_el is None:
                    o_el = ET.SubElement(set_el, "overview")
                    o_el.text = data["set_overview"]
                    changed_set = True
                elif (not (o_el.text or "").strip() or overwrite_existing_tags) and (o_el.text or "").strip() != data["set_overview"]:
                    o_el.text = data["set_overview"]
                    changed_set = True
            if changed_set:
                written.append("set")

    # Multi-value text lists
    list_map = [
        ("genres", "genre"),
        ("studios", "studio"),
        ("countries", "country"),
        ("tags", "tag"),
        ("directors", "director"),
        ("writers", "credits"),
    ]
    for data_key, tag_name in list_map:
        if data.get(data_key):
            if _set_list_tags(root, tag_name, data[data_key], overwrite=overwrite_existing_tags):
                written.append(data_key)

    # UniqueIDs (<uniqueid type="tmdb">...</uniqueid>)
    uids = data.get("uniqueids") or {}
    if uids:
        existing_uids = {(el.get("type") or "").strip().lower(): el for el in root.findall("uniqueid")}
        uid_changed = False
        for utype, uval in sorted(uids.items()):
            ut = utype.strip().lower()
            uv = str(uval or "").strip()
            if not ut or not uv:
                continue
            if ut in existing_uids:
                cur = (existing_uids[ut].text or "").strip()
                if (not cur or overwrite_existing_tags) and cur != uv:
                    existing_uids[ut].text = uv
                    uid_changed = True
            else:
                uel = ET.SubElement(root, "uniqueid", {"type": ut})
                uel.text = uv
                uid_changed = True
        if uid_changed:
            written.append("uniqueid")

    # Cast (<actor><name>...</name><role>...</role><order>...</order><thumb>...</thumb></actor>)
    cast = data.get("cast") or []
    if cast:
        existing_actors = root.findall("actor")
        if (not existing_actors) or overwrite_existing_tags:
            for ael in existing_actors:
                root.remove(ael)
            for idx, act in enumerate(cast):
                name = (act.get("name") or "").strip()
                if not name:
                    continue
                ael = ET.SubElement(root, "actor")
                ET.SubElement(ael, "name").text = name
                if act.get("role"):
                    ET.SubElement(ael, "role").text = str(act["role"]).strip()
                ET.SubElement(ael, "order").text = str(act.get("order", idx))
                if act.get("thumb"):
                    ET.SubElement(ael, "thumb").text = str(act["thumb"]).strip()
            written.append("cast")

    # Artwork (<thumb aspect="..."> and <fanart><thumb>...</thumb></fanart>)
    art = data.get("art") or {}
    if art:
        art_changed = False
        existing_thumbs = {}
        for th in root.findall("thumb"):
            asp = (th.get("aspect") or ("thumb" if root_tag == "episodedetails" else "poster")).strip().lower()
            if (th.text or "").strip():
                existing_thumbs.setdefault(asp, th)

        for atype, aurl in sorted(art.items()):
            at = atype.strip().lower()
            au = (aurl or "").strip()
            if not au or au.startswith("image://"):
                continue
            if at == "fanart":
                fa_el = root.find("fanart")
                cur_fa = None
                if fa_el is not None:
                    cur_fa = fa_el.find("thumb")
                if cur_fa is not None and (cur_fa.text or "").strip():
                    if overwrite_existing_tags and (cur_fa.text or "").strip() != au:
                        cur_fa.text = au
                        art_changed = True
                else:
                    if fa_el is None:
                        fa_el = ET.SubElement(root, "fanart")
                    ET.SubElement(fa_el, "thumb").text = au
                    art_changed = True
            else:
                if at in existing_thumbs:
                    cur_u = (existing_thumbs[at].text or "").strip()
                    if overwrite_existing_tags and cur_u != au:
                        existing_thumbs[at].text = au
                        art_changed = True
                else:
                    if root_tag == "episodedetails" and at == "thumb":
                        ET.SubElement(root, "thumb").text = au
                    else:
                        ET.SubElement(root, "thumb", {"aspect": at}).text = au
                    art_changed = True
        if art_changed:
            written.append("art")

    # TV show season names/plots (<namedseason number="1"> and <season number="1"><plot>...</plot></season>)
    seasons = data.get("seasons") or []
    if root_tag == "tvshow" and seasons:
        ns_map = {str(el.get("number")): el for el in root.findall("namedseason") if el.get("number") is not None}
        sp_map = {str(el.get("number")): el for el in root.findall("season") if el.get("number") is not None}
        sea_changed = False
        for s in seasons:
            snum = str(s["season"])
            sname = (s.get("name") or "").strip()
            splot = (s.get("plot") or "").strip()
            if sname:
                if snum in ns_map:
                    cur = (ns_map[snum].text or "").strip()
                    if (not cur or overwrite_existing_tags) and cur != sname:
                        ns_map[snum].text = sname
                        sea_changed = True
                else:
                    nsel = ET.SubElement(root, "namedseason", {"number": snum})
                    nsel.text = sname
                    sea_changed = True
            if splot:
                sel = sp_map.get(snum)
                if sel is None:
                    sel = ET.SubElement(root, "season", {"number": snum})
                    ET.SubElement(sel, "plot").text = splot
                    sea_changed = True
                else:
                    pel = sel.find("plot")
                    if pel is None:
                        ET.SubElement(sel, "plot").text = splot
                        sea_changed = True
                    elif (not (pel.text or "").strip() or overwrite_existing_tags) and (pel.text or "").strip() != splot:
                        pel.text = splot
                        sea_changed = True
        if sea_changed:
            written.append("seasons")

    if not written:
        return None, []

    _indent_xml(root)
    body = ET.tostring(root, encoding="unicode")
    xml_out = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body.strip() + "\n"
    return xml_out, written


def _table_columns(adapter, table_name):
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


def _load_item_nfo_payload(adapter, media_type, media_id):
    """Query Kodi DB for one movie, tvshow, or episode and build `(nfo_path, root_tag, label, data)`."""
    tables = set(adapter.get_tables())
    mtype = (media_type or "").strip().lower()
    mid = int(media_id)

    def _linked_names(link_tbl, entity_tbl, id_col):
        if link_tbl not in tables or entity_tbl not in tables:
            return []
        rows = adapter.query(
            "SELECT e.name FROM {} l JOIN {} e ON l.{} = e.{} WHERE l.media_id = %s AND l.media_type = %s".format(
                link_tbl, entity_tbl, id_col, id_col
            ),
            (mid, mtype)
        )
        return [r["name"].strip() for r in rows if r.get("name") and r["name"].strip()]

    def _linked_cast():
        if "actor_link" not in tables or "actor" not in tables:
            return []
        rows = adapter.query(
            "SELECT a.name, a.art_urls, l.role, l.cast_order "
            "FROM actor_link l JOIN actor a ON l.actor_id = a.actor_id "
            "WHERE l.media_id = %s AND l.media_type = %s ORDER BY l.cast_order ASC",
            (mid, mtype)
        )
        out = []
        for idx, r in enumerate(rows):
            name = (r.get("name") or "").strip()
            if not name:
                continue
            thumb = ""
            raw_art = (r.get("art_urls") or "").strip()
            if "<thumb>" in raw_art and "</thumb>" in raw_art:
                thumb = raw_art.split("<thumb>", 1)[1].split("</thumb>", 1)[0].strip()
            out.append({
                "name": name,
                "role": (r.get("role") or "").strip(),
                "order": r.get("cast_order") if r.get("cast_order") is not None else idx,
                "thumb": thumb,
            })
        return out

    def _linked_art():
        if "art" not in tables:
            return {}
        rows = adapter.query(
            "SELECT type, url FROM art WHERE media_id = %s AND media_type = %s",
            (mid, mtype)
        )
        return {
            (r.get("type") or "").strip().lower(): (r.get("url") or "").strip()
            for r in rows if (r.get("type") and r.get("url"))
        }

    def _linked_uids():
        if "uniqueid" not in tables:
            return {}
        rows = adapter.query(
            "SELECT type, value FROM uniqueid WHERE media_id = %s AND media_type = %s",
            (mid, mtype)
        )
        return {
            (r.get("type") or "").strip().lower(): (r.get("value") or "").strip()
            for r in rows if (r.get("type") and r.get("value"))
        }

    if mtype == "movie" and "movie" in tables:
        mcols = _table_columns(adapter, "movie")
        opt = []
        for col in ("c06", "c15", "c16", "c19", "c21", "premiered", "idSet"):
            if col in mcols:
                opt.append("m.{}".format(col))
        opt_sql = (", " + ", ".join(opt)) if opt else ""
        rows = adapter.query(
            "SELECT m.idMovie, m.c00, m.c01, m.c03, m.c11, m.c12, m.c14, m.c18 {}, f.strFilename, p.strPath "
            "FROM movie m JOIN files f ON m.idFile = f.idFile JOIN path p ON f.idPath = p.idPath "
            "WHERE m.idMovie = %s".format(opt_sql),
            (mid,)
        )
        if not rows:
            return None, None, None, None
        r = rows[0]
        base_folder = (r.get("strPath") or "").rstrip("/\\") + "/"
        fname = r.get("strFilename") or ""
        if not base_folder.strip("/") or not fname:
            return None, None, r.get("c00") or "Movie", None
        sidecar = base_folder + os.path.splitext(fname)[0] + ".nfo"
        movie_nfo = base_folder + "movie.nfo"
        nfo_path = sidecar if (file_exists(sidecar) or not file_exists(movie_nfo)) else movie_nfo

        rt_sec = str(r.get("c11") or "").strip()
        rt_min = str(int(rt_sec) // 60) if (rt_sec.isdigit() and int(rt_sec) >= 60) else ""
        set_name, set_overview = "", ""
        if r.get("idSet") and "sets" in tables:
            scols = _table_columns(adapter, "sets")
            s_sel = "strSet, strOverview" if "strOverview" in scols else "strSet, '' AS strOverview"
            srows = adapter.query("SELECT {} FROM sets WHERE idSet = %s".format(s_sel), (r["idSet"],))
            if srows:
                set_name = (srows[0].get("strSet") or "").strip()
                set_overview = (srows[0].get("strOverview") or "").strip()

        genres = _linked_names("genre_link", "genre", "genre_id") or [
            g.strip() for g in (r.get("c14") or "").split("/") if g.strip()
        ]
        studios = _linked_names("studio_link", "studio", "studio_id") or [
            s.strip() for s in (r.get("c18") or "").split("/") if s.strip()
        ]
        countries = _linked_names("country_link", "country", "country_id") or [
            c.strip() for c in (r.get("c21") or "").split("/") if c.strip()
        ]
        directors = _linked_names("director_link", "actor", "actor_id") or [
            d.strip() for d in (r.get("c15") or "").split("/") if d.strip()
        ]
        writers = _linked_names("writer_link", "actor", "actor_id") or [
            w.strip() for w in (r.get("c06") or "").split("/") if w.strip()
        ]
        data = {
            "title": (r.get("c00") or "").strip(),
            "originaltitle": (r.get("c16") or "").strip(),
            "plot": (r.get("c01") or "").strip(),
            "tagline": (r.get("c03") or "").strip(),
            "mpaa": (r.get("c12") or "").strip(),
            "premiered": (r.get("premiered") or "").strip(),
            "runtime_min": rt_min,
            "trailer": (r.get("c19") or "").strip(),
            "set_name": set_name,
            "set_overview": set_overview,
            "genres": genres,
            "studios": studios,
            "countries": countries,
            "tags": _linked_names("tag_link", "tag", "tag_id"),
            "directors": directors,
            "writers": writers,
            "cast": _linked_cast(),
            "art": _linked_art(),
            "uniqueids": _linked_uids(),
        }
        return nfo_path, "movie", data["title"] or fname, data

    if mtype == "tvshow" and "tvshow" in tables:
        tcols = _table_columns(adapter, "tvshow")
        opt = []
        for col in ("c05", "c15"):
            if col in tcols:
                opt.append("t.{}".format(col))
        opt_sql = (", " + ", ".join(opt)) if opt else ""
        grp_cols = "t.idShow, t.c00, t.c01, t.c08, t.c13, t.c14" + opt_sql
        rows = adapter.query(
            "SELECT t.idShow, t.c00, t.c01, t.c08, t.c13, t.c14 {}, MIN(p.strPath) AS show_path "
            "FROM tvshow t LEFT JOIN tvshowlinkpath tlp ON tlp.idShow = t.idShow "
            "LEFT JOIN path p ON tlp.idPath = p.idPath "
            "WHERE t.idShow = %s GROUP BY {}".format(opt_sql, grp_cols),
            (mid,)
        )
        if not rows:
            return None, None, None, None
        r = rows[0]
        show_path = (r.get("show_path") or "").rstrip("/\\")
        if not show_path:
            return None, None, r.get("c00") or "TV Show", None
        nfo_path = show_path + "/tvshow.nfo"

        seasons = []
        if "seasons" in tables:
            srows = adapter.query(
                "SELECT season, name, plot FROM seasons WHERE idShow = %s AND season >= 0 ORDER BY season ASC",
                (mid,)
            )
            seasons = [
                {"season": sr["season"], "name": (sr.get("name") or "").strip(), "plot": (sr.get("plot") or "").strip()}
                for sr in srows if (sr.get("name") or sr.get("plot"))
            ]

        genres = _linked_names("genre_link", "genre", "genre_id") or [
            g.strip() for g in (r.get("c08") or "").split("/") if g.strip()
        ]
        studios = _linked_names("studio_link", "studio", "studio_id") or [
            s.strip() for s in (r.get("c14") or "").split("/") if s.strip()
        ]
        data = {
            "title": (r.get("c00") or "").strip(),
            "plot": (r.get("c01") or "").strip(),
            "premiered": (r.get("c05") or "").strip(),
            "mpaa": (r.get("c13") or "").strip(),
            "status": (r.get("c15") or "").strip(),
            "genres": genres,
            "studios": studios,
            "tags": _linked_names("tag_link", "tag", "tag_id"),
            "cast": _linked_cast(),
            "art": _linked_art(),
            "uniqueids": _linked_uids(),
            "seasons": seasons,
        }
        return nfo_path, "tvshow", data["title"] or "TV Show", data

    if mtype == "episode" and "episode" in tables:
        ecols = _table_columns(adapter, "episode")
        opt = []
        for col in ("c04", "c05", "c10"):
            if col in ecols:
                opt.append("e.{}".format(col))
        opt_sql = (", " + ", ".join(opt)) if opt else ""
        rows = adapter.query(
            "SELECT e.idEpisode, e.c00, e.c01, e.c09, e.c12, e.c13 {}, f.strFilename, p.strPath "
            "FROM episode e JOIN files f ON e.idFile = f.idFile JOIN path p ON f.idPath = p.idPath "
            "WHERE e.idEpisode = %s".format(opt_sql),
            (mid,)
        )
        if not rows:
            return None, None, None, None
        r = rows[0]
        base_folder = (r.get("strPath") or "").rstrip("/\\") + "/"
        fname = r.get("strFilename") or ""
        if not base_folder.strip("/") or not fname:
            return None, None, r.get("c00") or "Episode", None
        nfo_path = base_folder + os.path.splitext(fname)[0] + ".nfo"

        rt_sec = str(r.get("c09") or "").strip()
        rt_min = str(int(rt_sec) // 60) if (rt_sec.isdigit() and int(rt_sec) >= 60) else ""
        directors = _linked_names("director_link", "actor", "actor_id") or [
            d.strip() for d in (r.get("c10") or "").split("/") if d.strip()
        ]
        writers = _linked_names("writer_link", "actor", "actor_id") or [
            w.strip() for w in (r.get("c04") or "").split("/") if w.strip()
        ]
        data = {
            "title": (r.get("c00") or "").strip(),
            "plot": (r.get("c01") or "").strip(),
            "aired": (r.get("c05") or "").strip(),
            "runtime_min": rt_min,
            "directors": directors,
            "writers": writers,
            "cast": _linked_cast(),
            "art": _linked_art(),
            "uniqueids": _linked_uids(),
        }
        return nfo_path, "episodedetails", data["title"] or fname, data

    return None, None, None, None


def export_item_nfo(adapter, media_type, media_id, overwrite_existing_tags=False, dry_run=False):
    """Export one movie, TV show, or episode's DB metadata safely into its sidecar `.nfo` file."""
    nfo_path, root_tag, label, data = _load_item_nfo_payload(adapter, media_type, media_id)
    if not nfo_path or not data:
        return {"path": nfo_path or "", "label": label or "", "status": "skipped", "fields_written": [], "error": ""}

    existing_xml = ""
    if file_exists(nfo_path):
        try:
            existing_xml = read_text_file(nfo_path)
        except Exception as e:
            return {"path": nfo_path, "label": label, "status": "error", "fields_written": [], "error": str(e)}

    new_xml, written = update_nfo_xml(existing_xml, root_tag, data, overwrite_existing_tags=overwrite_existing_tags)
    if not written or not new_xml:
        return {"path": nfo_path, "label": label, "status": "unchanged", "fields_written": [], "error": ""}

    if not dry_run:
        try:
            write_text_file(nfo_path, new_xml)
            clear_nfo_cache(keep_shared=False)
        except Exception as e:
            return {"path": nfo_path, "label": label, "status": "error", "fields_written": [], "error": str(e)}

    return {"path": nfo_path, "label": label, "status": "written", "fields_written": written, "error": ""}


def export_library_nfos(
    adapter,
    settings=None,
    scope="audited",
    overwrite_existing_tags=False,
    dry_run=False,
    progress_callback=None
):
    """
    Bulk export metadata from Kodi DB to sidecar `.nfo` files.
    `scope`: 'audited' (items updated by Updatarr), 'movies', 'tvshows', or 'episodes'.
    Returns list of result dicts for items that were written or errored, plus total_checked.
    """
    tables = set(adapter.get_tables())
    excl_tokens = get_exclusion_tokens(settings)
    targets = []  # list of (media_type, media_id, path_for_filter)

    if scope == "audited":
        db_key = adapter.get_display_name() if hasattr(adapter, "get_display_name") else "default"
        audit_mgr = AuditManager(db_key)
        seen = set()
        for key, _entry in audit_mgr.list_recent_audits(limit=0):
            if ":" not in key:
                continue
            mt, _, mid_s = key.partition(":")
            if mt not in ("movie", "tvshow", "episode"):
                continue
            try:
                mid = int(mid_s)
            except ValueError:
                continue
            if (mt, mid) not in seen:
                seen.add((mt, mid))
                targets.append((mt, mid, ""))
    elif scope == "movies" and "movie" in tables:
        rows = adapter.query(
            "SELECT m.idMovie, p.strPath FROM movie m "
            "JOIN files f ON m.idFile = f.idFile JOIN path p ON f.idPath = p.idPath ORDER BY m.c00 ASC"
        )
        for r in rows:
            if not is_path_excluded(r.get("strPath"), precomputed_tokens=excl_tokens):
                targets.append(("movie", int(r["idMovie"]), r.get("strPath") or ""))
    elif scope == "tvshows" and "tvshow" in tables:
        rows = adapter.query(
            "SELECT t.idShow, t.c00, MIN(p.strPath) AS show_path FROM tvshow t "
            "LEFT JOIN tvshowlinkpath tlp ON tlp.idShow = t.idShow "
            "LEFT JOIN path p ON tlp.idPath = p.idPath GROUP BY t.idShow, t.c00 ORDER BY t.c00 ASC"
        )
        for r in rows:
            if not is_path_excluded(r.get("show_path"), precomputed_tokens=excl_tokens):
                targets.append(("tvshow", int(r["idShow"]), r.get("show_path") or ""))
    elif scope == "episodes" and "episode" in tables:
        rows = adapter.query(
            "SELECT e.idEpisode, p.strPath FROM episode e "
            "JOIN files f ON e.idFile = f.idFile JOIN path p ON f.idPath = p.idPath ORDER BY e.idShow, e.idEpisode ASC"
        )
        for r in rows:
            if not is_path_excluded(r.get("strPath"), precomputed_tokens=excl_tokens):
                targets.append(("episode", int(r["idEpisode"]), r.get("strPath") or ""))

    results = []
    total = len(targets)
    for idx, (mt, mid, _p) in enumerate(targets, 1):
        res = export_item_nfo(
            adapter, mt, mid, overwrite_existing_tags=overwrite_existing_tags, dry_run=dry_run
        )
        if res["status"] in ("written", "error"):
            res["media_type"] = mt
            res["media_id"] = mid
            results.append(res)
        if progress_callback and (idx % 10 == 0 or idx == total):
            if progress_callback(idx, total, res.get("label") or "{} #{}".format(mt, mid)) is False:
                break

    return results, total
