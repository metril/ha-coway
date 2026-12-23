import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from coway_bridge.config import Config
from coway_bridge.server import DeviceHub
from test_server import wait_for

from coway_bridge import __version__
from coway_bridge import mqtt_bridge as m

MAC = "0008DC000001"
DID = MAC.lower()
RECORDED = {"devices": {MAC: {"device_discovery": True}}}
DEVICE_CONFIG = f"homeassistant/device/airmega_400s_{DID}/config"
PROBE = f"homeassistant/device/airmega_400s_{DID}/probe"
ONLINE = (f"coway_bridge/{DID}/online", "online", True)
# unique ids published by 0.2.10: they must never change
UNIQUE_IDS = {
    k: f"airmega_400s_0008dc000001_{k}"
    for k in (
        "fan",
        "light",
        "sensitivity",
        "timer",
        "pm10",
        "aqi",
        "light_sensor",
        "pre_filter",
        "max2_filter",
    )
}
DEV = {
    "control": {1: 1, 2: 0, 3: 2, 7: 2, 8: 120, 0xA: 3, 0xE: 1, 0x18: 0},
    "sensor": {2: 5, 7: 894, 0x11: 30, 0x12: 100, 0x30: 7},
}


def test_derive_state():
    s = m.derive_state(DEV)
    assert s["power"] == "ON" and s["percentage"] == 2 and s["preset"] == "Manual"
    assert (s["light"], s["sensitivity"], s["timer"]) == ("ON", "Low", "2 hours")
    assert (s["pm10"], s["light_sensor"], s["pre_filter"], s["max2_filter"]) == (5, 894, 70, 0)
    assert not any(k.startswith(("reg_", "sreg_")) for k in s)
    off = m.derive_state({"control": {1: 0, 3: 3, 2: 1}, "sensor": {}})
    assert off["power"] == "OFF" and off["percentage"] == 0 and off["preset"] == "Smart"
    assert m.derive_state({"control": {}, "sensor": {}}) == {}


def test_commands():
    c = m.command_to_writes
    assert c("power", "ON", DEV) == {1: 1} and c("power", "OFF", DEV) == {1: 0}
    assert c("power", "x", DEV) is None
    assert c("percentage", "1", DEV) == {3: 1}
    assert c("percentage", "2", DEV) == {3: 2} and c("percentage", "3", DEV) == {3: 3}
    assert c("percentage", "0", DEV) == {1: 0} and c("percentage", "9", DEV) == {3: 3}
    assert c("percentage", "2", {"control": {1: 0}}) == {1: 1, 3: 2}
    assert c("percentage", "x", DEV) is None
    assert c("preset", "smart", DEV) == {2: 1} and c("preset", "bedtime", DEV) == {2: 2}
    assert c("preset", "manual", DEV) == {3: 2} and c("preset", "bogus", DEV) is None
    assert c("light", "ON", DEV) == {7: 2} and c("light", "OFF", DEV) == {7: 0}
    smart = {"control": {**DEV["control"], 2: 1}}
    bed = {"control": {**DEV["control"], 2: 2}}
    assert c("sensitivity", "insensitive", smart) == {0xA: 3}
    assert c("sensitivity", "x", smart) is None
    assert [c("timer", t, bed)[8] for t in ("off", "1h", "2h", "4h", "8h")] == [
        0,
        60,
        120,
        240,
        480,
    ]
    assert c("nope", "1", DEV) is None


def test_discovery():
    msgs = m.discovery_messages(MAC, "0.0.0.13")
    topics = {t for t, _ in msgs}
    for t in (
        "fan/airmega_400s_0008dc000001/fan",
        "light/airmega_400s_0008dc000001/light",
        "select/airmega_400s_0008dc000001/sensitivity",
        "select/airmega_400s_0008dc000001/timer",
        "sensor/airmega_400s_0008dc000001/pm10",
        "sensor/airmega_400s_0008dc000001/light_sensor",
        "sensor/airmega_400s_0008dc000001/pre_filter",
        "sensor/airmega_400s_0008dc000001/max2_filter",
    ):
        assert f"homeassistant/{t}/config" in topics
    ids = [p["unique_id"] for _, p in msgs]
    assert len(ids) == len(set(ids))
    fan = dict(msgs)["homeassistant/fan/airmega_400s_0008dc000001/fan/config"]
    assert fan["name"] is None
    assert all("object_id" not in p for _, p in msgs)
    assert (fan["speed_range_min"], fan["speed_range_max"]) == (1, 3)
    assert fan["preset_modes"] == ["Smart", "Bedtime", "Manual"]
    d = fan["device"]
    assert (d["manufacturer"], d["model"], d["sw_version"]) == ("Coway", "Airmega 400S", "0.0.0.13")
    assert d["name"] == "Airmega 400S" and d["identifiers"] == ["airmega_400s_0008dc000001"]
    assert fan["unique_id"] == "airmega_400s_0008dc000001_fan"
    assert all("default_entity_id" not in p and "object_id" not in p for _, p in msgs)
    assert "Coway" not in " ".join(p["name"] or "" for _, p in msgs)
    assert d["connections"] == [["mac", "00:08:dc:00:00:01"]]
    assert fan["availability_mode"] == "all" and len(fan["availability"]) == 2
    assert not any("reg_" in t for t in topics)
    assert not any("coway" in t.lower() for t in topics)
    json.dumps(msgs)
    assert "sw_version" not in m.discovery_messages(MAC)[0][1]["device"]


