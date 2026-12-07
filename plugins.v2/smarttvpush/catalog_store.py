"""Small disk-backed catalog; source IDs never overlap."""
import json
import sqlite3
import time
from contextlib import closing
try:
    from .season_rules import normalize_present_episodes
except ImportError:  # direct module loading in the standalone test suite
    from season_rules import normalize_present_episodes

FILTERS = ('all', 'missing', 'airing', 'high', 'action', 'fantasy', 'comedy', 'ended', 'missing_tv', 'missing_anime')

def annotate_library(row, inventory):
    """Compare episode numbers, not just whether a season exists."""
    for season in row.get('seasons', []):
        expected = set(range(1, int(season.get('episodes') or 0) + 1))
        present = normalize_present_episodes(expected, (inventory or {}).get(str(season['number']), []))
        season['library_state'] = ('unknown' if inventory is None or not expected else
                                   'complete' if expected <= present else
                                   'partial' if expected & present else 'missing')
        season['missing_episodes'] = len(expected - present) if inventory is not None else None
    return row

class CatalogStore:
    def __init__(self, path):
        self.path = str(path)
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS inventory(id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated REAL NOT NULL)')

    def inventory_due(self, cutoff=None):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT c.payload FROM cards c LEFT JOIN inventory i ON c.id=i.id WHERE i.updated IS NULL OR i.updated < ? ORDER BY COALESCE(i.updated,0) LIMIT 50', (cutoff if cutoff is not None else time.time()-900,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def save_inventory(self, key, seasons):
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO inventory VALUES(?,?,?)', (str(key), json.dumps(seasons), time.time()))

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def upsert(self, rows):
        with closing(self.connect()) as db, db:
            db.executemany('INSERT OR REPLACE INTO cards VALUES(?,?,?)',
                           [(str(r['tmdb_id']), json.dumps(r, ensure_ascii=False), time.time()) for r in rows])

    def remove(self, key):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM cards WHERE id=?', (str(key),))
            db.execute('DELETE FROM inventory WHERE id=?', (str(key),))

    def page(self, page=1, category='all', search=''):
        counts = dict.fromkeys(FILTERS, 0)
        selected = []
        total = 0
        offset = (max(1, int(page)) - 1) * 50
        with closing(self.connect()) as db:
            unknown = 0
            for payload, inventory in db.execute('SELECT c.payload,i.payload FROM cards c LEFT JOIN inventory i ON c.id=i.id ORDER BY c.rowid'):
                r = annotate_library(json.loads(payload), json.loads(inventory) if inventory is not None else None)
                unknown += inventory is None
                total += 1
                if search and search.casefold() not in (' '.join([r.get('title',''), r.get('original_title',''), *r.get('genres',[])])).casefold():
                    continue
                ids = r.get('genre_ids') or []
                flags = {'all': True, 'missing': any(s['library_state'] in ('missing','partial') for s in r.get('seasons', [])), 'airing': any(s.get('state') == '更新中' for s in r.get('seasons', [])),
                         'high': float(r.get('rating') or 0) >= 8, 'action': 10759 in ids,
                         'fantasy': 10765 in ids, 'comedy': 35 in ids, 'ended': r.get('status') == 'Ended'}
                flags['missing_anime'] = flags['missing'] and 16 in ids
                flags['missing_tv'] = flags['missing'] and 16 not in ids
                for key in FILTERS:
                    counts[key] += bool(flags[key])
                if flags.get(category, True) and offset < counts.get(category, counts['all']) <= offset + 50:
                    selected.append(r)
        return {'items': selected, 'counts': counts, 'total': total, 'inventory_unknown': unknown,
                'total_pages': max(1, (counts.get(category, counts['all']) + 49)//50),
                'matched': counts.get(category, counts['all']), 'page': page,
                'has_next': counts.get(category, counts['all']) > offset + 50}

    def cached(self, key):
        with closing(self.connect()) as db:
            row = db.execute('SELECT payload,updated FROM cache WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row and time.time() - row[1] < 3600 else None

    def due(self):
        result = []
        with closing(self.connect()) as db:
            for payload, in db.execute('SELECT payload FROM cards WHERE updated < ? ORDER BY updated', (time.time()-86400,)):
                row = json.loads(payload)
                if row.get('status') != 'Ended':
                    result.append({'id': int(row['tmdb_id'])})
                if len(result) >= 10:
                    break
        return result

    def fresh_ids(self):
        """Avoid refetching unchanged details when discovery pages overlap."""
        now = time.time()
        result = set()
        with closing(self.connect()) as db:
            for key, payload, updated in db.execute('SELECT id,payload,updated FROM cards'):
                ttl = 7 * 86400 if json.loads(payload).get('status') == 'Ended' else 86400
                if now - updated < ttl:
                    result.add(key)
        return result

    def has_title_collision(self, key, title):
        """Whether another catalog entry uses the same localized title."""
        needle = ''.join(ch.casefold() for ch in str(title or '') if ch.isalnum())
        if not needle:
            return False
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id,payload FROM cards WHERE id<>?', (str(key),)).fetchall()
        for _, payload in rows:
            other = json.loads(payload).get('title') or ''
            if ''.join(ch.casefold() for ch in other if ch.isalnum()) == needle:
                return True
        return False

    def cache(self, key, payload):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM cache WHERE updated < ?', (time.time()-86400,))
            db.execute('INSERT OR REPLACE INTO cache VALUES(?,?,?)', (key,json.dumps(payload),time.time()))
            db.execute('DELETE FROM cache WHERE key NOT IN (SELECT key FROM cache ORDER BY updated DESC LIMIT 100)')
