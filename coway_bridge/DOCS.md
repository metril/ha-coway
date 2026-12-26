# Coway Bridge

Local control for the Coway Airmega 400S (AP-2015E). The purifier normally talks TLS 1.0 to the Coway cloud on TCP 9090; you redirect that traffic to this app instead. Entities appear in HA via MQTT discovery.

## Install
1. HA Settings, Apps, Repositories: add `https://github.com/metril/ha-coway`.
2. Install **Coway Bridge**, start it. Needs an MQTT broker: auto-discovered from HA, or set manually (see MQTT broker).
3. Open the **Coway Bridge** sidebar panel (debug UI).
4. Recommended: turn on **Watchdog** on the app page, so Home Assistant restarts the app if its purifier listener stops.

## MQTT broker
If `mqtt_host` is empty, the app asks the HA Supervisor for the broker of an installed MQTT app (host, port, credentials, TLS) and logs where it connected. All `mqtt_*` options are optional (shown under "Show unused optional configuration options"); any you set still takes precedence over the discovered values.

If no broker is provided, the app logs an error and keeps running without MQTT (purifier server and web UI still work). Under Home Assistant it keeps looking for the broker (every 30 s at first, then up to every 5 minutes), so starting the MQTT app later is enough. Otherwise set it manually:
- Local EMQX app: `mqtt_host` = the EMQX app hostname (or `homeassistant`), `mqtt_port` 1883, `mqtt_tls` false, plus username/password.
- External broker: `mqtt_host` `ha.example.com`, `mqtt_port` 8883, `mqtt_tls` true.

## Options
| Option | Default | Notes |
|---|---|---|
| `mqtt_host` / `mqtt_port` | empty / 1883 (8883 with TLS) | Empty = auto-discover from HA; set to override |
| `mqtt_username` / `mqtt_password` | empty | Broker credentials |
| `mqtt_tls` | false (or discovered) | TLS to broker |
| `mqtt_base_topic` | `coway_bridge` | Topic prefix for state/commands (change only if it clashes). May contain `/`; a leading or trailing `/` is ignored |
| `allowed_macs` | `[]` | Only these purifier MACs are accepted; empty accepts any. See Allowed purifiers |
| `cloud_relay` | false | Also connect upstream to the Coway cloud (see below) |
| `cloud_host` | `iocgwo.coway.co.kr:9090` | Upstream `host:port`, resolved at each connect |
| `log_frames_to_file` | false | Rotated `frames.log` in the app data dir (hex frames) |
| `log_level` | info | |

The debug UI is served on ingress port 8099 (not exposed on the host; under HAOS only the Supervisor ingress proxy may reach it). The purifier port is always 9090 inside the container; to use another host port, change it in the app's Network UI.

## Allowed purifiers
Write each `allowed_macs` entry as `0008DC000001`, `00:08:DC:00:00:01`, `00-08-DC-00-00-01` or `0008.dc00.0001`, upper or lower case. Spaces at the start or end are trimmed. Anything else, including spaces inside the address, is refused by Home Assistant when you save, and logged as an error at startup if it gets through. An invalid entry never opens access to other devices.

Messages with a malformed MAC address are always refused. While your purifier is reporting, another device claiming the same MAC is turned away for 90 s after the last report. A reconnect from the same IP is accepted at once; if the purifier's IP changes, it may have to wait up to 90 s. MAC addresses can be faked, so also limit port 9090 to the purifier in your firewall.

## MQTT topics
With the default `mqtt_base_topic` (`<mac>` is the lowercase purifier MAC):

| Topic | Purpose |
|---|---|
| `coway_bridge/status` | Bridge availability (`online`/`offline`, LWT) |
| `coway_bridge/<mac>/online` | Purifier availability |
| `coway_bridge/<mac>/state` | JSON state |
| `coway_bridge/<mac>/<entity>/set` | Commands (`power`, `percentage`, `preset`, `light`, `sensitivity`, `timer`) |

A purifier that is not connected when the app starts is published as `offline`, so an old `online` left over from a crash or power cut does not linger. Retained command messages are ignored: publish commands without the retain flag.

`select.*_timer` ("Bedtime timer") is available only while the purifier is on and in Bedtime mode; commands sent in another mode are ignored (logged as a warning; the web API answers 409). `select.*_sensitivity` ("Smart sensitivity") can be set in any mode and affects how Smart mode reacts to dust. Register 000A: 1 = sensitive (High), 2 = moderate (Medium), 3 = insensitive (Low).

Each purifier has one retained discovery message, `homeassistant/device/airmega_400s_<mac>/config`; unique IDs are `airmega_400s_<mac>_<entity>`.

