"""Bộ luật cảnh báo: ngưỡng warning/critical + thời gian kéo dài + hysteresis + nhắc lại.

Mỗi luật rút từ snapshot ra một hoặc nhiều "phép đo" (key, value, ngữ cảnh), ví dụ một phép đo
cho mỗi phân vùng. Mỗi key có trạng thái riêng nên phân vùng này đầy không che phân vùng khác.
"""

import fnmatch
import shutil

LEVELS = {"ok": 0, "warning": 1, "critical": 2}


class Alert:
    __slots__ = ("rule", "key", "severity", "title", "body", "value", "recovered", "previous")

    def __init__(self, rule, key, severity, title, body, value=None, recovered=False, previous=None):
        self.rule, self.key, self.severity = rule, key, severity
        self.title, self.body, self.value, self.recovered, self.previous = title, body, value, recovered, previous

    def to_dict(self):
        return {name: getattr(self, name) for name in self.__slots__}

    def __repr__(self):
        return f"Alert({self.rule}/{self.key} {self.severity} {self.title!r})"


class _KeyState:
    __slots__ = ("candidate", "ctx", "last_alert", "level", "since")

    def __init__(self):
        self.level = "ok"  # mức đã báo
        self.candidate = "ok"  # mức đang quan sát, chờ đủ for_seconds
        self.since = None
        self.last_alert = None
        self.ctx = {}  # ngữ cảnh lần đo gần nhất: để báo phục hồi đúng tên khi key biến mất


class ThresholdRule:
    """Luật ngưỡng chung.

    measure(snapshot) -> list[(key, value, ctx)]; describe(level, value, ctx) -> (title, body).
    higher_is_worse=False cho các đại lượng "càng thấp càng tệ" (dung lượng trống).
    """

    def __init__(self, name, measure, describe, higher_is_worse=True, hysteresis=0.0):
        self.name = name
        self.measure = measure
        self.describe = describe
        self.higher_is_worse = higher_is_worse
        self.hysteresis = hysteresis
        self.states = {}

    def _level_of(self, value, warning, critical, current, hysteresis=None):
        # hysteresis: đang ở một mức thì phải tốt hơn ngưỡng một khoảng mới hạ mức (chống nhấp nháy)
        def worse(threshold, margin):
            if self.higher_is_worse:
                return value >= threshold - margin
            return value <= threshold + margin

        hysteresis = self.hysteresis if hysteresis is None else hysteresis
        crit_margin = hysteresis if LEVELS[current] >= 2 else 0
        warn_margin = hysteresis if LEVELS[current] >= 1 else 0
        if worse(critical, crit_margin):
            return "critical"
        if worse(warning, warn_margin):
            return "warning"
        return "ok"

    def evaluate(self, snapshot, settings, now, repeat_seconds, report_recovery=True):
        if not settings.get("enabled", True):
            self.states.clear()
            return []
        warning, critical = settings["warning"], settings["critical"]
        hold = settings.get("for_seconds", 0)
        alerts = []
        seen = set()
        for key, value, ctx in self.measure(snapshot) or []:
            if value is None:
                continue
            seen.add(key)
            state = self.states.setdefault(key, _KeyState())
            state.ctx = ctx if isinstance(ctx, dict) else {}
            ctx_warning = ctx.get("_warning") if isinstance(ctx, dict) else None
            ctx_critical = ctx.get("_critical") if isinstance(ctx, dict) else None
            ctx_hysteresis = ctx.get("_hysteresis") if isinstance(ctx, dict) else None
            level = self._level_of(
                value,
                warning if ctx_warning is None else ctx_warning,
                critical if ctx_critical is None else ctx_critical,
                state.level,
                ctx_hysteresis,
            )
            if state.since is None or level != state.candidate:
                state.candidate, state.since = level, now
            held = now - state.since >= hold
            if level == state.level:
                # đang giữ mức critical: nhắc lại định kỳ
                if (
                    level == "critical"
                    and repeat_seconds
                    and state.last_alert is not None
                    and now - state.last_alert >= repeat_seconds
                ):
                    alerts.append(self._alert(key, level, value, ctx))
                    state.last_alert = now
                continue
            if LEVELS[level] > LEVELS[state.level]:
                if held:
                    state.level, state.last_alert = level, now
                    alerts.append(self._alert(key, level, value, ctx))
            else:
                # hạ mức: cần ổn định đủ lâu như khi tăng, để không báo "đã ổn" rồi lại báo
                if held:
                    was = state.level
                    state.level = level
                    if level == "ok" and was != "ok":
                        title, body = self.describe("ok", value, ctx)
                        alerts.append(Alert(self.name, key, "info", title, body, value, recovered=True, previous=was))
        for key in list(self.states):
            if key not in seen:
                state = self.states.pop(key)
                if state.level != "ok":
                    try:
                        title, body = self.describe("ok", None, state.ctx)
                    except (AttributeError, TypeError, ValueError):
                        title, body = "{} {} đã trở lại bình thường".format(self.name, key), "Không cần làm gì thêm."
                    alerts.append(Alert(self.name, key, "info", title, body, recovered=True, previous=state.level))
        return alerts

    def _alert(self, key, level, value, ctx):
        title, body = self.describe(level, value, ctx)
        return Alert(self.name, key, level, title, body, value)


