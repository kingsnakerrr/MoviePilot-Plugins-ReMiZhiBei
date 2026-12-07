import importlib.util
import unittest
from datetime import date
from pathlib import Path


RULES = Path(__file__).resolve().parents[1] / "plugins.v2" / "smarttvpush" / "season_rules.py"
spec = importlib.util.spec_from_file_location("season_rules", RULES)
rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rules)


class SeasonRulesTest(unittest.TestCase):
    def test_year_resolution_never_expand_episode_range(self):
        for suffix in ['.2002.1080p', '_2002_1080p', '-2002-1080p', '.2160p', '-1080p']:
            self.assertEqual(rules.torrent_episode_coverage(['Gundam.S01E01' + suffix + '.mkv']), {1: {1}})
        files = [f'Gundam.S01E{e:02d}.2002.1080p.mkv' for e in range(1, 49)]
        self.assertFalse(rules.safe_torrent_coverage(files, {1: set(range(1, 51))}))

    def test_single_only_never_accepts_pack_existing_or_multi_episode(self):
        wanted = {1: {49, 50}}
        self.assertEqual(rules.safe_torrent_coverage(['Gundam.S01E49.mkv'], wanted, True), {1: {49}})
        for files in [['Gundam.S01E48.mkv'], ['Gundam.S01E49.mkv','Gundam.S01E50.mkv'],
                      ['Gundam.S01E49-E50.mkv'], ['Gundam.S01E49.mkv','unknown.mkv']]:
            self.assertFalse(rules.safe_torrent_coverage(files, wanted, True))

    def test_complete_pack_rejects_extras_and_duplicate_videos(self):
        for files in [['Show.S01E01-E03.mkv'], ['Show.S01E01.mkv','Show.S01E02.mkv','unknown_movie.mkv'],
                      ['Show.S01E01.mkv','other.S01E01.mp4']]:
            self.assertFalse(rules.safe_torrent_coverage(files, {1: {1,2}}))
        self.assertEqual(rules.safe_torrent_coverage(['Show.S01E01.mkv','Show.S01E02.mkv','NCOP.mkv','Extras/PV01.mkv'], {1: {1,2}}), {1: {1,2}})

    def test_airing_only_known_past_episodes(self):
        detail = {'seasons':[{'season_number':1}]}
        fetch = lambda n: {'episodes': [{'episode_number':1,'air_date':'2025-01-01'},
                                       {'episode_number':2,'air_date':'2027-01-01'},
                                       {'episode_number':3,'air_date':None}]}
        self.assertEqual(rules.aired_seasons(detail, fetch, date(2026,1,1)), {1:{1}})
    def test_completed_seasons_excludes_future_and_missing_episodes(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 2, "air_date": "2025-01-01"},
            {"season_number": 2, "episode_count": 2, "air_date": "2026-01-01"},
            {"season_number": 3, "episode_count": 2, "air_date": "2026-01-01"},
        ], "next_episode_to_air": {"season_number": 3, "episode_number": 2}}
        episodes = {
            1: {"episodes": [{"episode_number": 1, "air_date": "2025-01-01"},
                             {"episode_number": 2, "air_date": "2025-01-08"}]},
            2: {"episodes": [{"episode_number": 1, "air_date": "2026-01-01"}]},
            3: {"episodes": [{"episode_number": 1, "air_date": "2026-01-01"},
                             {"episode_number": 2, "air_date": "2026-12-01"}]},
        }
        self.assertEqual(rules.completed_seasons(detail, episodes.get, date(2026, 10, 28)), {1: {1, 2}})

    def test_torrent_files_verify_multiple_seasons(self):
        files = ["Show.S01E01.mkv", "Show.S01E02.mkv", "Show/Season 2/Show.E01.mp4",
                 "Show/Season 2/Show.E02.mp4", "sample.txt"]
        self.assertEqual(rules.torrent_episode_coverage(files), {1: {1, 2}, 2: {1, 2}})

    def test_explicit_range_and_ambiguous_title(self):
        files = ["Show.S01E01-E10.mkv", "Show.S02.Complete.mkv"]
        self.assertEqual(rules.torrent_episode_coverage(files), {1: set(range(1, 11))})

    def test_chinese_subtitle_signal_must_be_explicit(self):
        self.assertTrue(rules.has_chinese_subtitle_signal("Show.S01.CHS", "", [], []))
        self.assertTrue(rules.has_chinese_subtitle_signal("Show", "", [], ["Show.zh-CN.ass"]))
        self.assertFalse(rules.has_chinese_subtitle_signal("Show.S01.Japanese", "English subtitles", [], []))

    def test_next_missing_season_requires_emby_in_order(self):
        complete = {1: {1, 2}, 2: {1, 2}, 3: {1, 2}}
        self.assertEqual(rules.next_missing_season(complete, complete), 1)
        self.assertEqual(rules.next_missing_season(complete, {2: {1, 2}, 3: {1, 2}}), 2)
        self.assertEqual(rules.next_missing_season(complete, {3: {1, 2}}), 3)
        self.assertIsNone(rules.next_missing_season(complete, {}))
        self.assertIsNone(rules.next_missing_season({2: {1, 2}}, {2: {1, 2}}))

    def test_title_season_prefilter_keeps_only_target_or_unspecified(self):
        self.assertTrue(rules.torrent_title_matches_season("Show.S01.Complete.CHS", 1))
        self.assertFalse(rules.torrent_title_matches_season("Show.S02.Complete.CHS", 1))
        self.assertTrue(rules.torrent_title_matches_season("Show.Complete.CHS", 1))

    def test_telegram_poster_uses_small_public_image(self):
        self.assertEqual(rules.telegram_poster_url("https://image.tmdb.org/t/p/original/abc.jpg"),
                         "https://image.tmdb.org/t/p/w342/abc.jpg")
        self.assertEqual(rules.telegram_poster_url("/poster/abc.jpg"), "")

    def test_continuous_emby_episode_numbers_are_normalized_only_when_complete(self):
        expected = set(range(1, 75))
        self.assertEqual(rules.normalize_present_episodes(expected, range(63, 137)), expected)
        self.assertEqual(rules.normalize_present_episodes(expected, range(63, 136)), set(range(63, 136)))

    def test_same_title_remake_requires_target_year(self):
        self.assertTrue(rules.release_year_matches("Hunter x Hunter 1999 S01", [], 1999, True))
        self.assertFalse(rules.release_year_matches("Hunter x Hunter 2011 S01", [], 1999, True))
        self.assertFalse(rules.release_year_matches("Hunter x Hunter S01", [], 1999, True))
        self.assertTrue(rules.release_year_matches("Unique Show S01", [], 2020, False))


if __name__ == "__main__":
    unittest.main()
