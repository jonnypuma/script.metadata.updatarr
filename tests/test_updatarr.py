# -*- coding: utf-8 -*-
import unittest
import os
import shutil
import tempfile
import sqlite3
from unittest.mock import patch, MagicMock

from lib.nfo_parser import parse_edition_from_xml, parse_edition_with_regex
from lib.filename_parser import parse_edition_from_filename
from lib.db_adapter import SQLiteAdapter
from lib.backup_manager import BackupManager, MIN_BACKUPS_RETAINED


class TestNfoParser(unittest.TestCase):
    def test_videoassettitle_tag(self):
        xml = "<movie><title>Lawrence of Arabia</title><videoassettitle>50th Anniversary Edition</videoassettitle></movie>"
        self.assertEqual(parse_edition_from_xml(xml), "50th Anniversary Edition")

    def test_edition_tag(self):
        xml = "<movie><title>Leon</title><edition>International Cut</edition></movie>"
        self.assertEqual(parse_edition_from_xml(xml), "International Cut")

    def test_nested_videoasset_title(self):
        xml = "<movie><videoasset><title>Director's Cut</title></videoasset></movie>"
        self.assertEqual(parse_edition_from_xml(xml), "Director's Cut")

    def test_regex_fallback(self):
        malformed = "<movie><unclosed><edition>Collector's Edition</edition>"
        self.assertEqual(parse_edition_with_regex(malformed), "Collector's Edition")

    def test_enum_and_placeholder_normalization(self):
        self.assertEqual(
            parse_edition_from_xml("<movie><edition>DIRECTORS_CUT</edition></movie>"),
            "Director's Cut"
        )
        self.assertEqual(
            parse_edition_from_xml("<movie><edition>THEATRICAL_EDITION</edition></movie>"),
            "Theatrical Cut"
        )
        self.assertEqual(
            parse_edition_from_xml("<movie><edition>EXTENDED_EDITION</edition></movie>"),
            "Extended Edition"
        )
        self.assertEqual(
            parse_edition_from_xml("<movie><edition>SPECIAL_EDITION</edition></movie>"),
            "Special Edition"
        )
        self.assertEqual(
            parse_edition_from_xml("<movie><edition>ULTIMATE_EDITION</edition></movie>"),
            "Ultimate Edition"
        )
        self.assertIsNone(parse_edition_from_xml("<movie><edition>NONE</edition></movie>"))
        self.assertIsNone(parse_edition_from_xml("<movie><edition>N/A</edition></movie>"))


class TestFilenameParser(unittest.TestCase):
    def test_anniversary_edition(self):
        filename = "Lawrence.of.Arabia.1962.50th.Anniversary.Edition.2160p.UHD.HDR.DV.BD.Remux.mkv"
        self.assertEqual(parse_edition_from_filename(filename), "50th Anniversary Edition")
        # Test ordinals
        self.assertEqual(parse_edition_from_filename("Movie.21st.Anniversary.Edition.mkv"), "21st Anniversary Edition")
        self.assertEqual(parse_edition_from_filename("Movie.22nd.Anniversary.Edition.mkv"), "22nd Anniversary Edition")
        self.assertEqual(parse_edition_from_filename("Movie.23rd.Anniversary.Edition.mkv"), "23rd Anniversary Edition")

    def test_compound_and_custom_cuts(self):
        self.assertEqual(
            parse_edition_from_filename("Movie.1990.Unrated.Directors.Cut.1080p.mkv"),
            "Unrated Director's Cut"
        )
        self.assertEqual(
            parse_edition_from_filename("Star.Wars.1977.Despecialized.Edition.1080p.mkv"),
            "Despecialized Edition"
        )

    def test_international_cut(self):
        filename = "Leon.1994.International.Cut.UHD.BluRay.2160p.mkv"
        self.assertEqual(parse_edition_from_filename(filename), "International Cut")

    def test_directors_cut(self):
        filename = "Leon.aka.The.Professional.Directors.Cut.1994.BluRay.1080p.mkv"
        self.assertEqual(parse_edition_from_filename(filename), "Director's Cut")

    def test_explicit_edition_token(self):
        filename = "Blade.Runner.1982.{edition-The Final Cut}.2160p.mkv"
        self.assertEqual(parse_edition_from_filename(filename), "The Final Cut")

    def test_criterion_edition(self):
        filename = "Seven.Samurai.1954.Criterion.Collection.1080p.mkv"
        self.assertEqual(parse_edition_from_filename(filename), "Criterion Collection Edition")


class TestBackupAndRestoreSQLite(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos146.db")

        # Create dummy SQLite database
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT);")
        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition');")
        cur.execute("INSERT INTO videoversion VALUES (1, 40400);")
        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.backup_mgr = BackupManager(self.adapter, retention=3)
        self.backup_mgr.backup_dir = os.path.join(self.temp_dir, "backups")
        self.backup_mgr._ensure_backup_dir()

    def tearDown(self):
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_backup_creation_and_listing(self):
        info = self.backup_mgr.create_backup()
        self.assertTrue(os.path.exists(info.identifier))
        backups = self.backup_mgr.list_backups()
        self.assertEqual(len(backups), 1)

    def test_minimum_retention_enforced(self):
        self.assertEqual(self.backup_mgr.retention, MIN_BACKUPS_RETAINED)
        self.assertGreaterEqual(self.backup_mgr.retention, 3)

        # Create 5 backups
        import time
        for i in range(5):
            # simulate different timestamps
            ts = "20261119_19000{}".format(i)
            bak_path = os.path.join(self.backup_mgr.backup_dir, "MyVideos146_bak_{}.db".format(ts))
            shutil.copy2(self.db_path, bak_path)

        # Prune
        self.backup_mgr._prune_sqlite_backups()
        remaining = self.backup_mgr.list_backups()
        self.assertEqual(len(remaining), 3)

    def test_restore_sqlite(self):
        # 1. Take initial backup with standard edition
        bak_info = self.backup_mgr.create_backup()

        # 2. Modify active DB
        self.adapter.execute("UPDATE videoversion SET idType = 999 WHERE idFile = 1;")
        self.adapter.commit()
        rows = self.adapter.query("SELECT idType FROM videoversion WHERE idFile = 1;")
        self.assertEqual(rows[0]["idType"], 999)

        # 3. Restore backup
        success = self.backup_mgr.restore_backup(bak_info)
        self.assertTrue(success)

        # 4. Verify restored value
        restored_rows = self.adapter.query("SELECT idType FROM videoversion WHERE idFile = 1;")
        self.assertEqual(restored_rows[0]["idType"], 40400)


class TestDefaultVersionManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos146.db")

        # Create schema for movies, episodes, files, paths, videoversion, videoversiontype
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute("CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, c00 TEXT);")
        cur.execute("CREATE TABLE tvshow (idShow INT PRIMARY KEY, c00 TEXT);")
        cur.execute("CREATE TABLE episode (idEpisode INT PRIMARY KEY, idFile INT, idShow INT, c00 TEXT, c12 TEXT, c13 TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")

        # Insert reference data
        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition', 1, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40401, 'Director''s Cut', 2, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40402, 'Extended Cut', 2, 1);")

        cur.execute("INSERT INTO path VALUES (1, 'smb://server/Movies/Blade Runner/');")
        cur.execute("INSERT INTO path VALUES (2, 'smb://server/TV/Twin Peaks/Season 2/');")

        # Movie with 2 versions
        cur.execute("INSERT INTO files VALUES (101, 1, 'Blade Runner Theatrical.mkv', 5, '2026-01-01 20:00:00');")
        cur.execute("INSERT INTO files VALUES (102, 1, 'Blade Runner Directors Cut.mkv', 0, NULL);")
        cur.execute("INSERT INTO movie VALUES (1, 101, 'Blade Runner');")
        cur.execute("INSERT INTO videoversion VALUES (101, 1, 'movie', 1, 40400);")
        cur.execute("INSERT INTO videoversion VALUES (102, 1, 'movie', 1, 40401);")

        # TV Episode with 2 versions
        cur.execute("INSERT INTO tvshow VALUES (10, 'Twin Peaks');")
        cur.execute("INSERT INTO files VALUES (201, 2, 'Twin Peaks S02E01 Broadcast.mkv', 2, '2026-02-01 21:00:00');")
        cur.execute("INSERT INTO files VALUES (202, 2, 'Twin Peaks S02E01 Extended.mkv', 0, NULL);")
        cur.execute("INSERT INTO episode VALUES (50, 201, 10, 'May the Giant Be with You', '2', '1');")
        cur.execute("INSERT INTO videoversion VALUES (201, 50, 'episode', 1, 40400);")
        cur.execute("INSERT INTO videoversion VALUES (202, 50, 'episode', 1, 40402);")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.bak_patcher = patch(
            "lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups")
        )
        self.vu_patcher = patch(
            "lib.version_updater.translate_path", return_value=os.path.join(self.temp_dir, "addon_data")
        )
        self.bak_patcher.start()
        self.vu_patcher.start()

    def tearDown(self):
        self.vu_patcher.stop()
        self.bak_patcher.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_get_multiversion_items(self):
        from lib.default_version_manager import get_multiversion_items
        items = get_multiversion_items(self.adapter)
        self.assertEqual(len(items), 2)

        movie_item = next(it for it in items if it.media_type == "movie")
        self.assertEqual(movie_item.id_media, 1)
        self.assertEqual(movie_item.title, "Blade Runner")
        self.assertEqual(len(movie_item.versions), 2)
        self.assertEqual(movie_item.default_file_id, 101)
        self.assertEqual(movie_item.get_default_version().id_file, 101)

        ep_item = next(it for it in items if it.media_type == "episode")
        self.assertEqual(ep_item.id_media, 50)
        self.assertIn("Twin Peaks", ep_item.title)
        self.assertEqual(len(ep_item.versions), 2)
        self.assertEqual(ep_item.default_file_id, 201)

    def test_swap_default_version_movie(self):
        from lib.default_version_manager import swap_default_version
        success, bak_info = swap_default_version(
            self.adapter,
            id_media=1,
            media_type="movie",
            target_file_id=102,
            sync_watched=True,
            retention=3
        )
        self.assertTrue(success)

        # Verify movie table now points to 102
        rows = self.adapter.query("SELECT idFile FROM movie WHERE idMovie = 1")
        self.assertEqual(rows[0]["idFile"], 102)

        # Verify watched count transferred to new default file 102
        file_rows = self.adapter.query("SELECT playCount, lastPlayed FROM files WHERE idFile = 102")
        self.assertEqual(file_rows[0]["playCount"], 5)
        self.assertEqual(file_rows[0]["lastPlayed"], "2026-01-01 20:00:00")

    def test_swap_default_version_episode(self):
        from lib.default_version_manager import swap_default_version
        success, bak_info = swap_default_version(
            self.adapter,
            id_media=50,
            media_type="episode",
            target_file_id=202,
            sync_watched=True,
            retention=3
        )
        self.assertTrue(success)

        # Verify episode table now points to 202
        rows = self.adapter.query("SELECT idFile FROM episode WHERE idEpisode = 50")
        self.assertEqual(rows[0]["idFile"], 202)

        # Verify watched count transferred to new default file 202
        file_rows = self.adapter.query("SELECT playCount, lastPlayed FROM files WHERE idFile = 202")
        self.assertEqual(file_rows[0]["playCount"], 2)


