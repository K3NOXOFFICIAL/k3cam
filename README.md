# k3cam

Tapo C100 person alerts (Frigate 0.17 + Mosquitto + k3cam-guard) and an HA voice satellite
on the Pi. Contract: [docs/SPEC.md](docs/SPEC.md). Everything ships with DRY-RUN ON.

## Layout
- `compose.yaml`: project `k3cam` (frigate, mosquitto, guard; `sim` profile: mediamtx + ffmpeg feeder)
- `frigate/frigate.yml.tmpl` -> `./k3cam render` -> `frigate/frigate.rendered.yml` (gitignored)
- `mosquitto/mosquitto.conf`; hashed password file `secrets/mosquitto.passwd`
- `secrets/` (gitignored, 0600, only on k3server): `mqtt-{frigate,guard,ha}.env`, `go2rtc.env`, `camera.env`
- `guard/`, `ha/`, `pi/`, `sim/`: see their own docs

## CLI (`./k3cam`, python3 stdlib)
Runs on kenos-pc and acts on k3server `~/k3cam` over ssh (`K3CAM_HOST`, default `k3server`).
Code is rsynced (never `.env`, `secrets/`, the rendered config; nothing is deleted remotely).
`--local` (or running on k3server) acts on the current checkout.

| Command | Does |
| --- | --- |
| `init-secrets` | creates missing secrets (random, 0600) + `.env`; never overwrites; prints file names only |
| `set-camera <ip> <user>` | asks for the camera-account password (no echo, TTY only), writes `secrets/camera.env` |
| `render` | writes `frigate/frigate.rendered.yml` (camera password only as `{FRIGATE_CAM_PASS}`) |
| `up [--sim]` / `down` / `logs [-f] [service]` | docker compose wrappers on k3server |
| `test` | runs every `tests/`, `guard/tests`, `ha/tests`, `pi/tests` suite |

## Quick start
```
./k3cam init-secrets
./k3cam set-camera 192.168.178.11 <camera-account-user>
./k3cam up
```

## Ports (k3server)
| Port | Service | Exposure |
| --- | --- | --- |
| 8971 | Frigate UI/API (login) | LAN |
| 5000 | Frigate API, unauthenticated | 127.0.0.1 only (guard uses it on the internal network) |
| 8554 | go2rtc RTSP restream (user/pass from `secrets/go2rtc.env`) | LAN |
| 1883 | Mosquitto (password, no anonymous) | LAN |
| 1984, 8555 | go2rtc API / WebRTC | not published |

If the LAN cannot reach them, the firewall needs (run by Keno, not by any script):
`sudo ufw allow from 192.168.178.0/24 to any port 8971,8554,1883 proto tcp`

## First Frigate login
Frigate 0.17 prints a one-time `admin` password in its first-start log. Keno retrieves it himself
on k3server: `cd ~/k3cam && docker compose logs frigate | grep -i password`. Never paste it anywhere.

## Camera hookup (5 steps)
TODO (deliverable 6).

## Pi runbook
TODO (deliverable 6).

## Rollback
`./k3cam down` stops and removes the k3cam containers and networks only. Data stays in
`/mnt/FAST-RAID/k3cam/{frigate,mosquitto,guard}`; delete it by hand if wanted.

## Risks
TODO (deliverable 6, from docs/SPEC.md "Risks to carry into README").
