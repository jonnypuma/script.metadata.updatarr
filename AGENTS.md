# AGENTS.md — Metadata Updatarr (`script.metadata.updatarr`)

## Project Overview & Current State
- **Add-on ID:** `script.metadata.updatarr` (renamed from `script.versions.updatarr` — never reference or recreate the old `script.versions.updatarr` folder).
- **Repository:** `C:\Users\gideo\Documents\GitHub\script.metadata.updatarr` (`https://github.com/jonnypuma/script.metadata.updatarr.git`).
- **Current Version:** `0.5.0` (see `addon.xml`, `CHANGELOG.md`, and `README.md`).
- **Pending Verification Note:** All `v0.5.0` code changes, docs, and `TestV050Enhancements` unit tests were implemented and mirror-synced to Kodi, but the unit test suite (`tests/test_updatarr.py`) still needs a live run once commands can execute in this workspace.

## Local Workflow & Deployment Rules
- **Kodi Mirror Sync:** Whenever runtime add-on files change (`addon.xml`, `main.py`, `context.py`, `service.py`, `lib/*`, `resources/*`, `README.md`, `CHANGELOG.md`, icon/fanart), mirror-sync them to:
  `C:\Users\gideo\AppData\Roaming\Kodi\addons\script.metadata.updatarr\`
  Do **not** copy dev-only files (`AGENTS.md`, `tests/`, `.git/`) into Kodi's add-on folder.
- **No Unrequested Publishing / Git Pushes:** Do **not** package/publish to `repository.skippyrepo` or push to GitHub unless explicitly requested by the user.
- **Windows Environment:** Commands run in Windows PowerShell; avoid POSIX-only shell syntax (`&&`, `rm -rf`, `grep`, etc.).

## Architecture Map
- **Entry points:**
  - `main.py` — Interactive Kodi menu & CLI dispatch (`--locks`, `--reset-cache`, `--export-nfo`, etc.) + multi-schema MariaDB sync orchestration.
  - `context.py` — Kodi *Manage* context menu (per-item version tagging, metadata enrichment, revert & lock, sidecar `.nfo` export).
  - `service.py` — Scheduled background scan service.
- **Core library (`lib/`):**
  - `db_adapter.py` — SQLite & PyMySQL/MariaDB adapter (`utf8mb4`, `connect_timeout=10`, `read_timeout=30`, `write_timeout=30`).
  - `backup_manager.py` & `run_logger.py` — SQLite, MySQL full, and row-scoped differential backups + run logs with millisecond collision-safe timestamps (`YYYYMMDD_HHMMSS_mmm`).
  - `metadata_updater.py` — Library enrichment (plots, TV status/dates, movie premiered/original title, episode guest cast, opt-in tags, IMDb/TVDB `uniqueid` backfill, extended artwork, smart retry backoff, row-scoped DB preloads).
  - `version_updater.py` — Kodi 21/22 Video Versions (`videoversion` / `videoversiontype`), edition detection, grouping, auto-defaults, label normalization.
  - `artwork_health.py` — Remote HTTP 404 & local/SMB missing artwork scanner/repair with offline-NAS parent-folder guard, `Textures.db` invalidation, audit logging, and secondary-schema replay.
  - `nfo_exporter.py` & `nfo_parser.py` — Sidecar `.nfo` read/write (safe in-place XML merge preserving `<playcount>`, `<watched>`, `<dateadded>`, `<edition>`, `<videoassettitle>`, `<fileinfo>`).
  - `tmdbhelper_client.py`, `fanart_client.py`, `omdb_client.py` — Metadata & artwork API clients.
  - `audit_manager.py`, `diagnostics.py`, `config.py`, `kodi_compat.py` — Locks/audit history, Library Health & Quota Dashboard, settings loader, and Kodi/CLI compatibility layer.

## Engineering Guardrails
- **SQLite + MariaDB/MySQL Parity:** Every query must work on both SQLite and MariaDB/MySQL (strict SQL mode, `ONLY_FULL_GROUP_BY`, integer coercion such as empty `movie.idSet` -> `0`, and `sync_all_mysql_schemas` across multiple `MyVideos*` schemas).
- **Backup & Performance Discipline:** Always take backups *before* mutating rows or inserting lookup rows (avoiding MariaDB implicit DDL commits breaking transactions). Use row-scoped backups and chunked `WHERE media_type = %s AND media_id IN (...)` preloads instead of full-table clones/scans.
- **Offline / CLI Testability:** Keep Kodi API imports guarded via `lib/kodi_compat.py` so the full unit test suite runs cleanly with standard Python outside Kodi.

## Testing
Run the full unit test suite from the repository root:
```powershell
python -m unittest tests/test_updatarr.py -v
```
