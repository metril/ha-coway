import asyncio
import json
import logging
import re

from aiohttp import ClientSession
from coway_bridge.__main__ import App
from coway_bridge.config import Config
from test_mqtt_discovery import GOOD, supervisor
from test_mqtt_map import fake_mqtt  # noqa: F401  (fixture)
from test_server import CTL, MAC, Purifier, wait_for


async def test_full_app_smoke(tmp_path):
    cfg = Config(
        listen_host="127.0.0.1",
        ingress_port=0,
        data_dir=str(tmp_path),
        log_frames_to_file=True,
    )
    app = App(cfg, mqtt=False, web_host="127.0.0.1", listen_port=0)
    await app.start()
    try:
        assert app.relay is None
        p = await Purifier.connect(app.hub.port)
        p.send(CTL)
        await wait_for(lambda: app.hub.device_state(MAC)["control"])
        async with ClientSession() as s:
            base = f"http://127.0.0.1:{app.web_port}"
            j = await (await s.get(f"{base}/api/state")).json()
            assert j["devices"][0]["mac"] == MAC
            assert (await s.get(f"{base}/")).status == 200
        await asyncio.sleep(0.05)
        line = (tmp_path / "frames.log").read_text().splitlines()[0]
        assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (P>A|A>P) ", line), line
        p.w.close()
    finally:
        await app.stop()


async def test_app_with_relay_enabled(tmp_path):
    cfg = Config(
        listen_host="127.0.0.1",
        ingress_port=0,
        data_dir=str(tmp_path),
        cloud_relay=True,
        cloud_host="127.0.0.1:1",
    )
    app = App(cfg, mqtt=False, web_host="127.0.0.1", listen_port=0)
    await app.start()
    try:
        async with ClientSession() as s:
            j = await (await s.get(f"http://127.0.0.1:{app.web_port}/api/state")).json()
            assert j["bridge"]["relay_enabled"] is True
    finally:
        await app.stop()


async def _late_app(tmp_path, url, env, delays=(0.01, 0.04)):
    cfg = Config(listen_host="127.0.0.1", ingress_port=0, data_dir=str(tmp_path))
    app = App(
        cfg,
        web_host="127.0.0.1",
        listen_port=0,
        supervisor_url=url,
        env=env,
        mqtt_retry=delays,
    )
    await app.start()
    return app


async def test_mqtt_discovery_retried_until_broker_appears(tmp_path, caplog, fake_mqtt):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    reply = {"result": "error"}
    runner, url, _ = await supervisor(reply)
    app = await _late_app(tmp_path, url, {"SUPERVISOR_TOKEN": "tok"})
    try:
        assert app.bridge is None and not app._mqtt_task.done()
        app.hub._dev(MAC)["online"] = True  # connected before the bridge exists
        await asyncio.sleep(0.15)
        assert app.bridge is None and not app._mqtt_task.done()
        reply.update(GOOD)
        await wait_for(lambda: app.bridge and app.bridge.connected)
        assert app.web.mqtt is app.bridge and app.cfg.mqtt_error == ""
        assert not app._mqtt_task.done()
        await wait_for(
            lambda: any(t.endswith("/online") for t, *_ in fake_mqtt.instances[0].published)
        )
        assert json.loads((tmp_path / "devices.json").read_text()) == {
            "devices": {MAC: {"device_discovery": True}}
        }
        errors = [r for r in caplog.records if "no broker configured" in r.getMessage()]
        assert [r.levelname for r in errors].count("ERROR") == 1 and len(errors) > 1
    finally:
        await app.stop()
        await runner.cleanup()


async def test_stop_is_prompt_during_retry_sleep(tmp_path):
    runner, url, _ = await supervisor({"result": "error"})
    app = await _late_app(tmp_path, url, {"SUPERVISOR_TOKEN": "tok"}, delays=(30, 300))
    try:
        assert app._mqtt_task is not None
        await asyncio.wait_for(app.stop(), 1)
        assert app._mqtt_task.done() and app.bridge is None
    finally:
        await runner.cleanup()


async def test_no_token_and_no_broker_has_no_mqtt_task(tmp_path):
    app = await _late_app(tmp_path, "http://127.0.0.1:1", {})
    try:
        assert app.bridge is None and app._mqtt_task is None
    finally:
        await app.stop()
