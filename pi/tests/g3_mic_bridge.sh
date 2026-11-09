#!/usr/bin/env bash
# G3: k3cam-mic.sh end to end on a desktop PipeWire (kenos-pc), plus its module parser.
#  1. parser: fake pactl replays a multi-line `pactl list short modules`; unload must hit
#     only the exact source_name=k3cam_mic pipe-source.
#  2. bridge: 1 kHz 8 kHz mu-law WAV (G.711, like the camera) -> real k3cam-mic.sh load/run
#     -> `parec -d k3cam_mic` -> Goertzel must find ~1 kHz.
# Safety: never touches pi.env (scratch K3CAM_PI_ENV), aborts if k3cam_mic already exists,
# unloads its module on any exit, asserts default sink/source unchanged and module gone.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
MIC=$HERE/../k3cam-mic.sh
SCRATCH=$HERE/../.scratch/g3
mkdir -p "$SCRATCH"
rm -f "$SCRATCH"/*.raw "$SCRATCH"/*.wav "$SCRATCH"/*.log "$SCRATCH"/*.env "$SCRATCH"/calls

fail() { echo "G3 FAIL: $*" >&2; exit 1; }

# ---- 1. parser ---------------------------------------------------------------------
FAKE=$SCRATCH/fakebin
mkdir -p "$FAKE"
cat >"$SCRATCH/modules.txt" <<'EOF'
1	libpipewire-module-rt	{
            nice.level    = -11
            #source_name=k3cam_mic
        }
20	libpipewire-module-link-factory	{
	source_name=k3cam_mic
	}
536870913	module-pipe-source	source_name=k3cam_mic2 file=/run/user/1000/x.fifo
536870914	module-pipe-source	source_name=k3cam_mic_old file=/run/user/1000/y.fifo
536870915	module-null-sink	sink_name=k3cam_mic
536870916	module-pipe-source	source_name=k3cam_mic file=/run/user/1000/k3cam_mic.fifo format=s16le rate=16000 channels=1
536870917	module-pipe-source	source_name="k3cam_mic file=/tmp/q"
EOF
cat >"$FAKE/pactl" <<EOF
#!/usr/bin/env bash
case "\$1 \${2:-}" in
"list short") cat "$SCRATCH/modules.txt" ;;
"unload-module "*) echo "unload \$2" >>"$SCRATCH/calls" ;;
*) echo "fake pactl: unexpected \$*" >&2; exit 1 ;;
esac
EOF
chmod +x "$FAKE/pactl"
: >"$SCRATCH/calls"
PATH=$FAKE:$PATH "$MIC" unload
calls=$(cat "$SCRATCH/calls")
[ "$calls" = "unload 536870916" ] || fail "parser unloaded [${calls//$'\n'/, }], want [unload 536870916]"
echo "G3 parser ok: unload hit only module 536870916"

# ---- 2. bridge on the live PipeWire --------------------------------------------------
for t in pactl parec ffmpeg python3; do command -v "$t" >/dev/null || fail "$t missing"; done
SINK0=$(pactl get-default-sink)
SOURCE0=$(pactl get-default-source)
echo "G3 defaults: sink=$SINK0 source=$SOURCE0"

has_module() { pactl list short modules | grep -Eq "(^|[[:space:]])source_name=k3cam_mic([[:space:]]|$)"; }
has_module && fail "a k3cam_mic module is already loaded; not touching it"

ENV=$SCRATCH/pi.env
WAV=$SCRATCH/tone.wav
RAW=$SCRATCH/rec.raw
ffmpeg -nostdin -y -hide_banner -loglevel error -f lavfi -i "sine=frequency=1000:sample_rate=8000:duration=6" \
    -c:a pcm_mulaw -ar 8000 -ac 1 "$WAV"
printf 'K3CAM_MIC=camera\nK3CAM_RTSP_URL=%s\n' "$WAV" >"$ENV"
export K3CAM_PI_ENV=$ENV

run_pid="" parec_pid="" cleaned=""
cleanup() {
    [ -n "$cleaned" ] && return 0
    cleaned=1
    [ -n "$parec_pid" ] && kill "$parec_pid" 2>/dev/null || true
    [ -n "$run_pid" ] && kill "$run_pid" 2>/dev/null || true
    wait 2>/dev/null || true
    "$MIC" unload || true
    if has_module; then echo "G3 FAIL: k3cam_mic module still loaded after unload" >&2; return 1; fi
    if [ "$(pactl get-default-sink)" != "$SINK0" ] || [ "$(pactl get-default-source)" != "$SOURCE0" ]; then
        pactl set-default-sink "$SINK0"; pactl set-default-source "$SOURCE0"
        echo "G3 FAIL: defaults changed (restored)" >&2; return 1
    fi
}
trap 'cleanup || exit 1' EXIT
trap 'exit 130' INT TERM

"$MIC" check || fail "check refused K3CAM_MIC=camera"
"$MIC" load
"$MIC" load | grep -q "already loaded" || fail "second load did not detect the module"
for _ in $(seq 50); do pactl list short sources | cut -f2 | grep -qx k3cam_mic && break; sleep 0.1; done
pactl list short sources | cut -f2 | grep -qx k3cam_mic || fail "source k3cam_mic did not appear"
[ "$(pactl get-default-sink)" = "$SINK0" ] || fail "default sink changed after load"
[ "$(pactl get-default-source)" = "$SOURCE0" ] || fail "default source changed after load"

parec -d k3cam_mic --raw --format=s16le --rate=16000 --channels=1 >"$RAW" &
parec_pid=$!
"$MIC" run 2>"$SCRATCH/run.log" &
run_pid=$!
sleep 4
ff_pid=$(pgrep -P "$run_pid" -x ffmpeg || true)
[ -n "$ff_pid" ] || fail "run has no ffmpeg child"
kill -TERM "$run_pid"
for _ in $(seq 30); do kill -0 "$run_pid" 2>/dev/null || break; sleep 0.1; done
kill -0 "$run_pid" 2>/dev/null && fail "run ignored TERM"
kill -0 "$ff_pid" 2>/dev/null && fail "run left ffmpeg $ff_pid behind"
run_pid=""
kill "$parec_pid"; wait "$parec_pid" 2>/dev/null || true
parec_pid=""

python3 -I - "$RAW" <<'EOF' || fail "tone check failed"
import array, math, sys
data = array.array("h", open(sys.argv[1], "rb").read())
rate = 16000
data = data[rate // 2:]                       # skip the first 0.5 s
if len(data) < rate:
    sys.exit(f"only {len(data)} samples recorded")
# loudest 1 s window (the pipe-source is silent until ffmpeg writes)
win = rate
best = max(range(0, len(data) - win + 1, rate // 4),
           key=lambda i: sum(x * x for x in data[i:i + win:8]))
x = data[best:best + win]
rms = math.sqrt(sum(v * v for v in x) / len(x))
def goertzel(f):
    c = 2 * math.cos(2 * math.pi * f / rate)
    s1 = s2 = 0.0
    for v in x:
        s1, s2 = v + c * s1 - s2, s1
    return s1 * s1 + s2 * s2 - c * s1 * s2
p = {f: goertzel(f) for f in (600, 1000, 1500, 2000, 3000)}
peak = max(range(100, 4001, 50), key=goertzel)
print(f"G3 tone: rms={rms:.0f} peak={peak} Hz ratio1k/600={p[1000]/p[600]:.0f} "
      f"ratio1k/1500={p[1000]/p[1500]:.0f}")
if rms < 300:
    sys.exit("recording is silent")
if abs(peak - 1000) > 50 or any(p[1000] < 10 * p[f] for f in p if f != 1000):
    sys.exit("1 kHz is not the dominant tone")
EOF

grep -q . "$SCRATCH/run.log" && { echo "run.log:"; cat "$SCRATCH/run.log"; }
cleanup || exit 1
trap - EXIT
echo "G3 PASS"
