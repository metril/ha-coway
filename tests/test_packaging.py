"""App packaging files: translations, app config, AppArmor profile and images."""

import re
import struct
from pathlib import Path

import pytest

APP = Path(__file__).parent.parent / "coway_bridge"
CONFIG = (APP / "config.yaml").read_text()


def _block(text, name):
    """Indented body of a top-level YAML mapping."""
    m = re.search(rf"^{name}:\n((?:[ \t].*\n|\n)+)", text + "\n", re.M)
    assert m, name
    return m[1]


def _keys(body):
    return re.findall(r"^  ([^\s:][^:]*):", body, re.M)


def test_translations_cover_schema_and_ports():
    tr = (APP / "translations/en.yaml").read_text()
    options = _block(tr, "configuration")
    assert sorted(_keys(options)) == sorted(_keys(_block(CONFIG, "schema")))
    entries = re.split(r"^  (?=\S)", options, flags=re.M)[1:]
    for e in entries:
        assert re.search(r"^    name: \S", e, re.M), e
        assert re.search(r"^    description: \S", e, re.M), e
    assert _keys(_block(tr, "network")) == _keys(_block(CONFIG, "ports"))


def test_app_config():
    assert re.search(r"^image: ghcr\.io/metril/coway-bridge$", CONFIG, re.M)
    assert re.search(r"^watchdog: http://\[HOST\]:\[PORT:8099\]/health$", CONFIG, re.M)
    assert not re.search(r"^init:", CONFIG, re.M)  # the image has no init of its own


def test_apparmor_profile_is_named_after_the_slug():
    slug = re.search(r"^slug: (\S+)$", CONFIG, re.M)[1]
    assert re.search(rf"^profile {slug} ", (APP / "apparmor.txt").read_text(), re.M)


@pytest.mark.parametrize("name,size", [("icon.png", (128, 128)), ("logo.png", (250, 100))])
def test_images(name, size):
    data = (APP / name).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 20_000
    assert struct.unpack(">II", data[16:24]) == size
    assert data[25] in (4, 6)  # has an alpha channel
