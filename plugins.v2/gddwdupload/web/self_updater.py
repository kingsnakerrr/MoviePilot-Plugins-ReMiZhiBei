import json
import os
import re
import shutil
import tempfile
import urllib.request
import zipfile
from typing import Any, Dict, Tuple

REPO_OWNER = "kingsnakerrr"
REPO_NAME = "MoviePilot-Plugins-ReMiZhiBei"
BRANCH = "main"
PACKAGE_URL = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{BRANCH}/package.v2.json"
ZIP_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/refs/heads/{BRANCH}.zip"


def _parse_ver(v: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(v or "0"))
    return tuple(int(n) for n in nums) if nums else (0,)


def check_github_update(plugin_key: str, current_version: str) -> Dict[str, Any]:
    req = urllib.request.Request(PACKAGE_URL, headers={"User-Agent": "MoviePilot-Plugin-Updater/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        pkg = json.loads(resp.read().decode("utf-8"))
    info = pkg.get(plugin_key) or {}
    latest = str(info.get("version") or "").strip()
    if not latest:
        raise RuntimeError(f"仓库 package.v2.json 中未找到插件 {plugin_key}")
    history = info.get("history") or {}
    changelog = history.get(f"v{latest}") or history.get(latest) or ""
    has_update = _parse_ver(latest) > _parse_ver(current_version)
    return {
        "plugin_key": plugin_key,
        "current_version": current_version,
        "latest_version": latest,
        "has_update": has_update,
        "changelog": changelog,
        "history": history,
    }


def apply_github_update(plugin_folder: str, target_dir: str) -> Dict[str, Any]:
    req = urllib.request.Request(ZIP_URL, headers={"User-Agent": "MoviePilot-Plugin-Updater/1.0"})
    tmp_dir = tempfile.mkdtemp(prefix="mp_plugin_upd_")
    zip_path = os.path.join(tmp_dir, "repo.zip")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(zip_path, "wb") as out:
            shutil.copyfileobj(resp, out)
        extract_dir = os.path.join(tmp_dir, "src")
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        roots = [d for d in os.listdir(extract_dir) if os.path.isdir(os.path.join(extract_dir, d))]
        if not roots:
            raise RuntimeError("下载的压缩包结构异常")
        src_plugin = os.path.join(extract_dir, roots[0], "plugins.v2", plugin_folder)
        if not os.path.isdir(src_plugin):
            raise RuntimeError(f"仓库中未找到目录 plugins.v2/{plugin_folder}")
        updated = 0
        for root, dirs, files in os.walk(src_plugin):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            rel_root = os.path.relpath(root, src_plugin)
            dst_root = target_dir if rel_root == "." else os.path.join(target_dir, rel_root)
            os.makedirs(dst_root, exist_ok=True)
            for fname in files:
                if fname.endswith(".pyc"):
                    continue
                shutil.copy2(os.path.join(root, fname), os.path.join(dst_root, fname))
                updated += 1
        return {"success": True, "updated_files": updated, "message": f"已更新 {updated} 个文件，请重启 MoviePilot 或重载插件生效"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
