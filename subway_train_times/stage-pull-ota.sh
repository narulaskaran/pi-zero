#!/bin/bash
#
# Pull-OTA Staging Script for reTerminal E1001 Subway Display
#
# Syncs reterminal-sketch.ino.example -> local reterminal-sketch.ino (preserving
# Wi-Fi credentials and Pi URL), compiles via arduino-cli, computes the MD5, and
# atomically stages reterminal.bin + metadata.json on the Raspberry Pi so the
# reTerminal pulls the update automatically on its next wake.
#
# ⚠️  Requires laptop/desktop or Pi 3/4/5 RAM (NOT Raspberry Pi Zero 512MB).
#
# Usage:
#   ./stage-pull-ota.sh [options] <pi_ssh_target>
#
# Options:
#   --no-sync            Compile local reterminal-sketch.ino as-is (skip template sync)
#   --sketch-dir <dir>   Local sketch directory (default: <script_dir>/reterminal-sketch)
#   --remote-dir <dir>   Remote firmware dir (default: ~/pi-zero/subway_train_times/firmware)
#   --dry-run            Sync, compile, and print version/MD5 without uploading
#   -h, --help           Show this help message
#
# Environment:
#   PI_SSH_TARGET        Default SSH target if not passed as positional argument
#
# Examples:
#   ./stage-pull-ota.sh pi@192.168.0.106
#   ./stage-pull-ota.sh --dry-run
#   PI_SSH_TARGET=ksn@ksn-pi ./stage-pull-ota.sh
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TEMPLATE_FILE="$SCRIPT_DIR/reterminal-sketch/reterminal-sketch.ino.example"
SKETCH_DIR="$SCRIPT_DIR/reterminal-sketch"
REMOTE_DIR="~/pi-zero/subway_train_times/firmware"
FQBN="esp32:esp32:esp32s3"

DO_SYNC=1
DRY_RUN=0
PI_TARGET="${PI_SSH_TARGET:-}"
BUILD_DIR=""

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC} $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1" >&2; }

cleanup() {
    if [ -n "$BUILD_DIR" ] && [ -d "$BUILD_DIR" ]; then
        rm -rf "$BUILD_DIR"
    fi
}
trap cleanup EXIT

usage() {
    sed -n '3,30p' "$0" | sed 's/^# \{0,1\}//'
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --no-sync)
                DO_SYNC=0
                shift
                ;;
            --sketch-dir)
                [ $# -ge 2 ] || { error "--sketch-dir requires a path"; exit 1; }
                SKETCH_DIR="$2"
                shift 2
                ;;
            --remote-dir)
                [ $# -ge 2 ] || { error "--remote-dir requires a path"; exit 1; }
                REMOTE_DIR="$2"
                shift 2
                ;;
            --dry-run)
                DRY_RUN=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            -*)
                error "Unknown option: $1"
                usage
                exit 1
                ;;
            *)
                if [ -n "$PI_TARGET" ] && [ "$PI_TARGET" != "${PI_SSH_TARGET:-}" ]; then
                    error "Unexpected extra argument: $1"
                    exit 1
                fi
                PI_TARGET="$1"
                shift
                ;;
        esac
    done

    if [ "$DRY_RUN" -eq 0 ] && [ -z "$PI_TARGET" ]; then
        error "Missing <pi_ssh_target> (pass as argument or set PI_SSH_TARGET, or use --dry-run)"
        usage
        exit 1
    fi
}

check_not_pi_zero() {
    if [ -f /proc/device-tree/model ] && grep -qi "Pi Zero" /proc/device-tree/model; then
        error "Running on Raspberry Pi Zero (512MB RAM is insufficient for ESP32 compilation)."
        echo "Run this script from your laptop/desktop instead."
        exit 1
    fi
}

check_prerequisites() {
    local missing=0
    for cmd in arduino-cli python3; do
        if ! command -v "$cmd" >/dev/null 2>&1; then
            error "Required command not found: $cmd"
            missing=1
        fi
    done

    if [ "$DRY_RUN" -eq 0 ]; then
        for cmd in ssh scp; do
            if ! command -v "$cmd" >/dev/null 2>&1; then
                error "Required command not found: $cmd"
                missing=1
            fi
        done
    fi

    if ! command -v md5sum >/dev/null 2>&1 && ! command -v md5 >/dev/null 2>&1; then
        error "Neither md5sum nor md5 found"
        missing=1
    fi

    [ "$missing" -eq 0 ] || exit 1
}