class _FakePaho:
    """Minimal paho stand-in: publish() returns an info with a mid; acks go to on_publish."""

    def __init__(self):
        self.mid = 0
        self.on_publish = lambda *a: None

    def publish(self, topic, *a, **kw):
        self.mid += 1
        return type("Info", (), {"mid": self.mid})()


class FakeClient:
    instances: list = []
    fail_first_publish = False
    sub_rc: list = [1]
    pub_rc = None
    puback_rc = None
    refuse = None  # (topic, payload) -> True: PUBACK "not authorized"
    crash = None  # (topic, payload) -> True: the first client's publish raises
    birth_rc: list = [1]
    old_rc: list = [1]  # subscriptions to the old discovery topics

    def __init__(self, *a, **kw):
        self.published = []
        self.subscribed = []
        self.kw = kw
        self.messages = self._msgs()
        self._client = _FakePaho()
        FakeClient.instances.append(self)

    async def _msgs(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        self.closed = True

    async def subscribe(self, topic, *a, **kw):
        self.subscribed.append(topic)
        if topic.endswith("/config"):
            return FakeClient.old_rc
        return FakeClient.birth_rc if topic == m.BIRTH_TOPIC else FakeClient.sub_rc

    async def publish(self, topic, payload, qos=0, retain=False):
        if FakeClient.fail_first_publish and self is FakeClient.instances[0] and "/state" in topic:
            raise RuntimeError("boom")
        if self is FakeClient.instances[0] and FakeClient.crash:
            if FakeClient.crash(topic, payload):
                raise RuntimeError("crash")
        self.published.append((topic, payload, retain))
        info = self._client.publish(topic, payload)
        rc = FakeClient.puback_rc
        if FakeClient.refuse and FakeClient.refuse(topic, payload):
            rc = 0x87
        if rc is not None:  # v5 PUBACK reason code via paho callback
            self._client.on_publish(None, None, info.mid, rc, None)
        return FakeClient.pub_rc


@pytest.fixture
def fake_mqtt(monkeypatch):
    import aiomqtt

    FakeClient.instances = []
    FakeClient.fail_first_publish = False
    FakeClient.sub_rc = [1]
    FakeClient.pub_rc = None
    FakeClient.puback_rc = None
    FakeClient.refuse = None
    FakeClient.crash = None
    FakeClient.birth_rc = [1]
    FakeClient.old_rc = [1]
    monkeypatch.setattr(aiomqtt, "Client", FakeClient)
    return FakeClient


def _bridge():
    hub = DeviceHub()
    hub._dev(MAC)["online"] = True
    hub._dev(MAC)["control"] = {1: 1}
    b = m.MqttBridge(hub, Config(mqtt_host="x"))
    b.retry_delay = 0.05
    return b


async def test_clean_shutdown_publishes_retained_offline(fake_mqtt):
    b = _bridge()
    task = asyncio.create_task(b.run())
    for _ in range(100):
        if fake_mqtt.instances and any(
            t.endswith("/online") for t, *_ in fake_mqtt.instances[0].published
        ):
            break
        await asyncio.sleep(0.02)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    c = fake_mqtt.instances[0]
    assert c.closed
    assert c.published[-2:] == [
        ("coway_bridge/status", "offline", True),
        (f"coway_bridge/{MAC.lower()}/online", "offline", True),
    ]


async def test_publisher_error_triggers_reconnect(fake_mqtt):
    fake_mqtt.fail_first_publish = True
    b = _bridge()
    task = asyncio.create_task(b.run())
    for _ in range(150):
        if len(fake_mqtt.instances) >= 2:
            break
        await asyncio.sleep(0.02)
    assert len(fake_mqtt.instances) >= 2
    b.request_stop()
    await asyncio.wait_for(task, 3)


async def test_subscribe_refused_logs_error_and_reconnects_with_backoff(fake_mqtt, caplog):
    fake_mqtt.sub_rc = [0x80]
    b = _bridge()
    b.cfg.mqtt_username = "coway"
    task = asyncio.create_task(b.run())
    for _ in range(150):
        if len(fake_mqtt.instances) >= 3:
            break
        await asyncio.sleep(0.02)
    assert len(fake_mqtt.instances) >= 3
    b.request_stop()
    await asyncio.wait_for(task, 3)
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errs and "coway_bridge/+/+/set" in errs[0].getMessage()
    assert "coway" in errs[0].getMessage()


async def test_backoff_capped_at_60s():
    assert m.MAX_RETRY_DELAY == 60.0
    assert min(5.0 * 2**10, m.MAX_RETRY_DELAY) == 60.0


async def test_publish_refused_logged_once_per_topic(fake_mqtt, caplog):
    fake_mqtt.pub_rc = 0x87  # v5 "Not authorized"
    b = _bridge()
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.3)
    b._put("coway_bridge/x/state", "1")
    b._put("coway_bridge/x/state", "2")
    await asyncio.sleep(0.2)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert sum("coway_bridge/x/state" in x for x in msgs) == 1
    assert any("coway_bridge/status" in x for x in msgs)


