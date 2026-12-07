"""在无 MoviePilot 宿主的本机跑纯逻辑测试。"""

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

failures = 0
for module_name in ("test_candidate_pool", "test_no_resource_policy", "test_config_bounds", "test_torrent_preflight", "test_seed_policy", "test_dispatch_policy", "test_frontend_features"):
    module = __import__(module_name)
    for name in sorted(dir(module)):
        if not name.startswith("test_"):
            continue
        fn = getattr(module, name)
        if not callable(fn):
            continue
        try:
            fn()
            print(f"PASS {module_name}.{name}")
        except Exception:
            failures += 1
            print(f"FAIL {module_name}.{name}")
            traceback.print_exc()

print("FAILURES", failures)
raise SystemExit(1 if failures else 0)
