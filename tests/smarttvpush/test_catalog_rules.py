import importlib.util
import unittest
from datetime import date
from pathlib import Path


RULES = Path(__file__).resolve().parents[1] / "plugins.v2" / "smarttvpush" / "catalog_rules.py"
spec = importlib.util.spec_from_file_location("catalog_rules", RULES)
rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rules)


class CatalogRulesTest(unittest.TestCase):
    def test_seasons_distinguish_complete_airing_and_future(self):
        detail = {"seasons": [
            {"season_number": 0, "episode_count": 2},
            {"season_number": 1, "air_date": "2024-01-01", "episode_count": 12},
            {"season_number": 2, "air_date": "2026-04-01", "episode_count": 12},
            {"season_number": 3, "air_date": "2027-01-01", "episode_count": 0},
            {"season_number": 99, "episode_count": 5}],
            "next_episode_to_air": {"season_number": 2}}
        self.assertEqual([(x["label"], x["state"]) for x in rules.anime_seasons(detail, date(2026, 10, 30))],
                         [("S01", "已播出"), ("S02", "更新中"), ("S03", "未开播")])

    def test_recently_airing_without_next_episode_date(self):
        detail = {"in_production": True, "last_air_date": "2026-10-15",
                  "seasons": [{"season_number": 1, "air_date": "2020-01-01"},
                              {"season_number": 2, "air_date": "2026-01-01"}]}
        self.assertEqual([s["state"] for s in rules.anime_seasons(detail, date(2026, 10, 30))],
                         ["已播出", "更新中"])


if __name__ == "__main__":
    unittest.main()