async def test_uses_mqtt_v5(fake_mqtt):
    import aiomqtt

    b = _bridge()
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.2)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    assert fake_mqtt.instances[0].kw["protocol"] == aiomqtt.ProtocolVersion.V5


async def test_puback_refused_via_paho_hook_logs_acl_error_once(fake_mqtt, caplog):
    fake_mqtt.puback_rc = 0x87  # Not authorized
    b = _bridge()
    b.cfg.mqtt_username = "coway"
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.3)
    b._put("coway_bridge/x/state", "1")
    b._put("coway_bridge/x/state", "2")
    await asyncio.sleep(0.2)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    mine = [x for x in msgs if "coway_bridge/x/state" in x]
    assert len(mine) == 1
    assert "check broker ACL for user 'coway'" in mine[0]


def test_aqi_and_names():
    assert m.derive_state({"control": {}, "sensor": {2: 12}}, aqi=11)["aqi"] == 11
    assert "aqi" not in m.derive_state({"control": {}, "sensor": {2: 12}})
    msgs = {t.split("/")[-2]: p for t, p in m.discovery_messages(MAC)}
    assert msgs["aqi"]["name"] == "AQI" and msgs["aqi"]["device_class"] == "aqi"
    assert "unit_of_measurement" not in msgs["aqi"]
    assert msgs["aqi"]["unique_id"] == f"airmega_400s_{MAC.lower()}_aqi"
    assert (
        msgs["light_sensor"]["name"] == "Light sensor"
        and msgs["light_sensor"]["unit_of_measurement"] == "lx"
    )
    assert (
        msgs["pre_filter"]["name"] == "Pre-filter" and msgs["max2_filter"]["name"] == "Max2 filter"
    )
    assert msgs["max2_filter"]["unique_id"] == f"airmega_400s_{MAC.lower()}_max2_filter"


def test_writes_for_shared():
    from coway_bridge import registers as R

    off = {1: 0, 3: 2}
    assert R.writes_for("mode", "smart", off) == {1: 1, 2: 1}
    assert R.writes_for("preset", "manual", off) == {1: 1, 3: 2}
    assert R.writes_for("mode", "manual", {1: 1}) == {3: 1}
    assert R.writes_for("mode", "x", off) is None
    bed, smart = {1: 1, 2: 2}, {1: 1, 2: 1}
    assert R.writes_for("timer", "8h", bed) == {8: 480} and R.writes_for("timer", "9h", bed) is None
    assert R.writes_for("sensitivity", "moderate", smart) == {0xA: 2}
    assert R.writes_for("sensitivity", "sensitive", bed) == {0xA: 1}
    assert R.writes_for("sensitivity", "insensitive", {1: 0, 2: 0}) == {0xA: 3}
    for ent, val, ctl, msg in [
        ("timer", "8h", smart, "Timer only works in Bedtime mode"),
        ("timer", "8h", {1: 0, 2: 2}, "Timer only works in Bedtime mode"),
    ]:
        with pytest.raises(R.CommandRejected, match=msg):
            R.writes_for(ent, val, ctl)
    assert R.writes_for("bogus", "x", off) is None


async def test_discovery_summary_logged_once_per_connect(fake_mqtt, caplog):
    caplog.set_level(logging.INFO)
    b = _bridge()
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.3)
    b._on_state(MAC, b.hub.device_state(MAC))  # repeated state must not re-log
    b._on_state(MAC, b.hub.device_state(MAC))
    await asyncio.sleep(0.1)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    lines = [r.getMessage() for r in caplog.records if "published discovery" in r.getMessage()]
    assert len(lines) == 1
    assert MAC in lines[0] and "configs (fan, light, sensitivity, timer, pm10, aqi" in lines[0]
    assert "homeassistant/" in lines[0]


@pytest.mark.parametrize(
    "rc,text",
    [
        (135, "not authorized. Set mqtt_username and mqtt_password (or check the broker's ACL)."),
        (134, "bad username or password."),
        (5, "not authorized."),
        (4, "bad username or password."),
    ],
)
async def test_connack_refused_actionable_error(monkeypatch, caplog, rc, text):
    import aiomqtt

    n = []

    class Refusing:
        def __init__(self, *a, **kw):
            n.append(1)

        async def __aenter__(self):
            raise aiomqtt.MqttCodeError(rc)

        async def __aexit__(self, *a):
            pass

    monkeypatch.setattr(aiomqtt, "Client", Refusing)
    b = _bridge()
    task = asyncio.create_task(b.run())
    for _ in range(150):
        if len(n) >= 3:
            break
        await asyncio.sleep(0.02)
    assert len(n) >= 3  # backoff retries continue
    assert f"MQTT broker refused the connection: {text}" in b.status()["error"]
    b.request_stop()
    await asyncio.wait_for(task, 3)
    errs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errs and f"MQTT broker refused the connection: {text}" in errs[0]


