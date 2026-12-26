# Changelog

## 0.3.2
- Fix: after the app reconnects a purifier that stopped answering, the unconfirmed command is now really sent again. In 0.3.1 the app waited for a full register read, which a purifier that has just connected may not answer; it now also accepts the settings report.

## 0.3.1
- Fix: the app now notices when the purifier stops answering commands although it keeps sending reports, and reconnects it by itself (at most once every 10 minutes). Before, control from Home Assistant failed silently until the app was restarted. A command that was not confirmed is sent once more after the reconnect, if it is less than 2 minutes old.
- Why the purifier stops answering is not known yet: this release recovers from it and records what happened. It does not prevent it. See "Troubleshooting" in the docs.
- The app now acknowledges every kind of report from the purifier, not only the three it knew, in case a missing acknowledgement is the cause. Unknown messages are logged once per connection.
- The state shown in Home Assistant is corrected from the full register read after a reconnect.
- Web UI: a **Diagnostics** button on the Diagnostics tab downloads the records. Lines in `frames.log` now have timestamps.

## 0.3.0
- MQTT: one device discovery message replaces nine. Existing entities keep their unique IDs, entity IDs and history; the migration runs once, automatically. If the broker's ACL refuses `homeassistant/device/#`, the app logs a warning and keeps the old format. Home Assistant may log "conflicting MQTT discovery message" warnings once during the migration; they are harmless. Read "Going back to 0.2.x" in the docs before downgrading.
- MQTT: discovery is re-sent when Home Assistant announces it has started (`homeassistant/status`).
- Home Assistant device page: filter sensors are now diagnostic and Smart sensitivity is a configuration entity, so they move to those sections. The device shows its model name, model ID and serial number.
- One multi-arch image, `ghcr.io/metril/coway-bridge`, now signed.
- Watchdog support (turn on **Watchdog** on the app page), a custom AppArmor profile, option descriptions, an icon and a logo.

## 0.2.10
Bug fixes and lower memory use.

- Availability: a purifier that is no longer connected is now marked offline in Home Assistant when the app starts, instead of staying available after a crash or power cut.
- A garbled or forged message with a malformed MAC address is now refused; before, it could stop MQTT until the app was restarted.
- Another device using your purifier's MAC can no longer take over its connection while the purifier is reporting: the guard now lasts 90 s instead of 30 s. Reconnects from the same IP are accepted at once; if the purifier gets a new IP, it may have to wait up to 90 s.
- `allowed_macs` accepts `0008DC000001`, `00:08:DC:00:00:01`, `00-08-DC-00-00-01` or `0008.dc00.0001`, upper or lower case; spaces at the start or end are trimmed. Anything else, including spaces inside the address, is refused by Home Assistant when you save, and logged as an error at startup if it gets through. Check your entries before updating.
- MQTT: retained commands are ignored, so an old command is no longer replayed to the purifier on every reconnect. An invalid command (such as an infinite fan speed) is logged and no longer disconnects the app from the broker.
- MQTT: a `mqtt_base_topic` containing `/` now works; before, every command was silently ignored.
- MQTT: if Home Assistant's MQTT broker is not ready when the app starts, the app keeps looking for it instead of staying without MQTT until restarted.
- Cloud relay: a command the purifier never confirmed no longer disturbs how later confirmations are matched, and the app does less work while the cloud is unreachable.
- A large burst of messages from the purifier no longer stalls the app.
- Web UI: a purifier is shown offline at the same moment as in Home Assistant (after 150 s of silence, not 60 s), so controls no longer grey out between reports. Retry now goes to the purifier the command was meant for, even if you have selected another. The correct app version is reported.
- Less memory used and a smaller download. The app now installs tested, fixed versions of its components.

## 0.2.9
- The HA fan now uses the purifier's real 3 speeds (`speed_range_min` 1, `speed_range_max` 3): HA shows 33 / 67 / 100 % in 3 steps instead of a 1-100 % slider. The bridge publishes and accepts the raw speed 1-3 on the percentage topics (0 = off); `fan.set_percentage` with 33 / 66 / 100 keeps working.

## 0.2.8
- Home Assistant values are properly capitalized: fan presets `Smart` / `Bedtime` / `Manual`, Bedtime timer `Off` / `1 hour` / `2 hours` / `4 hours` / `8 hours`, Smart sensitivity `Low` / `Medium` / `High` (matching the web UI). Commands still accept the old lowercase values, but HA itself only offers the new options, so update automations that set a preset, timer or sensitivity by name.

## 0.2.7
- The purifier light is now a Home Assistant `light` entity (was a `switch`). Update any automations that referenced `switch.airmega_400s_light` to the new `light.` entity.