# ---------------------------------------------------------------- các luật cụ thể


def _get(snapshot, *path):
    node = snapshot
    for part in path:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _top_memory(snapshot, count=3):
    items = _get(snapshot, "top", "memory") or []
    parts = ["{} ({:.0f} MB)".format(p.get("name"), p.get("rss_mb") or 0) for p in items[:count]]
    return ", ".join(parts)


def _top_cpu(snapshot, count=3):
    items = _get(snapshot, "top", "cpu") or []
    return ", ".join("{} ({:.0f}%)".format(p.get("name"), p.get("cpu_percent") or 0) for p in items[:count])


def _ok_text(label):
    return f"{label} đã trở lại bình thường", "Không cần làm gì thêm."


def _memory_used(snapshot):
    return [("ram", _get(snapshot, "memory", "used_percent"), snapshot)]


def _describe_memory(level, value, snapshot):
    if level == "ok":
        return _ok_text("RAM")
    avail = _get(snapshot, "memory", "available_mb")
    body = "Còn trống {} MB. Ngốn nhiều nhất: {}.".format(
        int(avail) if avail is not None else "?", _top_memory(snapshot) or "?"
    )
    if level == "critical":
        body += " Đóng bớt ứng dụng ngay, máy sắp đơ."
    return f"RAM đã dùng {value:.0f}%", body


def _swap_used(snapshot):
    if not _get(snapshot, "memory", "swap_total_mb"):
        return []
    return [("swap", _get(snapshot, "memory", "swap_used_percent"), snapshot)]


def _describe_swap(level, value, snapshot):
    if level == "ok":
        return _ok_text("Swap")
    return (
        f"Swap đã dùng {value:.0f}%",
        "Hệ thống đang đẩy RAM xuống đĩa, máy sẽ chậm dần. Ngốn RAM nhất: {}.".format(_top_memory(snapshot) or "?"),
    )


def _memory_pressure(snapshot):
    return [("psi-mem", _get(snapshot, "pressure", "memory", "full_avg10"), snapshot)]


def _describe_memory_pressure(level, value, snapshot):
    if level == "ok":
        return _ok_text("Áp lực bộ nhớ")
    return (
        f"Nghẽn bộ nhớ {value:.0f}% thời gian",
        "Các tiến trình đang phải chờ RAM (thrashing), giao diện sắp đứng. Ngốn RAM nhất: {}.".format(
            _top_memory(snapshot) or "?"
        ),
    )


def _io_pressure(snapshot):
    return [("psi-io", _get(snapshot, "pressure", "io", "full_avg10"), snapshot)]


