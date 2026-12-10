#!/bin/sh
# Cài / gỡ service giới hạn công suất CPU (PL1) — cần sudo.
#   ./install.sh               cài + bật ngay (mặc định 55 W)
#   PL1_W=45 ./install.sh      cài với mức khác
#   ./install.sh --uninstall   gỡ (giới hạn cũ trở lại sau khi khởi động lại)
set -e
D="$(cd "$(dirname "$0")" && pwd)"
UNIT=cpu-pl1-limit.service

if [ "${1:-}" = "--uninstall" ]; then
    sudo systemctl disable --now "$UNIT" 2>/dev/null || true
    sudo rm -f "/etc/systemd/system/$UNIT" /usr/local/bin/cpu-pl1-limit.sh
    sudo systemctl daemon-reload
    echo "Đã gỡ $UNIT. Khởi động lại để về giới hạn mặc định của BIOS."
    exit 0
fi

[ -d /sys/class/powercap/intel-rapl:0 ] || { echo "Không thấy Intel RAPL (/sys/class/powercap/intel-rapl:0)" >&2; exit 1; }

tmp="$(mktemp)"
sed "s/^Environment=PL1_W=.*/Environment=PL1_W=${PL1_W:-55}/; s/PL1 = [0-9]* W/PL1 = ${PL1_W:-55} W/" "$D/$UNIT" >"$tmp"
sudo install -m 0755 -o root -g root "$D/cpu-pl1-limit.sh" /usr/local/bin/cpu-pl1-limit.sh
sudo install -m 0644 -o root -g root "$tmp" "/etc/systemd/system/$UNIT"
rm -f "$tmp"
sudo systemctl daemon-reload
sudo systemctl enable "$UNIT"
sudo systemctl restart "$UNIT"
systemctl status "$UNIT" --no-pager --lines=4 || true
grep . /sys/class/powercap/intel-rapl*:0/constraint_0_power_limit_uw