class TestEpisodeVersionScan(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos146.db")

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute("CREATE TABLE tvshow (idShow INT PRIMARY KEY, c00 TEXT);")
        cur.execute("CREATE TABLE episode (idEpisode INT PRIMARY KEY, idFile INT, idShow INT, c00 TEXT, c12 TEXT, c13 TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")

        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition', 1, 1);")
        cur.execute("INSERT INTO path VALUES (1, 'smb://server/TV/Twin Peaks/Season 2/');")
        cur.execute("INSERT INTO tvshow VALUES (10, 'Twin Peaks');")

        # Episode file with an edition keyword in filename
        cur.execute("INSERT INTO files VALUES (301, 1, 'Twin.Peaks.S02E01.European.Cut.1080p.mkv', 0, NULL);")
        cur.execute("INSERT INTO episode VALUES (70, 301, 10, 'May the Giant Be with You', '2', '1');")

        # Pre-assign standard edition
        cur.execute("INSERT INTO videoversion VALUES (301, 70, 'episode', 1, 40400);")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.bak_patcher = patch(
            "lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups")
        )
        self.vu_patcher = patch(
            "lib.version_updater.translate_path", return_value=os.path.join(self.temp_dir, "addon_data")
        )
        self.bak_patcher.start()
        self.vu_patcher.start()

    def tearDown(self):
        self.vu_patcher.stop()
        self.bak_patcher.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_scan_and_update_episode(self):
        from lib.config import AddonSettings
        from lib.version_updater import VersionUpdater

        settings = AddonSettings()
        settings.scan_movies = False
        settings.scan_episodes = True
        settings.scan_filenames = True
        settings.scan_nfo = False
        settings.backup_retention = 3

        updater = VersionUpdater(self.adapter, settings)
        scan_res = updater.scan_for_changes()

        self.assertEqual(len(scan_res.changes), 1)
        change = scan_res.changes[0]
        self.assertEqual(change.media_type, "episode")
        self.assertEqual(change.id_media, 70)
        self.assertEqual(change.target_type, "European Cut")

        # Apply changes
        update_res = updater.apply_changes(scan_res.changes)
        self.assertEqual(update_res.applied_count, 1)

        # Verify database record updated
        rows = self.adapter.query("""
            SELECT v.idFile, v.idType, vt.name 
            FROM videoversion v 
            JOIN videoversiontype vt ON v.idType = vt.id 
            WHERE v.idFile = 301 AND v.media_type = 'episode'
        """)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "European Cut")
        self.assertGreaterEqual(rows[0]["idType"], 40801)

    def test_duplicate_idfile_updates_instead_of_insert_error(self):
        from lib.config import AddonSettings
        from lib.version_updater import VersionUpdater, PlannedChange
        from lib.run_logger import build_summary_lines, write_run_log

        # Insert an existing videoversion row with a different media_type or stale entry for idFile 302
        self.adapter.execute("INSERT INTO files VALUES (302, 1, 'Twin.Peaks.S02E02.Extended.Cut.1080p.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO episode VALUES (71, 302, 10, 'Coma', '2', '2');")
        self.adapter.execute("INSERT INTO videoversion VALUES (302, 71, 'video', 1, 40400);")
        self.adapter.commit()

        settings = AddonSettings()
        settings.scan_movies = False
        settings.scan_episodes = True
        settings.scan_filenames = True
        settings.scan_nfo = False
        settings.backup_retention = 3

        updater = VersionUpdater(self.adapter, settings)
        updater.load_version_types()
        change = PlannedChange(
            id_media=71,
            media_type="episode",
            title="Twin Peaks - S02E02 - Coma",
            id_file=302,
            filename="Twin.Peaks.S02E02.Extended.Cut.1080p.mkv",
            current_type="None",
            target_type="Extended Edition",
            in_videoversion=False  # Force code path where caller thought it was an INSERT
        )
        res = updater.apply_changes([change])
        self.assertEqual(res.applied_count, 1)

        rows = self.adapter.query("SELECT idType FROM videoversion WHERE idFile = 302")
        self.assertEqual(len(rows), 1)
        self.assertGreaterEqual(rows[0]["idType"], 40801)

        with patch("lib.run_logger.translate_path", return_value=os.path.join(self.temp_dir, "logs")):
            lines = build_summary_lines(
                config="SQLite Test",
                total_scanned=1,
                changes=[change],
                applied_count=res.applied_count,
                new_types=res.new_types_created,
                backup_info=res.backup_info
            )
            log_path = write_run_log(lines)
            self.assertTrue(os.path.exists(log_path))
            with open(log_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Status: Success", content)
            self.assertIn("Extended Edition", content)

    def test_db_label_normalization(self):
        from lib.version_updater import find_normalizable_labels, apply_label_normalization

        self.adapter.execute("INSERT INTO videoversiontype VALUES (40407, 'Director''s Cut', 1, 1);")
        self.adapter.execute("INSERT INTO videoversiontype VALUES (40813, 'DIRECTORS_CUT', 2, 1);")
        self.adapter.execute("INSERT INTO videoversiontype VALUES (40814, 'NONE', 2, 1);")
        self.adapter.execute("INSERT INTO files VALUES (303, 1, 'Movie.A.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO files VALUES (304, 1, 'Movie.B.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO videoversion VALUES (303, 72, 'movie', 1, 40813);")
        self.adapter.execute("INSERT INTO videoversion VALUES (304, 73, 'movie', 1, 40814);")
        self.adapter.commit()

        mappings = find_normalizable_labels(self.adapter)
        self.assertEqual(len(mappings), 2)

        updated_rows, removed_types, _ = apply_label_normalization(self.adapter, mappings, retention=3)
        self.assertEqual(updated_rows, 2)
        self.assertEqual(removed_types, 2)

        r_a = self.adapter.query("SELECT idType FROM videoversion WHERE idFile = 303")
        r_b = self.adapter.query("SELECT idType FROM videoversion WHERE idFile = 304")
        self.assertEqual(r_a[0]["idType"], 40407)
        self.assertEqual(r_b[0]["idType"], 40400)


class TestAdvancedFeatures(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos146.db")
        self.media_dir = os.path.join(self.temp_dir, "Movies", "Donnie Darko")
        self.hot_fuzz_dir = os.path.join(self.temp_dir, "Movies", "Hot Fuzz")
        os.makedirs(self.media_dir, exist_ok=True)
        os.makedirs(self.hot_fuzz_dir, exist_ok=True)

        # Shared folder with movie.nfo saying Theatrical Cut, plus a Directors Cut mkv
        with open(os.path.join(self.media_dir, "movie.nfo"), "w", encoding="utf-8") as f:
            f.write("<movie><title>Donnie Darko</title><edition>Theatrical Cut</edition></movie>")
        with open(os.path.join(self.media_dir, "Donnie.Darko.2001.Directors.Cut.2160p.mkv"), "w") as f:
            f.write("")
        with open(os.path.join(self.media_dir, "Donnie.Darko.2001.2160p.mkv"), "w") as f:
            f.write("")

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute("CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, c00 TEXT);")
        cur.execute("CREATE TABLE uniqueid (uniqueid_id INT PRIMARY KEY, media_id INT, media_type TEXT, value TEXT, type TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")

        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition', 1, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40406, 'Theatrical Cut', 1, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40407, 'Director''s Cut', 1, 1);")

        cur.execute("INSERT INTO path VALUES (1, ?);", (self.media_dir + os.sep,))
        cur.execute("INSERT INTO path VALUES (2, ?);", (self.hot_fuzz_dir + os.sep,))
        cur.execute("INSERT INTO files VALUES (1, 1, 'Donnie.Darko.2001.Directors.Cut.2160p.mkv', 1, '2026-01-01');")
        cur.execute("INSERT INTO files VALUES (2, 1, 'Donnie.Darko.2001.2160p.mkv', 0, NULL);")
        cur.execute("INSERT INTO files VALUES (3, 2, 'Hot.Fuzz.2007.2160p.DV.HDR.mkv', 0, NULL);")
        cur.execute("INSERT INTO files VALUES (4, 2, 'Hot.Fuzz.2007.1080p.mkv', 0, NULL);")

        # Donnie Darko as 2 duplicate movies sharing TMDB 141
        cur.execute("INSERT INTO movie VALUES (10, 1, 'Donnie Darko');")
        cur.execute("INSERT INTO movie VALUES (11, 2, 'Donnie Darko');")
        cur.execute("INSERT INTO uniqueid VALUES (1, 10, 'movie', '141', 'tmdb');")
        cur.execute("INSERT INTO uniqueid VALUES (2, 11, 'movie', '141', 'tmdb');")

        # Hot Fuzz already grouped multi-version without edition tags
        cur.execute("INSERT INTO movie VALUES (20, 3, 'Hot Fuzz');")
        cur.execute("INSERT INTO videoversion VALUES (3, 20, 'movie', 1, 40400);")
        cur.execute("INSERT INTO videoversion VALUES (4, 20, 'movie', 1, 40400);")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.bak_patcher = patch("lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups"))
        self.vu_patcher = patch("lib.version_updater.translate_path", return_value=os.path.join(self.temp_dir, "addon_data"))
        self.cm_patcher = patch("lib.custom_mappings.translate_path", return_value=os.path.join(self.temp_dir, "addon_data"))
        self.bak_patcher.start()
        self.vu_patcher.start()
        self.cm_patcher.start()

    def tearDown(self):
        self.cm_patcher.stop()
        self.vu_patcher.stop()
        self.bak_patcher.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_quality_parser_and_custom_mappings(self):
        from lib.filename_parser import parse_quality_from_filename, normalize_edition_name
        from lib.custom_mappings import clear_custom_mappings_cache

        self.assertEqual(parse_quality_from_filename("Movie.2020.2160p.DV.HDR.mkv"), "4K DV/HDR")
        self.assertEqual(parse_quality_from_filename("Movie.2020.1080p.BluRay.mkv"), "1080p")

        addon_data = os.path.join(self.temp_dir, "addon_data")
        os.makedirs(addon_data, exist_ok=True)
        import json
        with open(os.path.join(addon_data, "custom_mappings.json"), "w", encoding="utf-8") as f:
            json.dump({"rename": {"MY_RARE_CUT": "Rare Studio Cut"}, "ignore": ["JUNK_TAG"]}, f)
        clear_custom_mappings_cache()

        self.assertEqual(normalize_edition_name("MY_RARE_CUT"), "Rare Studio Cut")
        self.assertIsNone(normalize_edition_name("JUNK_TAG"))

    def test_shared_folder_precedence_quality_and_incremental(self):
        from lib.config import AddonSettings
        from lib.version_updater import VersionUpdater

        settings = AddonSettings()
        settings.scan_movies = True
        settings.scan_episodes = False
        settings.scan_nfo = True
        settings.scan_filenames = True
        settings.incremental_scan = True

        updater = VersionUpdater(self.adapter, settings)
        res = updater.scan_for_changes()
        by_file = {c.id_file: c.target_type for c in res.changes}

        # Shared folder: Directors.Cut filename beats shared movie.nfo (Theatrical Cut)
        self.assertEqual(by_file[1], "Director's Cut")
        # Hot Fuzz multi-version without edition must NOT be named after quality
        self.assertNotIn(3, by_file)
        self.assertNotIn(4, by_file)

        # Second incremental scan should skip previously scanned files
        res2 = updater.scan_for_changes()
        self.assertEqual(len(res2.changes), 0)

        # Force full rescan finds the editioned item again
        res3 = updater.scan_for_changes(force_full=True)
        self.assertGreaterEqual(len(res3.changes), 1)

    def test_group_duplicate_movies(self):
        from lib.duplicate_grouper import find_duplicate_movies, group_duplicate_movies

        groups = find_duplicate_movies(self.adapter)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].primary["idMovie"], 10)

        merged_movies, merged_files, _ = group_duplicate_movies(self.adapter, groups, retention=3)
        self.assertEqual(merged_movies, 1)
        self.assertEqual(merged_files, 1)

        movies_left = self.adapter.query("SELECT idMovie FROM movie WHERE idMovie IN (10, 11)")
        self.assertEqual(len(movies_left), 1)
        vv_rows = self.adapter.query("SELECT idFile, idMedia FROM videoversion WHERE idMedia = 10")
        self.assertEqual(len(vv_rows), 2)


