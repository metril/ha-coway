import asyncio
import ssl
import subprocess
from pathlib import Path

import pytest
from coway_bridge.config import Config
from coway_bridge.mqtt_bridge import MqttBridge
from coway_bridge.server import DeviceHub, _is_sha1_cert, build_ssl_context, ensure_cert

from coway_bridge import codec

HDR, MAC = "010100000TST0000000001", "0008DC000001"
CTL = "A1010RM000C0001000100020000000300010007000200080000000A0001000E00010012000000180001001900010021000000220000"
SEN = "A1020RM0004000200000007037E0011006400120064"


def client_ctx():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1
    ctx.maximum_version = ssl.TLSVersion.TLSv1
    ctx.set_ciphers("AES256-SHA:@SECLEVEL=0")
    return ctx


class Purifier:
    def __init__(self, r, w):
        self.r, self.w, self.buf = r, w, b""

    @classmethod
    async def connect(cls, port, mac=MAC):
        r, w = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx())
        p = cls(r, w)
        p.mac = mac
        return p

    def send(self, body):
        self.w.write(codec.make_frame(HDR, self.mac, body))

    async def recv(self, timeout=3):
        while True:
            fr, self.buf = codec.split_frames(self.buf)
            if fr:
                self.buf = b"".join(fr[1:]) + self.buf
                return codec.decode_frame(fr[0])
            d = await asyncio.wait_for(self.r.read(4096), timeout)
            if not d:
                return None
            self.buf += d

    async def recv_until(self, body):
        for _ in range(20):
            f = await self.recv()
            if f is None or f.body == body:
                return f
        raise AssertionError(body)


@pytest.fixture
async def hub(tmp_path):
    cert, key = ensure_cert(tmp_path)
    h = DeviceHub(silence_timeout=5)
    await h.start("127.0.0.1", 0, build_ssl_context(cert, key))
    yield h
    await h.stop()


async def wait_for(cond, t=3):
    for _ in range(int(t / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timeout")


def openssl(*args) -> str:
    return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True).stdout


def x509_text(cert) -> str:
    return openssl("x509", "-in", str(cert), "-noout", "-text")


def make_cert(tmp_path, digest, *extra):
    cert = tmp_path / f"{digest}.pem"
    openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=x", f"-{digest}",
        "-keyout", str(tmp_path / f"{digest}.key"), "-out", str(cert), *extra,
    )  # fmt: skip
    return cert


def test_cert_subject(tmp_path):
    cert, _ = ensure_cert(tmp_path)
    subject = openssl("x509", "-in", cert, "-noout", "-subject", "-nameopt", "RFC2253").strip()
    assert subject.removeprefix("subject=") == (
        "CN=Coway_iTrust,OU=SW Dev Unit,O=COWAY,L=Seoul,ST=Seoul,C=KR"
    )
    assert "sha1WithRSAEncryption" in x509_text(cert)
    assert ensure_cert(tmp_path)[0] == cert


def test_is_sha1_cert_checks_outer_signature_algorithm(tmp_path):
    assert _is_sha1_cert(make_cert(tmp_path, "sha1"))
    # SHA256-signed, but the sha1WithRSA OID bytes appear inside tbsCertificate
    decoy = make_cert(tmp_path, "sha256", "-addext", "extendedKeyUsage=1.2.840.113549.1.1.5")
    assert not _is_sha1_cert(decoy)
    bad = tmp_path / "bad.pem"
    for junk in (
        b"",
        b"\xff\xfe",
        b"-----BEGIN CERTIFICATE-----\nMAA=\n-----END CERTIFICATE-----\n",
    ):
        bad.write_bytes(junk)
        assert not _is_sha1_cert(bad)
    assert not _is_sha1_cert(tmp_path / "missing.pem")


def test_sha256_cert_is_regenerated(tmp_path, caplog):
    cert, _ = ensure_cert(tmp_path)
    Path(cert).write_bytes(make_cert(tmp_path, "sha256").read_bytes())
    ensure_cert(tmp_path)
    assert "not SHA1" in caplog.text
    assert "sha1WithRSAEncryption" in x509_text(cert)


