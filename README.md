# script.metadata.updatarr

**Metadata Updatarr** (`v0.5.2`) is a unified Kodi add-on (compatible with Kodi 21 Omega, Kodi 22 Piers, and Kodi 23+) that combines **Video Versions** management with **Missing Metadata, Artwork Health, Sidecar `.nfo` Export, Trailers & Localized Age Rating** enrichment directly in Kodi's database.

- **Author:** Skippy-McSkipface
- **Website:** [jonnypuma/script.metadata.updatarr](https://github.com/jonnypuma/script.metadata.updatarr)

---

## Features

### 1. Missing Metadata, Artwork, Sidecar `.nfo` Export & Localized Age Rating Recovery
- **Seasons (`seasons.plot`, `seasons.name`, `art`):** Fills missing season overviews, empty/generic season names, and season artwork (`poster` plus optional Fanart.tv `banner`/`landscape`, with optional Specials toggle).
- **Movies (`c01`–`c21`, `premiered`, links, `art`, `streamdetails`, `sets`):** Fills missing plot, tagline, original title (`c16`), release date (`premiered`), runtime, localized age rating (`c12`), genres (`genre_link`), studios (`studio_link`), directors (`c15` + `director_link`), writers (`c06` + `writer_link`), YouTube trailer (`c19`), production countries (`c21` + `country_link`), cast (`actor_link`), optional TMDB keywords (`tag` / `tag_link`), core & optional extended artwork (`poster`, `fanart`, `clearlogo`, `clearart`, `banner`, `landscape`, `discart`), video/audio/subtitle `streamdetails`, and auto-links unassigned movies into Movie Sets (`idSet`, with optional **2+ owned movies** minimum rule).
- **Movie Sets (`sets.strOverview`, `sets.strSet`, `art`):** Auto-creates/links sets and fills missing collection overviews, names, and set artwork (`poster`, `fanart`, `clearlogo`) from `.nfo` `<set>` tags or TMDB `/collection/{id}`.
- **TV Shows & Episodes (with 10x–25x Season-Level Episode Batching):** Fills missing TV show plot, status (`c15`: `Returning Series` / `Ended` / `Canceled`), first aired date (`c05`), localized age rating (`c13`), genres, studios, cast, optional TMDB keyword tags, and core/extended artwork (`characterart`, `clearart`, `banner`, `landscape`), plus episode placeholder title replacement (`Episode 1`, `TBA` -> real title), plot, runtime, directors (`c10` + `director_link`), writers (`c04` + `writer_link`), guest-star cast (`actor_link`), episode stills (`thumb`, including optional replacement of `image://video@...` auto-generated frame captures), and `streamdetails`—fetching all episodes per season in a single TMDB request.
- **Zero-Cost External ID Backfill (`tmdb`, `imdb`, `tvdb`):** Persists newly resolved `tmdb`, `imdb`, and `tvdb` IDs (via TMDB `external_ids` append) directly into Kodi's `uniqueid` table, unlocking Fanart.tv for TV shows and OMDb for movies in the exact same scan pass.
- **Row-Scoped MariaDB Preloads & Smart Exponential Retry Backoff (`24h -> 7d -> 30d`):** Write-phase link/art/uniqueid queries are strictly row-scoped (`WHERE media_id IN (...)`) for fast incremental updates on 100k+ item libraries, and items with unfillable gaps automatically retry on a `24h -> 7d -> 30d` cooldown instead of being permanently skipped.
- **Broken Remote (`404`/`410`) & Local/SMB Artwork Repair + `Textures*.db` Invalidation:** Concurrently scans remote HTTP/HTTPS URLs and optionally local/SMB paths (with an offline-NAS parent-folder safeguard), replaces broken links with live TMDB / Fanart.tv / OMDb URLs (`--repair-art`), logs repairs to `AuditManager`, and purges stale thumbnails in Kodi's local `Textures13.db` / `Textures14.db` and `Thumbnails/` cache.
- **Optional Sidecar `.nfo` Export / Write-Back (`--export-nfo`):** Safely writes enriched metadata from Kodi's DB back to sidecar `.nfo` files in-place (over local or SMB/NFS VFS) without wiping custom user tags (`<playcount>`, `<watched>`, `<edition>`, `<videoassettitle>`, `<fileinfo>`), available both in bulk (with Dry Run preview) and per-item via the context menu.
- **Country-Specific Age Ratings & Primary + Fallback TMDB Language:** Configure any ISO-3166-1 country code (e.g. `US`, `DK`, `DE`, `UK`, `NL`, `SE`, `AU`) with regional neighbor age conversion, optional foreign rating replacement, and per-field fallback language via TMDB `translations`.
- **Centralized Locks/Audit Manager, Cache Reset & Context Menu:**
  - Right-click -> **Manage -> Metadata Updatarr: Manage Item** to scan a single item, view audit history, revert & lock updated fields, lock/unlock fields, or export to `.nfo`.
  - Main menu **Manage Locked Items & Audit History** (`--locks`) and **Reset Incremental Scan & Retry Cache** (`--reset-cache`), plus retry-backoff queue visibility in **Library Health & Quota Dashboard** (`--status`).
- **Library Path / Source Exclusions:** Exclude folders or sources (e.g. `Home Videos; Sports`) via settings or **Manage Excluded Library Paths**.
- **Multi-Provider Fallback with Safe Rate Limits (`-5%`):**
  1. **Local `.nfo` files** (`seasonXX.nfo`, `tvshow.nfo`, `<filename>.nfo`, `movie.nfo`)
  2. **TMDbHelper / TMDB API** (capped at **47 req/s** = `50 - 5%` with `Retry-After` backoff)
  3. **OMDb API** (capped at **950 req/day** = `1,000 - 5%` persisted in `omdb_quota.json`)
  4. **Fanart.tv API** (optional artwork fallback capped at **19 req/s** = `20 - 5%`)

### 2. Video Versions Management
- **Movies & TV Episodes:** Detects and assigns Video Versions from `<videoassettitle>`, `<edition>`, filename patterns, and `custom_mappings.json` (manageable in-GUI via **Manage Custom Version Mappings**, `--mappings`).
- **Fast Incremental & Shared-Cache Scanning:** Uses cached folder listings (`list_dir`), 6-worker threaded NFO reads, `scan_state.json`, and a shared RAM `.nfo` cache across combined `Run All` / multi-schema runs so SMB `.nfo` files are never read twice.
- **Shared-Folder NFO Smart Precedence:** Prioritizes sidecar `<filename>.nfo` and filename edition tags before a shared `movie.nfo`.
- **Resolution / HDR Quality Fallback:** Labels multi-version duplicates with no edition tag (e.g., `4K DV/HDR` vs `1080p`).
- **Auto-Group Duplicate Movies & TV Episodes + Orphan Cleaner:** Merges separate movie entries (same TMDB/IMDB ID) and separate TV episode entries (same Show + `SxxExx`) into Kodi Video Versions, cleans up orphaned relational links, and removes dangling `videoversion` rows (`--group-duplicates`).
- **Complete Default Version Swapping & Bulk Auto-Pick Rules:** Swapping a default version updates `movie.c22` / `episode.c18` playable paths, watched counts, and active `bookmark` resume points (`type = 1`). Supports bulk auto-selection (`--auto-defaults` + scheduled setting) for **Prefer Highest Quality (4K DV/HDR > 4K > 1080p)**, **Prefer Director's / Extended Cut**, or **Prefer Theatrical / Standard Cut**.
- **Label Normalization:** Consolidates enum/placeholder `videoversiontype` entries in the DB.

### 3. Database, Fast Differential Backups & Persisted Service
- **Hardened MariaDB/MySQL & SQLite Support with Full Multi-Schema Sync:** Auto-detects `advancedsettings.xml` or `MyVideos*.db` with safe connection/read/write timeouts and `utf8mb4` charset, includes a manual **Test database connection** button, target schema switcher, and `sync_all_mysql_schemas` across version scans, metadata scans, scheduled runs, auto-defaults, duplicate grouping, label normalization, and broken artwork repair.
- **Collision-Safe Differential & Full 3+ Backups:** Incremental MariaDB updates (`<= 500` items) save instant millisecond-stamped row-scoped JSON differential backups (`mysql_diff_*_bak_*.json`) instead of cloning 97k-row tables, while bulk/manual runs take full table snapshots—all restorable from **Restore Database Backup** with `>= 3` backups retained.
- **Persisted Schedule & Playback Guard:** Background schedule timestamps persist across Kodi restarts (`service_state.json`) so Weekly (`168h`) and Monthly (`720h`) schedules fire reliably, and background DB writes automatically pause while video playback is active.

---

## CLI / JSON-RPC Shortcuts
```bash
python main.py --all
python main.py --scan
python main.py --full-scan
python main.py --dry-run
python main.py --metadata
python main.py --metadata-dry-run
python main.py --export-nfo
python main.py --status
python main.py --locks
python main.py --reset-cache
python main.py --excluded-paths
python main.py --defaults
python main.py --auto-defaults
python main.py --normalize
python main.py --group-duplicates
python main.py --repair-art
python main.py --mappings
python main.py --switch-db
python main.py --test-db
python main.py --logs
python main.py --backup
python main.py --restore
```

---

## License

MIT License. See [addon.xml](addon.xml) for metadata.
