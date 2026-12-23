"""Config: /data/options.json (HA app options), overridable by env COWAY_<KEY> and CLI."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

MAC_RE = re.compile(r"[0-9A-F]{12}")  # use fullmatch


@dataclass
class Config:
    mqtt_host: str = ""
    mqtt_port: int | None = None  # unset: discovered, else 1883 (8883 with TLS)
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool | None = None  # unset: discovered, else False
    mqtt_source: str = "options"  # options | supervisor | none (set at startup)
    mqtt_error: str = ""
    mqtt_base_topic: str = "coway_bridge"
    ingress_port: int = 8099
    listen_port: int = 9090  # remap the host port in the app's Network UI
    allowed_macs: list[str] = field(default_factory=list)
    cloud_relay: bool = False
    cloud_host: str = "iocgwo.coway.co.kr:9090"
    log_frames_to_file: bool = False
    log_level: str = "info"
    data_dir: str = "/data"
    listen_host: str = "0.0.0.0"

    def __post_init__(self) -> None:
        # invalid entries are kept as typed: they match nothing, so the list never becomes allow-all
        self.allowed_macs = [
            n if MAC_RE.fullmatch(n := normalize_mac(str(m))) else str(m) for m in self.allowed_macs
        ]


def normalize_mac(mac: str) -> str:
    return mac.strip().replace(":", "").replace("-", "").replace(".", "").upper()


def _coerce(name: str, value: Any, default: Any) -> Any:
    if default is None:
        default = {"mqtt_port": 0, "mqtt_tls": False}[name]
    if isinstance(default, bool):
        return (
            value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
        )
    if isinstance(default, int):
        return int(value)
    if isinstance(default, list):
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return list(value)
    return str(value)


def load_config(
    path: str | os.PathLike | None = "/data/options.json",
    env: dict[str, str] | None = None,
    overrides: dict[str, Any] | None = None,
) -> Config:
    """Precedence: overrides (CLI) > env (COWAY_<KEY>) > options file > defaults."""
    env = os.environ if env is None else env
    defaults = Config()
    values: dict[str, Any] = {}
    if path and Path(path).is_file():
        values.update(json.loads(Path(path).read_text()))
    known = {f.name for f in fields(Config)}
    for k in known:
        ev = env.get(f"COWAY_{k.upper()}")
        if ev is not None:
            values[k] = ev
    values.update({k: v for k, v in (overrides or {}).items() if v is not None})
    kwargs = {k: _coerce(k, v, getattr(defaults, k)) for k, v in values.items() if k in known}
    return Config(**kwargs)
