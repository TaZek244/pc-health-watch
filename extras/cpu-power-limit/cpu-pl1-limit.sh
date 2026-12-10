#!/bin/sh
# Đặt giới hạn công suất dài hạn (PL1) của CPU. PL2 (ngắn hạn) giữ nguyên.
PL1_W="${PL1_W:-55}"
uw=$((PL1_W * 1000000))
for d in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
    f="$d/constraint_0_power_limit_uw"
    [ -w "$f" ] && echo "$uw" > "$f" && echo "$d PL1 = ${PL1_W} W"
done
exit 0
