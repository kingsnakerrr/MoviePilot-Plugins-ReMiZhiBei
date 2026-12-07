import ast
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest


class CatalogSubscriptionTests(unittest.TestCase):
    def run_job(self, exists=False, state='更新中', result=(12, 'ok')):
        source = Path(__file__).parents[1] / 'plugins.v2/smarttvpush/__init__.py'
        cls = next(n for n in ast.parse(source.read_text(encoding='utf-8')).body
                   if isinstance(n, ast.ClassDef) and n.name == 'SmartTVPush')
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_catalog_subscribe_job')
        calls, actions = [], []
        def add(**kwargs):
            calls.append(kwargs)
            return result
        ns = {'SubscribeOper': lambda: SimpleNamespace(exists=lambda **kw: exists),
              'SubscribeChain': lambda: SimpleNamespace(add=add),
              'TmdbApi': lambda **kw: SimpleNamespace(get_info=lambda **kw: {'name':'Test','genres':[{'id':16}]}),
              'anime_seasons': lambda detail: [{'number':2, 'state':state}],
              'MediaType': SimpleNamespace(TV='tv'), 'settings':SimpleNamespace(SUPERUSER='admin'),
              'logger':SimpleNamespace(warning=lambda msg: None)}
        exec(compile(ast.Module(body=[method], type_ignores=[]), '<subscription>', 'exec'), ns)
        lock = threading.Lock()
        lock.acquire()
        instance = SimpleNamespace(_subscribe_lock=lock, _is_japanese_anime=lambda info: True,
                                   _set_catalog_action=lambda *args: actions.append(args))
        ns['_catalog_subscribe_job'](instance, 123, 2, '123:S02')
        self.assertFalse(lock.locked())
        return calls, actions

    def test_ongoing_season_is_native_mp_subscription(self):
        calls, actions = self.run_job()
        self.assertEqual(calls[0]['season'], 2)
        self.assertEqual(calls[0]['tmdbid'], 123)
        self.assertEqual(actions[-1][1], 'subscribed')

    def test_duplicate_does_not_add(self):
        calls, actions = self.run_job(exists=True)
        self.assertEqual(calls, [])
        self.assertEqual(actions[-1][1], 'subscribed')

    def test_finished_season_cannot_subscribe(self):
        calls, actions = self.run_job(state='已播出')
        self.assertEqual(calls, [])
        self.assertEqual(actions[-1][1], 'error')

    def test_failed_mp_submission_is_not_success(self):
        _, actions = self.run_job(result=(None, 'failed'))
        self.assertEqual(actions[-1][1], 'error')
