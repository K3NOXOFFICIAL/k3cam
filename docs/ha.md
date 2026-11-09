# k3cam: Home Assistant side

Files in `ha/`:
- `automations/k3cam_person_alert.json`: Frigate `frigate/events` (type `new`, label `person`, camera `bedroom`) while `zone.home` has been below 1 for 5 min, `switch.k3cam_alerts_enabled` is on and the automation has not run in the last 5 min. A `choose` inside the actions decides the path. The real path runs only when `states('switch.k3cam_dry_run') == 'off'`: it pushes to Keno's phones with the snapshot `/api/camera_proxy/camera.k3cam_last_snapshot`, turns the lights on and publishes `k3cam/incident`. Every other state (`on`, `unknown`, `unavailable`) takes the dry-run path: a persistent notification "[DRY-RUN] person at bedroom" plus `k3cam/incident`. The light and phone lists are the `variables` at the top of the file.
- `automations/k3cam_export_done.json`: a persistent notification when `k3cam/export/status` reports `saved` or `error`.
- `apply.py`: installs both automations (stdlib only, runs on kenos-pc).

## Apply

Prerequisites: the stack runs on k3server (Mosquitto on 1883), `~/k3cam/secrets/mqtt-ha.env` exists there, and `ssh k3server` works without a prompt.

```sh
cd ~/k3cam
python3 ha/apply.py --dry                          # plan only: GET requests, changes nothing
python3 ha/apply.py --broker 192.168.178.7:1883    # apply
```

`apply.py` reads `HA_URL`/`HA_TOKEN` from `~/.config/home-assistant/ha.env`. The token and the MQTT password are kept in memory and redacted from all output. The steps run in this order:
1. It reads the live services, states and config entries. Lights and `notify.*` services that do not exist are dropped from the posted copy and listed as "skipped".
2. It checks every input first: the backup service exists, `--broker` is given when needed, and the MQTT credentials are readable via `ssh k3server cat ~/k3cam/secrets/mqtt-ha.env`.
3. It runs a backup with `backup.create_automatic` (found in `GET /api/services` on HA 2026.11.0). It waits until `sensor.backup_backup_manager_state` is `idle` and `sensor.backup_last_successful_automatic_backup` has advanced. If the backup fails or the manager is busy, it aborts before any other change. `--no-backup` skips this step. Expect it to block about as long as the nightly backup: on 2026-11-09 that run took about 50 min (02:00 to 02:50), so a quiet terminal does not mean it hung. The backup uses HA's automatic-backup settings (locations, retention), so it counts as one of the automatic backups.
4. If HA has no MQTT entry, it creates one through the REST config flow: handler `mqtt`, menu step `broker`, then the broker form with user `ha`. The new `entry_id` is recorded in `ha/.applied.json` (gitignored). An existing MQTT entry is never touched.
5. It POSTs both automations to `/api/config/automation/config/k3cam_*`, then calls `automation.reload`.

Broker address: k3server's LAN IP is `192.168.178.7`, the same address HA is reached on. The HAOS VM runs on k3server behind `virbr-haos` (192.168.123.0/24, host side `192.168.123.1`). If the entry does not connect, check from the HA side which of the two addresses reaches 1883. Never edit the firewall yourself. If 1883 is blocked, Keno runs for example `sudo ufw allow from 192.168.123.0/24 to any port 1883 proto tcp` (VM network) or the same with `192.168.178.0/24` (LAN).

Remove: `python3 ha/apply.py --remove` (also takes `--dry` and `--no-backup`). It takes a backup first, then deletes only automations whose id starts with `k3cam_`, and the MQTT entry only if its id is recorded in `ha/.applied.json` and still exists. It never deletes an MQTT entry it did not create.

## Safe test procedure (dry-run on)

`zone.home` is normally 1 while Keno is home, so the live test skips the conditions. The presence, cooldown and alerts-enabled conditions are covered by `ha/tests/test_automations.py`.

1. Check that `switch.k3cam_dry_run` is `on`. If it is `off`, the next step sends REAL pushes and switches the lights on.
2. Developer tools -> Actions: `automation.trigger`, entity `automation.k3cam_person_alert`, `skip_condition: true`.
3. Expect the persistent notification "[DRY-RUN] person at bedroom", and on `k3cam/incident` a JSON with `camera: bedroom`, `event_id: manual-<epoch>`, `ts: <now>`, `reason: person`. The guard then exports a clip, and `k3cam_export_done` shows "k3cam export saved" (or "error").
4. A manual run updates `last_triggered`, so a real person event in the next 5 min is suppressed by the cooldown.

Only Keno turns `switch.k3cam_dry_run` off.

## Phones

The configured phones are `notify.mobile_app_s25_ultra_von_keno`, `notify.mobile_app_iphone_12_von_keno` and `notify.mobile_app_s22u`. HA also has `notify.mobile_app_samsung_s22_ultra`. Its tracker `device_tracker.samsung_s22_ultra` belongs to `person.main_home`, but it is NOT configured, because it may be a second registration of the same S22. Add it to `variables.phones` if Keno wants it. Hanna's and Nils' devices are never used.

## Existing tplink entry "Tapo C100 C100"

Read-only listing, taken 2026-11-09 from `GET /api/states` and matched on the `main_room_tapo_c100` id / "Tapo C100" name. REST has no entity-registry GET, so disabled entities are not shown. All entities were `unavailable` at the time.

| entity | name |
|---|---|
| `camera.main_room_tapo_c100_live_view` | Tapo C100 Live view |
| `switch.main_room_tapo_c100` | Tapo C100 (device switch, likely privacy mode) |
| `switch.main_room_tapo_c100_led` | Tapo C100 LED |
| `switch.main_room_tapo_c100_motion_detection` | Tapo C100 Motion detection |
| `switch.main_room_tapo_c100_person_detection` | Tapo C100 Person detection |
| `switch.main_room_tapo_c100_baby_cry_detection` | Tapo C100 Baby cry detection |
| `switch.main_room_tapo_c100_tamper_detection` | Tapo C100 Tamper detection |
| `sensor.main_room_tapo_c100_signal_level` | Tapo C100 Signal level |

Privacy mode and the siren (no siren entity was found) are out of scope: k3cam does not duplicate them. It never reads the camera password from this entry. The tplink live view is the second direct RTSP client of the camera. If the camera drops a stream after `up`, stop that live view first (see README).
