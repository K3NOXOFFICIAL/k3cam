# k3cam on the Raspberry Pi

The Pi runs Linux Voice Assistant (LVA, OHF-Voice, tag `v1.1.18`) as an ESPHome voice
satellite for Home Assistant. Its microphone is either the bedroom camera's audio
(`k3cam_mic`, fed from go2rtc on the host) or the Pi's own mic. Its speaker is the
3.5 mm jack, a Bluetooth speaker, a USB sound card or the PipeWire default.

```
go2rtc rtsp://the host:8554/bedroom_audio -> k3cam-mic.service (ffmpeg) -> fifo
  -> PipeWire module-pipe-source "k3cam_mic" -> k3cam-lva.service (LVA) -> HA Assist
```

## Install

On the Pi, as the desktop user (needs sudo for apt and linger), from a checkout of this repo:

```sh
pi/install-pi.sh
```

It is idempotent; re-run it to update. It:

- installs the apt packages (PipeWire/pulse tools, ffmpeg, bluez, LVA build deps);
- clones LVA `v1.1.18` to `~/linux-voice-assistant` and runs its `script/setup` (Python >= 3.11);
- installs `k3cam-mic.sh`, `k3cam-audio`, `k3cam_audio.py` and `pi.env.example` to `~/.local/bin`;
- creates `~/.config/k3cam/pi.env` from `pi.env.example` only if it is missing (dir 0700, file 0600);
- installs `k3cam-mic.service` and `k3cam-lva.service` to `~/.config/systemd/user`,
  enables linger, reloads, enables and restarts both units.

Then put the go2rtc credentials into `K3CAM_RTSP_URL` in `~/.config/k3cam/pi.env` and run
`k3cam-audio doctor`. Add the satellite in Home Assistant (ESPHome integration, it is
discovered over mDNS). The wake word is `okay_nabu`.

### The Pi must resolve `the host`

`K3CAM_RTSP_URL` points at `the host:8554`. Check `getent hosts the host` on the Pi. If it
prints nothing, add the host's LAN address to `/etc/hosts`, or put the address straight into
the URL. Without it the mic unit keeps restarting ffmpeg and logs a connection error.

## Units

| Unit | What it does |
|------|--------------|
| `k3cam-mic.service` | `ExecCondition` skips it unless `K3CAM_MIC=camera`. `load` creates the `k3cam_mic` pipe-source, `run` loops ffmpeg from `K3CAM_RTSP_URL` into its fifo (TCP for `rtsp://`), `unload` removes only that module on stop. The password in the URL is masked in the log. |
| `k3cam-lva.service` | Runs `k3cam-audio run-lva` in `~/linux-voice-assistant`. It `Wants=`/`After=` the mic unit but does not bind to it, so LVA keeps running with `K3CAM_MIC=local` or while the camera is down. |

Logs: `journalctl --user -u k3cam-mic -u k3cam-lva -f`.

## Pair a Bluetooth speaker

Put the speaker in pairing mode, then:

```sh
bluetoothctl --timeout 20 scan on      # note the speaker's MAC
k3cam-audio pair AA:BB:CC:DD:EE:FF     # pair + trust + connect, stores K3CAM_BT_MAC
k3cam-audio set-output bluetooth
```

`pair` only works on a device BlueZ has seen, so run the `scan on` line first (keep the speaker
in pairing mode until `pair` finishes). Being trusted, the speaker reconnects after a reboot. If
the sink does not appear, check `pactl list short sinks | grep bluez` and that `libspa-0.2-bluetooth` is installed.

## Switch output or mic

```sh
k3cam-audio set-output jack|bluetooth|usb|default
k3cam-audio set-mic camera|local
k3cam-audio doctor
```

`set-output` resolves the PipeWire sink, writes it to `K3CAM_OUTPUT_DEVICE` and restarts
`k3cam-lva`. `set-mic` restarts both units; with `local` LVA uses the Pi's default source (never
`k3cam_mic` or a monitor), and `k3cam-mic.service` is skipped by its condition.

`doctor` probes the camera stream with `ffprobe -timeout`, which needs ffmpeg >= 5 (Raspberry
Pi OS bookworm ships 5.1). On older ffmpeg that probe fails although the stream may be fine.

## Camera mic quality (G.711, 8 kHz)

The camera sends G.711 audio at 8 kHz, so the usable band ends near 3.4-4 kHz. `k3cam-mic`
upsamples it to the 16 kHz mono that LVA expects, but adds no detail above 4 kHz. Wake-word
and speech recognition work worse than with a real 16 kHz mic, mostly from across the room.
If `okay_nabu` is missed often, use `k3cam-audio set-mic local` with a USB mic on the Pi.

## ps visibility

While `k3cam-mic.service` runs, the RTSP URL including the go2rtc password is visible in `ps` and
`/proc/<pid>/cmdline` on the Pi (ffmpeg has no option to read credentials from a file). Accept this
on a single-user Pi, or mount `/proc` with `hidepid=2` so other users cannot see it.

## pi.env contract

`~/.config/k3cam/pi.env` holds `KEY=value` lines and is never sourced by the shell scripts.
The keys from SPEC.md are `K3CAM_RTSP_URL`, `K3CAM_MIC`, `K3CAM_OUTPUT`, `K3CAM_BT_MAC` and
`K3CAM_WAKE_WORD`. The Pi adds one key to that contract:

- `K3CAM_OUTPUT_DEVICE`: the resolved LVA `--audio-output-device` (for example
  `pulse/bluez_output.AA_BB_CC_DD_EE_FF.1`, or `pulse` for `default`). `k3cam-audio set-output`
  writes it; nobody edits it by hand.

`K3CAM_PI_ENV` overrides the path for `k3cam-mic.sh` (used by the tests).

## Rollback

```sh
systemctl --user disable --now k3cam-lva.service k3cam-mic.service
rm ~/.config/systemd/user/k3cam-lva.service ~/.config/systemd/user/k3cam-mic.service
systemctl --user daemon-reload
rm ~/.local/bin/k3cam-mic.sh ~/.local/bin/k3cam-audio ~/.local/bin/k3cam_audio.py ~/.local/bin/pi.env.example
rm -r ~/linux-voice-assistant          # optional
rm -r ~/.config/k3cam                  # optional: holds the go2rtc password
sudo loginctl disable-linger "$USER"   # only if nothing else needs linger
```

Stopping `k3cam-mic.service` already removes the `k3cam_mic` source. The apt packages stay
installed. Remove the satellite in Home Assistant under the ESPHome integration.

## Tests

- `shellcheck pi/*.sh pi/tests/*.sh`
- `pi/tests/g3_mic_bridge.sh` (desktop PipeWire, no Pi needed): checks the module parser with a
  fake `pactl`, then pushes a 1 kHz 8 kHz mu-law WAV through the real `k3cam-mic.sh` into
  `parec -d k3cam_mic` and checks the tone with a Goertzel filter. It uses a scratch `pi.env`,
  refuses to run if `k3cam_mic` already exists, unloads its module on any exit, and fails if
  the default sink or source changed.
