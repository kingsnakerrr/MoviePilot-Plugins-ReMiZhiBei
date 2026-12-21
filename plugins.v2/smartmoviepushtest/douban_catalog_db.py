"""本地豆瓣电影片库 SQLite 管理模块（专供 SmartMoviePushTest 使用）。

完全独立于 TMDB 片库，直接以豆瓣电影条目（douban_id）为主键，
存储豆瓣评分（rating.value）、评价人数（rating.count）、豆瓣类型、豆瓣地区、
热映/热门/Top250/分类来源，并在命中候选时按需回填 tmdb_id / imdb_id 缓存。
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# 豆瓣官方电影探索分类（来自 DoubanApi.movie_recommend recommend_categories）
DOUBAN_GENRES: List[str] = [
    "喜剧", "爱情", "动作", "科幻", "动画", "悬疑", "犯罪", "惊悚",
    "冒险", "音乐", "历史", "奇幻", "恐怖", "战争", "传记", "歌舞",
    "武侠", "灾难", "西部", "纪录片", "短片",
]

DOUBAN_COUNTRIES: List[str] = [
    "华语", "欧美", "韩国", "日本", "中国大陆", "美国", "中国香港", "中国台湾",
    "英国", "法国", "德国", "意大利", "西班牙", "印度", "泰国", "俄罗斯",
    "加拿大", "澳大利亚", "爱尔兰", "瑞典", "巴西", "丹麦",
]

# 地区大类展开映射（用于筛选「华语」「欧美」时兼容具体国家/地区名）
COUNTRY_GROUP_MAP: Dict[str, List[str]] = {
    "华语": ["中国大陆", "中国香港", "中国台湾", "华语", "香港", "台湾", "中国"],
    "欧美": ["美国", "英国", "法国", "德国", "意大利", "西班牙", "加拿大", "澳大利亚", "爱尔兰", "瑞典", "丹麦", "欧美"],
}

DOUBAN_SORTS: List[Tuple[str, str]] = [
    ("T", "综合排序"),
    ("U", "近期热度"),
    ("R", "首映时间"),
    ("S", "高分优先"),
]

_TITLE_NORM_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize_title(title: str) -> str:
    return _TITLE_NORM_RE.sub("", str(title or "").lower())


def parse_douban_item(item: Dict[str, Any], default_genre: str = "", default_country: str = "") -> Optional[Dict[str, Any]]:
    """将 DoubanApi 返回的单条电影 JSON 规范化为入库字典。自动过滤榜单卡片/广告。"""
    if not isinstance(item, dict):
        return None
    item_type = str(item.get("type") or "").strip().lower()
    if item_type and item_type != "movie":
        return None
    did = str(item.get("id") or "").strip()
    if not did or not did.isdigit():
        return None
    title = str(item.get("title") or "").strip()
    if not title:
        return None

    rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
    try:
        douban_score = round(float(rating.get("value") or 0.0), 1)
    except (TypeError, ValueError):
        douban_score = 0.0
    try:
        douban_votes = int(rating.get("count") or 0)
    except (TypeError, ValueError):
        douban_votes = 0

    card_subtitle = str(item.get("card_subtitle") or "").strip()
    year = 0
    raw_year = str(item.get("year") or "").strip()
    if raw_year.isdigit() and len(raw_year) == 4:
        year = int(raw_year)

    countries: List[str] = []
    genres: List[str] = []
    if isinstance(item.get("countries"), list):
        countries = [str(c).strip() for c in item["countries"] if str(c).strip()]
    if isinstance(item.get("genres"), list):
        genres = [str(g).strip() for g in item["genres"] if str(g).strip()]

    # card_subtitle 格式通常为: "2025 / 美国 / 动作 科幻 / 导演 / 主演"
    if card_subtitle:
        parts = [p.strip() for p in card_subtitle.split("/")]
        if not year and parts:
            m = re.search(r"(19\d{2}|20\d{2})", parts[0])
            if m:
                year = int(m.group(1))
        if not countries and len(parts) >= 2:
            countries = [tok.strip() for tok in parts[1].split() if tok.strip()]
        if not genres and len(parts) >= 3:
            genres = [tok.strip() for tok in parts[2].split() if tok.strip()]

    if default_genre and default_genre not in genres:
        genres.append(default_genre)
    if default_country and default_country not in ("华语", "欧美") and default_country not in countries:
        countries.append(default_country)

    poster_url = ""
    cover = item.get("cover")
    pic = item.get("pic")
    if isinstance(cover, dict) and cover.get("url"):
        poster_url = str(cover.get("url") or "").strip()
    elif isinstance(pic, dict) and (pic.get("large") or pic.get("normal")):
        poster_url = str(pic.get("large") or pic.get("normal") or "").strip()
    elif item.get("cover_url"):
        poster_url = str(item.get("cover_url") or "").strip()

    release_date = ""
    pubdate = item.get("pubdate")
    if isinstance(pubdate, list) and pubdate:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", str(pubdate[0]))
        if m:
            release_date = m.group(1)
    if not release_date and year > 0:
        release_date = f"{year:04d}-01-01"

    return {
        "douban_id": did,
        "title": title,
        "original_title": str(item.get("original_title") or "").strip(),
        "year": year,
        "release_date": release_date,
        "douban_score": douban_score,
        "douban_votes": douban_votes,
        "countries": ",".join(dict.fromkeys(countries)),
        "genres": ",".join(dict.fromkeys(genres)),
        "poster_url": poster_url,
        "card_subtitle": card_subtitle,
    }


class DoubanCatalogDB:
    """豆瓣本地电影片库 SQLite 管理器。"""

    def __init__(self, db_path: str = "/config/smartmoviepush_douban_test.db"):
        self.db_path = db_path
        self._lock = threading.Lock()
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS douban_movies (
                    douban_id TEXT PRIMARY KEY,
                    tmdb_id INTEGER,
                    imdb_id TEXT DEFAULT '',
                    title TEXT NOT NULL,
                    original_title TEXT DEFAULT '',
                    year INTEGER DEFAULT 0,
                    release_date TEXT DEFAULT '',
                    douban_score REAL DEFAULT 0.0,
                    douban_votes INTEGER DEFAULT 0,
                    countries TEXT DEFAULT '',
                    genres TEXT DEFAULT '',
                    poster_url TEXT DEFAULT '',
                    card_subtitle TEXT DEFAULT '',
                    sources TEXT DEFAULT '',
                    in_emby INTEGER DEFAULT 0,
                    updated_at TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_db_year ON douban_movies(year);
                CREATE INDEX IF NOT EXISTS idx_db_score_votes ON douban_movies(douban_score, douban_votes);
                CREATE INDEX IF NOT EXISTS idx_db_votes ON douban_movies(douban_votes DESC);
                CREATE INDEX IF NOT EXISTS idx_db_emby ON douban_movies(in_emby);
                CREATE INDEX IF NOT EXISTS idx_db_tmdb ON douban_movies(tmdb_id);
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT DEFAULT ''
                );
                """
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def upsert_movies(self, movies: Iterable[Dict[str, Any]], source_tag: str = "") -> int:
        rows = [m for m in movies if isinstance(m, dict) and m.get("douban_id")]
        if not rows:
            return 0
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            existing_map: Dict[str, Tuple[str, str, str]] = {}
            dids = [str(m["douban_id"]) for m in rows]
            for i in range(0, len(dids), 500):
                chunk = dids[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT douban_id, sources, genres, countries FROM douban_movies WHERE douban_id IN ({placeholders})",
                    chunk,
                ):
                    existing_map[str(r["douban_id"])] = (
                        str(r["sources"] or ""),
                        str(r["genres"] or ""),
                        str(r["countries"] or ""),
                    )

            params = []
            for m in rows:
                did = str(m["douban_id"])
                old_src, old_genres, old_countries = existing_map.get(did, ("", "", ""))
                src_list = [s for s in old_src.split(",") if s]
                if source_tag and source_tag not in src_list:
                    src_list.append(source_tag)
                merged_sources = ",".join(src_list)

                g_list = [g for g in old_genres.split(",") if g]
                for g in str(m.get("genres") or "").split(","):
                    g = g.strip()
                    if g and g not in g_list:
                        g_list.append(g)
                merged_genres = ",".join(g_list)

                c_list = [c for c in old_countries.split(",") if c]
                for c in str(m.get("countries") or "").split(","):
                    c = c.strip()
                    if c and c not in c_list:
                        c_list.append(c)
                merged_countries = ",".join(c_list)

                params.append((
                    did,
                    str(m.get("title") or ""),
                    str(m.get("original_title") or ""),
                    int(m.get("year") or 0),
                    str(m.get("release_date") or ""),
                    float(m.get("douban_score") or 0.0),
                    int(m.get("douban_votes") or 0),
                    merged_countries,
                    merged_genres,
                    str(m.get("poster_url") or ""),
                    str(m.get("card_subtitle") or ""),
                    merged_sources,
                    now_iso,
                ))

            conn.executemany(
                """
                INSERT INTO douban_movies (
                    douban_id, title, original_title, year, release_date,
                    douban_score, douban_votes, countries, genres,
                    poster_url, card_subtitle, sources, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(douban_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE douban_movies.title END,
                    original_title = CASE WHEN excluded.original_title != '' THEN excluded.original_title ELSE douban_movies.original_title END,
                    year = CASE WHEN excluded.year > 0 THEN excluded.year ELSE douban_movies.year END,
                    release_date = CASE WHEN length(excluded.release_date) >= 10 THEN excluded.release_date ELSE douban_movies.release_date END,
                    douban_score = CASE WHEN excluded.douban_score > 0 THEN excluded.douban_score ELSE douban_movies.douban_score END,
                    douban_votes = CASE WHEN excluded.douban_votes > douban_movies.douban_votes THEN excluded.douban_votes ELSE douban_movies.douban_votes END,
                    countries = CASE WHEN excluded.countries != '' THEN excluded.countries ELSE douban_movies.countries END,
                    genres = CASE WHEN excluded.genres != '' THEN excluded.genres ELSE douban_movies.genres END,
                    poster_url = CASE WHEN excluded.poster_url != '' THEN excluded.poster_url ELSE douban_movies.poster_url END,
                    card_subtitle = CASE WHEN excluded.card_subtitle != '' THEN excluded.card_subtitle ELSE douban_movies.card_subtitle END,
                    sources = excluded.sources,
                    updated_at = excluded.updated_at
                """,
                params,
            )
            return len(params)

    def update_tmdb_mapping(
        self,
        douban_id: str,
        tmdb_id: Optional[int],
        imdb_id: str = "",
        original_title: str = "",
        release_date: str = "",
    ) -> None:
        did = str(douban_id or "").strip()
        if not did:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE douban_movies
                SET tmdb_id = COALESCE(?, tmdb_id),
                    imdb_id = CASE WHEN ? != '' THEN ? ELSE imdb_id END,
                    original_title = CASE WHEN ? != '' AND original_title = '' THEN ? ELSE original_title END,
                    release_date = CASE WHEN length(?) = 10 THEN ? ELSE release_date END,
                    updated_at = ?
                WHERE douban_id = ?
                """,
                (
                    int(tmdb_id) if tmdb_id else None,
                    imdb_id, imdb_id,
                    original_title, original_title,
                    release_date, release_date,
                    datetime.now().isoformat(timespec="seconds"),
                    did,
                ),
            )

    def mark_in_emby(self, douban_id: Optional[str] = None, tmdb_id: Optional[int] = None, in_emby: int = 1) -> None:
        with self._lock, self._connect() as conn:
            if douban_id:
                conn.execute("UPDATE douban_movies SET in_emby = ? WHERE douban_id = ?", (int(in_emby), str(douban_id)))
            if tmdb_id:
                conn.execute("UPDATE douban_movies SET in_emby = ? WHERE tmdb_id = ?", (int(in_emby), int(tmdb_id)))

    def sync_emby_status(
        self,
        emby_tmdb_ids: Set[str],
        emby_title_years: Optional[Set[Tuple[str, int]]] = None,
    ) -> Tuple[int, int]:
        """将 Emby/YiYi 已入库状态同步到豆瓣片库（优先按 tmdb_id，未映射的按 标准化片名+年份 兜底）。"""
        tmdb_ints: Set[int] = set()
        for tid in (emby_tmdb_ids or set()):
            try:
                tmdb_ints.add(int(tid))
            except (TypeError, ValueError):
                continue
        title_year_set = emby_title_years or set()

        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT douban_id, tmdb_id, title, original_title, year, in_emby FROM douban_movies").fetchall()
            to_mark_1: List[Tuple[str]] = []
            to_mark_0: List[Tuple[str]] = []
            matched = 0
            for r in rows:
                did = str(r["douban_id"])
                tid = r["tmdb_id"]
                yr = int(r["year"] or 0)
                hit = False
                if tid is not None and int(tid) in tmdb_ints:
                    hit = True
                elif title_year_set and yr > 0:
                    nt = normalize_title(r["title"])
                    not_ = normalize_title(r["original_title"])
                    if (nt and (nt, yr) in title_year_set) or (not_ and (not_, yr) in title_year_set):
                        hit = True
                if hit:
                    matched += 1
                    if int(r["in_emby"] or 0) != 1:
                        to_mark_1.append((did,))
                else:
                    if int(r["in_emby"] or 0) != 0:
                        to_mark_0.append((did,))
            if to_mark_1:
                conn.executemany("UPDATE douban_movies SET in_emby = 1 WHERE douban_id = ?", to_mark_1)
            if to_mark_0:
                conn.executemany("UPDATE douban_movies SET in_emby = 0 WHERE douban_id = ?", to_mark_0)
            now_iso = datetime.now().isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('last_emby_sync_at', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (now_iso,),
            )
            return matched, len(rows)

    def get_movie_by_douban_id(self, douban_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM douban_movies WHERE douban_id = ?", (str(douban_id),)).fetchone()
            return dict(row) if row else None

    def get_movie_by_tmdb_id(self, tmdb_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM douban_movies WHERE tmdb_id = ?", (int(tmdb_id),)).fetchone()
            return dict(row) if row else None


    def list_unmapped_movies(self, limit: int = 40) -> List[Dict[str, Any]]:
        """返回尚未映射 TMDB ID 的高优先级豆瓣电影（优先已入库与高热度/高分片）。"""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT douban_id, title, original_title, year, douban_score, douban_votes "
                    "FROM douban_movies "
                    "WHERE (tmdb_id IS NULL OR tmdb_id = 0) AND title != '' "
                    "ORDER BY in_emby DESC, douban_votes DESC, douban_score DESC "
                    "LIMIT ?",
                    (max(1, min(int(limit or 40), 200)),),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def get_stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN in_emby = 1 THEN 1 ELSE 0 END) AS in_emby,
                       SUM(CASE WHEN tmdb_id IS NOT NULL AND tmdb_id > 0 THEN 1 ELSE 0 END) AS mapped_tmdb,
                       MIN(CASE WHEN year > 0 THEN year ELSE NULL END) AS min_year,
                       MAX(year) AS max_year
                FROM douban_movies
                """
            ).fetchone()
            total = int(row["total"] or 0)
            in_emby = int(row["in_emby"] or 0)
            mapped_tmdb = int(row["mapped_tmdb"] or 0)
            db_size = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
            return {
                "total": total,
                "in_emby": in_emby,
                "not_in_emby": max(0, total - in_emby),
                "mapped_tmdb": mapped_tmdb,
                "min_year": int(row["min_year"] or 0),
                "max_year": int(row["max_year"] or 0),
                "db_size_mb": round(db_size / (1024 * 1024), 2),
                "last_sync_at": self.get_meta("last_sync_at", ""),
                "last_emby_sync_at": self.get_meta("last_emby_sync_at", ""),
            }

    def get_facets(self) -> Dict[str, Any]:
        return {
            "genres": list(DOUBAN_GENRES),
            "countries": list(DOUBAN_COUNTRIES),
        }

    def pick_candidates(
        self,
        bucket: str,
        limit: int = 30,
        min_score: float = 0.0,
        min_votes: int = 0,
        start_year: int = 1950,
        current_year: Optional[int] = None,
        exclude_tmdb_ids: Optional[Set[str]] = None,
        exclude_douban_ids: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """严格按用户配置的分组门槛（无隐藏硬编码保底）从豆瓣片库抽取未入库候选。"""
        cur_year = current_year or datetime.now().year
        where = ["in_emby = 0"]
        params: List[Any] = []

        if float(min_score or 0) > 0:
            where.append("douban_score >= ?")
            params.append(float(min_score))
        if int(min_votes or 0) > 0:
            where.append("douban_votes >= ?")
            params.append(int(min_votes))

        if bucket == "new":
            where.append("year >= ?")
            params.append(cur_year - 1)
            order = (
                "CASE WHEN sources LIKE '%showing%' OR sources LIKE '%hot_gaia%' THEN 0 ELSE 1 END ASC, "
                "douban_votes DESC, douban_score DESC"
            )
        elif bucket == "recent":
            where.append("year >= ? AND year < ?")
            params.extend([cur_year - 5, cur_year - 1])
            order = "douban_score DESC, douban_votes DESC"
        elif bucket == "classic":
            where.append("year >= ? AND year < ?")
            params.extend([int(start_year), cur_year - 5])
            order = "douban_votes DESC, douban_score DESC"
        else:
            where.append("year >= ?")
            params.append(int(start_year))
            order = "RANDOM()"

        # 多取一些候选，在 Python 侧过滤已排除的 tmdb_id / douban_id
        fetch_limit = max(int(limit) * 5, 120)
        sql = f"SELECT * FROM douban_movies WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        params.append(fetch_limit)

        ex_tmdb = {str(x) for x in (exclude_tmdb_ids or set())}
        ex_douban = {str(x) for x in (exclude_douban_ids or set())}

        out: List[Dict[str, Any]] = []
        with self._connect() as conn:
            for r in conn.execute(sql, params):
                d = dict(r)
                if str(d["douban_id"]) in ex_douban:
                    continue
                if d.get("tmdb_id") and str(d["tmdb_id"]) in ex_tmdb:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
        return out

    def query_movies(
        self,
        year: Optional[int] = None,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        country: str = "",
        genre: str = "",
        in_emby: Optional[int] = None,
        min_score: Optional[float] = None,
        min_votes: Optional[int] = None,
        source: str = "",
        keyword: str = "",
        sort: str = "votes_desc",
        page: int = 1,
        page_size: int = 48,
        only_douban_ids: Optional[List[str]] = None,
        only_tmdb_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        where: List[str] = ["1=1"]
        params: List[Any] = []

        if only_douban_ids is not None or only_tmdb_ids is not None:
            d_ids = [str(x).strip() for x in (only_douban_ids or []) if str(x).strip()]
            t_ids = [int(x) for x in (only_tmdb_ids or []) if str(x).strip().isdigit()]
            if not d_ids and not t_ids:
                return {"items": [], "total": 0, "page": 1, "page_size": int(page_size or 48), "pages": 1}
            id_parts: List[str] = []
            if d_ids:
                id_parts.append(f"douban_id IN ({','.join('?' for _ in d_ids)})")
                params.extend(d_ids)
            if t_ids:
                id_parts.append(f"tmdb_id IN ({','.join('?' for _ in t_ids)})")
                params.extend(t_ids)
            where.append(f"({' OR '.join(id_parts)})")

        if year:
            where.append("year = ?")
            params.append(int(year))
        if year_from:
            where.append("year >= ?")
            params.append(int(year_from))
        if year_to:
            where.append("year <= ?")
            params.append(int(year_to))
        if country:
            c_clean = str(country).strip()
            expanded = COUNTRY_GROUP_MAP.get(c_clean)
            if expanded:
                or_clause = " OR ".join("countries LIKE ?" for _ in expanded)
                where.append(f"({or_clause})")
                params.extend(f"%{c}%" for c in expanded)
            else:
                where.append("countries LIKE ?")
                params.append(f"%{c_clean}%")
        if genre:
            where.append("genres LIKE ?")
            params.append(f"%{str(genre).strip()}%")
        if in_emby in (0, 1):
            where.append("in_emby = ?")
            params.append(int(in_emby))
        if min_score is not None and float(min_score) > 0:
            where.append("douban_score >= ?")
            params.append(float(min_score))
        if min_votes is not None and int(min_votes) > 0:
            where.append("douban_votes >= ?")
            params.append(int(min_votes))
        if source:
            where.append("sources LIKE ?")
            params.append(f"%{str(source).strip()}%")
        if keyword:
            kw = str(keyword).strip()
            if kw.isdigit():
                where.append("(douban_id = ? OR tmdb_id = ? OR title LIKE ?)")
                params.extend([kw, int(kw), f"%{kw}%"])
            else:
                where.append("(title LIKE ? OR original_title LIKE ? OR card_subtitle LIKE ?)")
                params.extend([f"%{kw}%", f"%{kw}%", f"%{kw}%"])

        sort_map = {
            "votes_desc": "douban_votes DESC, douban_score DESC",
            "score_desc": "douban_score DESC, douban_votes DESC",
            "year_desc": "year DESC, douban_votes DESC",
            "year_asc": "year ASC, douban_votes DESC",
            "updated_desc": "updated_at DESC, douban_votes DESC",
        }
        order_sql = sort_map.get(sort, "douban_votes DESC, douban_score DESC")
        page = max(1, int(page or 1))
        page_size = min(120, max(12, int(page_size or 48)))
        offset = (page - 1) * page_size
        where_sql = " AND ".join(where)

        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM douban_movies WHERE {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM douban_movies WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                params + [page_size, offset],
            ).fetchall()
            return {
                "items": [dict(r) for r in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size),
            }

    def query_annual_charts(
        self,
        year_from: int,
        year_to: int,
        top_n: int = 20,
        sort: str = "score_desc",
        min_votes: int = 10000,
        unowned_only: bool = False,
        country: str = "",
        genre: str = "",
        excluded_countries: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """按年份区间查询豆瓣年度电影榜单（每年 Top N，支持地区/类型/排除地区/高分榜/热度榜与仅看未入库）。"""
        y_from = max(1900, min(2100, int(year_from or 2025)))
        y_to = max(y_from, min(2100, int(year_to or y_from)))
        limit_per_year = max(10, min(1000, int(top_n or 50)))
        mv = max(0, int(min_votes or 0))
        order_sql = (
            "douban_votes DESC, douban_score DESC"
            if sort == "votes_desc"
            else "douban_score DESC, douban_votes DESC"
        )
        years_out: List[Dict[str, Any]] = []
        total_items = 0
        with self._connect() as conn:
            for yr in range(y_to, y_from - 1, -1):
                where = ["year = ?"]
                params: List[Any] = [yr]
                if mv > 0:
                    where.append("douban_votes >= ?")
                    params.append(mv)
                if country:
                    c_clean = str(country).strip()
                    expanded = COUNTRY_GROUP_MAP.get(c_clean)
                    if expanded:
                        where.append(f"({' OR '.join('countries LIKE ?' for _ in expanded)})")
                        params.extend(f"%{c}%" for c in expanded)
                    else:
                        where.append("countries LIKE ?")
                        params.append(f"%{c_clean}%")
                if genre:
                    where.append("genres LIKE ?")
                    params.append(f"%{str(genre).strip()}%")
                if excluded_countries:
                    for ec in excluded_countries:
                        ec_clean = str(ec).strip()
                        if not ec_clean:
                            continue
                        exp_ec = COUNTRY_GROUP_MAP.get(ec_clean) or [ec_clean]
                        for sub_c in exp_ec:
                            where.append("(countries IS NULL OR countries NOT LIKE ?)")
                            params.append(f"%{sub_c}%")
                rows = conn.execute(
                    f"SELECT * FROM douban_movies WHERE {' AND '.join(where)} ORDER BY {order_sql} LIMIT ?",
                    params + [limit_per_year],
                ).fetchall()
                raw_top_count = len(rows)
                items = []
                for idx, r in enumerate(rows, 1):
                    if unowned_only and int(r["in_emby"] or 0) == 1:
                        continue
                    d = dict(r)
                    d["rank"] = idx
                    d["poster_path"] = d.get("poster_url") or ""
                    d["vote_average"] = d.get("douban_score", 0.0)
                    d["vote_count"] = d.get("douban_votes", 0)
                    d["origin_country"] = d.get("countries", "")
                    d["overview"] = d.get("card_subtitle", "")
                    items.append(d)
                if items:
                    years_out.append({
                        "year": yr,
                        "count": len(items),
                        "raw_top_count": raw_top_count,
                        "items": items,
                    })
                    total_items += len(items)
        return {
            "year_from": y_from,
            "year_to": y_to,
            "top_n": limit_per_year,
            "total_items": total_items,
            "years": years_out,
        }

    def prune_movies(
        self,
        min_score: Optional[float] = None,
        min_votes: Optional[int] = None,
        keep_in_emby: bool = True,
    ) -> int:
        """按条件清理低于指定评分或低于指定评价人数的影片，返回删除数量。"""
        conds: List[str] = []
        params: List[Any] = []
        if min_score is not None and float(min_score) > 0:
            conds.append("douban_score < ?")
            params.append(float(min_score))
        if min_votes is not None and int(min_votes) > 0:
            conds.append("douban_votes < ?")
            params.append(int(min_votes))
        if not conds:
            return 0
        where_sql = f"({' OR '.join(conds)})"
        if keep_in_emby:
            where_sql += " AND in_emby = 0"
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"DELETE FROM douban_movies WHERE {where_sql}", params)
            deleted = int(cur.rowcount or 0)
        if deleted >= 500:
            try:
                with self._lock, self._connect() as conn:
                    conn.execute("VACUUM")
            except Exception:
                pass
        return deleted

    def clear_all(self) -> int:
        """清空整个本地豆瓣电影片库，返回删除数量。"""
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM douban_movies").fetchone()[0])
            conn.execute("DELETE FROM douban_movies")
            conn.execute("DELETE FROM meta WHERE key IN ('last_sync_at', 'last_emby_sync_at')")
        try:
            with self._lock, self._connect() as conn:
                conn.execute("VACUUM")
        except Exception:
            pass
        return total

    def backup_to(self, backup_dir: str = "/config/backups") -> str:
        os.makedirs(backup_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(backup_dir, f"smartmoviepush_douban_test_{ts}.db")
        with self._lock:
            shutil.copy2(self.db_path, dst)
        return dst