async def test_session_lifecycle_logged_at_info(hub, caplog):
    import logging

    caplog.set_level(logging.INFO)
    p = await Purifier.connect(hub.port)
    p.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.device_state(MAC)["firmware"] == "0.0.0.13")
    p.w.close()
    await wait_for(lambda: not hub.device_state(MAC)["online"])
    await asyncio.sleep(0.05)
    text = caplog.text
    assert "purifier connected" in text and MAC in text and "127.0.0.1" in text
    assert f"purifier {MAC} is now online" in text and f"purifier {MAC} is now offline" in text
    assert "purifier disconnected" in text and "0.0.0.13" in text


async def test_session_flow(hub):
    events = []
    hub.add_online_callback(lambda mac, on, fw: events.append(("online", mac, on, fw)))
    hub.add_state_callback(lambda mac, st: events.append(("state", mac)))
    frames = []
    hub.add_frame_observer(lambda mac, d, raw, dec: frames.append((d, dec.code if dec else None)))
    p = await Purifier.connect(hub.port)
    assert p.w.get_extra_info("ssl_object").version() == "TLSv1"
    p.send("A1000QMV0.0.0.13")
    p.send(CTL)
    p.send(SEN)
    seen = set()
    for _ in range(8):  # local mode: each push acked once + initial snapshot
        f = await p.recv()
        seen.add(f.body)
        if {"A1000SG", "A1010SG", "A1020SG", "A1012QG"} <= seen:
            break
    assert {"A1000SG", "A1010SG", "A1020SG", "A1012QG"} <= seen
    assert f.hdr == HDR and f.mac == MAC  # echoed
    await wait_for(lambda: hub.device_state(MAC)["sensor"].get(7) == 894)
    st = hub.device_state(MAC)
    assert st["online"] and st["firmware"] == "0.0.0.13"
    assert st["control"][1] == 1 and st["control"][0xE] == 1
    assert ("online", MAC, True, "0.0.0.13") in events and ("state", MAC) in events
    assert ("P>A", "A1010") in frames and ("A>P", "A1000") in frames

    # write
    assert await hub.write(MAC, {3: 2})
    f = await p.recv_until("A1011QG000100030002")
    assert f.body == "A1011QG000100030002"
    assert await hub.request_snapshot(MAC)
    await p.recv_until("A1012QG")
    # snapshot report
    p.send("A1012SM0001000A0001")
    await wait_for(lambda: hub.device_state(MAC)["snapshot"].get(0xA) == 1)

    # no periodic unsolicited traffic: the bridge only acks pushes
    with pytest.raises(TimeoutError):
        while True:
            await asyncio.wait_for(p.r.read(4096), 0.5)

    p.w.close()
    await wait_for(lambda: not hub.device_state(MAC)["online"])
    assert events[-1][:3] == ("online", MAC, False)
    assert not await hub.write(MAC, {1: 0})  # dropped while offline


async def test_replace_session(hub):
    online = []
    hub.add_online_callback(lambda mac, on, fw: online.append(on))
    a = await Purifier.connect(hub.port)
    a.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not None)
    first = hub.session(MAC)
    b = await Purifier.connect(hub.port)
    b.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) not in (None, first))
    while await a.recv() is not None:  # old connection gets closed
        pass
    assert hub.device_state(MAC)["online"]  # not marked offline by the replaced session
    assert False not in online


async def test_allowed_macs(tmp_path):
    cert, key = ensure_cert(tmp_path)
    h = DeviceHub(allowed_macs=["0008DC0000FF"])
    await h.start("127.0.0.1", 0, build_ssl_context(cert, key))
    try:
        p = await Purifier.connect(h.port)
        p.send("A1000QMV0.0.0.13")
        assert await p.recv() is None
        assert h.session(MAC) is None
    finally:
        await h.stop()


async def test_silence_timeout(tmp_path):
    cert, key = ensure_cert(tmp_path)
    h = DeviceHub(silence_timeout=0.3)
    await h.start("127.0.0.1", 0, build_ssl_context(cert, key))
    try:
        p = await Purifier.connect(h.port)
        p.send("A1000QMV0.0.0.13")
        await wait_for(lambda: h.device_state(MAC)["online"])
        await wait_for(lambda: not h.device_state(MAC)["online"])
    finally:
        await h.stop()


