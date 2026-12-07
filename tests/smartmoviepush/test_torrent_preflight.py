"""回归：电影合集不得按其中一部电影加入下载。"""

import importlib.util
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "plugins.v2" / "smartmoviepush" / "torrent_preflight.py"
spec = importlib.util.spec_from_file_location("torrent_preflight", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
validate_movie_files = module.validate_movie_files


def test_single_movie_allowed():
    assert validate_movie_files(["Film.2011.1080p.mkv", "Film.2011.srt"], 2011) is None


def test_sequel_collection_rejected():
    files = ["Film1.2009.mkv", "Film2.2011.mkv", "Film3.2013.mkv", "Film4.2017.mkv"]
    assert "4 个视频" in validate_movie_files(files, 2009)


def test_multiversion_and_extras_allowed():
    assert validate_movie_files(["Movie.2024.Theatrical.mkv", "Movie.2024.DirectorsCut.mkv"], 2024) is None
    assert validate_movie_files(["Movie.2024.mkv", "Featurettes/making_of.mkv", "Extras/bonus.mkv"], 2024) is None


def test_sample_ignored():
    assert validate_movie_files(["Movie.2020.mkv", "Sample/Movie.sample.mkv"], 2020) is None


def test_wrong_year_rejected():
    assert "年份" in validate_movie_files(["Happy.Feet.2.2011.mkv"], 2006)


def test_empty_rejected():
    assert validate_movie_files([])
