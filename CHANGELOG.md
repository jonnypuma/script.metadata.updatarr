# Changelog

All notable changes to **Metadata Updatarr** (`script.metadata.updatarr`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.5.4] - 2026-12-27

### Fixed
- **Suppress Toasts During Video Playback (`lib/kodi_compat.py`, `service.py`):** `show_notification()` now checks `xbmc.Player().isPlayingVideo()` and logs instead of showing a toast during playback, and `service.py` also guards its completion notification with `not is_video_playing()`.
- **Responsive Kodi Shutdown During Background Runs (`service.py`):** `run_silent_update()` now accepts `monitor` and passes `abortRequested()` cancellation callbacks to `VersionUpdater.scan_for_changes()`, `MetadataUpdater.scan_missing_metadata()`, and `scan_broken_artwork()`, aborting promptly between phases and MariaDB schemas.

### Changed
- **Metadata & Localization Cleanup (`addon.xml`, `resources/language/resource.language.en_gb/strings.po`):** Added `<news>` release highlights to `addon.xml` and removed unused string `#32072` from `strings.po`.

---

## [0.5.3] - 2026-12-17

### Removed
- **Quality-Based Version Naming (`lib/version_updater.py`, `lib/duplicate_grouper.py`, `lib/config.py`, `resources/settings.xml`):** Removed the `label_multiversion_quality` setting and quality-fallback version naming (`4K`, `4K DV/HDR`, `1080p`, etc.) when no edition is present in `.nfo` or filenames. Un-editioned items are left unchanged by the version scanner and default to `Standard Edition` when grouping duplicates. *(Quality parsing in `lib/default_version_manager.py` remains used only for ranking highest-quality default versions.)*

---

## [0.5.2] - 2026-12-08

### Added
- **Artwork Repair in Run All (`main.py`):** `run_all_updatarr()` (`Run All (Video Versions + Missing Metadata + Artwork Repair)`) now includes the broken artwork scanner and repair flow.
- **Local-First Artwork in Missing Metadata (`lib/metadata_updater.py`, `lib/artwork_health.py`):** `MetadataUpdater` now checks the media folder for standard local Kodi artwork files (`<stem>-<art_type>.*`, `<art_type>.*`, `seasonXX-<art_type>.*`, `<stem>.tbn`) via shared `find_local_artwork_file()` before querying TMDB or Fanart.tv.
- **Single-Item Broken Artwork Repair (`context.py`, `lib/artwork_health.py`):** Added **Repair Broken Artwork (404 / Missing Files)** (`scan_item_broken_artwork()`) to the right-click *Manage* context menu for movies, TV shows (including seasons/episodes), seasons, episodes, and movie sets.
- **Opt-In Background Artwork Repair (`service.py`, `lib/config.py`, `resources/settings.xml`):** Added `service_repair_broken_artwork` setting (default off) for replace-only (`remove_unresolvable=False`) scheduled artwork repair across primary and secondary MariaDB schemas.
- **Online `keyart` & Numbered `fanart1`–`fanart9` Fallback (`lib/tmdbhelper_client.py`, `lib/fanart_client.py`):** Mapped textless posters to `keyart` and multi-backdrop payloads to `fanart1`–`fanart9` across TMDB and Fanart.tv.

---

## [0.5.1] - 2026-12-08

### Added
- **Local-First Artwork Repair (`lib/artwork_health.py`):** When repairing broken or missing artwork links, `_resolve_replacement_art()` now checks the item's media folder first (cached 1x per folder via `list_dir`) for standard local Kodi artwork files (`<stem>-<art_type>.*`, `<art_type>.*`, `seasonXX-<art_type>.*`, `folder.*`/`logo.*`/`disc.*`/`backdrop.*`, and `<stem>.tbn`) before falling back to TMDB, Fanart.tv, or OMDb.

### Fixed
- **Skip Kodi Skin Icons in Artwork Health Scan (`lib/artwork_health.py`):** `is_local_or_network_art_path()` now ignores bare skin-relative texture names without directory separators (such as `DefaultFolder.png` and `DefaultVideo.png`), and `scan_broken_artwork()` skips `art_type = "icon"` entries.
- **Movie Set Unreachable-Share Guard (`lib/artwork_health.py`):** Added `_derive_parent_folder()` so Movie Set (`set`) `smb://`/`nfs://` artwork paths verify parent-folder reachability before flagging `MISSING_FILE`.