async def test_mqtt_bridge_publishes_and_commands(hub):
    b = MqttBridge(hub, Config())
    p = await Purifier.connect(hub.port)
    p.send("A1000QMV0.0.0.13")
    p.send(CTL)
    await wait_for(lambda: hub.device_state(MAC)["control"].get(1) == 1)
    topics = []
    while not b._q.empty():
        topics.append(b._q.get_nowait()[0])
    assert f"coway_bridge/{MAC.lower()}/state" in topics
    assert f"coway_bridge/{MAC.lower()}/online" in topics
    await b.handle_command(f"coway_bridge/{MAC.lower()}/percentage/set", "3")
    assert (await p.recv_until("A1011QG000100030003")).body.endswith("0003")


async def test_mqtt_mode_guard_ignores_and_republishes(hub, caplog):
    b = MqttBridge(hub, Config())
    p = await Purifier.connect(hub.port)
    p.send("A1000QMV0.0.0.13")
    p.send("A1010RM00020001000100020001")  # power on, mode 1 = smart
    await wait_for(lambda: hub.device_state(MAC)["control"].get(2) == 1)
    while not b._q.empty():
        b._q.get_nowait()
    base = f"coway_bridge/{MAC.lower()}"
    with caplog.at_level("WARNING"):
        await b.handle_command(f"{base}/timer/set", "2h")
    assert "Timer only works in Bedtime mode" in caplog.text
    assert not b._q.empty() and b._q.get_nowait()[0] == f"{base}/state"
    await b.handle_command(f"{base}/sensitivity/set", "sensitive")
    assert (await p.recv_until("A1011QG0001000A0001")).body.endswith("0001")


async def _connect_from(port, ip):
    r, w = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx(), local_addr=(ip, 0))
    p = Purifier(r, w)
    p.mac = MAC
    return p


async def test_live_session_from_other_ip_refused(hub, caplog):
    p1 = await Purifier.connect(hub.port)
    p1.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not None)
    first = hub.session(MAC)
    p2 = await _connect_from(hub.port, "127.0.0.2")
    p2.send("A1000QMV0.0.0.13")
    assert await p2.recv(timeout=3) is None  # newcomer closed
    assert hub.session(MAC) is first and first.online
    assert "refusing" in caplog.text and "127.0.0.2" in caplog.text and "127.0.0.1" in caplog.text


async def test_stale_or_same_ip_session_replaced(hub):
    p1 = await Purifier.connect(hub.port)
    p1.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not None)
    first = hub.session(MAC)
    p2 = await Purifier.connect(hub.port)  # same IP: replace
    p2.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not first and not first.online)
    second = hub.session(MAC)
    second.last_frame -= 91  # stale
    p3 = await _connect_from(hub.port, "127.0.0.2")  # other IP but old is stale: replace
    p3.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not second and not second.online)
    assert hub.session(MAC).serial == "00000TST0000000001"


async def test_tls_handshake_failure_logged_with_peer_ip(hub, caplog):
    r, w = await asyncio.open_connection("127.0.0.1", hub.port)
    w.write(b"not tls at all\n" * 4)
    await w.drain()
    await wait_for(lambda: "TLS handshake with 127.0.0.1 failed" in caplog.text)
    assert any(r.levelname == "WARNING" for r in caplog.records if "handshake" in r.getMessage())
    w.close()


async def test_session_connect_disconnect_logged(hub, caplog):
    import logging

    caplog.set_level(logging.INFO)
    p = await Purifier.connect(hub.port)
    p.send("A1000QMV0.0.0.13")
    await p.w.drain()
    await wait_for(lambda: "purifier connected: ip=127.0.0.1" in caplog.text)
    assert MAC in caplog.text
    p.w.close()
    await wait_for(lambda: "purifier disconnected" in caplog.text)
    assert "reason=closed by peer" in caplog.text


@pytest.mark.parametrize("bad", ["0008DC+/#001", "0008DC00000Z", "0008DC 00001"])
async def test_malformed_mac_dropped(hub, caplog, bad):
    seen = []
    hub.add_online_callback(lambda *a: seen.append(a))
    hub.add_frame_observer(lambda *a: seen.append(a))
    p = await Purifier.connect(hub.port, bad)
    p.send("A1000QMV0.0.0.13")
    assert await p.recv() is None
    assert hub.macs() == [] and hub.session(bad) is None and not seen
    assert any(r.levelname == "WARNING" and repr(bad) in r.getMessage() for r in caplog.records)


