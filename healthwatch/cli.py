"""Giao diện dòng lệnh: healthwatch <lệnh>."""

import argparse
import json
import os
import shutil
import sys
import time

from . import __version__, util
from . import config as config_mod

USAGE = """healthwatch {daemon,status,history,report,alerts,export,storage,check,test-alert,config}

  daemon        chạy theo dõi liên tục (thường do systemd --user chạy)
  status        tình trạng máy hiện tại
  history       số liệu hộp đen N phút gần nhất
  report        phân tích lần khởi động trước (sau khi máy đơ phải reset)
  alerts        gom nhóm cảnh báo gần đây
  export        gom hộp đen và thông tin chẩn đoán thành tar.gz
  storage       tình trạng dung lượng hộp đen (thêm --prune để dọn ngay)
  check         kiểm tra môi trường: journal, quyền, SysRq, earlyoom, smartctl...
  test-alert    gửi thử cảnh báo
  config        in cấu hình đang dùng / mặc định
"""


def _fmt(value, unit="", digits=0):
    if value is None:
        return "—"
    return "{:.{d}f}{}".format(value, unit, d=digits)


def _bar(percent, width=20):
    if percent is None:
        return " " * width
    filled = int(round(max(0, min(100, percent)) / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


def _daemon_status():
    from .daemon import status_path

    try:
        with open(status_path(), encoding="utf-8") as stream:
            data = json.load(stream)
        os.kill(int(data["pid"]), 0)
        if abs(time.time() - float(data.get("ts", 0))) > 120:
            return None
        if data.get("boot_id") != util.boot_id() or int(data.get("uid")) != os.getuid():
            return None
        if "healthwatch" not in util.read_text(f"/proc/{int(data['pid'])}/cmdline", ""):
            return None
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def format_snapshot(snap, active=None):
    lines = []
    cpu, mem = snap.get("cpu") or {}, snap.get("memory") or {}
    psi = snap.get("pressure") or {}
    lines.append(
        "CPU   {} {:>6}  iowait {}  load {} / {} / {}  ({} lõi)".format(
            _bar(cpu.get("percent")),
            _fmt(cpu.get("percent"), "%", 1),
            _fmt(cpu.get("iowait_percent"), "%", 1),
            _fmt(cpu.get("load1"), "", 2),
            _fmt(cpu.get("load5"), "", 2),
            _fmt(cpu.get("load15"), "", 2),
            cpu.get("count") or "?",
        )
    )
    lines.append(
        "RAM   {} {:>6}  còn trống {} MB / {} MB".format(
            _bar(mem.get("used_percent")),
            _fmt(mem.get("used_percent"), "%", 1),
            _fmt(mem.get("available_mb")),
            _fmt(mem.get("total_mb")),
        )
    )
    if mem.get("swap_total_mb"):
        lines.append(
            "Swap  {} {:>6}  {} / {} MB".format(
                _bar(mem.get("swap_used_percent")),
                _fmt(mem.get("swap_used_percent"), "%", 1),
                _fmt(mem.get("swap_used_mb")),
                _fmt(mem.get("swap_total_mb")),
            )
        )
    else:
        lines.append("Swap  không có swap — hết RAM là đơ ngay, nên tạo swap/zram")
    if psi:
        lines.append(
            "PSI   cpu some {}  mem some {} full {}  io some {} full {}  (avg10, % thời gian bị nghẽn)".format(
                _fmt((psi.get("cpu") or {}).get("some_avg10"), "%", 1),
                _fmt((psi.get("memory") or {}).get("some_avg10"), "%", 1),
                _fmt((psi.get("memory") or {}).get("full_avg10"), "%", 1),
                _fmt((psi.get("io") or {}).get("some_avg10"), "%", 1),
                _fmt((psi.get("io") or {}).get("full_avg10"), "%", 1),
            )
        )
    else:
        lines.append("PSI   kernel không hỗ trợ /proc/pressure (thêm psi=1 vào tham số kernel)")
    for disk in snap.get("disks") or []:
        total_gb = disk.get("total_gb")
        free_text = (
            "{} MB".format(_fmt(disk.get("free_mb")))
            if total_gb is not None and total_gb < 2
            else "{} GB".format(_fmt(disk.get("free_gb"), "", 1))
        )
        lines.append(
            "Đĩa  {:<14} {} {:>6}  trống {}  {}{}".format(
                str(disk.get("mount"))[:14],
                _bar(disk.get("used_percent"), 12),
                _fmt(disk.get("used_percent"), "%", 1),
                free_text,
                disk.get("device") or "",
                "  [CHỈ-ĐỌC!]" if disk.get("readonly") else "",
            )
        )
    for io in snap.get("io") or []:
        lines.append(
            "I/O  {:<14} bận {:>6}  đọc {} MB/s  ghi {} MB/s  trễ {} ms".format(
                io.get("device"),
                _fmt(io.get("util_percent"), "%", 1),
                _fmt(io.get("read_mb_s"), "", 1),
                _fmt(io.get("write_mb_s"), "", 1),
                _fmt(io.get("await_ms"), "", 1),
            )
        )
    temps = sorted((t for t in snap.get("thermal") or [] if t.get("temp_c") is not None), key=lambda t: -t["temp_c"])[
        :4
    ]
    if temps:
        lines.append(
            "Nhiệt "
            + "  ".join(
                "{} {}°C".format(("{} {}".format(t.get("chip") or "", t.get("label") or "")).strip(), _fmt(t["temp_c"]))
                for t in temps
            )
        )
    for battery in snap.get("battery") or []:
        capacity = battery.get("wear_percent")
        wear_text = _fmt(100 - capacity) if capacity is not None else "—"
        lines.append(
            "Pin   {} {}%  sức chứa {}% so với thiết kế (chai {}%)  trạng thái {}".format(
                battery.get("name"),
                _fmt(battery.get("capacity_percent")),
                _fmt(capacity),
                wear_text,
                battery.get("status") or "?",
            )
        )
    throttle = snap.get("thermal_throttle") or {}
    if throttle.get("throttled_percent") is not None:
        lines.append(
            "CPU   hạ xung nhiệt {:.1f}% thời gian trong {} phút qua".format(
                throttle["throttled_percent"], max(1, int(round((throttle.get("window_seconds") or 0) / 60.0)))
            )
        )
    if snap.get("failed_units"):
        lines.append("Unit lỗi: " + ", ".join(snap["failed_units"]))
    top = snap.get("top") or {}
    if top.get("memory"):
        lines.append(
            "Top RAM  " + ", ".join("{} {} MB".format(p.get("name"), _fmt(p.get("rss_mb"))) for p in top["memory"][:5])
        )
    if top.get("cpu"):
        lines.append(
            "Top CPU  " + ", ".join("{} {}%".format(p.get("name"), _fmt(p.get("cpu_percent"))) for p in top["cpu"][:5])
        )
    if active is not None:
        lines.append("")
        if active:
            lines.append("Cảnh báo đang hiệu lực:")
            for alert in active:
                lines.append("  [{}] {} — {}".format(alert.get("severity"), alert.get("title"), alert.get("body")))
        else:
            lines.append("Không có cảnh báo nào. ✔")
    return "\n".join(lines)


def cmd_status(args):
    data = _daemon_status()
    if data:
        snap, active, source = data["snapshot"], data.get("active") or [], "daemon"
    else:
        from .collectors.system import SystemCollector

        collector = SystemCollector()
        collector.sample()
        time.sleep(1)
        snap, active, source = collector.sample(), None, "đo trực tiếp (daemon không chạy)"
    if args.json:
        ranks = {"ok": 0, "info": 0, "warning": 1, "critical": 2}
        worst_rank = max((ranks.get(alert.get("severity"), 0) for alert in active or []), default=0)
        level = {0: "ok", 1: "warning", 2: "critical"}[worst_rank]
        print(
            json.dumps(
                {"source": source, "version": __version__, "level": level, "snapshot": snap, "active": active},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(f"PC Health Watch {__version__} — nguồn: {source}\n")
    print(format_snapshot(snap, active))
    from .freeze_reports import watchdog_status

    wd = watchdog_status()
    if wd:
        state = (
            "ĐANG NGHI ĐƠ {:.0f} s ({})".format(wd.get("elapsed") or 0, ", ".join(wd.get("reasons") or []))
            if wd.get("frozen")
            else "bình thường"
        )
        after = wd.get("action_after_seconds")
        delay = "sau {:.0f} phút đơ".format(after / 60.0) if isinstance(after, (int, float)) else "khi đơ quá lâu"
        print("\nWatchdog: mode={} → {} {} — {}".format(wd.get("mode"), wd.get("action"), delay, state))
    return 0


def cmd_history(args):
    from .recorder import read_recent

    records = read_recent(seconds=args.minutes * 60)
    if args.json:
        print(json.dumps(records, ensure_ascii=False))
        return 0
    if not records:
        print(f"Chưa có dữ liệu hộp đen trong {args.minutes} phút qua (daemon có chạy không?)")
        return 1
    print(
        "{:<8} {:>6} {:>6} {:>6} {:>8} {:>7} {:>6}  {}".format(
            "Giờ", "CPU%", "RAM%", "Swap%", "PSImem", "PSIio", "°C", "ghi chú"
        )
    )
    for rec in records:
        when = time.strftime("%H:%M:%S", time.localtime(rec.get("ts", 0)))
        kind = rec.get("type")
        if kind == "sample":
            psi = rec.get("pressure") or {}
            temps = [t.get("temp_c") for t in rec.get("thermal") or [] if t.get("temp_c") is not None]
            print(
                "{:<8} {:>6} {:>6} {:>6} {:>8} {:>7} {:>6}".format(
                    when,
                    _fmt((rec.get("cpu") or {}).get("percent")),
                    _fmt((rec.get("memory") or {}).get("used_percent")),
                    _fmt((rec.get("memory") or {}).get("swap_used_percent")),
                    _fmt((psi.get("memory") or {}).get("full_avg10"), "", 1),
                    _fmt((psi.get("io") or {}).get("full_avg10"), "", 1),
                    _fmt(max(temps) if temps else None),
                )
            )
        elif kind in ("alert", "event"):
            print("{:<8} {}".format(when, "⚠ " + str(rec.get("title") or rec.get("summary"))))
        elif kind in ("start", "stop"):
            print("{:<8} — daemon {} —".format(when, "bắt đầu" if kind == "start" else "dừng"))
    return 0


def cmd_report(args):
    try:
        from . import postmortem
    except ImportError as error:
        print(f"Thiếu module postmortem: {error}", file=sys.stderr)
        return 1
    report = postmortem.build_report(boot_index=args.boot)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(postmortem.format_report(report, color=sys.stdout.isatty()))
    return 0


def cmd_alerts(args):
    from .export import group_alerts, window_records

    groups = group_alerts(window_records(args.hours))
    if args.json:
        print(json.dumps(groups, ensure_ascii=False, indent=2))
        return 0
    print("{:<24} {:<9} {:>6} {:<19}  {}".format("Luật", "Mức", "Số lần", "Lần cuối", "Tiêu đề mới nhất"))
    for item in groups:
        print(
            "{:<24} {:<9} {:>6} {:<19}  {}".format(
                item["rule"],
                item["severity"],
                item["count"],
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["last"])),
                item["title"],
            )
        )
    return 0


def cmd_export(args):
    from .export import export_report, summary_report

    if args.summary:
        print(summary_report(args.hours), end="")
        return 0
    out, size, _, _, _ = export_report(args.hours, args.out)
    if args.json:
        print(json.dumps({"path": out, "bytes": size}, ensure_ascii=False))
    else:
        print("Đã tạo {} ({:.1f} KB)".format(out, size / 1024.0))
    return 0


def cmd_storage(args):
    from .recorder import Recorder, iter_records, storage_usage

    cfg, error = config_mod.load_config()
    if error:
        print(error, file=sys.stderr)
    directory = util.state_dir()
    storage = cfg.get("storage") or {}
    recorder = Recorder(
        directory=directory,
        retention_days=storage.get("retention_days", cfg.get("retention_days", 14)),
        max_total_mb=storage.get("max_total_mb", 200),
        compress_after_days=storage.get("compress_after_days", 1),
    )
    if args.prune:
        recorder.compress_old(time.time())
        recorder.enforce_limits(time.time())
    usage = storage_usage(directory)
    complete = None
    for item in reversed(usage["files"]):
        if item["name"].endswith(".gz") or item["name"].endswith(".jsonl"):
            complete = item
            break
    estimate = None
    if complete:
        records = list(iter_records(directory, [complete["name"]]))
        stamps = [record.get("ts") for record in records if isinstance(record.get("ts"), (int, float))]
        if len(stamps) >= 2 and max(stamps) > min(stamps):
            estimate = complete["bytes"] / 1024.0 / 1024.0 / ((max(stamps) - min(stamps)) / 86400.0)
        else:
            estimate = complete["bytes"] / 1024.0 / 1024.0
    print(f"Thư mục: {directory}")
    print("Số file: {}".format(len(usage["files"])))
    print("Tổng dung lượng: {:.2f} MB".format(usage["total_bytes"] / 1024.0 / 1024.0))
    print("Cũ nhất: {}".format(usage["oldest"] or "—"))
    print("Mới nhất: {}".format(usage["newest"] or "—"))
    print("Ước tính MB/ngày: {}".format(f"{estimate:.2f}" if estimate is not None else "—"))
    return 0


def _pkg(ubuntu, arch=None):
    """Lệnh cài gói theo distro đang chạy (Arch dùng pacman, còn lại apt)."""
    if shutil.which("pacman"):
        return "sudo pacman -S --needed " + (arch or ubuntu)
    return "sudo apt install " + ubuntu


def _check_rows():
    rows = []  # (ok: True/False/None, tên, chi tiết, gợi ý)

    def add(ok, name, detail, hint=""):
        rows.append((ok, name, detail, hint))

    add(sys.version_info >= (3, 8), "Python", sys.version.split()[0], "cần Python 3.8+")
    psi = os.path.exists("/proc/pressure/memory")
    add(psi, "PSI (/proc/pressure)", "có" if psi else "không có", "thêm `psi=1` vào GRUB_CMDLINE_LINUX_DEFAULT")
    persistent = os.path.isdir("/var/log/journal")
    add(
        persistent,
        "Journal lưu bền",
        "/var/log/journal" if persistent else "chỉ trong RAM — reset là mất log",
        "sudo mkdir -p /var/log/journal && sudo systemd-tmpfiles --create --prefix /var/log/journal"
        " && sudo systemctl restart systemd-journald",
    )
    code, out = util.run(["journalctl", "-k", "-n", "1", "--no-pager", "-q"], timeout=5)
    add(
        code == 0 and bool(out.strip()),
        "Đọc kernel log",
        "được" if out.strip() else "không",
        "sudo usermod -aG adm $USER (đăng xuất/vào lại)",
    )
    sysrq = util.read_text("/proc/sys/kernel/sysrq")
    add(
        sysrq in ("1",) or (sysrq.isdigit() and int(sysrq) & 0x80 and int(sysrq) & 0x40 and int(sysrq) & 0x10),
        "Magic SysRq (cứu máy khi đơ)",
        "kernel.sysrq = " + (sysrq or "?"),
        "echo 'kernel.sysrq=1' | sudo tee /etc/sysctl.d/99-sysrq.conf && sudo sysctl --system",
    )
    oom = (
        shutil.which("earlyoom")
        or os.path.exists("/usr/lib/systemd/systemd-oomd")
        or os.path.exists("/lib/systemd/systemd-oomd")
    )
    code_e, _ = util.run(["systemctl", "is-active", "--quiet", "earlyoom"], timeout=3)
    code_o, _ = util.run(["systemctl", "is-active", "--quiet", "systemd-oomd"], timeout=3)
    add(
        code_e == 0 or code_o == 0,
        "OOM killer sớm (earlyoom/systemd-oomd)",
        "đang chạy" if (code_e == 0 or code_o == 0) else ("đã cài nhưng chưa chạy" if oom else "chưa có"),
        (
            "sudo systemctl enable --now earlyoom"
            if shutil.which("earlyoom")
            else "sudo systemctl enable --now systemd-oomd"
            if oom
            else _pkg("earlyoom") + " && sudo systemctl enable --now earlyoom"
        )
        + " — tránh đơ cứng khi hết RAM",
    )
    swaps = util.read_text("/proc/swaps").splitlines()[1:]
    add(bool(swaps), "Swap", f"{len(swaps)} vùng swap" if swaps else "không có", "tạo swapfile hoặc cài zram-config")
    smartctl = shutil.which("smartctl")
    if smartctl:
        code_s, _ = util.run(["sudo", "-n", "smartctl", "--version"], timeout=5)
        add(
            os.geteuid() == 0 or code_s == 0,
            "SMART (sức khỏe SSD)",
            "đọc được" if (os.geteuid() == 0 or code_s == 0) else "cần sudo không mật khẩu cho smartctl",
            "chạy ./install.sh --smart-sudoers",
        )
    else:
        add(False, "SMART (sức khỏe SSD)", "chưa cài smartctl", _pkg("smartmontools"))
    add(
        bool(shutil.which("notify-send")),
        "notify-send",
        "có" if shutil.which("notify-send") else "thiếu",
        _pkg("libnotify-bin", "libnotify"),
    )
    notify_command = config_mod.load_config()[0]["notify"].get("command")
    if notify_command:
        executable = os.path.expandvars(os.path.expanduser(notify_command[0]))
        if not os.path.dirname(executable):
            executable = shutil.which(executable) or ""
        hook_ok = bool(executable and os.access(executable, os.X_OK))
        add(
            hook_ok,
            "notify.command",
            "có thể chạy" if hook_ok else "không tìm thấy file thực thi",
            "hook trỏ tới file không tồn tại — cảnh báo sẽ dùng notify-send dự phòng; sửa hoặc xoá "
            "notify.command trong {}".format(config_mod.default_path()),
        )
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401

        add(True, "python3-gi (popup)", "có")
    except (ImportError, ValueError):
        add(False, "python3-gi (popup)", "thiếu", _pkg("python3-gi gir1.2-gtk-3.0", "python-gobject gtk3"))
    code_d, out_d = util.run(["systemctl", "--user", "is-active", "pc-health-watch"], timeout=3)
    add(
        code_d == 0,
        "Daemon pc-health-watch",
        out_d.strip() or "không chạy",
        "systemctl --user enable --now pc-health-watch",
    )
    from .freeze_reports import watchdog_status

    wd = watchdog_status()
    add(
        bool(wd),
        "Freeze watchdog (tự tắt máy khi đơ)",
        "mode={}, {}".format(wd.get("mode"), wd.get("action")) if wd else "chưa cài / không chạy",
        "./install.sh --watchdog (xem docs/FREEZE-WATCHDOG.md)",
    )
    return rows


def cmd_check(args):
    rows = _check_rows()
    bad = 0
    for ok, name, detail, hint in rows:
        mark = "✔" if ok else "✘"
        print(f"{mark} {name:<40} {detail}")
        if not ok:
            bad += 1
            if hint:
                print("    → " + hint)
    print(f"\n{bad} mục cần xử lý." if bad else "\nMọi thứ sẵn sàng.")
    return 0 if not bad else 2


def cmd_test_alert(args):
    from .notify import Notifier

    cfg, _ = config_mod.load_config()
    severity = "critical" if args.critical else "warning"
    Notifier(cfg).send(severity, f"Thử cảnh báo ({severity})", "Nếu bạn thấy thông báo này thì cảnh báo hoạt động.")
    print(f"Đã gửi cảnh báo thử mức {severity}.")
    return 0


def cmd_config(args):
    if args.default:
        print(json.dumps(config_mod.DEFAULTS, ensure_ascii=False, indent=2))
        return 0
    cfg, error = config_mod.load_config()
    if error:
        print(error, file=sys.stderr)
    print("# " + config_mod.default_path())
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="healthwatch", usage=USAGE)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("daemon")
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("history")
    p.add_argument("-m", "--minutes", type=int, default=15)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("report")
    p.add_argument("--boot", type=int, default=-1, help="chỉ số boot của journalctl (-1 = lần trước)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("alerts")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("export")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--out", default=None)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("storage")
    p.add_argument("--prune", action="store_true")
    sub.add_parser("check")
    p = sub.add_parser("test-alert")
    p.add_argument("--critical", action="store_true")
    p = sub.add_parser("config")
    p.add_argument("--default", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "daemon":
        from .daemon import run_daemon

        return run_daemon()
    handlers = {
        "status": cmd_status,
        "history": cmd_history,
        "report": cmd_report,
        "alerts": cmd_alerts,
        "export": cmd_export,
        "storage": cmd_storage,
        "check": cmd_check,
        "test-alert": cmd_test_alert,
        "config": cmd_config,
    }
    if args.command not in handlers:
        print(USAGE)
        return 1
    return handlers[args.command](args)