class TestMissingMetadataUpdater(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos146.db")
        self.show_dir = os.path.join(self.temp_dir, "TV", "Penny Dreadful")
        self.movie_dir = os.path.join(self.temp_dir, "Movies", "Alien")
        os.makedirs(self.show_dir, exist_ok=True)
        os.makedirs(self.movie_dir, exist_ok=True)

        # Local tvshow.nfo + season01.nfo + episode.nfo
        with open(os.path.join(self.show_dir, "tvshow.nfo"), "w", encoding="utf-8") as f:
            f.write(
                '<tvshow><title>Penny Dreadful</title><plot>Dark Victorian tale.</plot>'
                '<mpaa>US:TV-MA</mpaa><genre>Drama</genre><genre>Horror</genre>'
                '<studio>Showtime</studio><actor><name>Eva Green</name><role>Vanessa Ives</role></actor>'
                '<namedseason number="1">Origin</namedseason></tvshow>'
            )
        with open(os.path.join(self.show_dir, "season01.nfo"), "w", encoding="utf-8") as f:
            f.write("<season><plot>Victorian London horrors unfold.</plot></season>")
        with open(os.path.join(self.show_dir, "Penny.Dreadful.S01E01.nfo"), "w", encoding="utf-8") as f:
            f.write(
                "<episodedetails><plot>Night Work begins.</plot><runtime>55</runtime>"
                "<fileinfo><streamdetails><video><codec>hevc</codec><width>1920</width><height>1080</height><durationinseconds>3300</durationinseconds></video>"
                "<audio><codec>eac3</codec><channels>6</channels><language>eng</language></audio></streamdetails></fileinfo>"
                "</episodedetails>"
            )

        # Local movie.nfo with full metadata + streamdetails
        with open(os.path.join(self.movie_dir, "movie.nfo"), "w", encoding="utf-8") as f:
            f.write(
                "<movie><plot>In space no one can hear you scream.</plot><tagline>The eighth passenger.</tagline>"
                "<mpaa>Rated R</mpaa><runtime>117</runtime><genre>Sci-Fi</genre><genre>Horror</genre>"
                "<studio>20th Century Fox</studio><actor><name>Sigourney Weaver</name><role>Ripley</role></actor>"
                "<fileinfo><streamdetails><video><codec>hevc</codec><width>3840</width><height>2160</height><hdrtype>dolbyvision</hdrtype><durationinseconds>7020</durationinseconds></video>"
                "<audio><codec>truehd</codec><channels>8</channels><language>eng</language></audio>"
                "<subtitle><language>eng</language></subtitle></streamdetails></fileinfo>"
                "</movie>"
            )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute("CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, c00 TEXT, c01 TEXT, c03 TEXT, c11 TEXT, c12 TEXT, c14 TEXT, c18 TEXT);")
        cur.execute("CREATE TABLE tvshow (idShow INT PRIMARY KEY, c00 TEXT, c01 TEXT, c08 TEXT, c13 TEXT, c14 TEXT);")
        cur.execute("CREATE TABLE episode (idEpisode INT PRIMARY KEY, idFile INT, idShow INT, c00 TEXT, c01 TEXT, c09 TEXT, c12 TEXT, c13 TEXT);")
        cur.execute("CREATE TABLE tvshowlinkpath (idShow INT, idPath INT);")
        cur.execute("CREATE TABLE seasons (idSeason INT PRIMARY KEY, idShow INT, season INT, name TEXT, userrating INT, plot TEXT);")
        cur.execute("CREATE TABLE uniqueid (uniqueid_id INT PRIMARY KEY, media_id INT, media_type TEXT, value TEXT, type TEXT);")
        cur.execute("CREATE TABLE genre (genre_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        cur.execute("CREATE TABLE genre_link (genre_id INT, media_id INT, media_type TEXT);")
        cur.execute("CREATE TABLE studio (studio_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        cur.execute("CREATE TABLE studio_link (studio_id INT, media_id INT, media_type TEXT);")
        cur.execute("CREATE TABLE actor (actor_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, art_urls TEXT);")
        cur.execute("CREATE TABLE actor_link (actor_id INT, media_id INT, media_type TEXT, role TEXT, cast_order INT);")
        cur.execute(
            "CREATE TABLE streamdetails (idFile INT, iStreamType INT, strVideoCodec TEXT, fVideoAspect REAL, "
            "iVideoWidth INT, iVideoHeight INT, strAudioCodec TEXT, iAudioChannels INT, strAudioLanguage TEXT, "
            "strSubtitleLanguage TEXT, iVideoDuration INT, strStereoMode TEXT, strVideoLanguage TEXT, strHdrType TEXT);"
        )
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")

        cur.execute("INSERT INTO path VALUES (1, ?);", (self.show_dir + os.sep,))
        cur.execute("INSERT INTO path VALUES (2, ?);", (self.movie_dir + os.sep,))
        cur.execute("INSERT INTO tvshow VALUES (1, 'Penny Dreadful', '', '', '', '');")
        cur.execute("INSERT INTO tvshowlinkpath VALUES (1, 1);")
        cur.execute("INSERT INTO uniqueid VALUES (1, 1, 'tvshow', '54671', 'tmdb');")

        # Season 1 has NFO, Season 2 has no NFO (uses TMDbHelper fallback)
        cur.execute("INSERT INTO seasons VALUES (10, 1, 1, 'Season 1', 0, NULL);")
        cur.execute("INSERT INTO seasons VALUES (11, 1, 2, '', 0, '');")

        # Episode 1 missing plot/runtime/streamdetails
        cur.execute("INSERT INTO files VALUES (99, 1, 'Penny.Dreadful.S01E01.mkv', 0, NULL);")
        cur.execute("INSERT INTO episode VALUES (20, 99, 1, 'Night Work', '', '0', '1', '1');")

        # Movie missing all fields + streamdetails
        cur.execute("INSERT INTO files VALUES (100, 2, 'Alien.1979.mkv', 0, NULL);")
        cur.execute("INSERT INTO movie VALUES (50, 100, 'Alien', '', NULL, '', '', '', '');")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.bak_patcher = patch("lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups"))
        self.meta_patcher = patch("lib.metadata_updater.translate_path", return_value=os.path.join(self.temp_dir, "addon_data"))
        self.bak_patcher.start()
        self.meta_patcher.start()

    def tearDown(self):
        self.meta_patcher.stop()
        self.bak_patcher.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_scan_and_apply_missing_metadata_nfo_and_tmdbhelper(self):
        from lib.config import AddonSettings
        from lib.metadata_updater import MetadataUpdater

        settings = AddonSettings()
        settings.season_scan_nfo = True
        settings.season_scan_tmdb = True
        settings.only_missing_season_plots = True
        settings.update_season_names = True
        settings.update_missing_movie_plots = True
        settings.update_missing_tv_metadata = True
        settings.update_missing_streamdetails = True

        updater = MetadataUpdater(self.adapter, settings)
        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_season_details", return_value={
                 "name": "Season 2: Witches",
                 "plot": "Evelyn Poole targets Vanessa."
             }):
            total, changes = updater.scan_missing_metadata(
                include_seasons=True, include_movies=True, include_tvshows=True, include_episodes=True
            )
            self.assertEqual(total, 5)
            self.assertEqual(len(changes), 5)

            applied, _ = updater.apply_metadata_changes(changes)
            self.assertEqual(applied, 5)

        s1 = self.adapter.query("SELECT name, plot FROM seasons WHERE idSeason = 10")[0]
        self.assertEqual(s1["name"], "Origin")
        self.assertEqual(s1["plot"], "Victorian London horrors unfold.")

        s2 = self.adapter.query("SELECT name, plot FROM seasons WHERE idSeason = 11")[0]
        self.assertEqual(s2["name"], "Season 2: Witches")
        self.assertEqual(s2["plot"], "Evelyn Poole targets Vanessa.")

        mov = self.adapter.query("SELECT c01, c03, c11, c12, c14, c18 FROM movie WHERE idMovie = 50")[0]
        self.assertEqual(mov["c01"], "In space no one can hear you scream.")
        self.assertEqual(mov["c03"], "The eighth passenger.")
        self.assertEqual(mov["c11"], "7020")
        self.assertEqual(mov["c12"], "Rated R")
        self.assertEqual(mov["c14"], "Sci-Fi / Horror")
        self.assertEqual(mov["c18"], "20th Century Fox")

        tv = self.adapter.query("SELECT c01, c08, c13, c14 FROM tvshow WHERE idShow = 1")[0]
        self.assertEqual(tv["c01"], "Dark Victorian tale.")
        self.assertEqual(tv["c08"], "Drama / Horror")
        self.assertEqual(tv["c13"], "US:TV-MA")
        self.assertEqual(tv["c14"], "Showtime")

        ep = self.adapter.query("SELECT c01, c09 FROM episode WHERE idEpisode = 20")[0]
        self.assertEqual(ep["c01"], "Night Work begins.")
        self.assertEqual(ep["c09"], "3300")

        mov_sd = self.adapter.query("SELECT * FROM streamdetails WHERE idFile = 100")
        self.assertEqual(len(mov_sd), 3)  # video + audio + subtitle
        ep_sd = self.adapter.query("SELECT * FROM streamdetails WHERE idFile = 99")
        self.assertEqual(len(ep_sd), 2)   # video + audio
        mov_cast = self.adapter.query("SELECT * FROM actor_link WHERE media_id = 50 AND media_type = 'movie'")
        self.assertEqual(len(mov_cast), 1)

        # Verify IMDB -> TMDB fallback helper
        with patch.object(updater.tmdb, "_request_json", return_value={"movie_results": [{"id": 348}]}):
            self.assertEqual(updater.tmdb.resolve_tmdb_id_from_imdb("tt0078748", "movie"), "348")

        # Verify TMDB safe rate limiter (47 req/s = 50 - 5%)
        from lib.tmdbhelper_client import RateLimiter, TMDB_SAFE_RPS
        self.assertEqual(TMDB_SAFE_RPS, 47)
        import time
        rl = RateLimiter(max_requests=3, window_seconds=0.15)
        t0 = time.monotonic()
        for _ in range(4):
            rl.acquire()
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.10)

    def test_omdb_daily_quota_limit(self):
        from lib.omdb_client import OMDbFallbackClient, OMDB_SAFE_DAILY_LIMIT
        self.assertEqual(OMDB_SAFE_DAILY_LIMIT, 950)

        with patch("lib.omdb_client.translate_path", return_value=os.path.join(self.temp_dir, "addon_data")):
            client = OMDbFallbackClient(api_key="test_key", daily_limit=2)
            self.assertEqual(client.get_remaining_daily_quota(), 2)
            self.assertTrue(client._reserve_quota_slot())
            self.assertTrue(client._reserve_quota_slot())
            self.assertEqual(client.get_remaining_daily_quota(), 0)
            # 3rd request on the same day must be blocked
            self.assertFalse(client._reserve_quota_slot())

    def test_accent_insensitive_actor_dedup(self):
        from lib.metadata_updater import MetadataUpdater, MetadataChange
        from lib.config import AddonSettings

        # Pre-seed 'Sinead Matthews' without accent (simulating MariaDB utf8mb4 collation)
        self.adapter.execute("INSERT INTO actor (name, art_urls) VALUES ('Sinead Matthews', '')")
        self.adapter.commit()

        updater = MetadataUpdater(self.adapter, AddonSettings())
        ch = MetadataChange(
            target_table="movie",
            id_col="idMovie",
            id_val=50,
            media_label="Alien",
            cast=[{"name": "Sinéad Matthews", "role": "Role", "order": 0, "thumb": ""}],
            media_type="movie"
        )
        applied, _ = updater.apply_metadata_changes([ch])
        self.assertEqual(applied, 1)

        actors = self.adapter.query("SELECT * FROM actor WHERE name LIKE 'Sin%Matthews'")
        self.assertEqual(len(actors), 1)