---

## [0.5.0] - 2026-12-04

### Added
- **Zero-Extra-API-Cost Metadata & Artwork Enrichment (`lib/tmdbhelper_client.py`, `lib/fanart_client.py`, `lib/metadata_updater.py`):**
  - **Automatic `imdb` & `tvdb` UniqueID Backfill:** Appends `external_ids` to existing TMDB movie/TV calls (zero extra requests), persists missing `imdb` and `tvdb` IDs into Kodi's `uniqueid` table, and immediately unlocks Fanart.tv for TV shows (`tvdb_id`) and OMDb for movies (`imdb_id`) in the same pass.
  - **Episode Guest-Star Cast (`actor_link`):** Wires already-extracted `.nfo` / TMDB episode guest stars into `actor` / `actor_link` (toggleable via `update_episode_guest_cast`), without putting guest-star-less episodes into retry backoff.
  - **Extended Fanart.tv Artwork Types:** Optional `update_extended_artwork` toggle backfills `clearart`, `banner`, `landscape`, `discart`, `characterart`, and season `banner`/`landscape` directly from the same cached Fanart.tv response (zero extra API calls) and `.nfo` `<thumb aspect="...">` tags.
- **Additional Kodi Metadata Fields (`lib/metadata_updater.py`, `lib/tmdbhelper_client.py`, `resources/settings.xml`):**
  - Fills missing TV Show **Status** (`tvshow.c15`, e.g. `Returning Series` / `Ended`), **First Aired Date** (`tvshow.c05`), Movie **Premiered Date** (`movie.premiered`), and **Original Title** (`movie.c16`) via `update_missing_tv_status_and_dates`.
  - Added opt-in `update_missing_tags` setting to import `.nfo` `<tag>` entries and TMDB `keywords` (piggybacked on existing `append_to_response`) into Kodi's `tag` and `tag_link` tables.
- **Broken Local/SMB Artwork Detection & Audit Trail (`lib/artwork_health.py`, `main.py`):**
  - Expanded **Artwork: Scan & Repair Broken (404 / Missing) Links** with a mode picker (**Remote HTTP/HTTPS Only**, **Local / SMB Files Only**, or **Both**), including an offline-NAS/unmounted-drive parent-folder safety guard so unreachable shares never cause false positives.
  - All repaired or removed artwork links are now recorded in `AuditManager` (`metadata_audit.json`).
- **Centralized Locks/Audit Manager, Scan Cache Reset & Retry-Queue Dashboard Stats (`lib/audit_manager.py`, `lib/diagnostics.py`, `lib/metadata_updater.py`, `lib/version_updater.py`, `main.py`):**
  - Added **Manage Locked Items & Audit History** (`--locks` / `action=locks`) to inspect, unlock individually, or bulk-unlock locked items and browse/clear recent audit history from the main menu.
  - Added **Reset Incremental Scan & Retry Cache** (`--reset-cache` / `action=resetcache`) with selective reset for the Metadata Retry Backoff queue, Metadata cache, Video Versions cache, or all caches.
  - **Library Health & Quota Dashboard** now displays active retry-backoff queue breakdown (`24h` / `7d` / `30d` and items due now) alongside missing TV status and movie premiered counts.
- **Optional Sidecar `.nfo` Export / Write-Back (`lib/nfo_exporter.py`, `context.py`, `main.py`, `lib/kodi_compat.py`):**
  - Added **Metadata: Export Enriched Metadata to .nfo Files** (`--export-nfo` / `action=exportnfo`) with Dry Run preview and single-item context menu action **Export / Sync Metadata to Sidecar .nfo**.
  - Safely updates XML tags in-place over local paths or SMB/NFS VFS (`xbmcvfs`) without wiping custom user tags (`<playcount>`, `<watched>`, `<dateadded>`, `<edition>`, `<videoassettitle>`, `<fileinfo>`).
