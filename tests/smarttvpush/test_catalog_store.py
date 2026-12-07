import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import closing

PLUGIN_DIR = Path(__file__).parents[1] / 'plugins.v2/smarttvpush'
sys.path.insert(0, str(PLUGIN_DIR))
spec = importlib.util.spec_from_file_location('catalog_store', PLUGIN_DIR / 'catalog_store.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class CatalogTests(unittest.TestCase):
    def test_inventory_episode_coverage_and_missing_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = module.CatalogStore(Path(tmp) / 'catalog.sqlite')
            rows = [{'tmdb_id': str(i), 'title':str(i), 'seasons':[
                {'number': 1, 'episodes': 3, 'state': '已播出'}]} for i in range(4)]
            store.upsert(rows)
            store.save_inventory('0', {'1': [1,2,3]})
            store.save_inventory('1', {'1': [1,3]})
            store.save_inventory('2', {})
            result = store.page(category='missing')
            self.assertEqual(result['matched'], 2)
            self.assertEqual(result['inventory_unknown'], 1)
            self.assertEqual(result['items'][0]['seasons'][0]['missing_episodes'], 1)
            self.assertEqual([r['seasons'][0]['library_state'] for r in store.page()['items']],
                             ['complete','partial','missing','unknown'])
            self.assertEqual(len(store.inventory_due()), 1)

    def test_persistence_counts_and_pagination(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'catalog.sqlite'
            store = module.CatalogStore(path)
            rows = [{'tmdb_id':str(i), 'title':f'Anime {i}', 'rating':9,
                     'genre_ids':[35], 'status':'Ended'} for i in range(125)]
            store.upsert(rows)
            store.upsert(rows[:10])
            result = module.CatalogStore(path).page(2, 'comedy')
            self.assertEqual(result['total'], 125)
            self.assertEqual(result['total_pages'], 3)
            self.assertEqual(result['counts']['high'], 125)
            self.assertEqual(len(result['items']), 50)
            self.assertTrue(result['has_next'])
            self.assertEqual(len(store.page(3)['items']), 25)
            self.assertFalse(store.page(3)['has_next'])
            self.assertEqual(store.page(category='airing')['matched'], 0)
            self.assertEqual(store.page(search='Anime 124')['matched'], 1)
            self.assertEqual(len(store.fresh_ids()), 125)
            with closing(store.connect()) as db, db:
                db.execute('UPDATE cards SET updated = updated - ?', (2 * 86400,))
            self.assertEqual(len(store.fresh_ids()), 125)
            with closing(store.connect()) as db, db:
                db.execute('UPDATE cards SET updated = updated - ?', (6 * 86400,))
            self.assertEqual(store.fresh_ids(), set())

    def test_source_cache_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = module.CatalogStore(Path(tmp) / 'a.sqlite')
            b = module.CatalogStore(Path(tmp) / 'b.sqlite')
            a.cache('page', {'items':[1]})
            self.assertEqual(a.cached('page'), {'items':[1]})
            self.assertIsNone(b.cached('page'))

    def test_continuous_emby_numbering_and_title_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = module.CatalogStore(Path(tmp) / 'catalog.sqlite')
            store.upsert([
                {'tmdb_id':'1', 'title':'Same Show', 'seasons':[{'number':2,'episodes':3,'state':'已播出'}]},
                {'tmdb_id':'2', 'title':'Same Show', 'seasons':[{'number':1,'episodes':3,'state':'已播出'}]},
            ])
            store.save_inventory('1', {'2':[63,64,65]})
            self.assertEqual(store.page()['items'][0]['seasons'][0]['library_state'], 'complete')
            self.assertTrue(store.has_title_collision('1', 'Same Show'))