## 0.2.6
- Protocol correction, based on a real purifier-to-cloud capture: the purifier pushes sensor reports (`A1020RM`, about every 60 s) and settings reports (`A1010RM`, on change) by itself, and the cloud only acknowledges each with the matching `SG`. `SG` is an ack, not a poll, and the cloud is otherwise silent (minutes of silence are normal).
- Fix: with the cloud relay, cloud silence no longer counts as a stalled upstream. Previously 30 s without a cloud frame made the bridge resume local polling alongside the cloud. Now only socket errors, EOF or a stalled writer mean upstream is down.
- Fix: on every upstream (re)connect the cloud first receives the purifier's original hello (`A1000QM`), then any buffered frames.
- With upstream up the bridge sends nothing to the purifier except your commands and requested snapshots (no local acks, no initial snapshot). If upstream goes down it acks the purifier's reports itself (like the cloud) immediately, and stops when upstream returns.
- Without the relay (or while upstream is down) the 10 s poll loop is gone: each purifier hello/report is acknowledged once, plus one initial snapshot on connect. The purifier-offline timeout is now 150 s (it pushes every 60 s).
- Web UI: `SG` frames are titled "Acknowledged" (e.g. "ack of sensor report"); poll wording removed.

## 0.2.5
- Fix: the web UI Cloud and MQTT pills and the Connections card now update immediately when the Coway cloud link or MQTT connection changes (new `connections` live message), instead of staying stale until another full refresh.
- Cloud pill shows a neutral "Cloud: on · waiting for purifier" when forwarding is enabled but no purifier is connected; yellow "Cloud: connecting" is only for an actual connection attempt.

## 0.2.4
- Fix: sensitivity register 000A mapping was reversed. Correct: 1 = sensitive (High), 2 = moderate (Medium), 3 = insensitive (Low). Existing HA automations that set the sensitivity select by name now write the right value.
- The off timer only works in Bedtime mode: the web UI shows the Off timer row only in Bedtime, and the HA select is renamed "Bedtime timer" and is unavailable unless the purifier is on and in Bedtime mode. Entity keys and unique IDs are unchanged. HA "Sensitivity" is renamed "Smart sensitivity" (settable in any mode).
- Timer commands in the wrong mode are rejected: web API returns 409 with a message; MQTT logs a warning, ignores the command and republishes state so HA reverts.
- Fix: a slow, unreachable, hanging or flapping Coway cloud can no longer affect the local bridge. Purifier frames are forwarded upstream through a bounded queue (oldest dropped with a warning) written by a separate task with a write timeout, so a stalled upstream never blocks the purifier session, commands, acks, MQTT or polling. Connect/TLS handshake are time-limited, relay errors never reach the session, and local polling resumes immediately whenever upstream is down, stalled or silent for 30 s.
- Web UI: Diagnostics message log rows use a fixed-column grid (time, direction, title, summary, code) so columns and vertical alignment stay consistent; compact on narrow screens.

## 0.2.3
- Unknown registers (`reg_XXXX` / `sreg_XXXX`) are no longer published to HA; they stay in the web UI register table and message log.
- New optional `mqtt_base_topic` (default `coway_bridge`, unchanged from 0.2.2).
- Entity keys renamed: `lux` to `light_sensor`, `prefilter` to `pre_filter`, `hepa` to `max2_filter` (discovery topics, unique IDs, state JSON).
- HA identifiers renamed from `coway_<mac>` to `airmega_400s_<mac>` (discovery node, unique IDs, device identifiers).
- **Upgrade note:** the base topic is unchanged, but discovery topics, unique IDs and entity keys changed. Delete the old Airmega device in HA (Settings, Devices & services, MQTT, INFO, three-dot menu, Delete) before or after updating. Old retained discovery under `homeassistant/*/coway_<mac>/` is cleared by deleting the device. Automations and dashboards must be re-pointed to the new entities.

## 0.2.2
- Fan entity gets an air-purifier icon.
- Availability robustness on shared brokers: retained `status` and per-purifier `online` are re-published every 5 minutes; shutdown marks offline only purifiers connected to this bridge, so one bridge stopping no longer marks another's devices offline.

## 0.2.1
- MQTT broker auto-discovery via the HA Supervisor (`mqtt:want`): leave `mqtt_host` empty to use the broker from an installed MQTT app. Explicit options still win.
- No broker configured: clear error in the log and UI; the purifier server and web UI keep running.

## 0.2.0
- Redesigned web UI: Device, Diagnostics and Setup tabs; light/dark; mobile layout; tooltips; plain-language message log.
- AQI (US EPA, from 5-minute mean PM10) in the UI and as an HA sensor.
- New commands: mode, timer, sensitivity (shared mapping for UI and MQTT).
- HA device renamed "Airmega 400S"; entity IDs derived by HA (e.g. sensor.airmega_400s_pm10); "Light sensor" and "Max2 filter" names.
- Connections card: MQTT and Coway cloud forwarding status.
- Discovery publish logged at INFO.

## 0.1.1

- Fix: server certificate is now SHA1-signed (generated with the `openssl` CLI); the purifier's old TLS stack rejects SHA256-signed certs. Existing non-SHA1 certs are regenerated.
- TLS handshake failures and connection errors on the purifier listener are logged at WARNING with the peer IP; purifier connect/disconnect are logged at INFO.
- MQTT: refused subscriptions (e.g. not authorized) are logged as ERROR and trigger a reconnect with exponential backoff (max 60s); publishes use QoS 1 and refused publishes are logged once per topic.
- Fix: SIGTERM now shuts the app down within a few seconds.
