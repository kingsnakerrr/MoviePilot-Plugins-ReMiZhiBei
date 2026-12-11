"""Local persistent SQLite movie catalog for SmartMoviePush.

Stores TMDB movie metadata (without downloading poster images locally),
tracks real-time Emby/YiYi in-library status (both additions and deletions),
and supports fast multi-dimensional filtering, sorting, random selection,
and atomic database backups.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TMDB_GENRE_MAP: Dict[int, str] = {
    28: "动作",
    12: "冒险",
    16: "动画",
    35: "喜剧",
    80: "犯罪",
    99: "纪录片",
    18: "剧情",
    10751: "家庭",
    14: "奇幻",
    36: "历史",
    27: "恐怖",
    10402: "音乐",
    9648: "悬疑",
    10749: "爱情",
    878: "科幻",
    10770: "电视电影",
    53: "惊悚",
    10752: "战争",
    37: "西部",
}

COUNTRY_LABELS: Dict[str, str] = {
    "CN": "中国大陆",
    "HK": "中国香港",
    "TW": "中国台湾",
    "US": "美国",
    "JP": "日本",
    "KR": "韩国",
    "GB": "英国",
    "FR": "法国",
    "DE": "德国",
    "IN": "印度",
    "IT": "意大利",
    "ES": "西班牙",
    "CA": "加拿大",
    "AU": "澳大利亚",
    "RU": "俄罗斯",
    "TH": "泰国",
}

LANGUAGE_COUNTRY_FALLBACK: Dict[str, str] = {
    "zh": "CN",
    "cn": "HK",
    "en": "US",
    "ja": "JP",
    "ko": "KR",
    "fr": "FR",
    "de": "DE",
    "hi": "IN",
    "ta": "IN",
    "te": "IN",
    "it": "IT",
    "es": "ES",
    "ru": "RU",
    "th": "TH",
}


class MovieCatalogDB:
    """Thread-safe local SQLite movie catalog stored under MoviePilot /config."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS movies (
                        tmdb_id INTEGER PRIMARY KEY,
                        imdb_id TEXT DEFAULT '',
                        title TEXT DEFAULT '',
                        original_title TEXT DEFAULT '',
                        overview TEXT DEFAULT '',
                        release_date TEXT DEFAULT '',
                        year INTEGER DEFAULT 0,
                        vote_average REAL DEFAULT 0.0,
                        vote_count INTEGER DEFAULT 0,
                        popularity REAL DEFAULT 0.0,
                        original_language TEXT DEFAULT '',
                        origin_country TEXT DEFAULT '',
                        genres TEXT DEFAULT '',
                        poster_path TEXT DEFAULT '',
                        in_emby INTEGER DEFAULT 0,
                        pt_status TEXT DEFAULT 'unsearched',
                        fail_count INTEGER DEFAULT 0,
                        last_searched_at REAL DEFAULT 0,
                        updated_at REAL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_movies_year ON movies(year);
                    CREATE INDEX IF NOT EXISTS idx_movies_score ON movies(vote_average);
                    CREATE INDEX IF NOT EXISTS idx_movies_votes ON movies(vote_count);
                    CREATE INDEX IF NOT EXISTS idx_movies_pop ON movies(popularity);
                    CREATE INDEX IF NOT EXISTS idx_movies_emby ON movies(in_emby);
                    CREATE INDEX IF NOT EXISTS idx_movies_country ON movies(origin_country);
                    CREATE INDEX IF NOT EXISTS idx_movies_pt ON movies(pt_status);

                    CREATE TABLE IF NOT EXISTS sync_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT DEFAULT ''
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def set_meta(self, key: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO sync_meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, raw),
                )
                conn.commit()
            finally:
                conn.close()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
                if not row:
                    return default
                val = row["value"]
                try:
                    return json.loads(val)
                except Exception:
                    return val
            finally:
                conn.close()

    @staticmethod
    def normalize_country(raw_country: Any, original_language: str = "") -> str:
        codes: List[str] = []
        if isinstance(raw_country, (list, tuple, set)):
            for c in raw_country:
                s = str(c or "").strip().upper()
                if s and s not in codes:
                    codes.append(s)
        elif isinstance(raw_country, str) and raw_country.strip():
            for part in raw_country.split(","):
                s = part.strip().upper()
                if s and s not in codes:
                    codes.append(s)
        if not codes and original_language:
            fb = LANGUAGE_COUNTRY_FALLBACK.get(str(original_language).strip().lower())
            if fb:
                codes.append(fb)
        return ",".join(codes[:4])

    @staticmethod
    def normalize_genres(raw_genres: Any) -> str:
        names: List[str] = []
        if isinstance(raw_genres, (list, tuple, set)):
            for g in raw_genres:
                if isinstance(g, dict):
                    name = str(g.get("name") or TMDB_GENRE_MAP.get(int(g.get("id") or 0), "")).strip()
                elif isinstance(g, int) or (isinstance(g, str) and g.isdigit()):
                    name = TMDB_GENRE_MAP.get(int(g), "")
                else:
                    name = str(g or "").strip()
                if name and name not in names:
                    names.append(name)
        elif isinstance(raw_genres, str) and raw_genres.strip():
            for part in raw_genres.split(","):
                s = part.strip()
                if s and s not in names:
                    names.append(s)
        return ",".join(names[:6])

    def upsert_movies(self, items: Sequence[Dict[str, Any]]) -> int:
        """Insert or update TMDB movies while preserving in_emby, pt_status, imdb_id, and existing countries."""
        if not items:
            return 0
        now = time.time()
        rows: List[Tuple[Any, ...]] = []
        for item in items:
            try:
                tmdb_id = int(item.get("tmdb_id") or item.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if tmdb_id <= 0:
                continue
            title = str(item.get("title") or "").strip()
            original_title = str(item.get("original_title") or "").strip()
            overview = str(item.get("overview") or "").strip()
            release_date = str(item.get("release_date") or "").strip()[:10]
            year = 0
            if len(release_date) >= 4 and release_date[:4].isdigit():
                year = int(release_date[:4])
            elif item.get("year"):
                try:
                    year = int(str(item.get("year"))[:4])
                except (TypeError, ValueError):
                    year = 0
            try:
                vote_average = round(float(item.get("vote_average") or 0.0), 2)
            except (TypeError, ValueError):
                vote_average = 0.0
            try:
                vote_count = int(item.get("vote_count") or 0)
            except (TypeError, ValueError):
                vote_count = 0
            try:
                popularity = round(float(item.get("popularity") or 0.0), 3)
            except (TypeError, ValueError):
                popularity = 0.0
            lang = str(item.get("original_language") or "").strip().lower()
            country = self.normalize_country(item.get("origin_country"), lang)
            genres = self.normalize_genres(item.get("genres") or item.get("genre_ids"))
            poster_path = str(item.get("poster_path") or "").strip()
            imdb_id = str(item.get("imdb_id") or "").strip()
            rows.append((
                tmdb_id, imdb_id, title, original_title, overview, release_date, year,
                vote_average, vote_count, popularity, lang, country, genres, poster_path, now,
            ))
        if not rows:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT INTO movies (
                        tmdb_id, imdb_id, title, original_title, overview, release_date, year,
                        vote_average, vote_count, popularity, original_language, origin_country,
                        genres, poster_path, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tmdb_id) DO UPDATE SET
                        imdb_id = CASE WHEN excluded.imdb_id != '' THEN excluded.imdb_id ELSE movies.imdb_id END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE movies.title END,
                        original_title = CASE WHEN excluded.original_title != '' THEN excluded.original_title ELSE movies.original_title END,
                        overview = CASE WHEN excluded.overview != '' THEN excluded.overview ELSE movies.overview END,
                        release_date = CASE WHEN excluded.release_date != '' THEN excluded.release_date ELSE movies.release_date END,
                        year = CASE WHEN excluded.year > 0 THEN excluded.year ELSE movies.year END,
                        vote_average = excluded.vote_average,
                        vote_count = excluded.vote_count,
                        popularity = excluded.popularity,
                        original_language = CASE WHEN excluded.original_language != '' THEN excluded.original_language ELSE movies.original_language END,
                        origin_country = CASE
                            WHEN excluded.origin_country != '' AND movies.origin_country = '' THEN excluded.origin_country
                            WHEN excluded.origin_country != '' AND instr(movies.origin_country, excluded.origin_country) = 0
                                 AND length(movies.origin_country) < 12 THEN movies.origin_country || ',' || excluded.origin_country
                            ELSE movies.origin_country
                        END,
                        genres = CASE WHEN excluded.genres != '' THEN excluded.genres ELSE movies.genres END,
                        poster_path = CASE WHEN excluded.poster_path != '' THEN excluded.poster_path ELSE movies.poster_path END,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
                conn.commit()
                return len(rows)
            finally:
                conn.close()

    def sync_emby_ids(self, emby_tmdb_ids: Iterable[Any]) -> Dict[str, int]:
        """Real-time reconciliation: mark present IDs as in_emby=1 and removed IDs as in_emby=0."""
        id_set = set()
        for raw in emby_tmdb_ids or []:
            s = str(raw or "").strip()
            if s.isdigit():
                id_set.add(int(s))
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.cursor()
                existing_marked = {
                    int(r[0]) for r in cur.execute("SELECT tmdb_id FROM movies WHERE in_emby = 1").fetchall()
                }
                to_add = id_set - existing_marked
                to_remove = existing_marked - id_set
                added = 0
                removed = 0
                if to_add:
                    batch = [(tid,) for tid in to_add]
                    cur.executemany("UPDATE movies SET in_emby = 1 WHERE tmdb_id = ?", batch)
                    added = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                if to_remove:
                    batch = [(tid,) for tid in to_remove]
                    cur.executemany("UPDATE movies SET in_emby = 0 WHERE tmdb_id = ?", batch)
                    removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
                self.set_meta("last_emby_sync_at", datetime.now().isoformat(timespec="seconds"))
                return {"total_emby": len(id_set), "marked_in": added, "marked_out": removed}
            finally:
                conn.close()

    def mark_emby_movie(self, tmdb_id: Any, in_emby: bool = True) -> None:
        s = str(tmdb_id or "").strip()
        if not s.isdigit():
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("UPDATE movies SET in_emby = ? WHERE tmdb_id = ?", (1 if in_emby else 0, int(s)))
                conn.commit()
            finally:
                conn.close()

    def update_pt_status(
        self,
        tmdb_id: Any,
        status: str,
        fail_count: Optional[int] = None,
        imdb_id: Optional[str] = None,
    ) -> None:
        s = str(tmdb_id or "").strip()
        if not s.isdigit():
            return
        tid = int(s)
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                if fail_count is not None and imdb_id:
                    conn.execute(
                        "UPDATE movies SET pt_status=?, fail_count=?, imdb_id=?, last_searched_at=? WHERE tmdb_id=?",
                        (status, int(fail_count), str(imdb_id), now, tid),
                    )
                elif fail_count is not None:
                    conn.execute(
                        "UPDATE movies SET pt_status=?, fail_count=?, last_searched_at=? WHERE tmdb_id=?",
                        (status, int(fail_count), now, tid),
                    )
                elif imdb_id:
                    conn.execute(
                        "UPDATE movies SET pt_status=?, imdb_id=?, last_searched_at=? WHERE tmdb_id=?",
                        (status, str(imdb_id), now, tid),
                    )
                else:
                    conn.execute(
                        "UPDATE movies SET pt_status=?, last_searched_at=? WHERE tmdb_id=?",
                        (status, now, tid),
                    )
                conn.commit()
            finally:
                conn.close()

    def query_movies(
        self,
        year: Optional[int] = None,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        country: str = "",
        genre: str = "",
        min_score: Optional[float] = None,
        min_votes: Optional[int] = None,
        emby_filter: str = "all",
        search: str = "",
        sort_by: str = "score_desc",
        page: int = 1,
        page_size: int = 60,
    ) -> Dict[str, Any]:
        where = ["1=1"]
        params: List[Any] = []
        if year and int(year) > 0:
            where.append("year = ?")
            params.append(int(year))
        if year_from and int(year_from) > 0:
            where.append("year >= ?")
            params.append(int(year_from))
        if year_to and int(year_to) > 0:
            where.append("year <= ?")
            params.append(int(year_to))
        if country and country.upper() != "ALL":
            where.append("(',' || origin_country || ',') LIKE ?")
            params.append(f"%,{country.strip().upper()},%")
        if genre and genre != "all":
            where.append("(',' || genres || ',') LIKE ?")
            params.append(f"%,{genre.strip()},%")
        if min_score is not None and float(min_score) > 0:
            where.append("vote_average >= ?")
            params.append(float(min_score))
        if min_votes is not None and int(min_votes) > 0:
            where.append("vote_count >= ?")
            params.append(int(min_votes))
        if emby_filter == "in_emby":
            where.append("in_emby = 1")
        elif emby_filter == "not_in_emby":
            where.append("in_emby = 0")
        elif emby_filter == "no_resource":
            where.append("pt_status = 'no_resource'")
        if search and search.strip():
            q = search.strip()
            if q.isdigit():
                where.append("(tmdb_id = ? OR title LIKE ? OR original_title LIKE ?)")
                params.extend([int(q), f"%{q}%", f"%{q}%"])
            else:
                where.append("(title LIKE ? OR original_title LIKE ?)")
                params.extend([f"%{q}%", f"%{q}%"])

        order_map = {
            "score_desc": "vote_average DESC, vote_count DESC, year DESC",
            "year_desc": "year DESC, release_date DESC, vote_average DESC",
            "year_asc": "year ASC, vote_average DESC",
            "votes_desc": "vote_count DESC, vote_average DESC",
            "pop_desc": "popularity DESC, vote_average DESC",
            "country_score": "origin_country ASC, vote_average DESC, vote_count DESC",
            "random": "RANDOM()",
        }
        order_sql = order_map.get(sort_by, order_map["score_desc"])
        where_sql = " AND ".join(where)
        page = max(1, int(page or 1))
        page_size = max(12, min(int(page_size or 60), 200))
        offset = (page - 1) * page_size

        with self._lock:
            conn = self._connect()
            try:
                total = conn.execute(f"SELECT COUNT(*) FROM movies WHERE {where_sql}", params).fetchone()[0]
                rows = conn.execute(
                    f"SELECT * FROM movies WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    params + [page_size, offset],
                ).fetchall()
                items = [dict(r) for r in rows]
                return {"total": int(total), "page": page, "page_size": page_size, "items": items}
            finally:
                conn.close()

    def pick_candidates(
        self,
        bucket: str,
        limit: int,
        min_score: float = 6.0,
        min_votes: int = 30,
        start_year: int = 1950,
        current_year: int = 2026,
        exclude_ids: Optional[Iterable[Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Fast SQL candidate picker replacing live TMDB discover calls."""
        excluded = {int(str(x)) for x in (exclude_ids or []) if str(x).isdigit()}
        where = ["in_emby = 0", "pt_status != 'no_resource'", "pt_status != 'suppressed'", "title != ''"]
        params: List[Any] = []
        if bucket == "new":
            where.append("year >= ? AND year <= ?")
            params.extend([current_year - 1, current_year])
            where.append("vote_average >= ?")
            params.append(max(5.5, float(min_score)))
            where.append("vote_count >= ?")
            params.append(max(10, min(30, int(min_votes))))
            order_sql = "popularity DESC, release_date DESC"
        elif bucket == "recent":
            where.append("year >= ? AND year < ?")
            params.extend([current_year - 5, current_year - 1])
            where.append("vote_average >= ?")
            params.append(max(6.2, float(min_score)))
            where.append("vote_count >= ?")
            params.append(max(50, int(min_votes)))
            order_sql = "RANDOM()"
        elif bucket == "classic":
            where.append("year >= ? AND year < ?")
            params.extend([int(start_year), current_year - 5])
            where.append("vote_average >= ?")
            params.append(max(6.8, float(min_score)))
            where.append("vote_count >= ?")
            params.append(max(200, int(min_votes)))
            order_sql = "RANDOM()"
        else:
            where.append("year >= ? AND year <= ?")
            params.extend([int(start_year), current_year])
            where.append("vote_average >= ?")
            params.append(float(min_score))
            where.append("vote_count >= ?")
            params.append(int(min_votes))
            order_sql = "RANDOM()"

        fetch_limit = max(limit * 4, 80)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM movies WHERE {' AND '.join(where)} ORDER BY {order_sql} LIMIT ?",
                    params + [fetch_limit],
                ).fetchall()
                out = []
                for r in rows:
                    if int(r["tmdb_id"]) in excluded:
                        continue
                    out.append(dict(r))
                    if len(out) >= limit:
                        break
                return out
            finally:
                conn.close()

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN in_emby = 1 THEN 1 ELSE 0 END) AS in_emby,
                        SUM(CASE WHEN in_emby = 0 THEN 1 ELSE 0 END) AS not_in_emby,
                        SUM(CASE WHEN pt_status = 'no_resource' THEN 1 ELSE 0 END) AS no_resource,
                        MIN(CASE WHEN year > 0 THEN year END) AS year_min,
                        MAX(year) AS year_max
                    FROM movies
                    """
                ).fetchone()
                size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
                return {
                    "total": int(row["total"] or 0),
                    "in_emby": int(row["in_emby"] or 0),
                    "not_in_emby": int(row["not_in_emby"] or 0),
                    "no_resource": int(row["no_resource"] or 0),
                    "year_min": int(row["year_min"] or 0),
                    "year_max": int(row["year_max"] or 0),
                    "db_size_mb": round(size_bytes / (1024 * 1024), 2),
                    "db_path": str(self.db_path),
                    "last_emby_sync_at": self.get_meta("last_emby_sync_at", ""),
                    "last_daily_sync_at": self.get_meta("last_daily_sync_at", ""),
                    "last_backup_path": self.get_meta("last_backup_path", ""),
                    "last_backup_at": self.get_meta("last_backup_at", ""),
                }
            finally:
                conn.close()

    def backup_database(self, backup_dir: Path, keep: int = 5) -> Dict[str, Any]:
        """Create an atomic SQLite backup snapshot and keep the latest N backups."""
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = backup_dir / f"smartmoviepush_catalog_{stamp}.db"
        with self._lock:
            src = self._connect()
            dst = sqlite3.connect(str(target), timeout=30)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        backups = sorted(backup_dir.glob("smartmoviepush_catalog_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in backups[keep:]:
            try:
                stale.unlink()
            except OSError:
                pass
        size_mb = round(target.stat().st_size / (1024 * 1024), 2)
        now_iso = datetime.now().isoformat(timespec="seconds")
        self.set_meta("last_backup_path", str(target))
        self.set_meta("last_backup_at", now_iso)
        return {"path": str(target), "size_mb": size_mb, "created_at": now_iso, "backup_count": min(len(backups), keep)}