sync_sketch_preserving_credentials() {
    local sketch_file="$SKETCH_DIR/reterminal-sketch.ino"

    if [ ! -f "$sketch_file" ]; then
        error "Local sketch not found: $sketch_file"
        echo "Copy $TEMPLATE_FILE to $sketch_file and fill in Wi-Fi + Pi server settings first."
        exit 1
    fi

    if [ "$DO_SYNC" -eq 1 ]; then
        if [ ! -f "$TEMPLATE_FILE" ]; then
            error "Template file not found: $TEMPLATE_FILE"
            exit 1
        fi
        info "Syncing template -> $sketch_file (preserving local Wi-Fi & Pi server settings)"
        python3 - "$TEMPLATE_FILE" "$sketch_file" <<'PY'
import re
import sys
from pathlib import Path

template_path, sketch_path = Path(sys.argv[1]), Path(sys.argv[2])
old_text = sketch_path.read_text()
creds = {}
for key in ("WIFI_SSID", "WIFI_PASSWORD", "PI_SERVER_URL"):
    match = re.search(rf'^(const char\*\s+{key}\s*=\s*"[^"]*";)$', old_text, re.M)
    if not match:
        sys.exit(f"Missing {key} definition in {sketch_path}")
    creds[key] = match.group(1)

new_text = template_path.read_text()
for key, line in creds.items():
    new_text, count = re.subn(
        rf'^const char\*\s+{key}\s*=\s*"[^"]*";$',
        lambda _, repl=line: repl,
        new_text,
        count=1,
        flags=re.M,
    )
    if count != 1:
        sys.exit(f"Failed to substitute {key} in template")

sketch_path.write_text(new_text)
PY
    else
        info "Skipping template sync (--no-sync); using $sketch_file as-is"
    fi

    # Guard against accidentally compiling placeholder credentials
    if grep -qE 'YOUR_WIFI_SSID|YOUR_WIFI_PASSWORD|YOUR_PI_IP' "$sketch_file"; then
        error "Placeholder credentials found in $sketch_file — fill in real Wi-Fi/Pi values first."
        exit 1
    fi
}

extract_fw_version() {
    local sketch_file="$SKETCH_DIR/reterminal-sketch.ino"
    python3 - "$sketch_file" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text()
match = re.search(r'^const char\*\s+FW_VERSION\s*=\s*"([^"]+)";', text, re.M)
if not match:
    sys.exit("Could not find FW_VERSION in sketch")
print(match.group(1))
PY
}

compute_md5() {
    local file="$1"
    if command -v md5sum >/dev/null 2>&1; then
        md5sum "$file" | awk '{print $1}'
    else
        md5 -q "$file"
    fi
}

compile_sketch() {
    BUILD_DIR="$(mktemp -d -t reterminal-pull-ota.XXXXXX)"
    info "Compiling $SKETCH_DIR for $FQBN..."
    arduino-cli compile --fqbn "$FQBN" --output-dir "$BUILD_DIR" "$SKETCH_DIR"
}

stage_on_pi() {
    local bin_path="$1"
    local fw_version="$2"
    local fw_md5="$3"
    local bin_size
    bin_size="$(wc -c < "$bin_path" | tr -d ' ')"

    info "Firmware ready: version=$fw_version md5=$fw_md5 size=${bin_size}B"

    if [ "$DRY_RUN" -eq 1 ]; then
        info "Dry run complete — skipping upload to Pi."
        return 0
    fi

    info "Staging atomically on $PI_TARGET:$REMOTE_DIR..."
    ssh "$PI_TARGET" "mkdir -p $REMOTE_DIR"
    scp "$bin_path" "$PI_TARGET:$REMOTE_DIR/reterminal.bin.tmp"
    ssh "$PI_TARGET" "
        set -e
        mv $REMOTE_DIR/reterminal.bin.tmp $REMOTE_DIR/reterminal.bin
        printf '{\"version\": \"%s\", \"md5\": \"%s\"}\n' '$fw_version' '$fw_md5' > $REMOTE_DIR/metadata.json.tmp
        mv $REMOTE_DIR/metadata.json.tmp $REMOTE_DIR/metadata.json
    "

    info "Staged successfully! Verifying server /status..."
    if ssh "$PI_TARGET" "curl -fsS http://127.0.0.1:5000/status" >/dev/null 2>&1; then
        ssh "$PI_TARGET" "curl -fsS http://127.0.0.1:5000/status | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin).get(\"staged_firmware\"), indent=2))'"
    else
        warn "Could not reach http://127.0.0.1:5000/status on $PI_TARGET (files were still staged)."
    fi

    info "reTerminal will automatically pull $fw_version on its next wake (or tap the Green button)."
}

main() {
    parse_args "$@"
    check_not_pi_zero
    check_prerequisites
    sync_sketch_preserving_credentials

    local fw_version
    fw_version="$(extract_fw_version)"
    compile_sketch

    local bin_path="$BUILD_DIR/reterminal-sketch.ino.bin"
    if [ ! -f "$bin_path" ]; then
        error "Expected compiled binary not found: $bin_path"
        exit 1
    fi

    local fw_md5
    fw_md5="$(compute_md5 "$bin_path")"
    stage_on_pi "$bin_path" "$fw_version" "$fw_md5"
}

main "$@"