async def test_lowercase_mac_uppercased(hub):
    p = await Purifier.connect(hub.port, MAC.lower())
    p.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not None)


async def test_other_ip_refused_within_live_window(hub):
    p1 = await Purifier.connect(hub.port)
    p1.send("A1000QMV0.0.0.13")
    await wait_for(lambda: hub.session(MAC) is not None)
    first = hub.session(MAC)
    first.last_frame -= 61  # one report interval: still live
    p2 = await _connect_from(hub.port, "127.0.0.2")
    p2.send("A1000QMV0.0.0.13")
    assert await p2.recv() is None
    assert hub.session(MAC) is first


@pytest.mark.parametrize("allowed", [["0008DC00000"], ["00 08 DC 00 00 01"], [""]])
async def test_invalid_allowed_macs_fail_closed(tmp_path, caplog, allowed):
    cert, key = ensure_cert(tmp_path)
    h = DeviceHub(Config(allowed_macs=allowed).allowed_macs)
    assert any(
        r.levelname == "ERROR" and repr(allowed[0]) in r.getMessage() for r in caplog.records
    )
    await h.start("127.0.0.1", 0, build_ssl_context(cert, key))
    try:
        p = await Purifier.connect(h.port)
        p.send("A1000QMV0.0.0.13")
        assert await p.recv() is None
        assert h.macs() == []
    finally:
        await h.stop()


def _record_online(hub):
    events = []
    hub.add_online_callback(lambda mac, on, fw: events.append((on, fw)))
    return events


async def test_first_hello_fires_online_once_with_firmware(hub):
    events = _record_online(hub)
    order = []
    hub.add_online_callback(lambda *a: order.append("online"))
    hub.add_frame_observer(lambda mac, d, raw, dec: order.append(d))
    p = await Purifier.connect(hub.port)
    p.send("A1000QMV0.0.0.13")
    p.send("A1000QMV0.0.0.13")  # unchanged repeat: no re-fire
    p.send(SEN)
    await wait_for(lambda: hub.device_state(MAC)["sensor"])
    assert events == [(True, "0.0.0.13")]
    assert order[0] == "online"
    p.send("A1000QMV0.0.0.14")  # changed: re-fire
    await wait_for(lambda: len(events) == 2)
    assert events[-1] == (True, "0.0.0.14")


async def test_firmware_after_other_first_frame(hub):
    events = _record_online(hub)
    p = await Purifier.connect(hub.port)
    p.send(SEN)
    p.send("A1000QMV0.0.0.13")
    await wait_for(lambda: len(events) == 2)
    assert events == [(True, None), (True, "0.0.0.13")]


@pytest.mark.parametrize("fw", ["0.0.0.13", "0.0.0.14"])
async def test_replacement_session_renotifies_once(hub, fw):
    events = _record_online(hub)
    a = await Purifier.connect(hub.port)
    a.send("A1000QMV0.0.0.13")
    await wait_for(lambda: events)
    b = await Purifier.connect(hub.port)
    b.send(f"A1000QMV{fw}")
    b.send(SEN)
    await wait_for(lambda: hub.device_state(MAC)["sensor"])
    assert events == [(True, "0.0.0.13"), (True, fw)]


async def test_frame_burst_yields_to_event_loop(hub):
    ticks, per_tick = 0, {}

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    hub.add_state_callback(lambda m, s: per_tick.__setitem__(ticks, per_tick.get(ticks, 0) + 1))
    t = asyncio.create_task(ticker())
    try:
        p = await Purifier.connect(hub.port)
        frame = codec.make_frame(HDR, MAC, SEN)
        p.w.write(frame * 1000)
        await wait_for(lambda: sum(per_tick.values()) == 1000)
    finally:
        t.cancel()
    assert max(per_tick.values()) <= 4096 // len(frame) + 1  # at most one read chunk per tick


# --- recovering a purifier that stopped answering -----------------------------------


@pytest.fixture
async def start_hub(tmp_path):
    cert, key = ensure_cert(tmp_path)
    hubs = []

    async def start(**kw):
        kw = {"silence_timeout": 5, "reply_timeout": 0.2, **kw}
        h = DeviceHub(**kw)
        await h.start("127.0.0.1", 0, build_ssl_context(cert, key))
        hubs.append(h)
        return h

    yield start
    for h in hubs:
        await h.stop()


