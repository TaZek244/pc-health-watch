"""Tạo gói chẩn đoán từ hộp đen, không cần phụ thuộc ngoài."""

import getpass
import json
import os
import platform
import re
import socket
import subprocess
import tarfile
import time

from . import __version__, config as config_mod, util
from .recorder import iter_records


def window_records(hours=24, now=None):
    now = time.time() if now is None else now
    cutoff = now - max(0, hours) * 3600
    return [r for r in iter_records(util.state_dir()) if isinstance(r.get("ts"), (int, float)) and r["ts"] >= cutoff]


def group_alerts(records):
    groups = {}
    for item in records:
        if item.get("type") != "alert":
            continue
        key = (item.get("rule", "?"), item.get("severity", "?"))
        group = groups.setdefault(
            key,
            {
                "rule": key[0],
                "severity": key[1],
                "count": 0,
                "first": item.get("ts"),
                "last": item.get("ts"),
                "title": item.get("title", ""),
            },
        )
        group["count"] += 1
        group["first"] = min(group["first"], item.get("ts", group["first"]))
        group["last"] = max(group["last"], item.get("ts", group["last"]))
        group["title"] = item.get("title", group["title"])
    return sorted(groups.values(), key=lambda x: (x["last"] or 0, x["rule"], x["severity"]), reverse=True)


def _fmt_time(value):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value)) if isinstance(value, (int, float)) else "—"


def _values(records, getter):
    result = []
    for record in records:
        try:
            value = getter(record)
        except (AttributeError, TypeError, ValueError):
            value = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result.append(float(value))
    return result


def _stats(records):
    fields = {
        "CPU%": lambda r: (r.get("cpu") or {}).get("percent"),
        "RAM%": lambda r: (r.get("memory") or {}).get("used_percent"),
        "nhiệt độ °C": lambda r: max(
            [x.get("temp_c") for x in r.get("thermal") or [] if isinstance(x.get("temp_c"), (int, float))] or [None]
        ),
        "PSI io%": lambda r: ((r.get("pressure") or {}).get("io") or {}).get("full_avg10"),
        "PSI memory%": lambda r: ((r.get("pressure") or {}).get("memory") or {}).get("full_avg10"),
    }
    return {
        name: {"min": min(values), "avg": sum(values) / len(values), "max": max(values), "count": len(values)}
        for name, getter in fields.items()
        if (values := _values(records, getter))
    }


def _machine_info(records):
    sample = next((r for r in reversed(records) if r.get("type") == "sample"), {})
    distro = ""
    try:
        for line in open("/etc/os-release", encoding="utf-8"):
            if line.startswith("PRETTY_NAME="):
                distro = line.strip().split("=", 1)[1].strip('"')
                break
    except OSError:
        pass
    return {
        "distro": distro or platform.platform(),
        "kernel": platform.release(),
        "uptime_seconds": _uptime(),
        "cpu": (sample.get("cpu") or {}).get("count") or os.cpu_count(),
        "ram_mb": (sample.get("memory") or {}).get("total_mb"),
    }


def _uptime():
    try:
        return float(util.read_text("/proc/uptime").split()[0])
    except (IndexError, TypeError, ValueError):
        return None


def _anonymize(value, user, hostname):
    if isinstance(value, dict):
        return {key: _anonymize(item, user, hostname) for key, item in value.items()}
    if isinstance(value, list):
        return [_anonymize(item, user, hostname) for item in value]
    if not isinstance(value, str):
        return value
    value = value.replace("/home/" + user, "~")
    value = re.sub(r"/home/[^/\\\s]+", "~", value)
    value = value.replace(hostname, "<host>")
    return value.replace(user, "<user>")


def _run(command):
    try:
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
        return completed.stdout, completed.returncode
    except (OSError, subprocess.SubprocessError) as error:
        return "Lỗi: {}\n".format(error), 1