def _describe_io_pressure(level, value, snapshot):
    if level == "ok":
        return _ok_text("Áp lực ổ đĩa")
    ios = _get(snapshot, "io") or []
    busiest = max(ios or [{}], key=lambda d: d.get("util_percent") or 0)
    details = []
    if (busiest.get("util_percent") or 0) >= 20:
        details.append("Ổ {} bận {}%".format(busiest.get("device", "?"), busiest.get("util_percent", "?")))
    top = (_get(snapshot, "top") or {}).get("io") or []
    if top:
        details.append("Tiến trình I/O nhiều nhất: {}".format(top[0].get("name") or "?"))
    suffix = (" " + "; ".join(details) + ".") if details else ""
    return (
        f"Nghẽn ổ đĩa {value:.0f}% thời gian",
        f"Mọi tác vụ phải chờ ổ đĩa {value:.0f}% thời gian trong 10 giây qua.{suffix} Có thể do swap, chép file lớn hoặc SSD có vấn đề.",
    )


def _io_latency(snapshot):
    return [
        (
            "await-" + str(d.get("device")),
            d.get("await_ms") if (d.get("util_percent") or 0) >= 5 else 0.0,
            d,
        )
        for d in _get(snapshot, "io") or []
    ]


def _describe_io_latency(level, value, disk):
    if level == "ok":
        return _ok_text("Độ trễ ổ " + str(disk.get("device")))
    return (
        "Ổ {} phản hồi chậm ({:.0f} ms/lệnh)".format(disk.get("device"), value),
        "SSD khỏe thường dưới 20 ms. Trễ cao kéo dài: nghi SSD lỗi, firmware/APST hoặc ổ quá đầy.",
    )


def _temperature(snapshot):
    sensors = [t for t in _get(snapshot, "thermal") or [] if t.get("temp_c") is not None]
    result = []
    for sensor in sensors:
        crit = sensor.get("crit_c")
        high = sensor.get("high_c")
        sane_crit = crit is not None and 40 < float(crit) < 130
        warning = high if sane_crit and high is not None and 40 < float(high) < float(crit) else None
        if sane_crit and warning is None:
            warning = float(crit) - 5
        context = dict(sensor, snapshot=snapshot)
        if sane_crit:
            context.update(_warning=warning, _critical=float(crit))
        key = "{}:{}".format(sensor.get("chip") or "?", sensor.get("label") or "?")
        result.append((key, sensor["temp_c"], context))
    return result


def _describe_temperature(level, value, sensor):
    if level == "ok":
        return _ok_text("Nhiệt độ")
    name = "{} {}".format(sensor.get("chip") or "", sensor.get("label") or "").strip()
    limit = sensor.get("_critical") if level == "critical" else sensor.get("_warning")
    return (
        "Nhiệt độ cao ở {}: {:.0f}°C{}".format(
            name or "?", value, " (giới hạn {:.0f}°C)".format(limit) if limit is not None else ""
        ),
        "Cảm biến {}. Ngốn CPU nhất: {}. Kiểm tra quạt/khe tản nhiệt.".format(
            name or "?", _top_cpu(sensor.get("snapshot") or {}) or "?"
        ),
    )


DISK_FULL_PERCENT = 90
SMALL_PARTITION_MOUNTS = {"/boot", "/boot/efi", "/efi"}


def disk_total_gb(disk):
    for key in ("total_gb", "size_gb"):
        if disk.get(key) is not None:
            return float(disk[key])
    free, used = disk.get("free_gb"), disk.get("used_percent")
    if free is not None and used is not None and used < 100:
        return float(free) / max(0.0001, 1.0 - float(used) / 100.0)
    return None


def is_small_partition(disk):
    total = disk_total_gb(disk)
    return disk.get("mount") in SMALL_PARTITION_MOUNTS or (total is not None and total < 2.0)


def disk_is_full(disk):
    used, free = disk.get("used_percent"), disk.get("free_gb")
    if used is None:
        return False
    if is_small_partition(disk):
        return used >= 98
    return used >= 98 or (used >= 90 and free is not None and free < 1)


