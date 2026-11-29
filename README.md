# script.metadata.updatarr

**Metadata Updatarr** (`v0.4.0`) is a unified Kodi add-on (compatible with Kodi 21 Omega, Kodi 22 Piers, and Kodi 23+) that combines **Video Versions** management with **Missing Metadata, Artwork Health, Trailers & Localized Age Rating** enrichment directly in Kodi's database.

- **Author:** Skippy-McSkipface
- **Website:** [jonnypuma/script.metadata.updatarr](https://github.com/jonnypuma/script.metadata.updatarr)

---

## Features

### 1. Missing Metadata, Artwork & Localized Age Rating Recovery
- **Seasons (`seasons.plot`, `seasons.name`, `art`):** Fills missing season overviews, empty/generic season names, and missing season posters (with optional Specials toggle).
- **Movies (`c01`–`c21`, links, `art`, `streamdetails`, `sets`):** Fills missing plot, tagline, runtime, localized age rating (`c12`), genres (`genre_link`), studios (`studio_link`), directors (`c15` + `director_link`), writers (`c06` + `writer_link`), YouTube trailer (`c19`), production countries (`c21` + `country_link`), cast (`actor_link`), artwork (`poster`, `fanart`, `clearlogo`), video/audio/subtitle `streamdetails`, and auto-links unassigned movies into Movie Sets (`idSet`, with optional **2+ owned movies** minimum rule).
- **Movie Sets (`sets.strOverview`, `sets.strSet`, `art`):** Auto-creates/links sets and fills missing collection overviews, names, and set artwork (`poster`, `fanart`, `clearlogo`) from `.nfo` `<set>` tags or TMDB `/collection/{id}`.
- **TV Shows & Episodes (with 10x–25x Season-Level Episode Batching):** Fills missing TV show plot, localized age rating (`c13`), genres, studios, cast, and artwork, plus episode placeholder title replacement (`Episode 1`, `TBA` -> real title), plot, runtime, directors (`c10` + `director_link`), writers (`c04` + `writer_link`), episode stills (`thumb`, including optional replacement of `image://video@...` auto-generated frame captures), and `streamdetails`—fetching all episodes per season in a single TMDB request.
- **Smart Exponential Retry Backoff (`24h -> 7d -> 30d`):** Newly aired episodes or titles whose metadata hasn't landed on TMDB yet automatically retry after 24 hours, 7 days, and 30 days instead of being permanently skipped by incremental state.
- **Broken (`404`/`410`) Artwork Scanner, Repair & `Textures*.db` Invalidation:** Concurrently scans remote HTTP/HTTPS URLs in `art`, replaces dead links with live TMDB / Fanart.tv / OMDb URLs (`--repair-art`), and purges stale thumbnails from Kodi's local `Textures13.db` / `Textures14.db` and `Thumbnails/` cache whenever artwork is replaced.
- **Persisted Resolved `tmdb` UniqueIDs:** Automatically saves newly resolved `tmdb` IDs (from `imdb` `/find` lookups) into Kodi's `uniqueid` table so future runs never need to re-resolve them.
- **Country-Specific Age Ratings:** Configure any ISO-3166-1 country code (e.g. `US`, `DK`, `DE`, `UK`, `NL`, `SE`, `AU`) with automatic neighbor-country age conversion when local TMDB data is missing, plus an optional toggle to replace foreign `Rated PG-13` certifications.
- **Primary + Fallback TMDB Language:** Queries your primary language first and automatically falls back per empty field to your fallback language (e.g. `en-US`) in a single TMDB `translations` request.
- **Context Menu Single-Item Scan, Audit, Revert & Field Locking:** Right-click -> **Manage -> Metadata Updatarr: Manage Item** on any movie, TV show (scans show + seasons + episodes), season, episode, or movie set to **Scan & Fill Missing Metadata Now**, view provider sources & old/new values, revert & lock updated fields, or lock an item/field against future updates.
- **Library Health & Quota Dashboard:** One-click GUI report (`--status`) showing missing metadata/artwork/`streamdetails` counts, foreign age rating counts, OMDb remaining daily quota (`xxx / 950`), locked items, excluded paths, and next scheduled run time.
- **Library Path / Source Exclusions:** Exclude folders or sources (e.g. `Home Videos; Sports`) via settings or the interactive **Manage Excluded Library Paths** menu.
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
- **Kodi-Version-Aware Database Detection, Multi-Schema Sync & Switcher:** Auto-detects MariaDB/MySQL (`advancedsettings.xml`) or SQLite (`MyVideos*.db`), includes a manual **Test database connection** button, lets you switch target schemas, and optionally syncs updates across all Kodi video schemas on your MariaDB server (`sync_all_mysql_schemas`).
- **Fast Row-Scoped Differential & Full 3+ Backups:** Incremental MariaDB updates (`<= 500` items) save instant row-scoped JSON differential backups (`mysql_diff_*_bak_*.json`) instead of cloning 97k-row tables, while bulk/manual runs take full table snapshots—all restorable from **Restore Database Backup** with `>= 3` backups retained.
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
python main.py --status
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