def _summary(records, cfg):
    groups = group_alerts(records)
    lines = ["# Healthwatch export", "", "- Phiên bản healthwatch: `{}`".format(__version__)]
    machine = _machine_info(records)
    lines += [
        "- Distro: {}".format(machine["distro"]),
        "- Kernel: {}".format(machine["kernel"]),
        "- Uptime: {} s".format(machine["uptime_seconds"] or "—"),
        "- CPU/RAM: {} lõi / {} MB".format(machine["cpu"] or "—", machine["ram_mb"] or "—"),
    ]
    lines += [
        "",
        "## Cấu hình đang hiệu lực",
        "",
        "```json",
        json.dumps(cfg, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Cảnh báo theo luật và mức",
        "",
        "| Luật | Mức | Số lần | Lần đầu | Lần cuối | Tiêu đề mới nhất |",
        "|---|---|---:|---|---|---|",
    ]
    for item in groups:
        lines.append(
            "| {} | {} | {} | {} | {} | {} |".format(
                item["rule"],
                item["severity"],
                item["count"],
                _fmt_time(item["first"]),
                _fmt_time(item["last"]),
                item["title"].replace("|", "\\|"),
            )
        )
    lines += ["", "## 20 cảnh báo gần nhất", ""]
    for item in [r for r in records if r.get("type") == "alert"][-20:]:
        lines.append(
            "- `{}` [{}] {} — {}".format(
                _fmt_time(item.get("ts")),
                item.get("severity", "?"),
                item.get("title", item.get("rule", "?")),
                item.get("body", ""),
            )
        )
    lines += ["", "## Thống kê mẫu", "", "| Số liệu | Min | Trung bình | Max | Số mẫu |", "|---|---:|---:|---:|---:|"]
    for name, values in _stats(records).items():
        lines.append(
            "| {} | {:.1f} | {:.1f} | {:.1f} | {} |".format(
                name, values["min"], values["avg"], values["max"], values["count"]
            )
        )
    starts = [r for r in records if r.get("type") in ("start", "stop")]
    lines += ["", "## Lần khởi động/dừng daemon", ""]
    lines += ["- `{}` {}".format(_fmt_time(r.get("ts")), r.get("type")) for r in starts]
    return "\n".join(lines) + "\n"


def summary_report(hours=24, now=None):
    records = window_records(hours, now)
    user, hostname = getpass.getuser(), socket.gethostname()
    cfg, _ = config_mod.load_config()
    return _summary(_anonymize(records, user, hostname), _anonymize(cfg, user, hostname))


def export_report(hours=24, out=None, now=None):
    records = window_records(hours, now)
    cfg, error = config_mod.load_config()
    user, hostname = getpass.getuser(), socket.gethostname()
    records = _anonymize(records, user, hostname)
    cfg = _anonymize(cfg, user, hostname)
    alerts = [r for r in records if r.get("type") == "alert"]
    samples = [r for r in records if r.get("type") == "sample"]
    if len(samples) > 5000:
        samples = [samples[int(i * (len(samples) - 1) / 4999)] for i in range(5000)]
    if out is None:
        out = os.path.expanduser("~/healthwatch-report-{}.tar.gz".format(time.strftime("%Y%m%d-%H%M")))
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    report, report_code = _run(["healthwatch", "report"])
    journal, journal_code = _run(
        [
            "journalctl",
            "--user",
            "-u",
            "pc-health-watch",
            "--since",
            "-{}h".format(hours),
            "--no-pager",
            "-o",
            "short-iso",
        ]
    )
    try:
        from .daemon import status_path

        with open(status_path(), encoding="utf-8") as stream:
            live_status = json.load(stream)
    except (OSError, ValueError, TypeError):
        live_status = None
    status = {
        "version": __version__,
        "generated": time.time(),
        "hours": hours,
        "records": len(records),
        "alerts": len(alerts),
        "samples": len(samples),
        "daemon_status": live_status,
    }
    if error:
        status["config_error"] = error
    contents = {
        "summary.md": _summary(records, cfg),
        "alerts.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in alerts),
        "samples.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in samples),
        "status.json": json.dumps(_anonymize(status, user, hostname), ensure_ascii=False, indent=2) + "\n",
        "report.txt": report,
        "journal.txt": journal,
    }
    try:
        from .freeze_reports import load_freeze_reports

        freezes = load_freeze_reports()
    except Exception:
        freezes = []
    with tarfile.open(out, "w:gz") as archive:
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            encoded = _anonymize(data, user, hostname).encode("utf-8")
            info.size, info.mtime = len(encoded), time.time()
            import io

            archive.addfile(info, io.BytesIO(encoded))
        for freeze in freezes:
            path = freeze.get("_file")
            if not path:
                continue
            full = os.path.join("/var/lib/pc-health-watch", path)
            if os.path.isfile(full):
                with open(full, encoding="utf-8") as stream:
                    freeze_data = _anonymize(stream.read(), user, hostname).encode("utf-8")
                info = tarfile.TarInfo("freeze-reports/" + os.path.basename(path))
                info.size, info.mtime = len(freeze_data), time.time()
                import io

                archive.addfile(info, io.BytesIO(freeze_data))
    return out, os.path.getsize(out), _summary(records, cfg), report_code, journal_code
