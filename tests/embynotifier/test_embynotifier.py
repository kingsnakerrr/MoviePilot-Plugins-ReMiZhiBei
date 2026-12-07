import importlib.util
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

# Stub app.plugins._PluginBase for standalone tests
app_mod = types.ModuleType("app")
plugins_mod = types.ModuleType("app.plugins")
class _PluginBase:
    pass
plugins_mod._PluginBase = _PluginBase
sys.modules.setdefault("app", app_mod)
sys.modules.setdefault("app.plugins", plugins_mod)

plugin_path = Path(__file__).resolve().parents[1] / "plugins.v2" / "embynotifier" / "__init__.py"
spec = importlib.util.spec_from_file_location("embynotifier_plugin", plugin_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class EmbyNotifierTest(unittest.TestCase):
    def test_url_normalization(self):
        self.assertEqual(mod._normalize_http_url("http://example.com:8787/"), "http://example.com:8787")
        self.assertEqual(mod._normalize_http_url("javascript:alert(1)"), "")
        self.assertEqual(mod._normalize_http_url(""), "")

    def test_summary_reads_sqlite_and_webhook(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "app.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE servers (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE routes (id INTEGER PRIMARY KEY, enabled INTEGER)")
            conn.execute("CREATE TABLE webhook_status (received_at TEXT, event TEXT, telegram_count INTEGER)")
            conn.execute("INSERT INTO servers VALUES (1)")
            conn.execute("INSERT INTO routes VALUES (1, 1), (2, 1), (3, 0)")
            conn.execute("INSERT INTO webhook_status VALUES ('2026-12-07 10:00:00', 'library.new', 2)")
            conn.commit()
            conn.close()

            p = mod.EmbyNotifier()
            p.init_plugin({"enabled": True, "console_url": "https://emby.example.com:8787", "db_path": str(db)})
            s = p._summary()
            self.assertEqual(s["servers"], 1)
            self.assertEqual(s["enabled"], 2)
            self.assertEqual(s["disabled"], 1)
            self.assertEqual(s["error"], "")
            self.assertIn("library.new", s["last_webhook"])

    def test_missing_db_returns_friendly_error(self):
        p = mod.EmbyNotifier()
        p.init_plugin({"db_path": "/nonexistent/path/app.db"})
        s = p._summary()
        self.assertIn("未找到通知数据库文件", s["error"])


if __name__ == "__main__":
    unittest.main()
