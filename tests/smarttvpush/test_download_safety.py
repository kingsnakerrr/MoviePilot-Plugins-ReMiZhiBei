import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
import sys
from unittest.mock import patch
from test_season_rules import rules

ROOT = Path(__file__).resolve().parents[1] / 'plugins.v2/smarttvpush'
spec = importlib.util.spec_from_file_location('library_guard', ROOT / 'library_guard.py')
guard = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'requests':SimpleNamespace()}):
    spec.loader.exec_module(guard)
tree = ast.parse((ROOT / '__init__.py').read_text(encoding='utf-8-sig'))
cls = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == 'SmartTVPush')
methods = [x for x in cls.body if isinstance(x, ast.FunctionDef) and x.name in ('_download_plan','_missing_seasons','_pack_keys','_submission_guard')]
env = {**vars(rules), 'MediaType':SimpleNamespace(TV='tv')}
exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(name='Subject', bases=[], keywords=[], body=methods, decorator_list=[])], type_ignores=[])), '<test>', 'exec'), env)

class DownloadSafetyTests(unittest.TestCase):
    def test_provider_id_ignores_missing_year_and_merges_episode_range(self):
        with patch.object(guard, 'emby_get', side_effect=[{'Items':[{'Id':'a','ProviderIds':{'Tmdb':'20111'},'ProductionYear':None}]}, {'Items':[{'ParentIndexNumber':1,'IndexNumber':1,'IndexNumberEnd':48}]}]):
            self.assertEqual(guard.inventory([{}], '20111', 'SEED', '2002'), {1:set(range(1,49))})

    def test_unavailable_and_wrong_identity_never_become_empty_library(self):
        with self.assertRaises(guard.LibraryUnavailable): guard.inventory([], '20111')
        with patch.object(guard, 'emby_get', return_value={'Items':[{'Id':'a','ProviderIds':{'Tmdb':'999'}}]}):
            with self.assertRaises(guard.LibraryUnavailable): guard.inventory([{}], '20111')
        with patch.object(guard, 'emby_get', side_effect=[{'Items':[]},{'Items':[{'Name':'SEED','ProductionYear':None}]}]):
            with self.assertRaises(guard.LibraryUnavailable): guard.inventory([{}], '20111', 'SEED','2002')

    def plan(self, present, airing=False):
        obj = env['Subject']()
        obj._live_existing = lambda media: SimpleNamespace(seasons=present)
        detail={'seasons':[{'season_number':1,'episode_count':50,'air_date':'2002-01-01'}]}
        if airing: detail['next_episode_to_air']={'season_number':1}
        tmdb=SimpleNamespace(get_info=lambda **k:detail, get_tv_season_detail=lambda *a: {'episodes':[{'episode_number':i,'air_date':'2002-01-01'} for i in range(1,51)]})
        return obj._download_plan(tmdb, SimpleNamespace(tmdb_id=20111))

    def test_seed_only_missing_49_50_and_single_torrents(self):
        self.assertEqual(self.plan({1:set(range(1,49))}), ({1:{49,50}}, True))

    def test_new_complete_season_can_pack_airing_cannot(self):
        self.assertEqual(self.plan({})[1], False)
        self.assertEqual(self.plan({}, True)[1], True)
        self.assertEqual(self.plan({1:set(range(1,51))}), ({},False))

    def test_final_guard_rechecks_live_library(self):
        obj=env['Subject']();obj.get_state=lambda:True;obj._disk_status=lambda:{'allowed':True}
        obj._active_tmdb_ids=lambda:set();obj.get_data=lambda k:{}
        obj._live_existing=lambda m:SimpleNamespace(seasons={1:{49}})
        with self.assertRaises(ValueError): obj._submission_guard(SimpleNamespace(tmdb_id=20111), {'episode_numbers':{'1':[49]},'single_only':True})