- **Full Multi-Schema MariaDB Sync Across Maintenance Tools (`main.py`, `lib/artwork_health.py`):**
  - Extended `sync_all_mysql_schemas` coverage to **Auto-Select Preferred Defaults**, **Group Duplicates & Clean Orphans**, **Normalize Labels in DB**, and **Scan & Repair Broken Artwork** (replaying verified URL fixes on secondary schemas without redundant network probes).

### Fixed
- **Row-Scoped Database Preloads (`lib/metadata_updater.py`):** Replaced unscoped full-table preloads of `art`, `actor_link`, `director_link`, `writer_link`, `genre_link`, `studio_link`, `country_link`, `tag_link`, and `uniqueid` in `apply_metadata_changes()` with chunked `WHERE media_type = %s AND media_id IN (...)` queries, and scoped `_preload_art_map()` to only the active scan media types.
- **Context Menu Backup Ordering, Row Scoping & Strict-Mode Revert (`context.py`):**
  - `_handle_update_version_tags()` now takes a fast row-scoped differential backup *before* inserting new `videoversiontype` rows (preventing MariaDB implicit DDL commits) and rolls back cleanly on error.
  - `_handle_revert_and_lock()` now uses row-scoped backups instead of cloning entire 97k-row tables and coerces empty reverted integer columns (such as `movie.idSet`) to `0` for MariaDB strict-mode safety.
- **MariaDB Timeouts & `utf8mb4` Charset (`lib/db_adapter.py`):** Added `connect_timeout=10`, `read_timeout=30`, `write_timeout=30`, and `charset="utf8mb4"` across all `pymysql.connect()` calls to prevent startup hangs on sleeping NAS hosts and handle 4-byte Unicode characters safely.
- **Sub-Second Collision Safety for Backups & Run Logs (`lib/backup_manager.py`, `lib/run_logger.py`):** Added millisecond timestamps and collision suffixes (`_01`, `_02`, ...) so rapid back-to-back backups (e.g., **Group Duplicates -> Scan All**) and run logs never overwrite each other while keeping legacy backup listing/pruning compatible.

---

## [0.4.0] - 2026-11-29

