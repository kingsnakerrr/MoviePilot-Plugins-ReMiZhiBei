import ast
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest


class DiskGuardTests(unittest.TestCase):
    def test_owned_old_and_tagged_tasks_stop_but_unrelated_does_not(self):
        source = Path(__file__).parents[1] / 'plugins.v2/smarttvpush/__init__.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'SmartTVPush')
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'disk_guard_tick')
        stopped, tagged = [], []
        torrents = [SimpleNamespace(hash=h, tags=t, state=s, downloader='qb', title=h)
                    for h, t, s in [('old', 'MOVIEPILOT', 'downloading'),
                                    ('new', '智能下载电视剧', 'downloading'),
                                    ('other', 'MOVIEPILOT', 'downloading'),
                                    ('paused', '智能下载电视剧', 'pausedDL')]]
        chain = SimpleNamespace(list_torrents=lambda **kw: torrents,
                                set_torrents_tag=lambda **kw: tagged.extend(kw['hashs']),
                                stop_torrents=lambda **kw: stopped.extend(kw['hashs']) or True)
        ns = {'DownloadChain': lambda: chain, 'logger': SimpleNamespace(error=lambda x: self.fail(x))}
        exec(compile(ast.Module(body=[method], type_ignores=[]), '<guard>', 'exec'), ns)
        instance = SimpleNamespace(_disk_task_lock=threading.Lock(),
                                   _load_download_history=lambda: [{'download_id': 'old'}],
                                   _disk_status=lambda: {'allowed': False}, _log=lambda *a: None)
        ns['disk_guard_tick'](instance)
        self.assertEqual(stopped, ['old', 'new'])
        self.assertEqual(tagged, ['old'])
        stopped.clear()
        instance._disk_status = lambda: {'allowed': True}
        ns['disk_guard_tick'](instance)
        self.assertEqual(stopped, [])