def test_fan_icon():
    msgs = {t.split("/")[-2]: p for t, p in m.discovery_messages(MAC)}
    assert msgs["fan"]["icon"] == "mdi:air-purifier"


async def test_periodic_republish_of_availability(fake_mqtt):
    b = _bridge()
    b.keepalive_interval = 0.05
    b.hub._dev("AABBCCDDEEFF")["online"] = False
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.4)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    pub = fake_mqtt.instances[0].published
    assert sum(p == ("coway_bridge/status", "online", True) for p in pub) >= 3
    mine = (f"coway_bridge/{MAC.lower()}/online", "online", True)
    assert sum(p == mine for p in pub) >= 3
    assert not any(
        t.startswith("coway_bridge/aabbccddeeff/online") and p == "online" for t, p, _ in pub
    )


async def test_shutdown_only_offlines_connected_devices(fake_mqtt):
    b = _bridge()
    b.hub._dev("AABBCCDDEEFF")["online"] = False
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.2)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    pub = fake_mqtt.instances[0].published
    assert (f"coway_bridge/{MAC.lower()}/online", "offline", True) in pub[-2:]
    assert not any(
        t == "coway_bridge/aabbccddeeff/online" and p == "offline" for t, p, _ in pub[-2:]
    )


def test_mode_dependent_availability():
    msgs = dict(m.discovery_messages(MAC))
    base = [{"topic": "coway_bridge/status"}, {"topic": f"coway_bridge/{MAC.lower()}/online"}]
    sens = msgs[f"homeassistant/select/airmega_400s_{MAC.lower()}/sensitivity/config"]
    assert sens["name"] == "Smart sensitivity" and sens["availability"] == base
    assert sens["options"] == ["Low", "Medium", "High"]
    p = msgs[f"homeassistant/select/airmega_400s_{MAC.lower()}/timer/config"]
    assert p["name"] == "Bedtime timer" and p["availability_mode"] == "all"
    assert p["unique_id"] == f"airmega_400s_{MAC.lower()}_timer"
    a = p["availability"]
    assert a[:2] == base
    assert a[2]["topic"] == f"coway_bridge/{MAC.lower()}/state"
    assert "value_json.preset == 'Bedtime'" in a[2]["value_template"]
    assert "value_json.power == 'ON'" in a[2]["value_template"]
    assert (a[2]["payload_available"], a[2]["payload_not_available"]) == ("online", "offline")
    fan = msgs[f"homeassistant/fan/airmega_400s_{MAC.lower()}/fan/config"]
    assert len(fan["availability"]) == 2


def test_light_is_light_platform():
    msgs = dict(m.discovery_messages(MAC))
    light = msgs["homeassistant/light/airmega_400s_0008dc000001/light/config"]
    assert light["state_value_template"] == "{{ value_json.light }}"
    assert "value_template" not in light


def test_ha_labels_round_trip():
    c = m.command_to_writes
    bed = {"control": {1: 1, 2: 2}, "sensor": {}}
    assert c("preset", "Bedtime", DEV) == {2: 2} and c("preset", "Smart", DEV) == {2: 1}
    assert c("timer", "8 hours", bed) == {8: 480} and c("timer", "Off", bed) == {8: 0}
    assert c("timer", "1 hour", bed) == {8: 60} and c("timer", "4h", bed) == {8: 240}
    assert c("sensitivity", "High", DEV) == {0xA: 1} and c("sensitivity", "Low", DEV) == {0xA: 3}
    assert c("sensitivity", "moderate", DEV) == {0xA: 2} and c("timer", "3 hours", bed) is None
    t = dict(m.discovery_messages(MAC))[
        f"homeassistant/select/airmega_400s_{MAC.lower()}/timer/config"
    ]
    assert t["options"] == ["Off", "1 hour", "2 hours", "4 hours", "8 hours"]


async def _session(b, fake, messages=()):
    """Run one bridge session, feeding it messages, then stop; returns the fake client."""

    async def msgs(self):
        for msg in messages:
            yield msg
        await asyncio.Event().wait()

    fake._msgs = msgs
    task = asyncio.create_task(b.run())
    await asyncio.sleep(0.1)
    b.request_stop()
    await asyncio.wait_for(task, 3)
    return fake.instances[-1]


@pytest.fixture
def feed_mqtt(fake_mqtt, monkeypatch):
    monkeypatch.setattr(fake_mqtt, "_msgs", fake_mqtt._msgs)  # restored after the test
    return fake_mqtt


def _msg(topic, payload, retain=False):
    attrs = {"topic": topic, "payload": payload.encode(), "retain": retain}
    return type("Msg", (), attrs)()