def snap(**regs):
    """A1012SM body; keywords are r<reg>=value."""
    return "A1012SM" + codec.build_regs({int(k[1:], 16): v for k, v in regs.items()})


W = "A1011QG"


class Fake:
    """Connected fake purifier: records what it gets, answers only what it is told to."""

    def __init__(self, p, on_probe=None, on_write=None):
        self.p, self.on_probe, self.on_write = p, on_probe, on_write
        self.got: list[str] = []
        self.closed = False
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            while (f := await self.p.recv(timeout=30)) is not None:
                self.got.append(f.body)
                reply = self.on_probe if f.body == "A1012QG" else None
                if f.body.startswith(W):
                    reply = self.on_write
                if reply:
                    self.p.send(reply)
        except (ConnectionError, OSError):
            pass
        self.closed = True

    def writes(self):
        return [b for b in self.got if b.startswith(W)]

    def probes(self):
        return self.got.count("A1012QG")


async def fake(hub, **kw):
    old = hub.session(MAC)
    p = await Purifier.connect(hub.port)
    f = Fake(p, **kw)
    p.send(SEN)
    await wait_for(lambda: hub.session(MAC) not in (None, old) and f.probes() == 1)
    return f


async def gone(hub, f):
    await wait_for(lambda: f.closed and hub.session(MAC) is None)


def body(pairs):
    return codec.write_body(pairs)


async def test_ignored_command_drops_and_is_resent_after_reconnect(start_hub, caplog):
    h = await start_hub()
    a = await fake(h)
    a.p.send(CTL)
    assert await asyncio.wait_for(h.write(MAC, {1: 0}), 0.15)  # returns without waiting
    a.p.send(SEN)  # reports do not prove it is answering
    await gone(h, a)
    assert a.writes() == [body({1: 0})] and a.probes() == 2
    assert "stopped answering" in caplog.text
    b = await fake(h, on_write="A1011SM0000")
    assert not b.writes()  # not before the first snapshot
    b.p.send(snap(r1=1))
    await wait_for(lambda: b.writes() == [body({1: 0})])
    await asyncio.sleep(0.7)
    assert not b.closed and b.writes() == [body({1: 0})] and b.probes() == 1


async def test_no_change_write_without_ack_is_not_dropped(start_hub):
    h = await start_hub()
    f = await fake(h, on_probe=snap(r1=1))
    await h.write(MAC, {1: 1})
    await wait_for(lambda: f.probes() == 2)
    await asyncio.sleep(0.6)
    assert not f.closed and f.writes() == [body({1: 1})] and f.probes() == 2


async def test_acked_write_needs_no_check(start_hub):
    h = await start_hub()
    f = await fake(h, on_write="A1011SM0000")
    await h.write(MAC, {1: 1})
    await asyncio.sleep(0.6)
    assert not f.closed and f.probes() == 1


async def test_ignored_write_is_resent_once_then_dropped(start_hub):
    h = await start_hub()
    f = await fake(h, on_probe=snap(r1=1))
    await h.write(MAC, {1: 0})
    await gone(h, f)
    assert f.writes() == [body({1: 0})] * 2


async def test_write_during_a_check_is_checked_too(start_hub):
    h = await start_hub()
    f = await fake(h, on_probe=snap(r3=2))
    await h.write(MAC, {3: 2})
    await h.write(MAC, {3: 3})
    f.p.send("A1011SM0000")  # only one of the two is acked
    await gone(h, f)
    assert f.writes() == [body({3: 2}), body({3: 3}), body({3: 3})]


async def test_earlier_ack_does_not_count_for_a_later_write(start_hub):
    h = await start_hub()
    f = await fake(h)
    f.p.send("A1011SM0000")
    await wait_for(lambda: h.session(MAC).last_reply)
    await h.write(MAC, {1: 0})
    await gone(h, f)


async def test_idle_check_drops_after_two_misses(start_hub):
    h = await start_hub(idle_check=0.3, reply_timeout=0.1)
    f = await fake(h)
    await gone(h, f)
    assert f.probes() == 3  # on connect, then two idle checks