def _disk_free(snapshot):
    out = []
    for d in _get(snapshot, "disks") or []:
        free, used = d.get("free_gb"), d.get("used_percent")
        if is_small_partition(d) and used is not None:
            context = dict(d, _warning=5.0, _critical=2.0, _hysteresis=3.0)
            out.append(("free-" + str(d.get("mount")), 100.0 - used, context))
        else:
            if free is not None and used is not None and used < DISK_FULL_PERCENT:
                free = float("inf")
            out.append(("free-" + str(d.get("mount")), free, d))
    return out


def _describe_disk_free(level, value, disk):
    if level == "ok":
        return _ok_text("Dung lượng " + str(disk.get("mount")))
    mount = disk.get("mount")
    if mount in SMALL_PARTITION_MOUNTS:
        hint = "Xóa kernel cũ không còn dùng trên /boot."
    elif shutil.which("pacman"):
        hint = "Dọn bộ nhớ đệm gói: `sudo pacman -Sc`, `paccache -r`, hoặc xóa file log cũ."
    elif shutil.which("apt-get"):
        hint = "Dọn bộ nhớ đệm gói: `sudo apt clean`, hoặc xóa file log cũ."
    else:
        hint = "Dọn file không cần thiết và `journalctl --vacuum-size=200M`."
    return (
        (
            "Phân vùng {} sắp đầy (còn {:.1f} MB)".format(disk.get("mount"), disk.get("free_mb"))
            if disk.get("free_mb") is not None
            else "Phân vùng {} sắp đầy (còn {:.1f} GB)".format(disk.get("mount"), disk.get("free_gb") or 0)
        ),
        "Đã dùng {}%. Ổ đầy làm hệ thống treo khi ghi. {}".format(disk.get("used_percent", "?"), hint),
    )


def _disk_readonly(snapshot):
    return [
        ("ro-" + str(d.get("mount")), 1 if d.get("readonly") else 0, d)
        for d in _get(snapshot, "disks") or []
        if d.get("mount") in ("/", "/home", "/var", "/boot", "/boot/efi", "/efi")
    ]


def _describe_readonly(level, value, disk):
    if level == "ok":
        return _ok_text("Phân vùng " + str(disk.get("mount")))
    return (
        "Phân vùng {} bị chuyển sang chỉ-đọc".format(disk.get("mount")),
        "Kernel thường làm vậy khi phát hiện lỗi đĩa/filesystem. Sao lưu dữ liệu, xem `journalctl -k`,"
        " chạy fsck từ live USB.",
    )


def _battery_wear(snapshot):
    return [
        (item.get("name", "battery"), item.get("wear_percent"), item)
        for item in _get(snapshot, "battery") or []
        if item.get("wear_percent") is not None
    ]


def _describe_battery_wear(level, value, battery):
    if level == "ok":
        return _ok_text("Pin " + str(battery.get("name")))
    return "Pin {} đã chai {:.0f}%".format(battery.get("name"), 100 - value), "Sức chứa đầy tối đa dưới 60% thiết kế."


def _battery_not_charging(snapshot):
    return [
        (
            item.get("name", "battery"),
            1
            if item.get("ac_online")
            and item.get("capacity_percent", 100) < 95
            and item.get("status") in ("Not charging", "Discharging")
            else 0,
            item,
        )
        for item in _get(snapshot, "battery") or []
    ]


def _describe_battery_not_charging(level, value, battery):
    if level == "ok":
        return _ok_text("Sạc pin " + str(battery.get("name")))
    return "Pin {} không sạc".format(battery.get("name")), "Đang cắm AC nhưng trạng thái là {} ở mức {}%.".format(
        battery.get("status"), battery.get("capacity_percent")
    )


def _failed_units(snapshot):
    return [("systemd", len(_get(snapshot, "failed_units") or []), {"units": _get(snapshot, "failed_units") or []})]