class TestMetaMenderEnhancements(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos154.db")
        self.mov_dir = os.path.join(self.temp_dir, "Movies", "Dune")
        self.home_dir = os.path.join(self.temp_dir, "Home Videos", "Vacation")
        self.show_dir = os.path.join(self.temp_dir, "TV", "Severance")
        os.makedirs(self.mov_dir, exist_ok=True)
        os.makedirs(self.home_dir, exist_ok=True)
        os.makedirs(self.show_dir, exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT, idParentPath INT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute(
            "CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, idSet INT, c00 TEXT, c01 TEXT, c03 TEXT, "
            "c06 TEXT, c11 TEXT, c12 TEXT, c14 TEXT, c15 TEXT, c18 TEXT);"
        )
        cur.execute("CREATE TABLE sets (idSet INT PRIMARY KEY, strSet TEXT, strOverview TEXT);")
        cur.execute("CREATE TABLE tvshow (idShow INT PRIMARY KEY, c00 TEXT, c01 TEXT, c08 TEXT, c13 TEXT, c14 TEXT);")
        cur.execute(
            "CREATE TABLE episode (idEpisode INT PRIMARY KEY, idFile INT, idShow INT, c00 TEXT, c01 TEXT, "
            "c04 TEXT, c09 TEXT, c10 TEXT, c12 TEXT, c13 TEXT);"
        )
        cur.execute("CREATE TABLE tvshowlinkpath (idShow INT, idPath INT);")
        cur.execute("CREATE TABLE seasons (idSeason INT PRIMARY KEY, idShow INT, season INT, name TEXT, userrating INT, plot TEXT);")
        cur.execute("CREATE TABLE uniqueid (uniqueid_id INT PRIMARY KEY, media_id INT, media_type TEXT, value TEXT, type TEXT);")
        cur.execute("CREATE TABLE actor (actor_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, art_urls TEXT);")
        cur.execute("CREATE TABLE actor_link (actor_id INT, media_id INT, media_type TEXT, role TEXT, cast_order INT);")
        cur.execute("CREATE TABLE director_link (actor_id INT, media_id INT, media_type TEXT);")
        cur.execute("CREATE TABLE writer_link (actor_id INT, media_id INT, media_type TEXT);")
        cur.execute("CREATE TABLE art (art_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INT, media_type TEXT, type TEXT, url TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")

        cur.execute("INSERT INTO path VALUES (1, ?, 0);", (self.mov_dir + os.sep,))
        cur.execute("INSERT INTO path VALUES (2, ?, 0);", (self.home_dir + os.sep,))
        cur.execute("INSERT INTO path VALUES (3, ?, 0);", (self.show_dir + os.sep,))

        cur.execute("INSERT INTO sets VALUES (5, 'Dune Collection', '');")
        cur.execute("INSERT INTO files VALUES (10, 1, 'Dune.2021.mkv', 0, NULL);")
        cur.execute(
            "INSERT INTO movie VALUES (1, 10, 5, 'Dune', 'Plot ok', 'Tagline ok', '', '9300', 'Rated PG-13', 'Sci-Fi', '', 'Legendary');"
        )
        cur.execute("INSERT INTO uniqueid VALUES (1, 1, 'movie', '438631', 'tmdb');")

        # Excluded Home Videos movie (should be ignored)
        cur.execute("INSERT INTO files VALUES (11, 2, 'Beach.Directors.Cut.mkv', 0, NULL);")
        cur.execute("INSERT INTO movie VALUES (2, 11, NULL, 'Beach Trip', '', '', '', '', '', '', '', '');")

        # TV show + Episode with placeholder title 'Episode 1' and auto-generated video thumb
        cur.execute("INSERT INTO tvshow VALUES (3, 'Severance', 'Work-life split.', 'Drama', 'US:TV-MA', 'Apple TV+');")
        cur.execute("INSERT INTO tvshowlinkpath VALUES (3, 3);")
        cur.execute("INSERT INTO uniqueid VALUES (2, 3, 'tvshow', '95396', 'tmdb');")
        cur.execute("INSERT INTO actor VALUES (1, 'Adam Scott', '');")
        cur.execute("INSERT INTO actor_link VALUES (1, 3, 'tvshow', 'Mark', 0);")
        cur.execute("INSERT INTO actor_link VALUES (1, 1, 'movie', 'Cameo', 0);")

        cur.execute("INSERT INTO files VALUES (12, 3, 'Severance.S01E01.mkv', 0, NULL);")
        cur.execute("INSERT INTO episode VALUES (30, 12, 3, 'Episode 1', '', '', '3400', '', '1', '1');")
        cur.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (30, 'episode', 'thumb', 'image://video@smb%3a%2f%2fserver%2fSeverance.S01E01.mkv/');")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.addon_data_dir = os.path.join(self.temp_dir, "addon_data")
        self.p_bak = patch("lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups"))
        self.p_meta = patch("lib.metadata_updater.translate_path", return_value=self.addon_data_dir)
        self.p_aud = patch("lib.audit_manager._addon_data_dir", return_value=self.addon_data_dir)
        self.p_pf = patch("lib.path_filter.translate_path", return_value=self.addon_data_dir)
        self.p_bak.start()
        self.p_meta.start()
        self.p_aud.start()
        self.p_pf.start()

    def tearDown(self):
        self.p_pf.stop()
        self.p_aud.stop()
        self.p_meta.stop()
        self.p_bak.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_country_certifications_and_fallback_language(self):
        from lib.tmdbhelper_client import TMDbFallbackClient, is_foreign_certification

        client_dk = TMDbFallbackClient(
            api_key="dummy", language="da-DK", fallback_language="en-US", cert_country="DK"
        )
        # 1. Exact DK release_date certification + primary missing -> English translation fallback
        fake_movie = {
            "overview": "",
            "tagline": "",
            "runtime": 155,
            "genres": [{"name": "Sci-Fi"}],
            "production_companies": [{"name": "Legendary"}],
            "belongs_to_collection": {"id": 726871, "name": "Dune Samling"},
            "poster_path": "/dune_poster.jpg",
            "backdrop_path": "/dune_fanart.jpg",
            "images": {"logos": [{"iso_639_1": "en", "file_path": "/dune_logo.png"}]},
            "release_dates": {
                "results": [
                    {"iso_3166_1": "US", "release_dates": [{"type": 3, "certification": "PG-13"}]},
                    {"iso_3166_1": "DK", "release_dates": [{"type": 3, "certification": "11"}]},
                ]
            },
            "credits": {
                "cast": [{"name": "Timothée Chalamet", "character": "Paul", "order": 0, "profile_path": "/tim.jpg"}],
                "crew": [
                    {"name": "Denis Villeneuve", "job": "Director", "department": "Directing", "profile_path": "/denis.jpg"},
                    {"name": "Jon Spaihts", "job": "Screenplay", "department": "Writing", "profile_path": None},
                ],
            },
            "translations": {
                "translations": [
                    {"iso_639_1": "en", "iso_3166_1": "US", "data": {"overview": "Fallback English overview.", "tagline": "Beyond fear."}}
                ]
            },
        }
        with patch.object(client_dk, "_request_json", return_value=fake_movie):
            md = client_dk.get_movie_details("438631")
            self.assertEqual(md["mpaa"], "DK:11")
            self.assertEqual(md["plot"], "Fallback English overview.")
            self.assertEqual(md["tagline"], "Beyond fear.")
            self.assertEqual(md["directors"][0]["name"], "Denis Villeneuve")
            self.assertEqual(md["writers"][0]["name"], "Jon Spaihts")
            self.assertTrue(md["art"]["clearlogo"].endswith("/dune_logo.png"))
            self.assertEqual(md["collection_id"], "726871")

        # 2. Neighbor-country conversion when DK is absent (PG-13 -> age 13 -> DK:11; DE -> FSK 12)
        only_us = {"release_dates": {"results": [{"iso_3166_1": "US", "release_dates": [{"type": 3, "certification": "PG-13"}]}]}}
        self.assertEqual(client_dk._extract_movie_mpaa(only_us), "DK:11")
        client_de = TMDbFallbackClient(api_key="dummy", cert_country="DE")
        self.assertEqual(client_de._extract_movie_mpaa(only_us), "FSK 12")
        self.assertTrue(is_foreign_certification("Rated PG-13", "DK"))
        self.assertFalse(is_foreign_certification("DK:11", "DK"))

    def test_sets_crew_art_placeholder_episodes_exclusions_and_audit_locks(self):
        from lib.config import AddonSettings
        from lib.metadata_updater import MetadataUpdater
        from lib.audit_manager import FieldLockManager, AuditManager

        settings = AddonSettings()
        settings.excluded_paths = "Home Videos"
        settings.certification_country = "DK"
        settings.replace_foreign_certifications = True
        settings.update_missing_set_metadata = True
        settings.update_placeholder_episode_titles = True
        settings.update_missing_crew = True
        settings.update_missing_artwork = True
        settings.replace_autogenerated_episode_thumbs = True
        settings.omdb_fallback_enabled = False

        updater = MetadataUpdater(self.adapter, settings)

        fake_mov_td = {
            "plot": "Plot ok",
            "tagline": "Tagline ok",
            "runtime_sec": "9300",
            "mpaa": "DK:11",
            "genres": ["Sci-Fi"],
            "studios": ["Legendary"],
            "cast": [],
            "directors": [{"name": "Denis Villeneuve", "thumb": ""}],
            "writers": [{"name": "Jon Spaihts", "thumb": ""}],
            "art": {"poster": "https://image.tmdb.org/t/p/original/p.jpg", "fanart": "https://image.tmdb.org/t/p/original/f.jpg", "clearlogo": "https://image.tmdb.org/t/p/original/l.png"},
            "collection_id": "726871",
            "collection_name": "Dune Collection",
        }
        fake_coll_td = {
            "name": "Dune Collection",
            "overview": "Epic Arrakis saga.",
            "art": {"poster": "https://image.tmdb.org/t/p/original/set_p.jpg", "fanart": "https://image.tmdb.org/t/p/original/set_f.jpg"},
        }
        fake_tv_td = {
            "plot": "Work-life split.",
            "mpaa": "DK:15",
            "genres": ["Drama"],
            "studios": ["Apple TV+"],
            "cast": [],
            "art": {"poster": "https://image.tmdb.org/t/p/original/tv_p.jpg"},
        }
        fake_ep_td = {
            "title": "Good News About Hell",
            "plot": "Mark is promoted to department chief.",
            "runtime_sec": "3400",
            "cast": [],
            "directors": [{"name": "Ben Stiller", "thumb": ""}],
            "writers": [{"name": "Dan Erickson", "thumb": ""}],
            "art": {"thumb": "https://image.tmdb.org/t/p/original/ep_clean.jpg"},
        }

        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_movie_details", return_value=fake_mov_td), \
             patch.object(updater.tmdb, "get_collection_details", return_value=fake_coll_td), \
             patch.object(updater.tmdb, "get_tvshow_details", return_value=fake_tv_td), \
             patch.object(updater.tmdb, "get_episode_details", return_value=fake_ep_td):

            total, changes = updater.scan_missing_metadata(force_full=True)
            # Home Videos movie (idMovie=2) must be excluded! Remaining: Dune (1), Dune Set (5), Severance (3), Ep (30) = 4
            self.assertEqual(total, 4)
            self.assertEqual(len(changes), 4)

            applied, _ = updater.apply_metadata_changes(changes)
            self.assertEqual(applied, 4)

        # Verify movie localized MPAA + crew + links + art
        mov = self.adapter.query("SELECT c06, c12, c15 FROM movie WHERE idMovie = 1")[0]
        self.assertEqual(mov["c12"], "DK:11")
        self.assertEqual(mov["c15"], "Denis Villeneuve")
        self.assertEqual(mov["c06"], "Jon Spaihts")
        self.assertEqual(len(self.adapter.query("SELECT * FROM director_link WHERE media_id = 1 AND media_type = 'movie'")), 1)
        self.assertEqual(len(self.adapter.query("SELECT * FROM writer_link WHERE media_id = 1 AND media_type = 'movie'")), 1)
        self.assertEqual(len(self.adapter.query("SELECT * FROM art WHERE media_id = 1 AND media_type = 'movie'")), 3)

        # Verify excluded movie untouched
        excl_mov = self.adapter.query("SELECT c01 FROM movie WHERE idMovie = 2")[0]
        self.assertEqual(excl_mov["c01"], "")

        # Verify movie set overview + art
        srow = self.adapter.query("SELECT strOverview FROM sets WHERE idSet = 5")[0]
        self.assertEqual(srow["strOverview"], "Epic Arrakis saga.")
        self.assertEqual(len(self.adapter.query("SELECT * FROM art WHERE media_id = 5 AND media_type = 'set'")), 2)

        # Verify episode placeholder title replaced + crew + auto-generated thumb replaced
        eprow = self.adapter.query("SELECT c00, c01, c04, c10 FROM episode WHERE idEpisode = 30")[0]
        self.assertEqual(eprow["c00"], "Good News About Hell")
        self.assertEqual(eprow["c10"], "Ben Stiller")
        self.assertEqual(eprow["c04"], "Dan Erickson")
        ep_art = self.adapter.query("SELECT url FROM art WHERE media_id = 30 AND media_type = 'episode' AND type = 'thumb'")[0]
        self.assertEqual(ep_art["url"], "https://image.tmdb.org/t/p/original/ep_clean.jpg")

        # Verify AuditManager recorded old -> new MPAA and FieldLockManager prevents future overwrite
        db_key = self.adapter.get_display_name()
        audit_mgr = AuditManager(db_key)
        mov_audit = audit_mgr.get_item_audit("movie", 1)
        self.assertEqual(mov_audit["fields"]["c12"]["old"], "Rated PG-13")
        self.assertEqual(mov_audit["fields"]["c12"]["new"], "DK:11")

        # Simulate revert + lock of movie mpaa
        self.adapter.execute("UPDATE movie SET c12 = 'Rated PG-13' WHERE idMovie = 1")
        self.adapter.commit()
        lock_mgr = FieldLockManager(db_key)
        lock_mgr.lock_fields("movie", 1, ["mpaa"])

        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_movie_details", return_value=fake_mov_td):
            _, changes_after_lock = updater.scan_missing_metadata(
                include_seasons=False, include_movies=True, include_tvshows=False, include_episodes=False, include_sets=False, force_full=True
            )
            self.assertEqual(len(changes_after_lock), 0)


class TestV030Enhancements(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos154.db")
        self.addon_data_dir = os.path.join(self.temp_dir, "addon_data")
        self.mov_dir = os.path.join(self.temp_dir, "Movies")
        os.makedirs(self.mov_dir, exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT, idParentPath INT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute(
            "CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, idSet INT, c00 TEXT, c01 TEXT, c03 TEXT, "
            "c06 TEXT, c11 TEXT, c12 TEXT, c14 TEXT, c15 TEXT, c18 TEXT, c19 TEXT, c21 TEXT);"
        )
        cur.execute("CREATE TABLE sets (idSet INTEGER PRIMARY KEY AUTOINCREMENT, strSet TEXT, strOverview TEXT);")
        cur.execute("CREATE TABLE uniqueid (uniqueid_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INT, media_type TEXT, value TEXT, type TEXT);")
        cur.execute("CREATE TABLE country (country_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        cur.execute("CREATE TABLE country_link (country_id INT, media_id INT, media_type TEXT);")
        cur.execute("CREATE TABLE actor (actor_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, art_urls TEXT);")
        cur.execute("CREATE TABLE actor_link (actor_id INT, media_id INT, media_type TEXT, role TEXT, cast_order INT);")
        cur.execute("CREATE TABLE art (art_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INT, media_type TEXT, type TEXT, url TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")
        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition', 1, 1);")
        cur.execute("INSERT INTO path VALUES (1, ?, 0);", (self.mov_dir + os.sep,))

        # Two Matrix movies (only imdb IDs, no tmdb IDs, no idSet, missing trailer & country)
        cur.execute("INSERT INTO files VALUES (1, 1, 'The.Matrix.1999.mkv', 1, NULL);")
        cur.execute("INSERT INTO files VALUES (2, 1, 'The.Matrix.Reloaded.2003.mkv', 0, NULL);")
        # Single standalone franchise movie (should NOT auto-create a set when movie_sets_min_two=True)
        cur.execute("INSERT INTO files VALUES (3, 1, 'John.Wick.2014.mkv', 0, NULL);")
        # Duplicate entry for The Matrix with orphaned art & actor_link
        cur.execute("INSERT INTO files VALUES (4, 1, 'The.Matrix.1999.IMAX.mkv', 0, NULL);")

        cur.execute("INSERT INTO movie VALUES (10, 1, 0, 'The Matrix', 'Plot1', 'Tag1', 'Wachowski', '8160', 'Rated R', 'Sci-Fi', 'Wachowski', 'WB', '', '');")
        cur.execute("INSERT INTO movie VALUES (11, 2, 0, 'The Matrix Reloaded', 'Plot2', 'Tag2', 'Wachowski', '8280', 'Rated R', 'Sci-Fi', 'Wachowski', 'WB', '', '');")
        cur.execute("INSERT INTO movie VALUES (12, 3, 0, 'John Wick', 'Plot3', 'Tag3', 'Kolstad', '6060', 'Rated R', 'Action', 'Stahelski', 'Lionsgate', '', '');")
        cur.execute("INSERT INTO movie VALUES (13, 4, 0, 'The Matrix', 'Dup', '', '', '8160', 'Rated R', 'Sci-Fi', '', 'WB', '', '');")

        cur.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (10, 'movie', 'tt0133093', 'imdb');")
        cur.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (11, 'movie', 'tt0234215', 'imdb');")
        cur.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (12, 'movie', 'tt2911666', 'imdb');")
        cur.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (13, 'movie', 'tt0133093', 'imdb');")

        # Orphaned art & actor_link on duplicate movie 13
        cur.execute("INSERT INTO actor VALUES (1, 'Keanu Reeves', '');")
        cur.execute("INSERT INTO actor_link VALUES (1, 10, 'movie', 'Neo', 0);")
        cur.execute("INSERT INTO actor_link VALUES (1, 11, 'movie', 'Neo', 0);")
        cur.execute("INSERT INTO actor_link VALUES (1, 12, 'movie', 'Wick', 0);")
        cur.execute("INSERT INTO actor_link VALUES (1, 13, 'movie', 'Neo', 0);")
        cur.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (13, 'movie', 'poster', 'https://example.com/dup.jpg');")

        conn.commit()
        conn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.p_bak = patch("lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups"))
        self.p_meta = patch("lib.metadata_updater.translate_path", return_value=self.addon_data_dir)
        self.p_aud = patch("lib.audit_manager._addon_data_dir", return_value=self.addon_data_dir)
        self.p_pf = patch("lib.path_filter.translate_path", return_value=self.addon_data_dir)
        self.p_svc = patch("service.translate_path", return_value=self.addon_data_dir)
        self.p_bak.start()
        self.p_meta.start()
        self.p_aud.start()
        self.p_pf.start()
        self.p_svc.start()

    def tearDown(self):
        self.p_svc.stop()
        self.p_pf.stop()
        self.p_aud.stop()
        self.p_meta.stop()
        self.p_bak.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_season_batching_for_episodes_and_persisted_schedule(self):
        from lib.tmdbhelper_client import TMDbFallbackClient
        from service import save_service_state, load_service_state, is_schedule_due

        client = TMDbFallbackClient(api_key="dummy", language="en-US", fallback_language="en-US")
        fake_season_payload = {
            "name": "Season 1",
            "overview": "Season overview",
            "episodes": [
                {"episode_number": 1, "name": "Pilot", "overview": "Ep 1 plot", "runtime": 48, "still_path": "/s1.jpg", "crew": [], "guest_stars": []},
                {"episode_number": 2, "name": "Second", "overview": "Ep 2 plot", "runtime": 45, "still_path": "/s2.jpg", "crew": [], "guest_stars": []},
                {"episode_number": 3, "name": "Third", "overview": "Ep 3 plot", "runtime": 46, "still_path": "/s3.jpg", "crew": [], "guest_stars": []},
            ]
        }
        calls = []

        def fake_urlopen(req, timeout=10):
            calls.append(req.full_url)
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def read(self):
                    import json as _j
                    return _j.dumps(fake_season_payload).encode("utf-8")
            return Resp()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            e1 = client.get_episode_details("100", 1, 1)
            e2 = client.get_episode_details("100", 1, 2)
            e3 = client.get_episode_details("100", 1, 3)
            # All 3 episodes served from ONE single season HTTP request!
            self.assertEqual(len(calls), 1)
            self.assertEqual(e1["title"], "Pilot")
            self.assertEqual(e2["plot"], "Ep 2 plot")
            self.assertEqual(e3["runtime_sec"], "2760")

        # Persisted Monthly (720h) schedule across restarts
        save_service_state(1000.0, pending_run=False, last_run_iso="2026-11-01 12:00:00")
        st = load_service_state()
        self.assertEqual(st["last_schedule_run"], 1000.0)
        self.assertFalse(is_schedule_due(st["last_schedule_run"], 720, now_ts=1000.0 + 719 * 3600))
        self.assertTrue(is_schedule_due(st["last_schedule_run"], 720, now_ts=1000.0 + 720 * 3600))

    def test_duplicate_orphan_cleanup_auto_sets_uniqueid_trailers_countries_single_scan_and_diagnostics(self):
        from lib.duplicate_grouper import find_duplicate_movies, group_duplicate_movies
        from lib.config import AddonSettings
        from lib.metadata_updater import MetadataUpdater
        from lib.diagnostics import build_diagnostics_report

        # 1. Group duplicate Matrix movie (13 -> 10) and verify orphaned art & actor_link on 13 are cleaned
        groups = find_duplicate_movies(self.adapter)
        self.assertEqual(len(groups), 1)
        group_duplicate_movies(self.adapter, groups, retention=3)
        self.assertEqual(len(self.adapter.query("SELECT * FROM art WHERE media_id = 13 AND media_type = 'movie'")), 0)
        self.assertEqual(len(self.adapter.query("SELECT * FROM actor_link WHERE media_id = 13 AND media_type = 'movie'")), 0)

        # 2. Scan movies: Matrix 1 & 2 share collection_id '2344' (>=2 -> set created!), John Wick has '86311' (1 movie -> skipped!)
        settings = AddonSettings()
        settings.auto_create_movie_sets = True
        settings.movie_sets_min_two = True
        settings.update_missing_trailers = True
        settings.update_missing_countries = True
        settings.update_missing_artwork = False
        settings.omdb_fallback_enabled = False

        updater = MetadataUpdater(self.adapter, settings)
        imdb_to_tmdb = {"tt0133093": "603", "tt0234215": "604", "tt2911666": "245891"}
        tmdb_details = {
            "603": {
                "plot": "Plot1", "tagline": "Tag1", "runtime_sec": "8160", "mpaa": "Rated R",
                "genres": ["Sci-Fi"], "studios": ["WB"],
                "countries": ["United States", "Australia"],
                "trailer": "plugin://plugin.video.youtube/play/?video_id=vKQi3bBA1y8",
                "cast": [], "directors": [], "writers": [], "art": {},
                "collection_id": "2344", "collection_name": "The Matrix Collection",
            },
            "604": {
                "plot": "Plot2", "tagline": "Tag2", "runtime_sec": "8280", "mpaa": "Rated R",
                "genres": ["Sci-Fi"], "studios": ["WB"],
                "countries": ["United States"],
                "trailer": "plugin://plugin.video.youtube/play/?video_id=kYzz0FSgpSU",
                "cast": [], "directors": [], "writers": [], "art": {},
                "collection_id": "2344", "collection_name": "The Matrix Collection",
            },
            "245891": {
                "plot": "Plot3", "tagline": "Tag3", "runtime_sec": "6060", "mpaa": "Rated R",
                "genres": ["Action"], "studios": ["Lionsgate"],
                "countries": ["United States"],
                "trailer": "plugin://plugin.video.youtube/play/?video_id=C0BMx-qxsP4",
                "cast": [], "directors": [], "writers": [], "art": {},
                "collection_id": "86311", "collection_name": "John Wick Collection",
            },
        }

        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "resolve_tmdb_id_from_imdb", side_effect=lambda i, media_type="movie": imdb_to_tmdb.get(i, "")), \
             patch.object(updater.tmdb, "get_movie_details", side_effect=lambda tid: tmdb_details.get(tid)), \
             patch.object(updater.tmdb, "get_collection_details", return_value={
                 "name": "The Matrix Collection", "overview": "Machines vs Zion.", "art": {}
             }):
            # Test single-item scan on John Wick first
            jw_single = updater.scan_single_item("movie", 12)
            self.assertEqual(len(jw_single), 1)
            self.assertIsNone(jw_single[0].assign_set)  # min_two=True blocks 1-movie set!

            # Full scan applies Matrix set (2 movies), trailers, countries, and persists tmdb uniqueids
            _, changes = updater.scan_missing_metadata(
                include_seasons=False, include_movies=True, include_tvshows=False, include_episodes=False, include_sets=False, force_full=True
            )
            self.assertEqual(len(changes), 3)
            updater.apply_metadata_changes(changes)

        m10 = self.adapter.query("SELECT idSet, c19, c21 FROM movie WHERE idMovie = 10")[0]
        m11 = self.adapter.query("SELECT idSet FROM movie WHERE idMovie = 11")[0]
        m12 = self.adapter.query("SELECT idSet, c19, c21 FROM movie WHERE idMovie = 12")[0]
        self.assertGreater(m10["idSet"], 0)
        self.assertEqual(m10["idSet"], m11["idSet"])
        self.assertEqual(m12["idSet"], 0)  # John Wick stayed unassigned due to min_two=True!
        self.assertIn("vKQi3bBA1y8", m10["c19"])
        self.assertEqual(m10["c21"], "United States / Australia")
        self.assertEqual(len(self.adapter.query("SELECT * FROM country_link WHERE media_id = 10 AND media_type = 'movie'")), 2)

        # Verify resolved tmdb IDs were persisted into uniqueid!
        tmdb_uids = self.adapter.query("SELECT value FROM uniqueid WHERE media_id = 10 AND media_type = 'movie' AND type = 'tmdb'")
        self.assertEqual(len(tmdb_uids), 1)
        self.assertEqual(tmdb_uids[0]["value"], "603")

        # Verify Library Health & Quota Dashboard report
        diag_lines = build_diagnostics_report(self.adapter, settings)
        diag_text = "\n".join(diag_lines)
        self.assertIn("Library Health & Quota Dashboard", diag_text)
        self.assertIn("Movies: 3 | Movie Sets: 1", diag_text)


class TestV040Enhancements(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "MyVideos154.db")
        self.tex_db_path = os.path.join(self.temp_dir, "Textures14.db")
        self.thumbs_dir = os.path.join(self.temp_dir, "Thumbnails")
        self.addon_data_dir = os.path.join(self.temp_dir, "addon_data")
        self.mov_dir = os.path.join(self.temp_dir, "Movies")
        self.tv_dir = os.path.join(self.temp_dir, "TV", "Breaking Bad")
        os.makedirs(self.mov_dir, exist_ok=True)
        os.makedirs(self.tv_dir, exist_ok=True)
        os.makedirs(os.path.join(self.thumbs_dir, "a"), exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE path (idPath INT PRIMARY KEY, strPath TEXT, idParentPath INT);")
        cur.execute("CREATE TABLE files (idFile INT PRIMARY KEY, idPath INT, strFilename TEXT, playCount INT, lastPlayed TEXT);")
        cur.execute(
            "CREATE TABLE movie (idMovie INT PRIMARY KEY, idFile INT, idSet INT, c00 TEXT, c01 TEXT, c03 TEXT, "
            "c06 TEXT, c11 TEXT, c12 TEXT, c14 TEXT, c15 TEXT, c18 TEXT, c19 TEXT, c21 TEXT, c22 TEXT);"
        )
        cur.execute("CREATE TABLE tvshow (idShow INT PRIMARY KEY, c00 TEXT, c01 TEXT, c08 TEXT, c13 TEXT, c14 TEXT);")
        cur.execute("CREATE TABLE tvshowlinkpath (idShow INT, idPath INT);")
        cur.execute("CREATE TABLE seasons (idSeason INT PRIMARY KEY, idShow INT, season INT, name TEXT, plot TEXT);")
        cur.execute(
            "CREATE TABLE episode (idEpisode INT PRIMARY KEY, idFile INT, idShow INT, c00 TEXT, c01 TEXT, "
            "c04 TEXT, c09 TEXT, c10 TEXT, c12 TEXT, c13 TEXT, c18 TEXT);"
        )
        cur.execute(
            "CREATE TABLE bookmark (idBookmark INT PRIMARY KEY, idFile INT, timeInSeconds REAL, "
            "totalTimeInSeconds REAL, thumbNailImage TEXT, player TEXT, playerState TEXT, type INT);"
        )
        cur.execute("CREATE TABLE uniqueid (uniqueid_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INT, media_type TEXT, value TEXT, type TEXT);")
        cur.execute("CREATE TABLE actor (actor_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, art_urls TEXT);")
        cur.execute("CREATE TABLE actor_link (actor_id INT, media_id INT, media_type TEXT, role TEXT, cast_order INT);")
        cur.execute("CREATE TABLE art (art_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INT, media_type TEXT, type TEXT, url TEXT);")
        cur.execute("CREATE TABLE videoversion (idFile INT PRIMARY KEY, idMedia INT, media_type TEXT, itemType INT, idType INT);")
        cur.execute("CREATE TABLE videoversiontype (id INT PRIMARY KEY, name TEXT, owner INT, itemType INT);")
        cur.execute("INSERT INTO videoversiontype VALUES (40400, 'Standard Edition', 1, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40801, 'Director''s Cut', 2, 1);")
        cur.execute("INSERT INTO videoversiontype VALUES (40802, '4K DV/HDR', 2, 1);")
        cur.execute("INSERT INTO path VALUES (1, ?, 0);", (self.mov_dir + os.sep,))
        cur.execute("INSERT INTO path VALUES (2, ?, 0);", (self.tv_dir + os.sep,))
        conn.commit()
        conn.close()

        # Build Textures14.db
        tconn = sqlite3.connect(self.tex_db_path)
        tcur = tconn.cursor()
        tcur.execute("CREATE TABLE texture (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, cachedurl TEXT);")
        tcur.execute("CREATE TABLE sizes (idtexture INT, size INT, width INT, height INT);")
        tconn.commit()
        tconn.close()

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.patches = [
            patch("lib.backup_manager.translate_path", return_value=os.path.join(self.temp_dir, "backups")),
            patch("lib.metadata_updater.translate_path", return_value=self.addon_data_dir),
            patch("lib.version_updater.translate_path", return_value=self.addon_data_dir),
            patch("lib.audit_manager._addon_data_dir", return_value=self.addon_data_dir),
            patch("lib.path_filter.translate_path", return_value=self.addon_data_dir),
            patch("lib.custom_mappings.translate_path", return_value=self.addon_data_dir),
            patch("lib.texture_cache.find_latest_textures_db", return_value=self.tex_db_path),
            patch("lib.texture_cache.translate_path", return_value=self.thumbs_dir),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.adapter.close()
        shutil.rmtree(self.temp_dir)

    def test_default_version_swap_c22_bookmark_and_bulk_auto_rules(self):
        from lib.default_version_manager import swap_default_version, apply_auto_default_versions

        mov_p = self.mov_dir + os.sep
        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Blade.Runner.1982.Theatrical.1080p.mkv', 2, '2026-11-01');")
        self.adapter.execute("INSERT INTO files VALUES (2, 1, 'Blade.Runner.1982.Directors.Cut.1080p.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO files VALUES (3, 1, 'Blade.Runner.1982.Theatrical.2160p.DV.HDR.mkv', 0, NULL);")
        self.adapter.execute(
            "INSERT INTO movie VALUES (1, 1, 0, 'Blade Runner', 'Plot', 'Tag', 'Wri', '7000', 'Rated R', 'Sci-Fi', 'Dir', 'WB', '', 'US', ?);",
            (mov_p + "Blade.Runner.1982.Theatrical.1080p.mkv",)
        )
        self.adapter.execute("INSERT INTO videoversion VALUES (1, 1, 'movie', 1, 40400);")
        self.adapter.execute("INSERT INTO videoversion VALUES (2, 1, 'movie', 1, 40801);")
        self.adapter.execute("INSERT INTO videoversion VALUES (3, 1, 'movie', 1, 40802);")
        self.adapter.execute("INSERT INTO bookmark VALUES (1, 1, 1845.0, 7020.0, '', 'VideoPlayer', '', 1);")
        self.adapter.commit()

        # 1. Swap default 1 -> 2 and verify c22 playable path + playCount + active resume bookmark sync
        swap_default_version(self.adapter, id_media=1, media_type="movie", target_file_id=2, sync_watched=True, retention=3)
        mrow = self.adapter.query("SELECT idFile, c22 FROM movie WHERE idMovie = 1")[0]
        self.assertEqual(mrow["idFile"], 2)
        self.assertEqual(mrow["c22"], mov_p + "Blade.Runner.1982.Directors.Cut.1080p.mkv")
        f2 = self.adapter.query("SELECT playCount FROM files WHERE idFile = 2")[0]
        self.assertEqual(f2["playCount"], 2)
        bm2 = self.adapter.query("SELECT timeInSeconds FROM bookmark WHERE idFile = 2 AND type = 1")
        self.assertEqual(len(bm2), 1)
        self.assertEqual(bm2[0]["timeInSeconds"], 1845.0)

        # 2. Bulk auto-default rule '4k_hdr' picks idFile 3 (2160p DV/HDR)
        swapped, _ = apply_auto_default_versions(self.adapter, "4k_hdr", retention=3)
        self.assertEqual(swapped, 1)
        mrow2 = self.adapter.query("SELECT idFile, c22 FROM movie WHERE idMovie = 1")[0]
        self.assertEqual(mrow2["idFile"], 3)
        self.assertEqual(mrow2["c22"], mov_p + "Blade.Runner.1982.Theatrical.2160p.DV.HDR.mkv")

        # 3. Bulk auto-default rule 'directors_extended' picks idFile 2 (Director's Cut)
        swapped_dc, _ = apply_auto_default_versions(self.adapter, "directors_extended", retention=3)
        self.assertEqual(swapped_dc, 1)
        self.assertEqual(self.adapter.query("SELECT idFile FROM movie WHERE idMovie = 1")[0]["idFile"], 2)

    def test_smart_retry_backoff_in_metadata_scan_state(self):
        from lib.config import AddonSettings
        from lib.metadata_updater import MetadataUpdater

        self.adapter.execute("INSERT INTO tvshow VALUES (1, 'Severance', 'Show plot', 'Drama', 'TV-MA', 'Apple');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (1, 'tvshow', '95396', 'tmdb');")
        self.adapter.execute("INSERT INTO files VALUES (10, 2, 'Severance.S02E05.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO episode VALUES (50, 10, 1, 'Episode 5', '', '', '0', '', '2', '5', '');")
        self.adapter.commit()

        settings = AddonSettings()
        settings.season_scan_nfo = False
        settings.update_missing_artwork = False
        updater = MetadataUpdater(self.adapter, settings)

        # Attempt 1 at t=100,000: TMDB still only has placeholder 'Episode 5' and empty plot -> unresolved!
        empty_ep = {"title": "", "plot": "", "runtime_sec": "", "cast": [], "directors": [], "writers": [], "art": {}}
        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_episode_details", return_value=empty_ep):
            scanned1, ch1 = updater.scan_missing_metadata(
                include_seasons=False, include_movies=False, include_tvshows=False, include_episodes=True, include_sets=False,
                now_ts=100000
            )
            self.assertEqual(scanned1, 1)
            self.assertEqual(len(ch1), 0)

        # Attempt 2 at t=103,600 (+1h, inside 24h backoff): skipped!
        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_episode_details", return_value=empty_ep):
            scanned2, _ = updater.scan_missing_metadata(
                include_seasons=False, include_movies=False, include_tvshows=False, include_episodes=True, include_sets=False,
                now_ts=103600
            )
            self.assertEqual(scanned2, 0)

        # Attempt 3 at t=186,405 (>24h later): retried and now resolved!
        ready_ep = {"title": "Trojan's Horse", "plot": "Real plot arrived!", "runtime_sec": "2880", "cast": [], "directors": [], "writers": [], "art": {}}
        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_episode_details", return_value=ready_ep):
            scanned3, ch3 = updater.scan_missing_metadata(
                include_seasons=False, include_movies=False, include_tvshows=False, include_episodes=True, include_sets=False,
                now_ts=186405
            )
            self.assertEqual(scanned3, 1)
            self.assertEqual(len(ch3), 1)
            updater.apply_metadata_changes(ch3)

        ep_row = self.adapter.query("SELECT c00, c01, c09 FROM episode WHERE idEpisode = 50")[0]
        self.assertEqual(ep_row["c00"], "Trojan's Horse")
        self.assertEqual(ep_row["c01"], "Real plot arrived!")

    def test_fast_mysql_diff_backup_and_restore(self):
        from lib.db_adapter import MySQLAdapter

        class FakeMySQLAdapter(MySQLAdapter):
            def __init__(self, sqlite_delegate):
                super().__init__("127.0.0.1", 3306, "kodi", "kodi", "kodi22_videos154")
                self.resolved_db_name = "kodi22_videos154"
                self._s = sqlite_delegate

            def query(self, sql, params=None):
                return self._s.query(sql.replace("`", ""), params)

            def execute(self, sql, params=None):
                return self._s.execute(sql.replace("`", ""), params)

            def executemany(self, sql, params_list):
                return self._s.executemany(sql.replace("`", ""), params_list)

            def commit(self):
                return self._s.commit()

            def rollback(self):
                return self._s.rollback()

            def get_tables(self):
                return self._s.get_tables()

        self.adapter.execute("INSERT INTO movie VALUES (20, 1, 0, 'Heat', 'Original Plot', '', '', '10200', 'Rated R', 'Crime', '', 'WB', '', 'US', '');")
        self.adapter.commit()

        fake_mysql = FakeMySQLAdapter(self.adapter)
        mgr = BackupManager(fake_mysql, retention=3)
        bak = mgr.create_backup(
            extra_tables=["movie", "art"],
            row_scopes=[
                {"table": "movie", "col": "idMovie", "ids": [20]},
                {"table": "art", "col": "media_id", "media_type": "movie", "ids": [20]},
            ]
        )
        self.assertTrue(bak.identifier.startswith("diff:"))

        # Mutate movie 20 and insert new art row for movie 20
        self.adapter.execute("UPDATE movie SET c01 = 'Changed Plot' WHERE idMovie = 20")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (20, 'movie', 'poster', 'https://img/new.jpg')")
        self.adapter.commit()

        # Restore diff snapshot -> reverts movie 20 plot and deletes newly added art row!
        listed = mgr.list_backups()
        self.assertTrue(any(b.identifier == bak.identifier for b in listed))
        mgr.restore_backup(bak)
        self.assertEqual(self.adapter.query("SELECT c01 FROM movie WHERE idMovie = 20")[0]["c01"], "Original Plot")
        self.assertEqual(len(self.adapter.query("SELECT * FROM art WHERE media_id = 20 AND media_type = 'movie'")), 0)

    def test_shared_nfo_cache_and_textures_db_invalidation(self):
        from lib.config import AddonSettings
        from lib.version_updater import VersionUpdater
        from lib.metadata_updater import MetadataUpdater
        from lib.nfo_parser import clear_nfo_cache
        import lib.nfo_parser as nfo_mod

        clear_nfo_cache()
        nfo_path = os.path.join(self.tv_dir, "Breaking.Bad.S01E01.Directors.Cut.nfo")
        with open(nfo_path, "w", encoding="utf-8") as f:
            f.write(
                "<episodedetails><title>Pilot</title><edition>Director's Cut</edition>"
                "<plot>Walter White begins.</plot><thumb>https://image.tmdb.org/t/p/original/clean.jpg</thumb></episodedetails>"
            )

        self.adapter.execute("INSERT INTO tvshow VALUES (2, 'Breaking Bad', 'Plot', 'Drama', 'TV-MA', 'AMC');")
        self.adapter.execute("INSERT INTO files VALUES (21, 2, 'Breaking.Bad.S01E01.Directors.Cut.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO episode VALUES (61, 21, 2, 'Pilot', '', 'Gilligan', '3480', 'Gilligan', '1', '1', '');")
        auto_thumb = "image://video@smb%3a%2f%2fnas%2fBreaking.Bad.S01E01.mkv/"
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (61, 'episode', 'thumb', ?);", (auto_thumb,))
        self.adapter.commit()

        # Seed Textures14.db + cached thumb file on disk
        thumb_file = os.path.join(self.thumbs_dir, "a", "a1b2c3.jpg")
        with open(thumb_file, "wb") as tf:
            tf.write(b"OLD_THUMB")
        tconn = sqlite3.connect(self.tex_db_path)
        tconn.execute("INSERT INTO texture (id, url, cachedurl) VALUES (5, ?, 'a/a1b2c3.jpg');", (auto_thumb,))
        tconn.execute("INSERT INTO sizes VALUES (5, 1, 320, 180);")
        tconn.commit()
        tconn.close()

        settings = AddonSettings()
        settings.replace_autogenerated_episode_thumbs = True
        settings.season_scan_tmdb = False

        real_read = nfo_mod.read_text_file
        read_calls = []

        def counting_read(p):
            read_calls.append(p)
            return real_read(p)

        with patch.object(nfo_mod, "read_text_file", side_effect=counting_read):
            v_upd = VersionUpdater(self.adapter, settings)
            vres = v_upd.scan_for_changes(force_full=True, preserve_nfo_cache=False)
            self.assertEqual(len(vres.changes), 1)
            self.assertEqual(vres.changes[0].target_type, "Director's Cut")

            m_upd = MetadataUpdater(self.adapter, settings)
            _, mchanges = m_upd.scan_missing_metadata(
                include_seasons=False, include_movies=False, include_tvshows=False, include_episodes=True, include_sets=False,
                force_full=True, preserve_nfo_cache=True
            )
            self.assertEqual(len(mchanges), 1)
            # NFO file on disk was read ONLY ONCE across both VersionUpdater and MetadataUpdater!
            self.assertEqual(len(read_calls), 1)
            m_upd.apply_metadata_changes(mchanges)

        # Verify Textures14.db entry and cached thumbnail file were purged!
        tconn2 = sqlite3.connect(self.tex_db_path)
        rem_tex = tconn2.execute("SELECT * FROM texture WHERE id = 5").fetchall()
        tconn2.close()
        self.assertEqual(len(rem_tex), 0)
        self.assertFalse(os.path.exists(thumb_file))

    def test_duplicate_episodes_orphan_videoversions_broken_art_and_custom_mappings(self):
        from lib.duplicate_grouper import (
            find_duplicate_episodes, group_duplicate_episodes,
            find_orphaned_videoversions, clean_orphaned_videoversions
        )
        from lib.artwork_health import scan_broken_artwork, repair_broken_artwork
        from lib.custom_mappings import save_custom_mappings, get_raw_custom_mappings
        from lib.config import AddonSettings, resolve_target_database_configs

        # 1. Duplicate TV episodes + orphan videoversion row
        self.adapter.execute("INSERT INTO tvshow VALUES (3, 'Andor', 'Plot', 'Sci-Fi', 'TV-14', 'Disney+');")
        self.adapter.execute("INSERT INTO files VALUES (31, 2, 'Andor.S01E01.1080p.mkv', 1, '2026-10-01');")
        self.adapter.execute("INSERT INTO files VALUES (32, 2, 'Andor.S01E01.2160p.DV.HDR.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO episode VALUES (71, 31, 3, 'Kassa', 'Plot', '', '2400', '', '1', '1', '');")
        self.adapter.execute("INSERT INTO episode VALUES (72, 32, 3, 'Kassa', 'Dup', '', '2400', '', '1', '1', '');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (72, 'episode', 'thumb', 'https://dead.example/dup_ep.jpg');")
        # Dangling videoversion pointing to deleted movie 999
        self.adapter.execute("INSERT INTO videoversion VALUES (999, 999, 'movie', 1, 40400);")
        self.adapter.commit()

        ep_groups = find_duplicate_episodes(self.adapter)
        self.assertEqual(len(ep_groups), 1)
        merged_ep, merged_f, _ = group_duplicate_episodes(self.adapter, ep_groups, retention=3)
        self.assertEqual((merged_ep, merged_f), (1, 1))
        self.assertEqual(len(self.adapter.query("SELECT * FROM episode WHERE idShow = 3")), 1)
        self.assertEqual(len(self.adapter.query("SELECT * FROM art WHERE media_id = 72 AND media_type = 'episode'")), 0)
        self.assertEqual(len(self.adapter.query("SELECT * FROM videoversion WHERE idMedia = 71 AND media_type = 'episode'")), 2)

        orphans = find_orphaned_videoversions(self.adapter)
        self.assertEqual(len(orphans), 1)
        cleaned, _ = clean_orphaned_videoversions(self.adapter, orphans, retention=3)
        self.assertEqual(cleaned, 1)
        self.assertEqual(len(find_orphaned_videoversions(self.adapter)), 0)

        # 2. Broken 404 artwork scan & repair
        self.adapter.execute("INSERT INTO movie VALUES (30, 31, 0, 'Alien', 'Plot', '', '', '7000', 'Rated R', 'Sci-Fi', '', 'Fox', '', 'US', '');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (30, 'movie', '348', 'tmdb');")
        dead_poster = "https://image.tmdb.org/t/p/original/dead404.jpg"
        live_poster = "https://image.tmdb.org/t/p/original/live200.jpg"
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (30, 'movie', 'poster', ?);", (dead_poster,))
        self.adapter.commit()

        def fake_checker(u):
            return (False, 404) if "dead404" in u else (True, 200)

        settings = AddonSettings()
        with patch("lib.artwork_health.TMDbFallbackClient.is_available", return_value=True), \
             patch("lib.artwork_health.TMDbFallbackClient.get_movie_details", return_value={"art": {"poster": live_poster}}):
            broken, checked = scan_broken_artwork(self.adapter, settings=settings, url_checker=fake_checker)
            self.assertEqual(checked, 1)
            self.assertEqual(len(broken), 1)
            self.assertEqual(broken[0]["new_url"], live_poster)
            rep, rem, _ = repair_broken_artwork(self.adapter, broken, retention=3)
            self.assertEqual((rep, rem), (1, 0))
            self.assertEqual(
                self.adapter.query("SELECT url FROM art WHERE media_id = 30 AND media_type = 'movie' AND type = 'poster'")[0]["url"],
                live_poster
            )

        # 3. Custom mappings writer & multi-schema config resolver
        self.assertTrue(save_custom_mappings({"Hybrid": "IMAX Edition"}, ["Proper"]))
        raw_cm = get_raw_custom_mappings()
        self.assertEqual(raw_cm["rename"]["Hybrid"], "IMAX Edition")
        self.assertEqual(raw_cm["ignore"], ["Proper"])

        settings.db_auto_detect = False
        settings.db_type = "mysql"
        settings.db_host = "192.168.0.26"
        settings.db_name = "kodi22_videos"
        settings.sync_all_mysql_schemas = True
        with patch("lib.db_adapter.list_mysql_video_databases", return_value=["kodi22_videos154", "kodi22_videos150"]):
            cfgs = resolve_target_database_configs(settings)
            self.assertEqual([c.name for c in cfgs], ["kodi22_videos154", "kodi22_videos150"])


class TestV050Enhancements(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="updatarr_v050_")
        self.db_path = os.path.join(self.temp_dir, "MyVideos154.db")
        self.media_dir = os.path.join(self.temp_dir, "movies")
        self.show_dir = os.path.join(self.temp_dir, "tvshows", "Andor")
        os.makedirs(self.media_dir, exist_ok=True)
        os.makedirs(self.show_dir, exist_ok=True)
        self._old_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.temp_dir

        self.adapter = SQLiteAdapter(self.db_path)
        self.adapter.connect()
        self.adapter.execute("CREATE TABLE path (idPath INTEGER PRIMARY KEY, strPath TEXT, idParentPath INTEGER);")
        self.adapter.execute("CREATE TABLE files (idFile INTEGER PRIMARY KEY, idPath INTEGER, strFilename TEXT, playCount INTEGER, lastPlayed TEXT);")
        self.adapter.execute("CREATE TABLE videoversiontype (id INTEGER PRIMARY KEY, name TEXT, owner INTEGER, itemType INTEGER);")
        self.adapter.execute("CREATE TABLE videoversion (idFile INTEGER, idMedia INTEGER, media_type TEXT, itemType INTEGER, idType INTEGER);")
        self.adapter.execute(
            "CREATE TABLE movie (idMovie INTEGER PRIMARY KEY, idFile INTEGER, idSet INTEGER, "
            "c00 TEXT, c01 TEXT, c03 TEXT, c06 TEXT, c11 TEXT, c12 TEXT, c14 TEXT, c15 TEXT, "
            "c16 TEXT, c18 TEXT, c19 TEXT, c21 TEXT, c22 TEXT, premiered TEXT);"
        )
        self.adapter.execute("CREATE TABLE sets (idSet INTEGER PRIMARY KEY, strSet TEXT, strOverview TEXT);")
        self.adapter.execute(
            "CREATE TABLE tvshow (idShow INTEGER PRIMARY KEY, c00 TEXT, c01 TEXT, c05 TEXT, "
            "c08 TEXT, c13 TEXT, c14 TEXT, c15 TEXT);"
        )
        self.adapter.execute("CREATE TABLE tvshowlinkpath (idShow INTEGER, idPath INTEGER);")
        self.adapter.execute("CREATE TABLE seasons (idSeason INTEGER PRIMARY KEY, idShow INTEGER, season INTEGER, name TEXT, plot TEXT);")
        self.adapter.execute(
            "CREATE TABLE episode (idEpisode INTEGER PRIMARY KEY, idFile INTEGER, idShow INTEGER, "
            "c00 TEXT, c01 TEXT, c04 TEXT, c05 TEXT, c09 TEXT, c10 TEXT, c12 TEXT, c13 TEXT, c18 TEXT);"
        )
        self.adapter.execute("CREATE TABLE uniqueid (uniqueid_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER, media_type TEXT, value TEXT, type TEXT);")
        self.adapter.execute("CREATE TABLE art (art_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER, media_type TEXT, type TEXT, url TEXT);")
        self.adapter.execute("CREATE TABLE genre (genre_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        self.adapter.execute("CREATE TABLE genre_link (genre_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE studio (studio_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        self.adapter.execute("CREATE TABLE studio_link (studio_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE country (country_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        self.adapter.execute("CREATE TABLE country_link (country_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE tag (tag_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);")
        self.adapter.execute("CREATE TABLE tag_link (tag_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE actor (actor_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, art_urls TEXT);")
        self.adapter.execute("CREATE TABLE actor_link (actor_id INTEGER, media_id INTEGER, media_type TEXT, role TEXT, cast_order INTEGER);")
        self.adapter.execute("CREATE TABLE director_link (actor_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE writer_link (actor_id INTEGER, media_id INTEGER, media_type TEXT);")
        self.adapter.execute("CREATE TABLE streamdetails (idFile INTEGER, iStreamType INTEGER, strVideoCodec TEXT, fVideoAspect REAL, iVideoWidth INTEGER, iVideoHeight INTEGER, iVideoDuration INTEGER, strStereoMode TEXT, strVideoLanguage TEXT, strHdrType TEXT, strAudioCodec TEXT, iAudioChannels INTEGER, strAudioLanguage TEXT, strSubtitleLanguage TEXT);")
        self.adapter.execute("INSERT INTO path VALUES (1, ?, 0);", (self.media_dir.replace("\\", "/") + "/",))
        self.adapter.execute("INSERT INTO path VALUES (2, ?, 0);", (self.show_dir.replace("\\", "/") + "/",))
        self.adapter.commit()

    def tearDown(self):
        self.adapter.close()
        if self._old_appdata is not None:
            os.environ["APPDATA"] = self._old_appdata
        else:
            os.environ.pop("APPDATA", None)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_v050_scoped_preloads_external_ids_status_dates_tags_guest_cast_and_extended_art(self):
        from lib.config import AddonSettings
        from lib.metadata_updater import MetadataUpdater

        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Parasite.2019.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO movie VALUES (1, 1, 0, 'Parasite', 'Plot', 'Tagline', 'Bong', '7920', 'Rated R', 'Drama', 'Bong', '', 'Barunson', 'plugin://yt', 'South Korea', '', '');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (1, 'movie', '496243', 'tmdb');")
        self.adapter.execute("INSERT INTO actor (actor_id, name, art_urls) VALUES (1, 'Song Kang-ho', '');")
        self.adapter.execute("INSERT INTO actor_link VALUES (1, 1, 'movie', 'Ki-taek', 0);")
        self.adapter.execute("INSERT INTO streamdetails (idFile, iStreamType, strVideoCodec) VALUES (1, 0, 'h265');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (1, 'movie', 'poster', 'https://img/p.jpg');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (1, 'movie', 'fanart', 'https://img/f.jpg');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (1, 'movie', 'clearlogo', 'https://img/l.png');")

        self.adapter.execute("INSERT INTO tvshow VALUES (10, 'Andor', 'Rebellion rises.', '', 'Sci-Fi', 'TV-14', 'Disney+', '');")
        self.adapter.execute("INSERT INTO tvshowlinkpath VALUES (10, 2);")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (10, 'tvshow', '83867', 'tmdb');")
        self.adapter.execute("INSERT INTO actor_link VALUES (1, 10, 'tvshow', 'Lead', 0);")
        self.adapter.execute("INSERT INTO seasons VALUES (100, 10, 1, 'Season 1', 'Season plot');")
        self.adapter.execute("INSERT INTO files VALUES (2, 2, 'Andor.S01E01.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO episode VALUES (200, 2, 10, 'Kassa', 'Cassian searches.', 'Tony Gilroy', '2022-09-21', '2520', 'Toby Haynes', '1', '1', '');")
        self.adapter.execute("INSERT INTO streamdetails (idFile, iStreamType, strVideoCodec) VALUES (2, 0, 'h265');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (200, 'episode', 'thumb', 'https://img/ep.jpg');")
        self.adapter.commit()

        settings = AddonSettings()
        settings.season_scan_nfo = False
        settings.update_missing_tags = True
        settings.update_extended_artwork = True
        settings.update_episode_guest_cast = True
        settings.auto_create_movie_sets = False
        updater = MetadataUpdater(self.adapter, settings)

        # Verify scoped art preload only loads requested media_type
        updater._preload_art_map(updater._get_table_set(), media_types=["episode"])
        self.assertIn(("episode", 200), updater._existing_art_map)
        self.assertNotIn(("movie", 1), updater._existing_art_map)

        mock_movie = {
            "original_title": "Gisaengchung",
            "premiered": "2019-05-30",
            "imdb_id": "tt6751668",
            "tags": ["dark comedy", "social commentary"],
            "art": {},
        }
        mock_tv = {
            "status": "Ended",
            "premiered": "2022-09-21",
            "imdb_id": "tt9253284",
            "tvdb_id": "393189",
            "tags": ["rebellion"],
            "art": {"poster": "https://img/tv_p.jpg", "fanart": "https://img/tv_f.jpg", "clearlogo": "https://img/tv_l.png"},
        }
        mock_ep = {
            "title": "Kassa",
            "plot": "Cassian searches.",
            "runtime_sec": "2520",
            "cast": [{"name": "Stellan Skarsgard", "role": "Luthen Rael", "order": 0, "thumb": ""}],
            "directors": [],
            "writers": [],
            "art": {},
        }
        with patch.object(updater.tmdb, "is_available", return_value=True), \
             patch.object(updater.tmdb, "get_movie_details", return_value=mock_movie), \
             patch.object(updater.tmdb, "get_tvshow_details", return_value=mock_tv), \
             patch.object(updater.tmdb, "get_episode_details", return_value=mock_ep), \
             patch.object(updater.fanart, "is_available", return_value=True), \
             patch.object(updater.fanart, "get_movie_art", return_value={"clearart": "https://fa/m_ca.png", "discart": "https://fa/m_disc.png"}), \
             patch.object(updater.fanart, "get_tvshow_art", return_value={"characterart": "https://fa/tv_char.png"}):
            _, changes = updater.scan_missing_metadata(
                include_seasons=False, include_movies=True, include_tvshows=True, include_episodes=True, include_sets=False,
                force_full=True
            )
            self.assertEqual(len(changes), 3)
            applied, _ = updater.apply_metadata_changes(changes)
            self.assertEqual(applied, 3)

        m = self.adapter.query("SELECT c16, premiered FROM movie WHERE idMovie = 1")[0]
        self.assertEqual(m["c16"], "Gisaengchung")
        self.assertEqual(m["premiered"], "2019-05-30")
        self.assertEqual(
            self.adapter.query("SELECT value FROM uniqueid WHERE media_id = 1 AND media_type = 'movie' AND type = 'imdb'")[0]["value"],
            "tt6751668"
        )
        m_tags = {r["name"] for r in self.adapter.query("SELECT t.name FROM tag_link l JOIN tag t ON l.tag_id = t.tag_id WHERE l.media_id = 1 AND l.media_type = 'movie'")}
        self.assertEqual(m_tags, {"dark comedy", "social commentary"})
        m_art = {r["type"]: r["url"] for r in self.adapter.query("SELECT type, url FROM art WHERE media_id = 1 AND media_type = 'movie'")}
        self.assertEqual(m_art.get("discart"), "https://fa/m_disc.png")

        tv = self.adapter.query("SELECT c05, c15 FROM tvshow WHERE idShow = 10")[0]
        self.assertEqual(tv["c05"], "2022-09-21")
        self.assertEqual(tv["c15"], "Ended")
        tv_uids = {r["type"]: r["value"] for r in self.adapter.query("SELECT type, value FROM uniqueid WHERE media_id = 10 AND media_type = 'tvshow'")}
        self.assertEqual(tv_uids.get("tvdb"), "393189")
        tv_art = {r["type"]: r["url"] for r in self.adapter.query("SELECT type, url FROM art WHERE media_id = 10 AND media_type = 'tvshow'")}
        self.assertEqual(tv_art.get("characterart"), "https://fa/tv_char.png")

        ep_cast = [r["name"] for r in self.adapter.query("SELECT a.name FROM actor_link l JOIN actor a ON l.actor_id = a.actor_id WHERE l.media_id = 200 AND l.media_type = 'episode'")]
        self.assertEqual(ep_cast, ["Stellan Skarsgard"])

    def test_v050_mariadb_timeouts_charset_subsecond_backups_logs_and_context_coercion(self):
        from lib.db_adapter import MySQLAdapter, DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT, DEFAULT_WRITE_TIMEOUT, DEFAULT_CHARSET
        from lib.run_logger import write_run_log
        import context as ctx_mod

        with patch("lib.db_adapter.pymysql.connect") as mock_conn:
            mock_cur = MagicMock()
            mock_cur.fetchall.return_value = [("kodi22_videos154",)]
            mock_conn.return_value.cursor.return_value = mock_cur
            ad = MySQLAdapter("192.168.0.26", 3306, "kodi", "kodi", "kodi22_videos")
            ad.connect()
            _, kwargs = mock_conn.call_args
            self.assertEqual(kwargs["connect_timeout"], DEFAULT_CONNECT_TIMEOUT)
            self.assertEqual(kwargs["read_timeout"], DEFAULT_READ_TIMEOUT)
            self.assertEqual(kwargs["write_timeout"], DEFAULT_WRITE_TIMEOUT)
            self.assertEqual(kwargs["charset"], DEFAULT_CHARSET)

        # Collision-safe rapid backups & run logs
        mgr = BackupManager(self.adapter, retention=5)
        b1 = mgr.create_backup()
        b2 = mgr.create_backup()
        self.assertNotEqual(b1.identifier, b2.identifier)
        self.assertGreaterEqual(len(mgr.list_backups()), 2)

        l1 = write_run_log(["run 1"])
        l2 = write_run_log(["run 2"])
        self.assertNotEqual(l1, l2)

        # Strict-mode revert coercion for integer columns
        self.assertEqual(ctx_mod._coerce_revert_value("movie", "idSet", ""), 0)
        self.assertEqual(ctx_mod._coerce_revert_value("movie", "idSet", "12"), 12)
        self.assertEqual(ctx_mod._coerce_revert_value("movie", "c01", ""), "")

    def test_v050_local_artwork_health_offline_guard_audit_nfo_export_and_cache_resets(self):
        from lib.artwork_health import scan_broken_artwork, repair_broken_artwork, sync_artwork_repairs_to_secondary
        from lib.audit_manager import FieldLockManager, AuditManager
        from lib.nfo_exporter import export_item_nfo
        from lib.metadata_updater import MetadataUpdater, get_metadata_scan_cache_stats, reset_metadata_scan_cache
        from lib.version_updater import reset_version_scan_cache
        from lib.config import AddonSettings

        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Dune.2021.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO movie VALUES (5, 1, 0, 'Dune', 'Paul Atreides journeys to Arrakis.', 'Beyond fear, destiny awaits.', 'Denis Villeneuve', '9300', 'Rated PG-13', 'Sci-Fi', 'Denis Villeneuve', 'Dune', 'Legendary', 'plugin://yt', 'USA', '', '2021-10-22');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (5, 'movie', '438631', 'tmdb');")
        missing_local = os.path.join(self.media_dir, "missing_poster.jpg")
        live_poster = "https://image.tmdb.org/t/p/original/dune_live.jpg"
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'poster', ?);", (missing_local,))
        self.adapter.commit()

        # 1. Offline-NAS guard: if parent folder reports unreachable, missing local art is NOT flagged!
        broken_offline, _ = scan_broken_artwork(
            self.adapter,
            include_remote=False,
            include_local=True,
            local_exists_checker=lambda _p: False
        )
        self.assertEqual(len(broken_offline), 0)

        # 2. Reachable folder + missing art file -> flagged, repaired, audited, and replayed on secondary
        settings = AddonSettings()
        with patch("lib.artwork_health.TMDbFallbackClient.is_available", return_value=True), \
             patch("lib.artwork_health.TMDbFallbackClient.get_movie_details", return_value={"art": {"poster": live_poster}}):
            broken, checked = scan_broken_artwork(
                self.adapter,
                settings=settings,
                url_checker=lambda _u: (True, 200),
                include_remote=False,
                include_local=True
            )
            self.assertEqual(checked, 1)
            self.assertEqual(len(broken), 1)
            self.assertEqual(broken[0]["status_code"], "MISSING_FILE")
            rep, rem, _ = repair_broken_artwork(self.adapter, broken, retention=3)
            self.assertEqual((rep, rem), (1, 0))

        db_key = self.adapter.get_display_name()
        audit_mgr = AuditManager(db_key)
        recent = audit_mgr.list_recent_audits()
        self.assertTrue(any("art_repaired(poster)" in (e.get("extras") or []) for _, e in recent))

        # Verify secondary replay works cleanly
        self.adapter.execute("UPDATE art SET url = ? WHERE media_id = 5 AND media_type = 'movie' AND type = 'poster'", (missing_local,))
        self.adapter.commit()
        rep2, rem2 = sync_artwork_repairs_to_secondary(self.adapter, broken, retention=3)
        self.assertEqual((rep2, rem2), (1, 0))

        # 3. Safe sidecar .nfo export preserving custom user tags
        nfo_file = os.path.join(self.media_dir, "Dune.2021.nfo")
        with open(nfo_file, "w", encoding="utf-8") as nf:
            nf.write("<movie><title>Dune</title><edition>IMAX Edition</edition><playcount>2</playcount></movie>")
        res = export_item_nfo(self.adapter, "movie", 5, overwrite_existing_tags=False, dry_run=False)
        self.assertEqual(res["status"], "written")
        with open(nfo_file, "r", encoding="utf-8") as nf:
            exported_xml = nf.read()
        self.assertIn("<edition>IMAX Edition</edition>", exported_xml)
        self.assertIn("<playcount>2</playcount>", exported_xml)
        self.assertIn("<plot>Paul Atreides journeys to Arrakis.</plot>", exported_xml)
        self.assertIn("<premiered>2021-10-22</premiered>", exported_xml)

        # 4. Centralized locks & scan cache stats/resets
        lock_mgr = FieldLockManager(db_key)
        lock_mgr.lock_fields("movie", 5, ["plot"])
        self.assertEqual(len(lock_mgr.list_all_locks()), 1)
        self.assertEqual(lock_mgr.clear_all_locks(), 1)
        self.assertEqual(len(lock_mgr.list_all_locks()), 0)

        upd = MetadataUpdater(self.adapter, settings)
        upd._save_meta_scan_state(db_key, {
            "movie:5": {"ts": 1000, "attempts": 1, "unresolved": False},
            "episode:99": {"ts": 1000, "attempts": 2, "unresolved": True},
        })
        st = get_metadata_scan_cache_stats(db_key, now_ts=2000)
        self.assertEqual(st["completed"], 1)
        self.assertEqual(st["retry_queue"], 1)
        self.assertEqual(st["backoff_7d"], 1)
        self.assertEqual(reset_metadata_scan_cache(db_key=db_key, retry_queue_only=True), 1)
        st2 = get_metadata_scan_cache_stats(db_key, now_ts=2000)
        self.assertEqual(st2["completed"], 1)
        self.assertEqual(st2["retry_queue"], 0)
        self.assertEqual(reset_version_scan_cache(db_key=db_key), 0)

    def test_artwork_health_ignores_skin_icons_and_guards_set_smb_paths(self):
        from lib.artwork_health import is_local_or_network_art_path, scan_broken_artwork

        self.assertFalse(is_local_or_network_art_path("DefaultFolder.png"))
        self.assertFalse(is_local_or_network_art_path("DefaultVideo.png"))
        self.assertTrue(is_local_or_network_art_path("smb://nas/MovieSetInfo/Fast/banner.jpg"))

        self.adapter.execute("INSERT INTO sets (idSet, strSet, strOverview) VALUES (10, 'Fast Collection', '');")
        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Dune.2021.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO movie VALUES (5, 1, 10, 'Dune', '', '', '', '', '', '', '', '', '', '', '', '', '');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'icon', 'DefaultFolder.png');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (10, 'set', 'banner', 'smb://nas/MovieSetInfo/Fast/banner.jpg');")
        self.adapter.commit()

        # Unreachable set SMB folder -> skipped by derived parent-folder guard; skin icon also skipped
        broken_unreachable, checked = scan_broken_artwork(
            self.adapter,
            include_remote=False,
            include_local=True,
            local_exists_checker=lambda _p: False
        )
        self.assertEqual(checked, 1)
        self.assertEqual(len(broken_unreachable), 0)

        # Reachable set folder, missing banner file -> flagged as MISSING_FILE
        broken_missing, checked2 = scan_broken_artwork(
            self.adapter,
            include_remote=False,
            include_local=True,
            local_exists_checker=lambda p: p.endswith("/")
        )
        self.assertEqual(checked2, 1)
        self.assertEqual(len(broken_missing), 1)
        self.assertEqual(broken_missing[0]["media_type"], "set")
        self.assertEqual(broken_missing[0]["art_type"], "banner")

    def test_artwork_health_prefers_local_artwork_before_online_fallback(self):
        from lib.artwork_health import scan_broken_artwork
        from lib.config import AddonSettings

        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Dune.2021.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO movie VALUES (5, 1, 0, 'Dune', '', '', '', '', '', '', '', '', '', '', '', '', '');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (5, 'movie', '438631', 'tmdb');")
        stale_banner = os.path.join(self.media_dir, "Dune.2021.mkv-xpost-banner.jpg")
        local_banner = os.path.join(self.media_dir, "banner.jpg")
        with open(local_banner, "wb") as bf:
            bf.write(b"fake-jpg")
        stale_clearart = os.path.join(self.media_dir, "Dune.2021.mkv-xpost-clearart.png")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'banner', ?);", (stale_banner,))
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'clearart', ?);", (stale_clearart,))
        self.adapter.commit()

        settings = AddonSettings()
        with patch("lib.artwork_health.FanartTVClient.is_available", return_value=True), \
             patch("lib.artwork_health.FanartTVClient.get_movie_art", return_value={
                 "banner": "https://assets.fanart.tv/fanart/dune-banner.jpg",
                 "clearart": "https://assets.fanart.tv/fanart/dune-clearart.png",
             }):
            broken, _ = scan_broken_artwork(
                self.adapter,
                settings=settings,
                url_checker=lambda _u: (True, 200),
                include_remote=False,
                include_local=True,
            )

        by_type = {b["art_type"]: b for b in broken}
        self.assertEqual(by_type["banner"]["source"], "Local File")
        self.assertEqual(os.path.normpath(by_type["banner"]["new_url"]), os.path.normpath(local_banner))
        self.assertEqual(by_type["clearart"]["source"], "Fanart.tv")
        self.assertEqual(by_type["clearart"]["new_url"], "https://assets.fanart.tv/fanart/dune-clearart.png")

    def test_metadata_updater_uses_local_artwork_before_online_and_single_item_fanart_keyart_repair(self):
        from lib.metadata_updater import MetadataUpdater
        from lib.artwork_health import scan_item_broken_artwork
        from lib.tmdbhelper_client import TMDbFallbackClient
        from lib.config import AddonSettings

        # Local poster.jpg on disk with NO <thumb> in .nfo -> MetadataUpdater must pick Local File
        local_poster = os.path.join(self.media_dir, "poster.jpg")
        with open(local_poster, "wb") as pf:
            pf.write(b"fake-poster")
        self.adapter.execute("INSERT INTO files VALUES (1, 1, 'Dune.2021.mkv', 0, NULL);")
        self.adapter.execute("INSERT INTO movie VALUES (5, 1, 0, 'Dune', 'Plot', 'Tagline', 'Dir', '9000', 'PG-13', 'Sci-Fi', 'Dir', 'Dune', 'Studio', 'plugin://yt', 'US', '', '2021-10-22');")
        self.adapter.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (5, 'movie', '438631', 'tmdb');")
        self.adapter.commit()

        settings = AddonSettings()
        settings.update_missing_artwork = True
        settings.update_missing_streamdetails = False
        upd = MetadataUpdater(self.adapter, settings)
        with patch.object(upd.tmdb, "is_available", return_value=False), \
             patch.object(upd.fanart, "is_available", return_value=False):
            _, changes = upd.scan_missing_metadata(
                include_seasons=False, include_movies=True, include_tvshows=False,
                include_episodes=False, include_sets=False, force_full=True
            )
        self.assertEqual(len(changes), 1)
        self.assertIn("Local File", changes[0].source)
        self.assertEqual(os.path.normpath(changes[0].art["poster"]), os.path.normpath(local_poster))

        # Single-item broken artwork scan + keyart / fanart2 online fallback
        client = TMDbFallbackClient(api_key="dummy")
        extracted = client._extract_artwork({
            "poster_path": "/p1.jpg",
            "backdrop_path": "/b1.jpg",
            "images": {
                "posters": [{"file_path": "/key1.jpg", "iso_639_1": None}],
                "backdrops": [{"file_path": "/b1.jpg"}, {"file_path": "/b2.jpg"}],
                "logos": [],
            }
        }, media_type="movie")
        self.assertEqual(extracted["keyart"], "https://image.tmdb.org/t/p/original/key1.jpg")
        self.assertEqual(extracted["fanart2"], "https://image.tmdb.org/t/p/original/b2.jpg")

        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'keyart', 'https://dead/keyart.jpg');")
        self.adapter.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (5, 'movie', 'fanart2', 'https://dead/fanart2.jpg');")
        self.adapter.commit()

        with patch("lib.artwork_health.TMDbFallbackClient.is_available", return_value=True), \
             patch("lib.artwork_health.TMDbFallbackClient.get_movie_details", return_value={"art": extracted}):
            broken, checked = scan_item_broken_artwork(
                self.adapter,
                media_type="movie",
                media_id=5,
                settings=settings,
                url_checker=lambda u: (False, 404) if "dead/" in u else (True, 200),
                include_remote=True,
                include_local=True,
            )
        self.assertEqual(checked, 2)
        by_type = {b["art_type"]: b for b in broken}
        self.assertEqual(by_type["keyart"]["new_url"], "https://image.tmdb.org/t/p/original/key1.jpg")
        self.assertEqual(by_type["fanart2"]["new_url"], "https://image.tmdb.org/t/p/original/b2.jpg")

    def test_service_abort_and_notification_suppression_during_playback(self):
        import service
        import lib.kodi_compat as kc

        # 1. show_notification must suppress dialog.notification when xbmc.Player().isPlayingVideo() is True
        fake_dialog = MagicMock()
        fake_player = MagicMock()
        fake_player.isPlayingVideo.return_value = True
        fake_xbmc = MagicMock()
        fake_xbmc.Player.return_value = fake_player
        fake_xbmcgui = MagicMock()
        fake_xbmcgui.Dialog.return_value = fake_dialog
        with patch.object(kc, "HAS_KODI", True), \
             patch.object(kc, "xbmc", fake_xbmc, create=True), \
             patch.object(kc, "xbmcgui", fake_xbmcgui, create=True):
            kc.show_notification("Metadata Updatarr", "Updated 5 items")
        fake_dialog.notification.assert_not_called()

        # 2. run_silent_update aborts immediately when monitor.abortRequested() is True
        from lib.config import DatabaseConfig
        fake_monitor = MagicMock()
        fake_monitor.abortRequested.return_value = True
        db_cfg = DatabaseConfig(db_type="sqlite", sqlite_path=self.db_path)
        with patch.object(service, "resolve_target_database_configs", return_value=[db_cfg]), \
             patch.object(service, "get_adapter_for_config") as mock_get_adapter:
            res = service.run_silent_update(trigger_reason="Test", monitor=fake_monitor)
        self.assertEqual(res, 0)
        mock_get_adapter.assert_not_called()


if __name__ == "__main__":
    unittest.main()