async def test_idle_check_answered_keeps_connection(start_hub):
    h = await start_hub(idle_check=0.2, reply_timeout=0.1)
    f = await fake(h, on_probe=snap(r1=1))
    await wait_for(lambda: f.probes() >= 5)
    assert not f.closed


async def test_no_idle_check_while_relayed(start_hub):
    h = await start_hub(idle_check=0.2, reply_timeout=0.1)
    f = await fake(h)
    h.session(MAC).relayed = True
    await asyncio.sleep(0.8)
    assert not f.closed and f.probes() == 1


async def test_drops_are_rate_limited_per_mac(start_hub, caplog):
    h = await start_hub(idle_check=0.15, reply_timeout=0.05, drop_interval=600)
    a = await fake(h)
    await gone(h, a)
    b = await fake(h)
    await wait_for(lambda: b.probes() >= 6)
    assert not b.closed and caplog.text.count("not dropping") == 1
    h._dropped[MAC] -= 600
    await gone(h, b)


async def test_unconfirmed_write_expires(start_hub):
    h = await start_hub(resend_ttl=0.5)
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    await asyncio.sleep(0.2)
    b = await fake(h)
    b.p.send(snap(r1=1))
    await asyncio.sleep(0.3)
    assert not b.writes()


async def test_newer_command_replaces_unconfirmed_write(start_hub):
    h = await start_hub()
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    b = await fake(h, on_write="A1011SM0000")
    await h.write(MAC, {3: 2})
    b.p.send(snap(r1=1))
    await asyncio.sleep(0.3)
    assert b.writes() == [body({3: 2})]


async def test_resend_skipped_when_values_already_match(start_hub):
    h = await start_hub()
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    b = await fake(h)
    b.p.send(snap(r1=0))
    await asyncio.sleep(0.3)
    assert not b.writes()


async def test_never_resent_across_a_second_reconnect(start_hub):
    h = await start_hub(drop_interval=0)
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    b = await fake(h, on_probe=None)
    b.p.send(snap(r1=1))
    await gone(h, b)
    c = await fake(h)
    c.p.send(snap(r1=1))
    await asyncio.sleep(0.3)
    assert b.writes() == [body({1: 0})] and not c.writes()


async def test_resend_uses_settings_report_when_read_all_is_ignored(start_hub):
    """Seen live: right after connecting the purifier reports settings, but no A1012SM."""
    h = await start_hub()
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    b = await fake(h, on_write="A1011SM0000")
    b.p.send(CTL)
    await wait_for(lambda: b.writes() == [body({1: 0})])
    assert b.got.index("A1010SG") < b.got.index(body({1: 0}))  # the report is acked first


async def test_relayed_resend_uses_first_settings_report(start_hub):
    h = await start_hub()
    a = await fake(h)
    await h.write(MAC, {1: 0})
    await gone(h, a)
    b = await fake(h, on_write="A1011SM0000")
    h.session(MAC).relayed = True
    b.p.send(CTL)
    await wait_for(lambda: b.writes() == [body({1: 0})])


async def test_snapshot_updates_control(start_hub):
    h = await start_hub()
    seen = []
    h.add_state_callback(lambda m, st: seen.append(st["control"].get(1)))
    f = await fake(h)
    f.p.send(CTL)
    f.p.send(snap(r1=0, rE=7))
    await wait_for(lambda: h.device_state(MAC)["snapshot"].get(0xE) == 7)
    st = h.device_state(MAC)
    assert st["control"][1] == 0 and st["control"][0xE] == 1 and seen[-1] == 0


async def test_every_report_is_acked_and_unknown_ones_logged_once(start_hub, caplog):
    import logging

    caplog.set_level(logging.INFO)
    h = await start_hub()
    f = await fake(h)
    f.p.send("A1051RM0001")
    f.p.send("A1051RM0002")
    await wait_for(lambda: f.got.count("A1051SG") == 2)
    logged = [r.getMessage() for r in caplog.records if "unknown message" in r.getMessage()]
    assert len(logged) == 1 and "A1051RM" in logged[0] and "0001" in logged[0]
    h.session(MAC).relayed = True
    f.p.send("A1051RM0003")
    await asyncio.sleep(0.2)
    assert f.got.count("A1051SG") == 2