If your broker restricts topics (ACL), the app's user needs:

| Access | Topics | Purpose |
|---|---|---|
| publish | `coway_bridge/#` (your `mqtt_base_topic`) | State and availability |
| subscribe | `coway_bridge/+/+/set` | Commands |
| publish | `homeassistant/device/#` | Device discovery |
| publish | `homeassistant/+/+/+/config` | 0.2.x discovery topics: migration and fallback |
| subscribe | `homeassistant/status` | Re-send discovery when Home Assistant starts |
| subscribe | `homeassistant/+/+/+/config` | Optional: notice that an older version ran, and migrate again |

If `homeassistant/device/#` is refused, the app logs a warning and uses the 0.2.x per-entity topics.

### Going back to 0.2.x
These steps keep the entities, their IDs and your customisations. `<mac>` is the purifier's MAC in lowercase without separators (for example `0008dc000001`); repeat steps 3 and 5 for each purifier.
1. Take a backup.
2. Stop the app.
3. Publish `{"migrate_discovery": true}` with the retain flag to `homeassistant/device/airmega_400s_<mac>/config`.
4. Install and start the older version, and wait for the entities to be available.
5. Publish an empty retained message to the same topic.

Home Assistant logs harmless "conflicting MQTT discovery message" warnings at step 5. If you upgrade again later, the app migrates again by itself.

## Network (pfSense example)
The purifier must reach this app on TCP 9090 while believing it talks to the cloud.
1. **NAT port forward** (Firewall, NAT, Port Forward): interface = IoT VLAN, protocol TCP, source = purifier IP, destination = `iocgwo.coway.co.kr` (alias of its IPs) port 9090, redirect target = HAOS IP port 9090. Match only traffic from the purifier so the app's own relay connection is not looped back.
2. **Filter rule** on the IoT VLAN: pass TCP from purifier to HAOS IP:9090. Restrict the source to the IoT VLAN/purifier; never expose 9090 elsewhere. Set `allowed_macs` as well.
3. Keep the purifier's other traffic as you prefer (it can be blocked from the internet if relay is off).

## Wi-Fi setup
To (re)provision the purifier, put it in pairing mode (hold the Wi-Fi button until the LED blinks), join the open network `Airmega_400s` on a laptop, and run:

    curl -O https://raw.githubusercontent.com/metril/ha-coway/main/coway_bridge/app/coway_bridge/setup_cli.py
    python3 setup_cli.py --serial YOUR_SERIAL --ssid 'My SSID'

`--serial` is the serial number on the unit's label (also shown in the debug UI Status card once a unit has connected). The CLI prompts for the Wi-Fi password (or pass `--password`). Alternatively: `pip install "git+https://github.com/metril/ha-coway"` and run `coway-setup` with the same arguments. The debug UI's Setup card generates the command (without the password). Then rejoin your normal Wi-Fi.

## Cloud relay
With `cloud_relay: true` the app opens a TLS connection per purifier to `cloud_host`, forwards frames both ways (so IoCare keeps working), still decodes everything for HA, and stops acknowledging the purifier itself (the cloud does that). The bridge sends nothing to the purifier except HA commands and, if one is not confirmed, the read-back and resend that check it. HA commands are injected as `A1011QG`/`A1012QG` frames and only the acks matching those local commands are swallowed so the cloud never sees them. Purifier frames received before upstream connects are buffered (up to 50) and flushed on connect. On every (re)connect the purifier's hello (`A1000QM`) is replayed to the cloud first. Cloud silence is normal and never drops the link. If upstream drops, the app acknowledges the purifier's reports locally (like the cloud) and retries with exponential backoff (max 5 min). No IP is hardcoded; name resolution uses the HAOS resolver.

## Troubleshooting
**Commands stop working.** After some days the purifier can stop answering commands while its reports keep arriving. The cause is not known. The app checks every command (and asks the purifier for its state after 15 minutes without an answer) and reconnects it when it does not respond; the log says `stopped answering`. It does this at most once every 10 minutes.

To help find the cause, turn on `log_frames_to_file`. After such an event, use **Diagnostics** on the web UI's Diagnostics tab to download a zip with the frame logs and the last 3 `stuck-*.log` records. The files contain your purifier's MAC and serial number: do not post them publicly.

## Discovering new registers
Unknown registers are not published to HA; they are highlighted (`!`) in the debug UI register table and message log. To find a command register (e.g. filter reset): enable relay mode, trigger the action in the IoCare app, then find the cloud-to-purifier (`C→P`) `A1011QG` frame in the UI Frame log. Use **Download** to save a capture (`allframes.txt` format, one hex frame per line) for analysis.