def _writes(b):
    """Record hub writes instead of sending them."""
    writes: list = []

    async def write(mac, w):
        writes.append(w)

    b.hub.write = write
    return writes


async def test_absent_known_device_offlined_before_status_online(fake_mqtt, tmp_path):
    cfg = Config(mqtt_host="x", data_dir=str(tmp_path))
    hub = DeviceHub()
    hub._dev(MAC)["online"] = True
    await _session(m.MqttBridge(hub, cfg), fake_mqtt)
    assert json.loads((tmp_path / "devices.json").read_text()) == RECORDED
    # restart with no purifier connected
    pub = (await _session(m.MqttBridge(DeviceHub(), cfg), fake_mqtt)).published
    assert pub[:2] == [
        (f"coway_bridge/{MAC.lower()}/online", "offline", True),
        ("coway_bridge/status", "online", True),
    ]


async def test_known_online_device_not_offlined(fake_mqtt, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps({"devices": {MAC: {}}}))
    b = _bridge()
    b = m.MqttBridge(b.hub, Config(mqtt_host="x", data_dir=str(tmp_path)))
    pub = (await _session(b, fake_mqtt)).published
    online = (f"coway_bridge/{MAC.lower()}/online", "offline", True)
    assert online not in pub[: pub.index(("coway_bridge/status", "online", True))]


def test_devices_file_written_only_for_new_mac(tmp_path):
    path = tmp_path / "devices.json"
    path.write_text(json.dumps({"devices": {MAC: {"x": 1}, "a/+": {}, "123": {}}}))
    b = m.MqttBridge(DeviceHub(), Config(data_dir=str(tmp_path)))
    before = path.read_text()
    b._on_online(MAC, True, None)
    assert path.read_text() == before
    b._on_online("AABBCCDDEEFF", True, None)
    assert json.loads(path.read_text()) == {"devices": {MAC: {"x": 1}, "AABBCCDDEEFF": {}}}
    assert [p.name for p in tmp_path.iterdir()] == ["devices.json"]


@pytest.mark.parametrize("content", ["{nope", "[]", '{"devices": 3}', None])
def test_bad_devices_file_warns_once(tmp_path, caplog, content):
    if content is None:
        data_dir = tmp_path / "missing"  # unwritable: directory does not exist
    else:
        data_dir = tmp_path
        (tmp_path / "devices.json").write_text(content)
        (tmp_path / "devices.json.tmp").mkdir()  # makes the rewrite fail too
    b = m.MqttBridge(DeviceHub(), Config(data_dir=str(data_dir)))
    b._on_online(MAC, True, None)
    b._on_online("AABBCCDDEEFF", True, None)
    warnings = [r for r in caplog.records if "devices.json" in r.getMessage()]
    assert len(warnings) == 1


@pytest.mark.parametrize("payload", ["inf", "-inf", "nan", "1e400"])
def test_non_finite_speed_ignored(payload):
    assert m.command_to_writes("percentage", payload, DEV) is None


async def test_retained_command_ignored(feed_mqtt):
    b = _bridge()
    writes = _writes(b)
    topic = f"coway_bridge/{MAC.lower()}/power/set"
    await _session(b, feed_mqtt, [_msg(topic, "OFF", retain=True), _msg(topic, "ON")])
    assert writes == [{1: 1}]


async def test_bad_message_does_not_end_session(feed_mqtt, caplog):
    b = _bridge()
    writes: list = []

    async def write(mac, w):
        if not writes:
            writes.append(None)
            raise RuntimeError("boom")
        writes.append(w)

    b.hub.write = write
    topic = f"coway_bridge/{MAC.lower()}/power/set"
    await _session(b, feed_mqtt, [_msg(topic, "ON"), _msg(topic, "OFF")])
    assert writes == [None, {1: 0}]
    assert len(feed_mqtt.instances) == 1
    assert "boom" in caplog.text


@pytest.mark.parametrize(
    "configured,base",
    [("home/coway", "home/coway"), (" /home/coway/ ", "home/coway"), (" / ", "coway_bridge")],
)
async def test_base_topic_with_slashes(configured, base):
    hub = DeviceHub()
    hub._dev(MAC)["control"] = {1: 0}
    b = m.MqttBridge(hub, Config(mqtt_base_topic=configured))
    writes = _writes(b)
    assert b.base == base
    for topic in (
        f"x{base}/{MAC.lower()}/power/set",
        f"{base}/x/{MAC.lower()}/power/set",
        f"{base}/{MAC.lower()}/power/set/x",
        f"{base}/{MAC.lower()}/power/set",
    ):
        await b.handle_command(topic, "ON")
    assert writes == [{1: 1}]


