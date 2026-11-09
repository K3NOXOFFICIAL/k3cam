#!/usr/bin/env bash
# k3cam camera mic bridge: RTSP audio -> ffmpeg -> PipeWire pipe-source "k3cam_mic".
#   check   exit 0 only when K3CAM_MIC=camera in pi.env (systemd ExecCondition)
#   load    load module-pipe-source k3cam_mic (no-op when already loaded)
#   run     ffmpeg loop K3CAM_RTSP_URL -> fifo, restarts when ffmpeg exits
#   unload  unload only the module-pipe-source with source_name=k3cam_mic
set -u

ENV_FILE=${K3CAM_PI_ENV:-$HOME/.config/k3cam/pi.env}
SOURCE=k3cam_mic
FIFO=${XDG_RUNTIME_DIR:?XDG_RUNTIME_DIR not set}/k3cam_mic.fifo
RETRY_SEC=3

# Value of KEY in pi.env (same rules as k3cam_audio._parse; the file is never sourced).
env_get() {
    local line key val
    [ -r "$ENV_FILE" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line#"${line%%[![:space:]]*}"}
        case $line in '' | '#'*) continue ;; *=*) ;; *) continue ;; esac
        key=${line%%=*}
        key=${key%"${key##*[![:space:]]}"}
        [ "$key" = "$1" ] || continue
        val=${line#*=}
        val=${val#"${val%%[![:space:]]*}"}
        val=${val%"${val##*[![:space:]]}"}
        if [ ${#val} -ge 2 ]; then
            case $val in \"*\" | \'*\')
                [ "${val:0:1}" = "${val: -1}" ] && val=${val:1:${#val}-2} ;;
            esac
        fi
        printf '%s\n' "$val"
        return 0
    done <"$ENV_FILE"
}

# IDs of loaded module-pipe-source modules whose args hold the exact token
# source_name=k3cam_mic. PipeWire prints some module args over several lines,
# so a record starts only at "<id>\t<name>" and continuation lines belong to it.
module_ids() {
    pactl list short modules | awk -v want="source_name=$SOURCE" '
        function flush() { if (id != "" && name == "module-pipe-source" && hit) print id }
        /^[0-9]+\t[^ \t]+(\t|$)/ {
            flush()
            n = split($0, f, "\t"); id = f[1]; name = f[2]; hit = 0
            rest = ""; for (i = 3; i <= n; i++) rest = rest " " f[i]
            $0 = rest
        }
        { for (i = 1; i <= NF; i++) if ($i == want) hit = 1 }
        END { flush() }'
}

mask() { sed -u -E 's#(://[^/:@[:space:]]*:)[^@[:space:]]*@#\1***@#g'; }

cmd_check() {
    [ "$(env_get K3CAM_MIC)" = camera ]
}

cmd_load() {
    if [ -n "$(module_ids)" ]; then
        echo "k3cam-mic: $SOURCE already loaded"
        return 0
    fi
    pactl load-module module-pipe-source source_name="$SOURCE" file="$FIFO" \
        format=s16le rate=16000 channels=1 >/dev/null
}

cmd_unload() {
    local id rc=0
    for id in $(module_ids); do
        pactl unload-module "$id" || rc=1
    done
    return $rc
}

cmd_run() {
    local url child="" rc
    url=$(env_get K3CAM_RTSP_URL)
    if [ -z "$url" ]; then
        echo "k3cam-mic: K3CAM_RTSP_URL is empty in $ENV_FILE" >&2
        return 2
    fi
    local -a in_opts=(-re)
    case $url in rtsp://*) in_opts=(-rtsp_transport tcp) ;; esac
    trap '[ -n "$child" ] && kill "$child" 2>/dev/null; wait "$child" 2>/dev/null; exit 0' TERM INT
    while :; do
        ffmpeg -nostdin -y -hide_banner -loglevel error "${in_opts[@]}" -i "$url" \
            -vn -f s16le -ar 16000 -ac 1 "$FIFO" 2> >(mask >&2) &
        child=$!
        wait "$child"
        rc=$?
        child=""
        echo "k3cam-mic: ffmpeg exited ($rc), restarting in ${RETRY_SEC}s" >&2
        sleep "$RETRY_SEC" &
        child=$!
        wait "$child"
        child=""
    done
}

case ${1:-} in
check) cmd_check ;;
load) cmd_load ;;
run) cmd_run ;;
unload) cmd_unload ;;
*)
    echo "usage: ${0##*/} check|load|run|unload" >&2
    exit 64
    ;;
esac