### Added
- **Complete Default Version Swapping & Resume Sync (`lib/default_version_manager.py`):** Swapping a default movie or episode version now updates Kodi's playable file path columns (`movie.c22` / `episode.c18`), copies active `bookmark` resume points (`type = 1`), uses cross-DB sorting, and creates row-scoped backups of `movie`/`episode`, `files`, and `bookmark`.
- **Bulk Auto-Select Preferred Default Versions (`lib/default_version_manager.py`, `main.py`, `service.py`, `resources/settings.xml`):** Added **Video Versions: Auto-Select Preferred Defaults** (`--auto-defaults` / `action=autodefaults`) plus optional scheduled rule `auto_default_version_rule` (`Prefer Highest Quality (4K DV/HDR > 4K > 1080p)`, `Prefer Director's / Extended Cut`, `Prefer Theatrical / Standard Cut`).
- **Smart Exponential Retry Backoff (`lib/metadata_updater.py`):** Items with unfillable metadata gaps (such as newly aired episodes whose title/plot hasn't arrived on TMDB yet) are no longer skipped forever in `metadata_scan_state.json`; they now retry automatically on a `24h -> 7d -> 30d` cooldown until resolved.
- **Fast Row-Scoped Differential MariaDB Backups (`lib/backup_manager.py`):** Incremental MariaDB/MySQL updates touching `<= 500` items now create instant JSON row-scoped differential snapshots (`mysql_diff_<db>_bak_<ts>.json`) instead of cloning 97,000-row tables, fully integrated into **Restore Database Backup** and `3+` backup retention pruning.
- **Shared NFO Read Cache & `Textures*.db` Cache Invalidation (`lib/nfo_parser.py`, `lib/texture_cache.py`, `lib/metadata_updater.py`, `lib/version_updater.py`):**
  - Combined (`Run All` / scheduled / multi-schema) runs share directory `.nfo` listings and decoded `.nfo` text in RAM so SMB `.nfo` files are read only once across both scanners.
  - Overwritten artwork URLs (such as `image://video@...` episode frame thumbs or repaired `404` links) are automatically invalidated in Kodi's local `Textures*.db` (`Textures13.db` / `Textures14.db`) and `Thumbnails/` folder.
- **Duplicate TV Episode Grouping & Orphaned `videoversion` Cleaner (`lib/duplicate_grouper.py`, `main.py`, `lib/diagnostics.py`):** Expanded **Video Versions: Group Duplicates & Clean Orphans** (`--group-duplicates`) to merge duplicate TV `episode` rows sharing `(idShow, season, episode)` into Episode Video Versions (with orphan link cleanup) and clean dangling `videoversion` rows pointing to deleted files/media.
- **Broken (`404`/`410`) Remote Artwork Scanner & Repair (`lib/artwork_health.py`, `main.py`):** Added **Artwork: Scan & Repair Broken (404) Links** (`--repair-art` / `action=repairart`) to check remote HTTP/HTTPS `art` URLs concurrently (`HEAD` with `GET Range: bytes=0-0` fallback), replace dead links with live TMDB / Fanart.tv / OMDb URLs, and purge stale thumbnails in `Textures*.db`.
- **GUI Editor for `custom_mappings.json` (`lib/custom_mappings.py`, `main.py`):** Added **Manage Custom Version Mappings** (`--mappings` / `action=mappings`) to add, edit, or delete custom edition `rename` rules and `ignore` tokens directly inside Kodi.
- **Multi-Schema MariaDB Sync (`lib/config.py`, `main.py`, `service.py`, `resources/settings.xml`):** Added optional `sync_all_mysql_schemas` toggle to apply Video Version and Missing Metadata updates across all active Kodi video schemas on a MariaDB server (e.g., `kodi22_videos154` and `kodi22_videos150`).

---

## [0.3.0] - 2026-11-29

### Added
- **Season-Level Episode Batching (`lib/tmdbhelper_client.py`):** `get_episode_details()` now extracts episode titles, plots, runtimes, stills, crew, and guest stars directly from the cached `tv/{id}/season/{s}` payload (1 request per season instead of 1 per episode, reducing API calls by 10x–25x on large TV libraries), falling back to individual episode calls only when per-episode fallback-language translations are required.
- **Persisted Background Schedule & Playback Guard (`service.py`):**
  - Persists `last_schedule_run` in `addon_data/script.metadata.updatarr/service_state.json` so **Weekly** (`168h`) and **Monthly** (`720h`) schedules survive Kodi restarts.
  - Defers background scans/commits while `xbmc.Player().isPlayingVideo()` is active, includes Movie Sets in scheduled runs, and writes structured background run logs (`updatarr_*.log`).
- **Auto-Build Movie Sets with "Min 2 Movies" Rule (`lib/metadata_updater.py`, `resources/settings.xml`):** Automatically links unassigned movies (`idSet = 0 / NULL`) to their `.nfo` `<set>` or TMDB `belongs_to_collection` (creating the set, overview, and set artwork), with `movie_sets_min_two` enabled by default so brand-new sets are only created when you own 2+ movies in that franchise.
- **Single-Item Context Menu Metadata Scan (`context.py`, `lib/metadata_updater.py`):** Added **Scan & Fill Missing Metadata Now** to the right-click context menu for instant single-movie, TV show (show + seasons + episodes), season, episode, or movie set enrichment.
- **Library Health & Quota Dashboard (`lib/diagnostics.py`, `main.py`):** Added **Library Health & Quota Dashboard** (`--status` / `action=status`) reporting missing metadata/artwork/`streamdetails` counts, foreign certification counts, remaining OMDb daily quota (`xxx / 950`), locked/audited counts, excluded paths, and next scheduled run time.
- **Missing Trailers & Production Countries (`lib/metadata_updater.py`, `lib/tmdbhelper_client.py`, `lib/omdb_client.py`):** Recovers missing YouTube trailers (`movie.c19` -> `plugin://plugin.video.youtube/play/?video_id=...`) and production countries (`movie.c21` + `country` / `country_link`).
- **Persist Resolved `tmdb` UniqueIDs (`lib/metadata_updater.py`):** Newly resolved `tmdb` IDs (from `imdb` `/find` lookups) are now saved into Kodi's `uniqueid` table so future runs never need to re-resolve them.

### Fixed
- **Duplicate Movie Grouper Backup Coverage & Orphan Cleanup (`lib/duplicate_grouper.py`, `lib/backup_manager.py`):** `group_duplicate_movies()` now snapshots `movie` and all relational tables on MariaDB/MySQL, respects `excluded_paths` and field locks, and cleans up orphaned rows across `uniqueid`, `art`, `actor_link`, `director_link`, `writer_link`, `genre_link`, `studio_link`, `country_link`, `tag_link`, and `rating`.

---

## [0.2.0] - 2026-11-28

### Added
- **Country-Specific Age Ratings / Certifications (`lib/tmdbhelper_client.py`, `lib/omdb_client.py`, `lib/metadata_updater.py`):**
  - Added `certification_country` setting (ISO-3166-1 code such as `US`, `DK`, `DE`, `UK`, `NL`, `SE`, `NO`, `FI`, `FR`, `BE`, `AT`, `AU`) with regional neighbor-country age conversion when local TMDB certifications are not yet available.
  - Added optional `replace_foreign_certifications` toggle to convert existing foreign MPAA strings (e.g. `Rated PG-13` / `US:TV-MA`) into your country's rating format.
- **Primary + Fallback TMDB Language (`lib/tmdbhelper_client.py`):** Added `tmdb_fallback_language` (default `en-US`) using single-request TMDB `translations` appends (plus fallback request support) so untranslated plots, taglines, and titles automatically fall back per field.
- **Movie Sets / Collections Enrichment (`lib/metadata_updater.py`, `main.py`):** Fills missing `sets.strOverview`, `sets.strSet`, and collection artwork (`poster`, `fanart`, `clearlogo`) from member `.nfo` `<set>` tags or TMDB `/collection/{id}`, plus a new **Movie Sets Only** scope option.
- **Placeholder Episode Title Replacement (`lib/metadata_updater.py`, `lib/tmdbhelper_client.py`):** Detects placeholder episode titles (`TBA`, `TBD`, `Episode 1`, `Ep. 1`, `Folge 1`, `Afsnit 1`, `Aflevering 1`, etc.) and replaces `episode.c00` once the real title is available.
- **Directors & Writers Recovery (`lib/metadata_updater.py`):** Fills missing directors and writers across movies (`c15` + `director_link`, `c06` + `writer_link`) and episodes (`c10` + `director_link`, `c04` + `writer_link`) from `.nfo`, TMDB crew credits, and OMDb.
- **Missing Artwork & Clean Episode Stills (`lib/metadata_updater.py`, `lib/fanart_client.py`):**
  - Populates missing `poster`, `fanart`, `clearlogo` (movies, TV shows, movie sets, seasons) and episode `thumb` stills in Kodi's `art` table via `.nfo`, TMDB `images`, and optional **Fanart.tv** (`19 req/s` safe cap).
  - Added `replace_autogenerated_episode_thumbs` toggle to replace `image://video@...` auto-extracted frame thumbs with clean episode stills.
- **Per-Item Audit Trail, Revert & Field Locking (`lib/audit_manager.py`, `context.py`, `addon.xml`):**
  - Expanded context menu (`Manage -> Metadata Updatarr: Manage Item`) to movies, TV shows, seasons, episodes, and movie sets.
  - Added **View Metadata Audit & Sources**, **Revert & Lock Updated Field**, and **Keep / Lock Item Fields** (`field_locks.json` + `metadata_audit.json`).
- **Library Path / Source Exclusions (`lib/path_filter.py`, `main.py`):** Added `excluded_paths` setting and interactive **Manage Excluded Library Paths** menu (`--excluded-paths`) respected by both Video Versions and Missing Metadata scanners.

---

## [0.1.4] - 2026-11-22

### Added
- **Test Database Connection Button (`resources/settings.xml`, `main.py`):** Added a **Test database connection** button (`action=testdb` / `--test-db`) under manual **Database** settings that verifies connectivity, server version, and movie/TV show/season counts.
- **Monthly Schedule Option (`resources/settings.xml`):** Added **Monthly (30 days)** (`720` hours) to the background **Update frequency** options.

---

## [0.1.3] - 2026-11-21

### Fixed
- **Accent-Insensitive Actor/Genre/Studio Lookup (`lib/metadata_updater.py`):** Folded Unicode accents/diacritics in `actor_cache`, `genre_cache`, and `studio_cache` keys (`_norm_lookup_key`) and added duplicate-key fallback on `INSERT` so MariaDB's accent-insensitive unique indexes (`ix_actor_1`, etc., e.g. `Sinéad Matthews` vs `Sinead Matthews`) never fail with `1062 Duplicate entry`.

---

## [0.1.2] - 2026-11-21

### Fixed
- **Missing Metadata Preview Values (`lib/metadata_updater.py`):** `MetadataChange.summary_parts()` now displays human-readable field names and the actual detected values (e.g., `name: 'Season 1: Water'`, `plot: '...'`, `cast(12): ...`) in the Dry Run Preview and Summary modals instead of only bare column names.

---

## [0.1.1] - 2026-11-21

### Added
- **Expanded Metadata & Media Info (`lib/metadata_updater.py`):** Added missing TV show & episode metadata recovery (plot, MPAA, runtime, genres, studios, cast) and `streamdetails` media info recovery from `.nfo` `<fileinfo><streamdetails>`.
- **Missing Metadata Scope Picker & Performance:**
  - Added per-scope selection (**Seasons Only**, **Movies Only**, **TV Shows Only**, **Episodes Only**, **All Incremental**, **All Full Rescan**).
  - Added per-folder `list_dir` NFO caching, incremental `metadata_scan_state.json`, thread-safety locks in `MetadataUpdater` and `TMDbFallbackClient`, IMDB-to-TMDB `/find` fallback resolution, and preloaded link caches (`genre_link`, `studio_link`, `actor_link`).
- **TMDB Rate Limiting (`lib/tmdbhelper_client.py`):** Added a thread-safe rolling-window `RateLimiter` capped at **47 req/s** (`50 req/s - 5%` safety margin) across both direct TMDB API calls and TMDbHelper fallback, plus `Retry-After` / exponential backoff on `HTTP 429`.
- **OMDb Tertiary Fallback & Batch DB Writes (`lib/omdb_client.py`, `lib/db_adapter.py`, `lib/metadata_updater.py`):**
  - Added `OMDbFallbackClient` (reads `omdb_api_key` or TMDbHelper's `omdb_apikey`) with a persisted daily cap of **950 requests/day** (`1,000 - 5%`) in `omdb_quota.json`.
  - Added `executemany()` batching in `SQLiteAdapter` and `MySQLAdapter` for `genre_link`, `studio_link`, `actor_link`, and `streamdetails` inserts.
- **Full Table Backup Coverage (`lib/backup_manager.py`):** MariaDB/MySQL backups snapshot and restore all touched metadata tables (`videoversion`, `videoversiontype`, `seasons`, `movie`, `tvshow`, `episode`, `streamdetails`).
- **Custom Artwork:** Generated distinct 512x512 `icon.png` and 1920x1080 `fanart.jpg` for **Metadata Updatarr**.

---

## [0.1.0] - 2026-11-20

### Added
- **Unified Add-on (`script.metadata.updatarr`):** Combines full Video Versions management (from `script.versions.updatarr` v0.2.0) with Missing Metadata recovery.
- **Season Plots & Names Updater (`lib/metadata_updater.py`):**
  - Scans `seasons` for missing plots (`seasons.plot`) and empty/generic names (`seasons.name`).
  - Reads local `seasonXX.nfo` and `tvshow.nfo` (`<namedseason>`, `<season>`) first, with automatic fallback to **TMDbHelper** (`plugin.video.themoviedb.helper`) or an optional TMDB API key (`lib/tmdbhelper_client.py`).
- **Missing Movie Plots & Taglines:** Fills missing `movie.c01` (plot) and `movie.c03` (tagline) from local `.nfo` files with TMDbHelper fallback.
- **Combined Run & Service (`main.py`, `service.py`):** Added **Run All (Video Versions + Missing Metadata)** plus dedicated **Missing Metadata** scan & dry-run menu items and background service support.
