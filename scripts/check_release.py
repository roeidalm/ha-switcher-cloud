"""Verify the exact repository tree used by Marketplace and HACS for a tagged release."""

import json
import os
import subprocess
from pathlib import Path

from packaging.version import Version

root = Path(__file__).resolve().parents[1]
folder = root / "custom_components" / "switcher_cloud"
manifest = json.loads((folder / "manifest.json").read_text())
hacs = json.loads((root / "hacs.json").read_text())
version = manifest["version"]
assert str(Version(version)) == version
if os.environ.get("GITHUB_REF_TYPE") == "tag":
    assert os.environ["GITHUB_REF_NAME"] == version
assert manifest["domain"] == folder.name and manifest["name"] == hacs["name"]
assert not hacs.get("zip_release") and not hacs.get("content_in_root")
assert (folder / "LICENSE").read_bytes() == (root / "LICENSE").read_bytes()
files = subprocess.check_output(
    ["git", "ls-files", "-z", "custom_components/"], cwd=root
).decode().rstrip("\0").split("\0")
untracked = {str(p.relative_to(root)) for p in folder.glob("*.py")} - set(files)
assert not untracked, f"Untracked integration modules: {sorted(untracked)}"
for filename in files:
    path = root / filename
    assert path.is_relative_to(folder) and path.is_file() and not path.is_symlink(), filename
    assert path.name in {"LICENSE", "panel.js"} or path.suffix in {".json", ".yaml", ".py", ".png"}, filename
    if path.suffix == ".json":
        json.loads(path.read_text())
print(f"{manifest['name']} {version} · {len(files)} integration files")
