import importlib.util
import unittest
from pathlib import Path


RULES = Path(__file__).resolve().parents[1] / "plugins.v2" / "smarttvpush" / "history_rules.py"
spec = importlib.util.spec_from_file_location("history_rules", RULES)
rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rules)


class HistoryRulesTest(unittest.TestCase):
    def test_backfills_only_successful_submissions_by_lane(self):
        row = {"time": "2026-10-29 21:27", "type": "anime",
               "message": "章鱼哔的原罪 (2025) 手动确认，已提交完整季度：S01（6集）"}
        item = rules.legacy_submission(row)
        self.assertEqual((item["lane"], item["seasons"], item["mode"]),
                         ("anime", ["S01"], "manual"))
        self.assertTrue(item["legacy"])
        self.assertEqual(item["download_id"], "")

    def test_does_not_backfill_recommendations_or_failures(self):
        self.assertIsNone(rules.legacy_submission({"type": "anime", "message": "已同步到 Telegram 和插件候选列表"}))
        self.assertIsNone(rules.legacy_submission({"type": "anime", "message": "下载提交失败：站点错误"}))
        self.assertIsNone(rules.legacy_submission({"type": "Telegram", "message": "剧名 已提交完整季度：S01（6集）"}))


if __name__ == "__main__":
    unittest.main()
