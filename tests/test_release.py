"""Release consistency: versions, pinned image requirements and CI coverage."""

import re
import tomllib
from pathlib import Path

from coway_bridge import __version__

ROOT = Path(__file__).parent.parent
APP = ROOT / "coway_bridge"


def _toml(name):
    return tomllib.loads((ROOT / name).read_text())


def test_versions_match():
    cfg = re.search(r'^version: "([^"]+)"$', (APP / "config.yaml").read_text(), re.M)
    assert cfg and cfg[1] == __version__
    assert _toml("pyproject.toml")["project"]["version"] == __version__


def test_requirements_match_lock():
    """requirements.txt is the runtime dependency closure of uv.lock (Linux)."""
    lock = {p["name"]: p for p in _toml("uv.lock")["package"]}
    want, todo = {}, [d["name"] for d in lock["coway-bridge"]["dependencies"]]
    while todo:
        name = todo.pop()
        if name not in want:
            want[name] = lock[name]["version"]
            todo += [
                d["name"]
                for d in lock[name].get("dependencies", [])
                if "win32" not in d.get("marker", "")
            ]
    lines = (APP / "requirements.txt").read_text().splitlines()
    got = dict(re.match(r"([\w.-]+)==([^\s;]+)", x).groups() for x in lines if re.match(r"\w", x))
    assert got == want


def test_every_test_file_is_in_a_ci_shard():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    sharded = [f for line in re.findall(r"^\s+files: (.+)$", ci, re.M) for f in line.split()]
    have = sorted(f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py"))
    assert sorted(sharded) == have
