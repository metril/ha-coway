import json
import re
from pathlib import Path

import pytest
from coway_bridge.config import Config, load_config, normalize_mac

CONFIG_YAML = Path(__file__).resolve().parent.parent / "coway_bridge" / "config.yaml"
VALID = [
    "0008DC000001",
    "00:08:dc:00:00:01",
    "00-08-DC-00-00-01",
    "0008.dc00.0001",
    " 0008DC000001 ",
]
INVALID = ["00 08 DC 00 00 01", "0008DC00000", "0008DC0000011", "0008DC00000G", "", "   "]


def schema_pattern() -> str:
    m = re.search(r"^  allowed_macs:\n    - match\((.*)\)$", CONFIG_YAML.read_text(), re.M)
    assert m, "allowed_macs schema is not a match()"
    return m.group(1)


@pytest.mark.parametrize("raw", VALID)
def test_valid_mac_formats(raw):
    assert normalize_mac(raw) == "0008DC000001"
    assert Config(allowed_macs=[raw]).allowed_macs == ["0008DC000001"]
    assert re.match(schema_pattern(), raw)  # Supervisor uses re.match


@pytest.mark.parametrize("raw", INVALID)
def test_invalid_mac_kept_as_typed_and_rejected_by_schema(raw):
    assert Config(allowed_macs=[raw]).allowed_macs == [raw]  # kept: never means allow-all
    assert not re.match(schema_pattern(), raw)


def test_precedence(tmp_path):
    p = tmp_path / "options.json"
    p.write_text(
        json.dumps({"mqtt_host": "file", "mqtt_port": 1884, "allowed_macs": ["00:08:dc:00:00:01"]})
    )
    c = load_config(
        p,
        env={"COWAY_MQTT_HOST": "env", "COWAY_MQTT_TLS": "true"},
        overrides={"mqtt_port": 9, "log_level": None},
    )
    assert (c.mqtt_host, c.mqtt_port, c.mqtt_tls) == ("env", 9, True)
    assert c.allowed_macs == ["0008DC000001"]
    assert c.cloud_host == "iocgwo.coway.co.kr:9090"


def test_defaults_without_file(tmp_path):
    c = load_config(
        tmp_path / "none.json", env={"COWAY_ALLOWED_MACS": "aa:bb:cc:dd:ee:ff, 0008dc000001"}
    )
    assert c.allowed_macs == ["AABBCCDDEEFF", "0008DC000001"] and not c.cloud_relay