def test_device_discovery_message():
    topic, msg = m.device_discovery_message(MAC, "0.0.0.13", serial="TESTSERIAL")
    assert topic == DEVICE_CONFIG
    assert msg["origin"] == {
        "name": "Coway Bridge",
        "sw_version": __version__,
        "support_url": "https://github.com/metril/ha-coway",
    }
    assert msg["device"]["identifiers"] == [f"airmega_400s_{DID}"]
    assert msg["device"]["connections"] == [["mac", "00:08:dc:00:00:01"]]
    comps = msg["components"]
    assert {k: c["unique_id"] for k, c in comps.items()} == UNIQUE_IDS
    shared = {k: msg[k] for k in ("availability", "availability_mode", "state_topic")}
    # only the timer overrides a shared option (HA: component options win over root ones)
    assert {k for k, c in comps.items() if set(c) & set(shared)} == {"timer"}
    assert len(comps["timer"]["availability"]) == 3
    # what HA merges equals the old per-entity config
    old = m.discovery_messages(MAC, "0.0.0.13", serial="TESTSERIAL")
    assert len(old) == len(comps)
    for t, payload in old:
        platform, key = t.split("/")[1], t.split("/")[-2]
        merged = {**shared, "device": msg["device"], **comps[key]}
        assert merged.pop("platform") == platform and merged == payload


def test_entity_categories_and_device_info():
    for serial in ("TESTSERIAL", None):
        comps = m.device_discovery_message(MAC, serial=serial)[1]
        old = m.discovery_messages(MAC, serial=serial)
        for d in (comps["device"], old[0][1]["device"]):
            assert (d["model"], d["model_id"]) == ("Airmega 400S", "AP-2015E")
            assert d.get("serial_number") == serial and ("serial_number" in d) == bool(serial)
        for payloads in (comps["components"], {t.split("/")[-2]: p for t, p in old}):
            cats = {k: p.get("entity_category") for k, p in payloads.items()}
            assert {k: v for k, v in cats.items() if v} == {
                "sensitivity": "config",
                "pre_filter": "diagnostic",
                "max2_filter": "diagnostic",
            }


def _old_topics():
    return [t for t, _ in m.discovery_messages(MAC)]


def _expected_migration():
    """(topic, kind, retained) of every publish of a complete migration, in order."""
    return [
        (PROBE, "empty", False),
        *[(t, "migrate", True) for t in _old_topics()],
        (DEVICE_CONFIG, "config", True),
        *[(t, "empty", True) for t in _old_topics()],
    ]


def _discovery(client):
    """The client's publishes under the discovery prefix, payloads classified."""

    def kind(p):
        if not p:
            return "empty"
        return "migrate" if json.loads(p) == {"migrate_discovery": True} else "config"

    return [(t, kind(p), r) for t, p, r in client.published if t.startswith("homeassistant/")]


def _tmp_bridge(tmp_path):
    hub = _bridge().hub
    b = m.MqttBridge(hub, Config(mqtt_host="x", data_dir=str(tmp_path)))
    b.retry_delay = 0.01
    return b


def _devices(tmp_path):
    return json.loads((tmp_path / "devices.json").read_text())


