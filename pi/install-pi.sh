#!/usr/bin/env bash
# k3cam Pi installer (Raspberry Pi OS / Debian, run as the desktop user, idempotent).
# Installs deps, Linux Voice Assistant, the k3cam scripts and the user units.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
LVA_REPO=https://github.com/OHF-Voice/linux-voice-assistant
LVA_TAG=v1.1.18
LVA_DIR=$HOME/linux-voice-assistant
BIN=$HOME/.local/bin
UNITS=$HOME/.config/systemd/user
CONF_DIR=$HOME/.config/k3cam

APT_PACKAGES=(
    avahi-utils pulseaudio-utils alsa-utils pipewire-bin pipewire-alsa pipewire-pulse
    build-essential libmpv-dev libasound2-plugins python3-venv python3-dev ffmpeg
    bluez libspa-0.2-bluetooth
)

log() { printf '==> %s\n' "$*"; }

log "apt packages"
sudo apt-get update
sudo apt-get install -y "${APT_PACKAGES[@]}"

log "Python >= 3.11"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    { echo "Python >= 3.11 required (found $(python3 -V 2>&1))" >&2; exit 1; }

log "Linux Voice Assistant $LVA_TAG -> $LVA_DIR"
if [ -d "$LVA_DIR/.git" ]; then
    git -C "$LVA_DIR" fetch --depth 1 origin tag "$LVA_TAG"
    git -C "$LVA_DIR" -c advice.detachedHead=false checkout -q "$LVA_TAG"
else
    git -c advice.detachedHead=false clone --depth 1 --branch "$LVA_TAG" "$LVA_REPO" "$LVA_DIR"
fi
(cd "$LVA_DIR" && script/setup)

log "k3cam scripts -> $BIN"
# k3cam_audio.py finds pi.env.example in its own directory, so they stay together.
install -d "$BIN"
install -m 0755 "$HERE/k3cam-mic.sh" "$HERE/k3cam-audio" "$BIN/"
install -m 0644 "$HERE/k3cam_audio.py" "$HERE/pi.env.example" "$BIN/"

log "config $CONF_DIR/pi.env"
install -d -m 0700 "$CONF_DIR"
chmod 0700 "$CONF_DIR"
if [ ! -e "$CONF_DIR/pi.env" ]; then
    install -m 0600 "$HERE/pi.env.example" "$CONF_DIR/pi.env"
    echo "    created from pi.env.example: set K3CAM_RTSP_URL before the mic works"
else
    chmod 0600 "$CONF_DIR/pi.env"
    echo "    kept existing pi.env"
fi

log "user units -> $UNITS"
install -d "$UNITS"
install -m 0644 "$HERE/systemd/k3cam-mic.service" "$HERE/systemd/k3cam-lva.service" "$UNITS/"

log "linger (user services run without a login)"
sudo loginctl enable-linger "$USER"

log "enable units"
systemctl --user daemon-reload
systemctl --user enable k3cam-mic.service k3cam-lva.service
systemctl --user restart k3cam-mic.service k3cam-lva.service

log "done; check with: k3cam-audio doctor"
