"""Home Assistant MQTT discovery + state/command bridge.

Mapping is done by pure functions (derive_state, command_to_writes, device_discovery_message and
the old-format fallback discovery_messages) so they can be tested without a broker. MqttBridge
wires them to a DeviceHub and an aiomqtt client.

Topics: <base>/status (bridge LWT), <base>/<mac>/online, <base>/<mac>/state (JSON),
        <base>/<mac>/<entity>/set (commands).
Discovery: <prefix>/device/airmega_400s_<mac>/config (device format; .../probe tests the ACL first);
        old <prefix>/<platform>/airmega_400s_<mac>/<entity>/config (migrated once, or the fallback);
        homeassistant/status (Home Assistant birth: republish).
        Retained old topics of a migrated purifier (a 0.2.x was run since) trigger the migration again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import ssl
from pathlib import Path

from . import __version__
from . import registers as R
from .aqi import AqiTracker
from .server import DeviceHub

log = logging.getLogger(__name__)
BASE = "coway_bridge"  # default topic prefix
NODE = "airmega_400s"
PREFIX = "homeassistant"
BIRTH_TOPIC = "homeassistant/status"
ORIGIN = {
    "name": "Coway Bridge",
    "sw_version": __version__,
    "support_url": "https://github.com/metril/ha-coway",
}
MIGRATE = json.dumps({"migrate_discovery": True})
MAC_RE = re.compile(r"[0-9A-F]{12}")
SPEED_MIN, SPEED_MAX = 1, 3  # HA maps this range to percent (speed_range_min/max)
# HA-facing labels for the internal (lowercase) values used by registers.writes_for / the web UI
PRESET_LABELS = {"smart": "Smart", "bedtime": "Bedtime", "manual": "Manual"}
TIMER_LABELS = {"off": "Off", "1h": "1 hour", "2h": "2 hours", "4h": "4 hours", "8h": "8 hours"}
SENS_LABELS = {"insensitive": "Low", "moderate": "Medium", "sensitive": "High"}
LABELS = {"preset": PRESET_LABELS, "timer": TIMER_LABELS, "sensitivity": SENS_LABELS}
PRESET_OPTIONS = [PRESET_LABELS[p] for p in R.PRESETS]
TIMER_OPTIONS = [TIMER_LABELS[v] for v in R.TIMER.values()]
SENS_OPTIONS = [SENS_LABELS[v] for v in R.SENSITIVITY.values()]


def from_label(entity: str, value: str) -> str:
    """HA label (or internal value, any case) -> internal value; unknown passes through."""
    v = value.strip().lower()
    for internal, label in LABELS[entity].items():
        if v in (internal, label.lower()):
            return internal
    return value


def dev_id(mac: str) -> str:
    return mac.lower()


def derive_state(dev: dict, aqi: int | None = None) -> dict:
    """device_state() dict -> flat JSON-able state published to <base>/<mac>/state."""
    c, s = dev.get("control", {}), dev.get("sensor", {})
    out: dict = {}
    power = c.get(R.R_POWER)
    if power is not None:
        out["power"] = "ON" if power else "OFF"
        speed = c.get(R.R_SPEED)
        out["percentage"] = speed if power and SPEED_MIN <= (speed or 0) <= SPEED_MAX else 0
    if R.R_MODE in c:
        out["preset"] = PRESET_LABELS[R.MODE_NAMES.get(c[R.R_MODE], "manual")]
    if R.R_LIGHT in c:
        out["light"] = "ON" if c[R.R_LIGHT] == R.LIGHT_ON else "OFF"
    if c.get(R.R_SENS) in R.SENSITIVITY:
        out["sensitivity"] = SENS_LABELS[R.SENSITIVITY[c[R.R_SENS]]]
    if c.get(R.R_TIMER) in R.TIMER:
        out["timer"] = TIMER_LABELS[R.TIMER[c[R.R_TIMER]]]
    if R.S_PM10 in s:
        out["pm10"] = s[R.S_PM10]
    if aqi is not None:
        out["aqi"] = aqi
    if R.S_LUX in s:
        out["light_sensor"] = s[R.S_LUX]
    if R.S_PREFILTER in s:
        out["pre_filter"] = max(0, 100 - s[R.S_PREFILTER])
    if R.S_HEPA in s:
        out["max2_filter"] = max(0, 100 - s[R.S_HEPA])
    return out


def command_to_writes(entity: str, payload: str, dev: dict) -> dict[int, int] | None:
    """Map an MQTT command to {reg: val} writes; None if invalid/unsupported."""
    c = dev.get("control", {})
    p = payload.strip()
    if entity == "power":
        if p.upper() not in ("ON", "OFF"):
            return None
        return {R.R_POWER: int(p.upper() == "ON")}
    if entity == "percentage":
        try:
            speed = int(float(p))  # raw fan speed 1-3; HA converts from percent
        except (ValueError, OverflowError):  # OverflowError: inf, 1e400
            return None
        if speed <= 0:
            return {R.R_POWER: 0}
        w = {R.R_SPEED: min(speed, SPEED_MAX)}
        if not c.get(R.R_POWER):
            w = {R.R_POWER: 1, **w}
        return w
    if entity in ("preset", "timer", "sensitivity"):
        return R.writes_for(entity, from_label(entity, p), c)
    if entity == "light":
        if p.upper() not in ("ON", "OFF"):
            return None
        return {R.R_LIGHT: R.LIGHT_ON if p.upper() == "ON" else R.LIGHT_OFF}
    return None


def _device(mac: str, firmware: str | None, serial: str | None) -> dict:
    device = {
        "identifiers": [f"{NODE}_{dev_id(mac)}"],
        "connections": [["mac", ":".join(mac[i : i + 2] for i in range(0, 12, 2)).lower()]],
        "manufacturer": "Coway",
        "model": "Airmega 400S",
        "model_id": "AP-2015E",
        "name": "Airmega 400S",
    }
    if firmware:
        device["sw_version"] = firmware
    if serial:
        device["serial_number"] = serial
    return device


def _shared(mac: str, base: str) -> dict:
    """Options common to all entities (root level of the device discovery message)."""
    t = f"{base}/{dev_id(mac)}"
    return {
        "availability": [{"topic": f"{base}/status"}, {"topic": f"{t}/online"}],
        "availability_mode": "all",
        "state_topic": f"{t}/state",
    }


def _entities(mac: str, base: str) -> list[tuple[str, str, dict]]:
    """[(platform, key, entity-specific options incl. unique_id)] for one device."""
    did = dev_id(mac)
    t = f"{base}/{did}"
    entities: list[tuple[str, str, dict]] = []

    def add(platform: str, key: str, payload: dict) -> None:
        entities.append((platform, key, {"unique_id": f"{NODE}_{did}_{key}", **payload}))

    add(
        "fan",
        "fan",
        {
            "icon": "mdi:air-purifier",
            "name": None,  # main entity takes the device name -> fan.airmega_400s
            "state_value_template": "{{ value_json.power }}",
            "command_topic": f"{t}/power/set",
            "percentage_state_topic": f"{t}/state",
            "percentage_value_template": "{{ value_json.percentage }}",
            "percentage_command_topic": f"{t}/percentage/set",
            "speed_range_min": SPEED_MIN,
            "speed_range_max": SPEED_MAX,
            "preset_mode_state_topic": f"{t}/state",
            "preset_mode_value_template": "{{ value_json.preset }}",
            "preset_mode_command_topic": f"{t}/preset/set",
            "preset_modes": PRESET_OPTIONS,
        },
    )
    add(
        "light",
        "light",
        {
            "name": "Light",
            "state_value_template": "{{ value_json.light }}",
            "command_topic": f"{t}/light/set",
            "icon": "mdi:lightbulb",
        },
    )

    def bedtime_only() -> dict:
        return {
            "availability": [
                *_shared(mac, base)["availability"],
                {
                    "topic": f"{t}/state",
                    "value_template": (
                        "{{ 'online' if value_json.power == 'ON' "
                        "and value_json.preset == 'Bedtime' else 'offline' }}"
                    ),
                    "payload_available": "online",
                    "payload_not_available": "offline",
                },
            ],
            "availability_mode": "all",
        }

    add(
        "select",
        "sensitivity",
        {
            "name": "Smart sensitivity",
            "value_template": "{{ value_json.sensitivity }}",
            "command_topic": f"{t}/sensitivity/set",
            "options": SENS_OPTIONS,
            "icon": "mdi:tune",
            "entity_category": "config",
        },
    )
    add(
        "select",
        "timer",
        {
            **bedtime_only(),
            "name": "Bedtime timer",
            "value_template": "{{ value_json.timer }}",
            "command_topic": f"{t}/timer/set",
            "options": TIMER_OPTIONS,
            "icon": "mdi:timer-outline",
        },
    )
    add(
        "sensor",
        "pm10",
        {
            "name": "PM10",
            "value_template": "{{ value_json.pm10 }}",
            "device_class": "pm10",
            "unit_of_measurement": "µg/m³",
            "state_class": "measurement",
        },
    )
    add(
        "sensor",
        "aqi",
        {
            "name": "AQI",
            "value_template": "{{ value_json.aqi }}",
            "device_class": "aqi",
            "state_class": "measurement",
        },
    )
    add(
        "sensor",
        "light_sensor",
        {
            "name": "Light sensor",
            "value_template": "{{ value_json.light_sensor }}",
            "device_class": "illuminance",
            "unit_of_measurement": "lx",
            "state_class": "measurement",
        },
    )
    add(
        "sensor",
        "pre_filter",
        {
            "name": "Pre-filter",
            "value_template": "{{ value_json.pre_filter }}",
            "unit_of_measurement": "%",
            "icon": "mdi:air-filter",
            "state_class": "measurement",
            "entity_category": "diagnostic",
        },
    )
    add(
        "sensor",
        "max2_filter",
        {
            "name": "Max2 filter",
            "value_template": "{{ value_json.max2_filter }}",
            "unit_of_measurement": "%",
            "icon": "mdi:air-filter",
            "state_class": "measurement",
            "entity_category": "diagnostic",
        },
    )
    return entities


def discovery_messages(
    mac: str,
    firmware: str | None = None,
    base: str = BASE,
    prefix: str = PREFIX,
    serial: str | None = None,
) -> list[tuple[str, dict]]:
    """Old format (fallback): [(config_topic, payload)] for all entities of one device."""
    node = f"{NODE}_{dev_id(mac)}"
    common = {"device": _device(mac, firmware, serial), **_shared(mac, base)}
    return [
        (f"{prefix}/{platform}/{node}/{key}/config", {**common, **payload})
        for platform, key, payload in _entities(mac, base)
    ]


def device_discovery_message(
    mac: str,
    firmware: str | None = None,
    base: str = BASE,
    prefix: str = PREFIX,
    serial: str | None = None,
) -> tuple[str, dict]:
    """(config_topic, payload) of HA device discovery: one message with all entities.

    Component options override the root ones (the timer's availability).
    """
    return f"{prefix}/device/{NODE}_{dev_id(mac)}/config", {
        "device": _device(mac, firmware, serial),
        "origin": ORIGIN,
        **_shared(mac, base),
        "components": {
            key: {"platform": platform, **payload}
            for platform, key, payload in _entities(mac, base)
        },
    }


MAX_RETRY_DELAY = 60.0


def _rc_value(rc) -> int:
    """Reason/return code as int (aiomqtt returns ints for MQTT 3.1.1, ReasonCode for v5)."""
    v = getattr(rc, "value", rc)
    return v if isinstance(v, int) else 0


def rc_failed(rc) -> bool:
    return _rc_value(rc) >= 0x80


class SubscribeRefused(Exception):
    pass


_NOT_AUTH = (
    "MQTT broker refused the connection: not authorized. "
    "Set mqtt_username and mqtt_password (or check the broker's ACL)."
)
_BAD_CRED = "MQTT broker refused the connection: bad username or password."


def _connack_refusal(e: Exception) -> str | None:
    """Actionable text for a CONNACK refusal (v5 reason 134/135, v3.1.1 rc 4/5)."""
    rc = getattr(e, "rc", None)
    code = getattr(rc, "value", rc)
    if code in (135, 5):
        return _NOT_AUTH
    if code in (134, 4):
        return _BAD_CRED
    return None


class MqttBridge:
    def __init__(self, hub: DeviceHub, cfg, base: str | None = None, prefix: str = PREFIX):
        self.hub, self.cfg, self.prefix = hub, cfg, prefix
        base = base or getattr(cfg, "mqtt_base_topic", "") or ""
        self.base = base.strip().strip("/") or BASE
        self._devices_path = Path(cfg.data_dir) / "devices.json"
        self._devices_warned = False
        self._known = self._load_known()  # mac -> per-device data, persisted
        self._q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._stop = asyncio.Event()
        self.keepalive_interval = 300.0  # re-publish retained availability this often
        self.retry_delay = 5.0  # initial backoff; doubles per failure up to MAX_RETRY_DELAY
        self.birth_delay = 5.0  # max random delay before answering Home Assistant's birth
        self._birth = asyncio.Event()
        self._pub_refused: set[str] = set()
        self._nak: set[str] = set()  # topics whose latest publish was refused
        self._queued: set[str] = set()  # MACs with a discovery marker in the queue
        self._logged_discovery: set[tuple[str, str]] = set()
        self._acl_warned = False
        self._migrated: set[str] = set()  # MACs a migration was started for in this session
        self._info: dict[str, tuple[str | None, str | None]] = {}  # mac -> (firmware, serial)
        self.aqi = AqiTracker.for_hub(hub)
        self._connected = False
        self._error: str | None = None
        self._status_cbs: list = []
        hub.add_state_callback(self._on_state)
        hub.add_online_callback(self._on_online)

    def _warn_devices(self, what: str, e: Exception) -> None:
        if not self._devices_warned:
            self._devices_warned = True
            log.warning("cannot %s %s: %r", what, self._devices_path, e)

    def _load_known(self) -> dict[str, dict]:
        try:
            devices = json.loads(self._devices_path.read_text())["devices"]
            return {
                mac.upper(): data if isinstance(data, dict) else {}
                for mac, data in devices.items()
                if MAC_RE.fullmatch(mac.upper())
            }
        except FileNotFoundError:
            pass
        except Exception as e:  # unreadable or corrupt: start empty
            self._warn_devices("read", e)
        return {}

    def _remember(self, mac: str) -> None:
        """Record a MAC this bridge has published, so it can be offlined after a restart."""
        mac = mac.upper()
        if mac in self._known or not MAC_RE.fullmatch(mac):
            return
        self._known[mac] = {}
        self._save_known()

    def _save_known(self) -> None:
        tmp = self._devices_path.with_name("devices.json.tmp")
        try:
            tmp.write_text(json.dumps({"devices": self._known}))
            os.replace(tmp, self._devices_path)
        except OSError as e:
            self._warn_devices("write", e)

    def add_status_callback(self, cb) -> None:
        self._status_cbs.append(cb)

    def _changed(self) -> None:
        for cb in self._status_cbs:
            try:
                cb()
            except Exception:
                log.exception("mqtt status callback failed")

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, v: bool) -> None:
        old, self._connected = self._connected, v
        if old != v:
            self._changed()

    @property
    def error(self) -> str | None:
        return self._error

    @error.setter
    def error(self, v: str | None) -> None:
        old, self._error = self._error, v
        if old != v:
            self._changed()

    def status(self) -> dict:
        """Connection status for the web UI (never includes the password)."""
        c = self.cfg
        return {
            "source": c.mqtt_source,
            "host": c.mqtt_host,
            "port": c.mqtt_port,
            "tls": bool(c.mqtt_tls),
            "username": c.mqtt_username or None,
            "connected": self.connected,
            "error": self.error,
        }

    def _state_json(self, mac: str, dev: dict) -> str:
        return json.dumps(derive_state(dev, self.aqi.aqi(mac)))

    def _put(self, topic: str | None, payload: str, retain: bool = True) -> bool:
        """Queue a publish; topic None: discovery of the MAC in payload, built when sent."""
        try:
            self._q.put_nowait((topic, payload, retain))
            return True
        except asyncio.QueueFull:
            log.warning("mqtt queue full, dropping %s", topic or f"discovery for {payload}")
            return False

    def _publish_discovery(self, mac: str) -> None:
        self._remember(mac)
        if mac not in self._queued and self._put(None, mac):
            self._queued.add(mac)

    def _log_discovery(self, mac: str, fmt: str, msgs: list) -> None:
        if (mac, fmt) not in self._logged_discovery:  # once per (re)connect
            self._logged_discovery.add((mac, fmt))
            log.info(
                "published discovery for %s: %s format, %d configs (%s) under %s/",
                mac,
                fmt,
                len(msgs),
                ", ".join(t.split("/")[-2] for t, _ in msgs),
                self.prefix,
            )

    def _warn_acl(self) -> None:
        if not self._acl_warned:
            self._acl_warned = True
            log.warning(
                "mqtt broker refused device discovery: allow user %r to publish %s/device/# "
                "(broker ACL). Retrying on the next connect.",
                self.cfg.mqtt_username or None,
                self.prefix,
            )

    async def _send_discovery(self, client, mac: str) -> None:
        firmware, serial = self._info.get(mac, (None, None))
        args = (mac, firmware, self.base, self.prefix, serial)
        topic, payload = device_discovery_message(*args)
        old = discovery_messages(*args)
        if self._known.get(mac, {}).get("device_discovery"):
            if await self._pub(client, topic, json.dumps(payload)):
                self._log_discovery(mac, "device", old)
            else:
                self._warn_acl()
        elif not await self._migrate(client, mac, topic, json.dumps(payload), old):
            self._warn_acl()
            for t, p in old:
                await self._pub(client, t, json.dumps(p))
            self._log_discovery(mac, "old", old)

    async def _migrate(self, client, mac: str, topic: str, payload: str, old: list) -> bool:
        """Move one device to device discovery; False if the broker refuses that.

        Safe to repeat: recorded only once every step was accepted.
        """
        # not the config topic: an empty payload there would delete the device from HA
        self._migrated.add(mac)
        probe = topic.removesuffix("config") + "probe"
        if not await self._pub(client, probe, "", retain=False):
            return False
        ok = [await self._pub(client, t, MIGRATE) for t, _ in old]
        if not await self._pub(client, topic, payload):
            return False
        ok += [await self._pub(client, t, "") for t, _ in old]
        self._log_discovery(mac, "device", old)
        if all(ok) and mac in self._known:
            self._known[mac]["device_discovery"] = True
            self._save_known()
        return True

    def _on_state(self, mac: str, dev: dict) -> None:
        self._put(f"{self.base}/{dev_id(mac)}/state", self._state_json(mac, dev))

    def _update_info(self, mac: str, firmware: str | None) -> bool:
        """Track (firmware, serial); True if discovery needs publishing again."""
        session = self.hub.session(mac)
        serial = session.serial if session else self._info.get(mac, (None, None))[1]
        old, self._info[mac] = self._info.get(mac), (firmware, serial)
        return old != self._info[mac]

    def _on_online(self, mac: str, online: bool, firmware: str | None) -> None:
        if self._update_info(mac, firmware):
            self._publish_discovery(mac)
        self._put(f"{self.base}/{dev_id(mac)}/online", "online" if online else "offline")

    def _republish_all(self) -> None:
        for mac in self.hub.macs():
            dev = self.hub.device_state(mac)
            self._update_info(mac, dev["firmware"])
            self._publish_discovery(mac)
            self._put(f"{self.base}/{dev_id(mac)}/state", self._state_json(mac, dev))
            self._put(f"{self.base}/{dev_id(mac)}/online", "online" if dev["online"] else "offline")

    async def handle_command(self, topic: str, payload: str) -> None:
        prefix = f"{self.base}/"
        parts = topic.removeprefix(prefix).split("/")
        if not topic.startswith(prefix) or len(parts) != 3 or parts[2] != "set":
            return
        did, entity, _ = parts
        mac = next((m for m in self.hub.macs() if dev_id(m) == did), None)
        if mac is None:
            return
        dev = self.hub.device_state(mac)
        try:
            writes = command_to_writes(entity, payload, dev)
        except R.CommandRejected as e:
            log.warning("ignoring command %s=%r: %s", topic, payload, e)
            self._put(f"{self.base}/{dev_id(mac)}/state", self._state_json(mac, dev))
            return
        if not writes:
            log.warning("ignoring command %s=%r", topic, payload)
            return
        await self.hub.write(mac, writes)

    def request_stop(self) -> None:
        """Ask run() to publish retained offline topics, disconnect cleanly and return."""
        self._stop.set()

    def _check_pub(self, topic: str, rc) -> None:
        """Log (once per topic) if the broker refused a publish (v5 PUBACK reason code >= 0x80)."""
        if rc_failed(rc):
            self._nak.add(topic)
            if topic.startswith(f"{self.prefix}/device/"):
                return  # _send_discovery warns and falls back
            if topic not in self._pub_refused:
                self._pub_refused.add(topic)
                log.error(
                    "mqtt publish to %s refused by broker (reason code 0x%02x): "
                    "check broker ACL for user %r",
                    topic,
                    _rc_value(rc),
                    self.cfg.mqtt_username or None,
                )
        else:
            self._pub_refused.discard(topic)

    def _hook_puback(self, client) -> None:
        """aiomqtt drops PUBACK reason codes; tap paho's on_publish to see ACL refusals."""
        pc = getattr(client, "_client", None)
        if pc is None or not hasattr(pc, "on_publish"):
            return
        topics: dict[int, str] = {}
        orig_publish, orig_cb = pc.publish, pc.on_publish

        def publish(topic, *a, **kw):
            info = orig_publish(topic, *a, **kw)
            if getattr(info, "mid", None) is not None:
                topics[info.mid] = topic
            return info

        def on_publish(c, userdata, mid, reason_code=None, properties=None):
            t = topics.pop(mid, None)
            if t is not None and reason_code is not None:
                self._check_pub(t, reason_code)
            return orig_cb(c, userdata, mid, reason_code, properties)

        pc.publish, pc.on_publish = publish, on_publish

    async def _pub(self, client, topic: str, payload, retain: bool = True) -> bool:
        """QoS1 publish; False if refused (PUBACK hook, which runs first, or return value)."""
        self._nak.discard(topic)
        rc = await client.publish(topic, payload, qos=1, retain=retain)
        if rc is not None:
            self._check_pub(topic, rc)
        return topic not in self._nak

    async def _subscribe(self, client, topic: str) -> None:
        rcs = await client.subscribe(topic, qos=1)
        if not isinstance(rcs, (list, tuple)):
            rcs = [rcs]
        bad = [rc for rc in rcs if rc_failed(rc)]
        if bad:
            log.error(
                "mqtt subscribe to %s refused by broker (reason code 0x%02x): "
                "check broker ACL for user %r",
                topic,
                _rc_value(bad[0]),
                self.cfg.mqtt_username or None,
            )
            raise SubscribeRefused(topic)

    async def _subscribe_optional(self, client, topic: str) -> bool:
        """Subscribe to something the bridge can live without; False (and a warning) if refused."""
        rcs = await client.subscribe(topic, qos=1)
        if any(rc_failed(rc) for rc in (rcs if isinstance(rcs, (list, tuple)) else [rcs])):
            log.warning(
                "mqtt subscribe to %s refused by broker: allow it for user %r (broker ACL)",
                topic,
                self.cfg.mqtt_username or None,
            )
            return False
        return True

    async def _subscribe_old_discovery(self, client) -> None:
        """Retained old-format configs show that an older version ran after the migration."""
        for mac in list(self._known):
            topic = f"{self.prefix}/+/{NODE}_{dev_id(mac)}/+/config"
            if not await self._subscribe_optional(client, topic):
                break  # the others would be refused too

    def _on_old_config(self, topic: str) -> None:
        """A retained config on an old topic of a migrated purifier: migrate it again."""
        for mac, data in self._known.items():
            if not data.get("device_discovery") or mac in self._migrated:
                continue
            if any(topic == t for t, _ in discovery_messages(mac, prefix=self.prefix)):
                log.info("old discovery topics found for %s: migrating again", mac)
                del data["device_discovery"]
                self._save_known()
                if mac in self.hub.macs():  # else its next connect migrates
                    self._publish_discovery(mac)
                return

    async def _answer_birth(self) -> None:
        while True:
            await self._birth.wait()
            await asyncio.sleep(random.uniform(0, self.birth_delay))
            self._birth.clear()  # births during the delay are answered by this republish
            self._put(f"{self.base}/status", "online")
            self._republish_all()

    async def _offline_absent(self, client) -> None:
        """Correct stale retained "online" (crash, power cut) for our devices not here now."""
        for mac in list(self._known):  # only our own: another bridge may share the base topic
            if not (mac in self.hub.macs() and self.hub.device_state(mac)["online"]):
                await self._pub(client, f"{self.base}/{dev_id(mac)}/online", "offline")

    async def _publish_offline(self, client) -> None:
        await self._pub(client, f"{self.base}/status", "offline")
        for mac in self.hub.macs():
            if self.hub.device_state(mac)["online"]:  # only devices connected to this bridge
                await self._pub(client, f"{self.base}/{dev_id(mac)}/online", "offline")

    async def _heartbeat(self, client) -> None:
        """Re-publish retained availability so another bridge's LWT/shutdown can't stick."""
        while True:
            await asyncio.sleep(self.keepalive_interval)
            await self._pub(client, f"{self.base}/status", "online")
            for mac in self.hub.macs():
                if self.hub.device_state(mac)["online"]:
                    await self._pub(client, f"{self.base}/{dev_id(mac)}/online", "online")

    async def _listen(self, client) -> None:
        async for m in client.messages:
            topic = str(m.topic)
            retained = getattr(m, "retain", False)
            if topic.startswith(f"{self.prefix}/") and topic.endswith("/config"):
                if retained and m.payload:  # not retained: our own publishes
                    self._on_old_config(topic)
                continue
            if retained:  # replayed on every reconnect: not a new command
                continue
            if topic == BIRTH_TOPIC:
                if m.payload == b"online":
                    self._birth.set()
                continue
            try:
                await self.handle_command(topic, m.payload.decode(errors="replace"))
            except Exception:
                log.exception("mqtt command %s failed", m.topic)

    async def _wait_stop(self) -> None:
        await self._stop.wait()
        raise _Stop

    async def run(self) -> None:
        import aiomqtt

        cfg = self.cfg
        delay = self.retry_delay
        while not self._stop.is_set():
            try:
                tls = ssl.create_default_context() if cfg.mqtt_tls else None
                async with aiomqtt.Client(
                    cfg.mqtt_host,
                    cfg.mqtt_port,
                    username=cfg.mqtt_username or None,
                    password=cfg.mqtt_password or None,
                    tls_context=tls,
                    protocol=aiomqtt.ProtocolVersion.V5,
                    will=aiomqtt.Will(f"{self.base}/status", "offline", retain=True),
                ) as client:
                    self._hook_puback(client)
                    log.info("mqtt connected")
                    self.connected, self.error = True, None
                    self._logged_discovery.clear()
                    self._acl_warned = False
                    self._birth.clear()
                    self._queued.clear()
                    while not self._q.empty():
                        self._q.get_nowait()
                    await self._offline_absent(client)  # before status makes them available
                    await self._pub(client, f"{self.base}/status", "online")
                    await self._subscribe(client, f"{self.base}/+/+/set")
                    await self._subscribe_optional(client, BIRTH_TOPIC)
                    self._migrated.clear()
                    await self._subscribe_old_discovery(client)
                    delay = self.retry_delay
                    self._republish_all()
                    stopping = False
                    try:
                        async with asyncio.TaskGroup() as tg:
                            tg.create_task(self._publisher(client))
                            tg.create_task(self._listen(client))
                            tg.create_task(self._answer_birth())
                            tg.create_task(self._heartbeat(client))
                            tg.create_task(self._wait_stop())
                    except* _Stop:
                        stopping = True
                    except* Exception as eg:  # publisher/listener failure: reconnect
                        self.error = f"session failed: {eg.exceptions[0]!r}"
                        log.warning("mqtt session failed: %s; reconnecting", eg.exceptions)
                    self.connected = False
                    if stopping:
                        await self._publish_offline(client)  # before the clean disconnect
                        return
            except (aiomqtt.MqttError, SubscribeRefused) as e:
                self.connected = False
                refused = _connack_refusal(e)
                if refused:
                    self.error = refused
                    log.error("%s Retrying in %gs.", refused, delay)
                else:
                    self.error = str(e) or type(e).__name__
                    log.warning("mqtt error: %r; retrying in %gs", e, delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)

    async def _publisher(self, client) -> None:
        while True:
            topic, payload, retain = await self._q.get()
            if topic is None:
                self._queued.discard(payload)
                await self._send_discovery(client, payload)
            else:
                await self._pub(client, topic, payload, retain)


class _Stop(Exception):
    pass