def _describe_failed_units(level, value, context):
    if level == "ok":
        return _ok_text("Systemd")
    units = ", ".join(context.get("units") or [])
    return (
        "Systemd có unit lỗi",
        "Các unit lỗi: {}. Kiểm tra `systemctl status <unit>`; sau khi xử lý dùng `systemctl reset-failed`.".format(
            units
        ),
    )


def _thermal_throttle(snapshot):
    item = _get(snapshot, "thermal_throttle") or {}
    value = item.get("throttled_percent")
    return [] if value is None else [("cpu", value, item)]


def _describe_thermal_throttle(level, value, context):
    if level == "ok":
        return _ok_text("Hạ xung nhiệt CPU")
    minutes = max(1, int(round((context.get("window_seconds") or 600) / 60.0)))
    return (
        "CPU bị hạ xung nhiệt {:.0f}% thời gian".format(value),
        "Trong {} phút qua CPU bị giảm xung {:.0f}% thời gian vì quá nóng — máy chậm hẳn. "
        "Kiểm tra quạt/khe tản nhiệt, vệ sinh bụi, kê cao laptop.".format(minutes, value),
    )


def build_rules():
    """Trả dict tên luật -> ThresholdRule. Tên khớp khóa trong config['rules']."""
    return {
        "memory_used": ThresholdRule("memory_used", _memory_used, _describe_memory, hysteresis=3),
        "swap_used": ThresholdRule("swap_used", _swap_used, _describe_swap, hysteresis=5),
        "memory_pressure": ThresholdRule("memory_pressure", _memory_pressure, _describe_memory_pressure, hysteresis=5),
        "io_pressure": ThresholdRule("io_pressure", _io_pressure, _describe_io_pressure, hysteresis=10),
        "io_latency": ThresholdRule("io_latency", _io_latency, _describe_io_latency, hysteresis=100),
        "temperature": ThresholdRule("temperature", _temperature, _describe_temperature, hysteresis=4),
        "disk_free_gb": ThresholdRule(
            "disk_free_gb", _disk_free, _describe_disk_free, higher_is_worse=False, hysteresis=0.5
        ),
        "disk_readonly": ThresholdRule("disk_readonly", _disk_readonly, _describe_readonly),
        "battery_wear": ThresholdRule("battery_wear", _battery_wear, _describe_battery_wear, higher_is_worse=False),
        "battery_not_charging": ThresholdRule(
            "battery_not_charging", _battery_not_charging, _describe_battery_not_charging
        ),
        "failed_units": ThresholdRule("failed_units", _failed_units, _describe_failed_units),
        "thermal_throttle": ThresholdRule(
            "thermal_throttle", _thermal_throttle, _describe_thermal_throttle, hysteresis=3
        ),
    }


# disk_readonly không có ngưỡng trong config: 1 = critical ngay
FIXED_SETTINGS = {"disk_readonly": {"warning": 1, "critical": 1, "for_seconds": 0}}


class RuleEngine:
    def __init__(self, config):
        self.rules = build_rules()
        self.config = config

    def evaluate(self, snapshot, now):
        notify = self.config["notify"]
        repeat = notify.get("repeat_minutes", 10) * 60
        repeat_rules = notify.get("repeat_rules", "__legacy__")
        alerts = []
        for name, rule in self.rules.items():
            settings = dict(self.config["rules"].get(name, {}))
            settings.update(FIXED_SETTINGS.get(name, {}))
            if "warning" not in settings:
                continue
            if name == "failed_units":
                ignored = settings.get("ignore") or []
                units = [
                    u
                    for u in (_get(snapshot, "failed_units") or [])
                    if not any(fnmatch.fnmatchcase(u, p) for p in ignored)
                ]
                snapshot = dict(snapshot or {}, failed_units=units)
            rule_repeat = 0 if name == "battery_wear" else repeat
            if repeat_rules != "__legacy__":
                rule_repeat = rule_repeat if repeat_rules is None or name in repeat_rules else 0
            alerts.extend(rule.evaluate(snapshot, settings, now, rule_repeat))
        return alerts
