#!/bin/sh
# Install sentinel for the current user. Never needs root.
#
#   ./install.sh                      install, run the first check, enable the timers
#   ./install.sh --digest-at 09:00    when the daily digest goes out (default 12:00)
#   ./install.sh --interval 15min     how often the check runs (default 15min)
#   ./install.sh --quiet-first-run    first check records its summary but sends no notification
#   ./install.sh --no-enable          install files only
#   ./install.sh --root-helper        print the (optional, sudo) commands for the SMART helper
#   ./install.sh --uninstall          remove units and binary (state and config stay)
set -eu

here=$(cd "$(dirname "$0")" && pwd)
bin_dir="${SENTINEL_BIN_DIR:-$HOME/.local/bin}"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
unit_dir="$config_home/systemd/user"
conf_dir="$config_home/sentinel"
digest_at="12:00"
interval="15min"
enable=1
first_run_args=""

while [ $# -gt 0 ]; do
    case "$1" in
        --digest-at) digest_at="$2"; shift 2 ;;
        --interval) interval="$2"; shift 2 ;;
        --quiet-first-run) first_run_args="--no-notify"; shift ;;
        --no-enable) enable=0; shift ;;
        --root-helper)
            cat <<EOF
# SMART needs root. These commands install smartmontools and a small system timer that saves
# \`smartctl -j\` for every disk to /var/lib/sentinel/smart every 6 hours; sentinel reads it from there.
sudo pacman -S --needed smartmontools        # or your distribution's package manager
sudo install -Dm755 "$here/sentinel" /usr/local/bin/sentinel
sudo install -Dm644 -t /etc/systemd/system "$here/contrib/sentinel-smart.service" "$here/contrib/sentinel-smart.timer"
sudo systemctl daemon-reload
sudo systemctl enable --now sentinel-smart.timer
sudo systemctl start sentinel-smart.service
# Optional, for smartd's own warnings in the journal (sentinel picks those up too):
sudo systemctl enable --now smartd
EOF
            exit 0 ;;
        --uninstall)
            systemctl --user disable --now sentinel.timer sentinel-digest.timer 2>/dev/null || true
            rm -f "$unit_dir/sentinel.service" "$unit_dir/sentinel.timer" \
                  "$unit_dir/sentinel-digest.service" "$unit_dir/sentinel-digest.timer" "$bin_dir/sentinel"
            systemctl --user daemon-reload 2>/dev/null || true
            echo "sentinel removed. State (~/.local/state/sentinel) and config ($conf_dir) were kept."
            exit 0 ;;
        -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "install.sh: unknown option $1" >&2; exit 2 ;;
    esac
done

case "$digest_at" in
    [0-2][0-9]:[0-5][0-9]) ;;
    *) echo "install.sh: --digest-at wants HH:MM, got '$digest_at'" >&2; exit 2 ;;
esac

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    echo "install.sh: sentinel needs Python 3.11 or newer" >&2
    exit 1
fi

mkdir -p "$bin_dir" "$unit_dir" "$conf_dir"
install -m 755 "$here/sentinel" "$bin_dir/sentinel"
install -m 644 "$here/systemd/sentinel.service" "$here/systemd/sentinel-digest.service" "$unit_dir/"
sed "s/@INTERVAL@/$interval/g" "$here/systemd/sentinel.timer" > "$unit_dir/sentinel.timer"
sed "s/@DIGEST_AT@/$digest_at/g" "$here/systemd/sentinel-digest.timer" > "$unit_dir/sentinel-digest.timer"
if [ "$bin_dir" != "$HOME/.local/bin" ]; then
    sed -i "s|%h/.local/bin/sentinel|$bin_dir/sentinel|" "$unit_dir/sentinel.service" "$unit_dir/sentinel-digest.service"
fi
if [ ! -e "$conf_dir/config.toml" ]; then
    install -m 644 "$here/config.example.toml" "$conf_dir/config.toml"
    echo "config: $conf_dir/config.toml (defaults; edit to taste)"
fi
echo "installed: $bin_dir/sentinel"

if [ "$enable" = 0 ]; then
    echo "units copied to $unit_dir, not enabled (--no-enable)"
    exit 0
fi

state="${XDG_STATE_HOME:-$HOME/.local/state}/sentinel/state.json"
if [ ! -e "$state" ]; then
    echo "first check (everything it finds becomes the baseline):"
    # shellcheck disable=SC2086
    "$bin_dir/sentinel" run $first_run_args
fi

systemctl --user daemon-reload
systemctl --user enable --now sentinel.timer sentinel-digest.timer
echo "timers: check every $interval, digest daily at $digest_at"
echo "try: sentinel status"
