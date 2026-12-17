# k3cam

Tapo C100 person alerts (Frigate 0.17 + Mosquitto + k3cam-guard) and an HA voice satellite
on the Pi. Contract: [docs/SPEC.md](docs/SPEC.md). Everything ships with DRY-RUN ON.

## Layout
- `compose.yaml`: project `k3cam` (frigate, mosquitto, guard; `sim` profile: mediamtx + ffmpeg feeder)
- `frigate/frigate.yml.tmpl` -> `./k3cam render` -> `frigate/frigate.rendered.yml` (gitignored)
- `mosquitto/mosquitto.conf`; hashed password file `secrets/mosquitto.passwd`
- `secrets/` (gitignored, 0600, only on the host): `mqtt-{frigate,guard,ha}.env`, `go2rtc.env`, `camera.env`
- `guard/`, `ha/`, `pi/`, `sim/`: see their own docs

## CLI (`./k3cam`, python3 stdlib)
Runs on kenos-pc and acts on the host `~/k3cam` over ssh (`K3CAM_HOST`, default `the host`).
Code is rsynced (never `.env`, `secrets/`, the rendered config; nothing is deleted remotely).
`--local` (or running on the host) acts on the current checkout.

| Command | Does |
| --- | --- |
| `init-secrets` | creates missing secrets (random, 0600) + `.env`; never overwrites; prints file names only |
| `set-camera <ip> <user>` | asks for the camera-account password (no echo, TTY only), writes `secrets/camera.env` |
| `render` | writes `frigate/frigate.rendered.yml` (camera password only as `{FRIGATE_CAM_PASS}`) |
| `up [--sim]` / `down` / `logs [-f] [service]` | docker compose wrappers on the host |
| `test` | runs every `tests/`, `guard/tests`, `ha/tests`, `pi/tests` suite |

## Ports (the host)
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
on the host, reading it on screen only and never pasting it anywhere:
`cd ~/k3cam && ./k3cam logs frigate | grep -i password` (or `docker compose logs frigate | grep -i password`).
Change it in the UI right after the first login.

## Camera hookup (5 steps)
The camera is at `192.168.178.11` (MAC `58:d8:12:97:e8:16`, already paired).

1. **Tapo app**: set up the camera, then Camera Settings -> Advanced -> Camera Account and create
   the RTSP account (user + password).
2. **DHCP reservation** on the router so `192.168.178.11` stays with that MAC.
3. **Secrets and camera** on the host. `set-camera` reads the password with no echo and needs a
   TTY, so Keno runs it in his OWN terminal, not through a script or agent:
   ```
   ssh -t the host '~/k3cam/k3cam set-camera 192.168.178.11 <camera-account-user>'
   ./k3cam init-secrets
   ./k3cam render
   ./k3cam up
   ```
4. **Frigate UI** at `https://the host:8971`. Log in as `admin` with the one-time password from the
   first-start log (see "First Frigate login"), draw the motion/object masks (timestamp overlay,
   windows), and set a new admin password.
5. **Home Assistant**: `python3 ha/apply.py --broker 192.168.178.7:1883` (fallback broker
   `192.168.123.1`, the VM-side address; details in [docs/ha.md](docs/ha.md)). It starts an HA backup
   first, which takes about 50 min; a quiet terminal does not mean it hung.

Pi voice satellite: install per [docs/pi.md](docs/pi.md).

The guard's dry-run switch stays ON (nothing is exported or deleted) until Keno turns it off himself.

## Rollback
- Stack: `./k3cam down` stops and removes the k3cam containers and networks only. Data stays in
  `/mnt/FAST-RAID/k3cam/{frigate,mosquitto,guard}`; delete it by hand if wanted.
- Home Assistant: `python3 ha/apply.py --remove` (backs up first, removes only `k3cam_*` automations
  and the MQTT entry it created).
- Pi: `systemctl --user disable --now k3cam-lva k3cam-mic` (full steps in [docs/pi.md](docs/pi.md)).

## Risks
- The camera mic is G.711 at 8 kHz: speech and wake-word detection are weaker than with a 16 kHz mic.
- The camera allows only a few concurrent streams. go2rtc is the single client, but HA's tplink
  live view opens its own stream; watching it may starve the restream.
- The phone snapshot in alerts needs HA remote access (Nabu Casa or equivalent); without it the
  link does not open away from home.
- Docker images land on the root disk; recordings and exports live on the RAID0 `/mnt/FAST-RAID`
  (striped, no redundancy: a disk loss loses all recordings).
- the host IO pressure: do not pull images or run docker while `/proc/pressure/io` `full avg10`
  is above 20.
- Other details: [docs/SPEC.md](docs/SPEC.md).

Docs: [docs/ha.md](docs/ha.md), [docs/pi.md](docs/pi.md).
