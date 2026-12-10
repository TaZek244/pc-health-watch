# CPU power limit (PL1)

Optional, separate from the health daemon. A root oneshot service that lowers the CPU's long-term
power limit (Intel RAPL **PL1**) at boot and after every resume, so the laptop stays below the
temperature where it starts thermal throttling. The short-term limit (PL2) is left unchanged, so
short bursts stay fast.

Written for an Acer Nitro AN515-57 (i7-11800H) whose firmware sets PL1 = 90 W, far above what its
cooling can sustain (90+ °C and repeated `thermal_throttle` alerts). It works on any Intel CPU that
exposes `/sys/class/powercap/intel-rapl:0`.

```bash
./install.sh               # install and apply now, PL1 = 55 W
PL1_W=45 ./install.sh      # another value
./install.sh --uninstall   # remove (firmware limit returns after a reboot)
```

Files: `cpu-pl1-limit.sh` → `/usr/local/bin/`, `cpu-pl1-limit.service` → `/etc/systemd/system/`.
The script writes `constraint_0_power_limit_uw` for both `intel-rapl:0` (MSR) and `intel-rapl-mmio:0`
(the CPU enforces the lower of the two).

Check the effect after a few days with `healthwatch alerts --hours 72`. If it still throttles, lower
PL1; if heavy workloads get noticeably slower and temperatures are fine, raise it.
