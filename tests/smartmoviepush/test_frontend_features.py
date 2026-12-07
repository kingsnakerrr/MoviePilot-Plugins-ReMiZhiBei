"""Protect the annual-download and history UI from stale-source rebuilds."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush"


def test_source_keeps_annual_and_history_features():
    source = (ROOT / "src" / "components" / "Page.vue").read_text(encoding="utf-8")
    for marker in ("annualDispatchForm", "按年份筛选电影", "年度下载记录",
                   "openHistory('annual')", "historyPageSize", "pushForm.min_seeders"):
        assert marker in source, f"Missing frontend source feature: {marker}"


def test_built_page_keeps_annual_and_history_features():
    assets = list((ROOT / "dist" / "assets").glob("__federation_expose_Page-*.js"))
    assert len(assets) == 1, f"Expected one built page asset, got {len(assets)}"
    built = assets[0].read_text(encoding="utf-8")
    for marker in ("按年份筛选电影", "年度下载记录", "最低做种人数（默认 10）"):
        assert marker in built, f"Missing built frontend feature: {marker}"