async def test_migration_sequence_then_device_config_only(fake_mqtt, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    pub = await _session(_tmp_bridge(tmp_path), fake_mqtt)
    assert _discovery(pub) == _expected_migration()
    assert pub.published.index(ONLINE) > max(
        i for i, (t, *_) in enumerate(pub.published) if t.startswith("homeassistant/")
    )
    assert _devices(tmp_path) == RECORDED
    assert "device format" in caplog.text and "old format" not in caplog.text
    # migrated: only the device config, and devices.json is left alone
    raw = json.dumps(RECORDED, indent=3)
    (tmp_path / "devices.json").write_text(raw)
    pub = await _session(_tmp_bridge(tmp_path), fake_mqtt)
    assert _discovery(pub) == [(DEVICE_CONFIG, "config", True)]
    assert (tmp_path / "devices.json").read_text() == raw


async def test_lost_devices_file_reruns_without_deleting_device(fake_mqtt, tmp_path):
    await _session(_tmp_bridge(tmp_path), fake_mqtt)
    (tmp_path / "devices.json").unlink()
    pub = await _session(_tmp_bridge(tmp_path), fake_mqtt)
    assert _discovery(pub) == _expected_migration()
    assert (DEVICE_CONFIG, "", True) not in pub.published
    assert _devices(tmp_path) == RECORDED


@pytest.mark.parametrize("step", range(20))
async def test_crash_mid_migration_finishes_on_reconnect(fake_mqtt, tmp_path, step):
    n = []

    def crash(topic, payload):
        if topic.startswith("homeassistant/"):
            n.append(1)
        return len(n) == step + 1

    fake_mqtt.crash = crash
    b = _tmp_bridge(tmp_path)
    task = asyncio.create_task(b.run())
    await wait_for(
        lambda: len(fake_mqtt.instances) > 1 and ONLINE in fake_mqtt.instances[1].published
    )
    b.request_stop()
    await asyncio.wait_for(task, 3)
    first, second = fake_mqtt.instances[:2]
    assert _discovery(first) == _expected_migration()[:step] and ONLINE not in first.published
    assert _discovery(second) == _expected_migration()
    assert _devices(tmp_path) == RECORDED


async def test_refused_probe_uses_old_format_and_retries(fake_mqtt, tmp_path, caplog):
    fake_mqtt.refuse = lambda t, p: t.startswith("homeassistant/device/")
    b = _tmp_bridge(tmp_path)
    b.hub._dev("0008DC000002")["online"] = True
    for _ in range(2):  # every connect probes again
        caplog.clear()
        pub = await _session(b, fake_mqtt)
        mine = [x for x in _discovery(pub) if DID in x[0]]
        assert mine == [(PROBE, "empty", False), *[(t, "config", True) for t in _old_topics()]]
        sent = [(t, json.loads(p)) for t, p, _ in pub.published if t in _old_topics()]
        assert sent == m.discovery_messages(MAC)
        warns = [
            r.getMessage() for r in caplog.records if "homeassistant/device/#" in r.getMessage()
        ]
        assert len(warns) == 1
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        assert _devices(tmp_path)["devices"][MAC] == {}
        b._stop.clear()


async def test_refused_device_config_republishes_old(fake_mqtt, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    fake_mqtt.refuse = lambda t, p: t == DEVICE_CONFIG
    pub = await _session(_tmp_bridge(tmp_path), fake_mqtt)
    expected = _expected_migration()[:11]
    assert _discovery(pub) == expected + [(t, "config", True) for t in _old_topics()]
    assert _devices(tmp_path) == {"devices": {MAC: {}}}
    assert "homeassistant/device/#" in caplog.text and "old format" in caplog.text


@pytest.mark.parametrize("kind", ["migrate", "empty"])
async def test_refused_old_topic_step_is_not_recorded(fake_mqtt, tmp_path, kind):
    bad = _old_topics()[3]
    fake_mqtt.refuse = lambda t, p: t == bad and bool(p) == (kind == "migrate")
    await _session(_tmp_bridge(tmp_path), fake_mqtt)
    assert _devices(tmp_path) == {"devices": {MAC: {}}}


async def test_serial_and_firmware_changes_republish(fake_mqtt, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps(RECORDED))
    b = _tmp_bridge(tmp_path)
    b.hub._sessions[MAC] = SimpleNamespace(serial="TESTSERIAL")
    task = asyncio.create_task(b.run())
    await wait_for(lambda: fake_mqtt.instances and ONLINE in fake_mqtt.instances[0].published)
    pub = fake_mqtt.instances[0]

    async def configs():
        await asyncio.sleep(0.02)
        return [json.loads(p) for t, p, _ in pub.published if t == DEVICE_CONFIG]

    assert [c["device"]["serial_number"] for c in await configs()] == ["TESTSERIAL"]
    b._on_online(MAC, True, None)
    del b.hub._sessions[MAC]
    b._on_online(MAC, False, None)
    assert len(await configs()) == 1
    b.hub._sessions[MAC] = SimpleNamespace(serial="TESTSERIAL2")
    b._on_online(MAC, True, None)
    assert (await configs())[-1]["device"]["serial_number"] == "TESTSERIAL2"
    b._on_online(MAC, True, "0.0.0.14")
    assert (await configs())[-1]["device"]["sw_version"] == "0.0.0.14"
    assert len(await configs()) == 3
    b.request_stop()
    await asyncio.wait_for(task, 3)


async def test_refused_birth_subscription_keeps_session(feed_mqtt, caplog):
    feed_mqtt.birth_rc = [0x87]
    b = _bridge()
    writes = _writes(b)
    pub = await _session(b, feed_mqtt, [_msg(f"coway_bridge/{DID}/power/set", "ON")])
    assert len(feed_mqtt.instances) == 1 and writes == [{1: 1}] and ONLINE in pub.published
    assert pub.subscribed == ["coway_bridge/+/+/set", "homeassistant/status"]
    assert any(
        r.levelname == "WARNING" and "homeassistant/status" in r.getMessage()
        for r in caplog.records
    )
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


@pytest.fixture
def inbox(feed_mqtt):
    """Messages to deliver to the running session, at any time."""
    q: asyncio.Queue = asyncio.Queue()

    async def msgs(self):
        while True:
            yield await q.get()

    feed_mqtt._msgs = msgs
    return q


async def _started(b, fake):
    task = asyncio.create_task(b.run())
    await wait_for(lambda: fake.instances and ONLINE in fake.instances[0].published)
    return task, fake.instances[0].published


async def test_birth_republishes_once(fake_mqtt, inbox, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps(RECORDED))
    b = _tmp_bridge(tmp_path)
    b.birth_delay = 0.02
    task, pub = await _started(b, fake_mqtt)
    n = len(pub)
    inbox.put_nowait(_msg("homeassistant/status", "online", retain=True))
    inbox.put_nowait(_msg("homeassistant/status", "offline"))
    await asyncio.sleep(0.1)
    assert len(pub) == n
    for _ in range(3):
        inbox.put_nowait(_msg("homeassistant/status", "online"))
    await wait_for(lambda: len(pub) >= n + 4)
    await asyncio.sleep(0.1)
    assert [t for t, *_ in pub[n:]] == [
        "coway_bridge/status",
        DEVICE_CONFIG,
        f"coway_bridge/{DID}/state",
        f"coway_bridge/{DID}/online",
    ]
    b.request_stop()
    await asyncio.wait_for(task, 3)


async def test_commands_handled_during_birth_delay(fake_mqtt, inbox, monkeypatch):
    monkeypatch.setattr(m.random, "uniform", lambda lo, hi: hi)
    b = _bridge()
    b.birth_delay = 60
    writes = _writes(b)
    task, pub = await _started(b, fake_mqtt)
    n = len(pub)
    inbox.put_nowait(_msg("homeassistant/status", "online"))
    inbox.put_nowait(_msg(f"coway_bridge/{DID}/power/set", "ON"))
    await wait_for(lambda: writes == [{1: 1}])
    assert len(pub) == n
    b.request_stop()
    await asyncio.wait_for(task, 1)  # the pending republish is cancelled with the session


OLD_FILTER = f"homeassistant/+/airmega_400s_{DID}/+/config"


def _retained_old(payload='{"name": "x"}'):
    return [_msg(t, payload, retain=True) for t in _old_topics()]


async def test_reupgrade_after_downgrade_migrates_again(fake_mqtt, inbox, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps(RECORDED))
    b = _tmp_bridge(tmp_path)
    writes = _writes(b)
    task, _ = await _started(b, fake_mqtt)
    client = fake_mqtt.instances[0]
    assert OLD_FILTER in client.subscribed
    assert _discovery(client) == [(DEVICE_CONFIG, "config", True)]
    for msg in _retained_old():
        inbox.put_nowait(msg)
    expected = [(DEVICE_CONFIG, "config", True), *_expected_migration()]
    await wait_for(lambda: len(_discovery(client)) >= len(expected))
    for msg in _retained_old():  # late redelivery: no second migration
        inbox.put_nowait(msg)
    await asyncio.sleep(0.05)
    assert _discovery(client) == expected
    assert _devices(tmp_path) == RECORDED and not writes
    b.request_stop()
    await asyncio.wait_for(task, 3)


async def test_late_retained_after_first_migration_ignored(fake_mqtt, inbox, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps({"devices": {MAC: {}}}))
    b = _tmp_bridge(tmp_path)
    task, _ = await _started(b, fake_mqtt)
    for msg in _retained_old():
        inbox.put_nowait(msg)
    await asyncio.sleep(0.05)
    assert _discovery(fake_mqtt.instances[0]) == _expected_migration()
    assert _devices(tmp_path) == RECORDED
    b.request_stop()
    await asyncio.wait_for(task, 3)


async def test_old_topic_of_absent_purifier_only_clears_flag(feed_mqtt, tmp_path):
    (tmp_path / "devices.json").write_text(json.dumps(RECORDED))
    b = m.MqttBridge(DeviceHub(), Config(mqtt_host="x", data_dir=str(tmp_path)))
    marker = _msg(_old_topics()[0], '{"migrate_discovery": true}', retain=True)
    pub = await _session(b, feed_mqtt, [marker])
    assert _discovery(pub) == []
    assert _devices(tmp_path) == {"devices": {MAC: {}}}


async def test_unrelated_discovery_messages_ignored(feed_mqtt, tmp_path, monkeypatch):
    (tmp_path / "devices.json").write_text(json.dumps(RECORDED))
    b = _tmp_bridge(tmp_path)
    handled: list = []

    async def handle(*a):
        handled.append(a)

    monkeypatch.setattr(b, "handle_command", handle)
    old = _old_topics()[0]
    msgs = [
        _msg(old, "", retain=True),
        _msg(old, "{}"),  # not retained: our own publish echoed
        _msg(old.replace(DID, "0008dc000002"), "{}", retain=True),
        _msg(f"homeassistant/fan/airmega_400s_{DID}/other/config", "{}", retain=True),
        _msg(DEVICE_CONFIG, "{}", retain=True),
    ]
    pub = await _session(b, feed_mqtt, msgs)
    assert _discovery(pub) == [(DEVICE_CONFIG, "config", True)]
    assert _devices(tmp_path) == RECORDED and not handled


async def test_refused_old_topic_subscription_keeps_session(fake_mqtt, tmp_path, caplog):
    fake_mqtt.old_rc = [0x87]
    other = "0008DC000002"
    devices = {MAC: {"device_discovery": True}, other: {"device_discovery": True}}
    (tmp_path / "devices.json").write_text(json.dumps({"devices": devices}))
    pub = await _session(_tmp_bridge(tmp_path), fake_mqtt)
    assert len(fake_mqtt.instances) == 1 and ONLINE in pub.published
    assert _discovery(pub) == [(DEVICE_CONFIG, "config", True)]
    warns = [r for r in caplog.records if "/+/config" in r.getMessage()]
    assert [r.levelname for r in warns] == ["WARNING"]
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
