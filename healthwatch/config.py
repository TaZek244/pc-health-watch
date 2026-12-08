"""Cấu hình mặc định + nạp từ ~/.config/pc-health-watch/config.json (ghi đè từng phần)."""

import copy
import json
import os

from . import util

# Ngưỡng chọn cho máy để bàn/laptop phổ thông. warning/critical theo đơn vị của từng luật;
# for_seconds = giá trị phải vượt ngưỡng liên tục bấy lâu mới báo (tránh báo vì đỉnh nhọn).
DEFAULTS = {
    "interval_seconds": 5,
    "record_every_seconds": 10,
    "retention_days": 14,
    "recording": {
        "normal_seconds": 30,
        "elevated_seconds": 2,
        "cooldown_seconds": 120,
        "elevated": {"memory_percent": 80, "temp_c": 85},
    },
    "storage": {"retention_days": 14, "max_total_mb": 200, "compress_after_days": 1},
    "rules": {
        # % RAM đã dùng (theo MemAvailable)
        "memory_used": {"enabled": True, "warning": 90, "critical": 96, "for_seconds": 20},
        # % swap đã dùng
        "swap_used": {"enabled": True, "warning": 70, "critical": 90, "for_seconds": 30},
        # PSI memory full avg10 (% thời gian MỌI tác vụ bị nghẽn vì RAM) — dấu hiệu sắp đơ rõ nhất
        "memory_pressure": {"enabled": True, "warning": 10, "critical": 30, "for_seconds": 10},
        # PSI io full avg10 — ổ đĩa nghẽn, giao diện sẽ giật/đứng
        "io_pressure": {"enabled": True, "warning": 30, "critical": 60, "for_seconds": 20},
        # Thời gian chờ trung bình mỗi lệnh I/O (ms) — SSD khỏe thường < 20 ms
        "io_latency": {"enabled": True, "warning": 300, "critical": 1500, "for_seconds": 15},
        # °C của cảm biến nóng nhất
        "temperature": {"enabled": True, "warning": 88, "critical": 97, "for_seconds": 15},
        # GB trống tối thiểu trên mỗi phân vùng (thấp là xấu)
        "disk_free_gb": {"enabled": True, "warning": 5, "critical": 1, "for_seconds": 0},
        # Phân vùng hệ thống bị remount read-only (thường do lỗi đĩa)
        "disk_readonly": {"enabled": True},
        # Lỗi kernel nguy hiểm trong journal (I/O error, OOM, hung task, GPU...)
        "kernel_log": {"enabled": True, "min_severity": "warning"},
        # Sức khỏe SSD qua smartctl (cần sudo không mật khẩu cho smartctl — xem README)
        "smart": {"enabled": True, "every_minutes": 360},
        "battery_wear": {"enabled": True, "warning": 60, "critical": 60, "for_seconds": 0},
        "battery_not_charging": {"enabled": True, "warning": 1, "critical": 1, "for_seconds": 300},
        "failed_units": {
            "enabled": True,
            "warning": 1,
            "critical": 3,
            "for_seconds": 0,
            "ignore": ["NetworkManager-wait-online.service", "systemd-networkd-wait-online.service"],
        },
        "thermal_throttle": {
            "enabled": True,
            "warning": 10,
            "critical": 30,
            "for_seconds": 60,
        },  # % thời gian bị hạ xung / 10 phút
    },
    # Thăm dò giao diện (gnome-shell/X/...) cho freeze watchdog: chỉ TIMEOUT mới tính là treo
    "gui_probe": {"enabled": True, "interval_seconds": 10, "timeout_seconds": 8},
    "notify": {
        "command": None,  # hook desktop riêng, ví dụ ["my-notifier", "{severity}", "{title}", "{body}"]
        "desktop": True,  # notify-send
        "popup": True,  # cửa sổ GTK giữa màn hình cho mức critical
        "sound": True,  # tiếng bíp khi critical
        "repeat_minutes": 10,  # nhắc lại cảnh báo critical còn kéo dài
        "repeat_rules": [
            "memory_pressure",
            "memory_used",
            "swap_used",
            "temperature",
            "disk_free_gb",
            "disk_readonly",
            "io_latency",
            "smart",
        ],
        "recovered": "critical",  # chỉ báo phục hồi của cảnh báo critical
        "min_severity": "warning",  # info chỉ ghi hộp đen và log
    },
    # Hành động cứu máy. TẮT mặc định — bật nếu bạn chấp nhận tool tự đóng ứng dụng.
    "actions": {
        "relieve_memory": {
            "enabled": False,
            "pressure_full_avg10": 40,  # PSI memory full avg10 vượt mức này...
            "for_seconds": 15,  # ...liên tục bấy lâu thì gửi SIGTERM tiến trình ngốn RAM nhất của bạn
            "protect": [
                "gnome-shell",
                "Xorg",
                "Xwayland",
                "systemd",
                "pulseaudio",
                "pipewire",
                "sshd",
                "Hyprland",
                "sway",
                "kwin_wayland",
                "kwin_x11",
                "wayfire",
                "niri",
                "labwc",
                "i3",
                "wireplumber",
                "pipewire-pulse",
                "dbus-daemon",
                "dbus-broker",
                "dunst",
                "mako",
                "waybar",
                "greetd",
                "systemd-logind",
            ],
        }
    },
}


def _merge(base, override):
    """Ghi đè đệ quy; chỉ nhận khóa có trong mặc định và cùng kiểu (số nguyên/thực coi như nhau)."""
    for key, value in override.items():
        if key not in base:
            continue
        current = base[key]
        if isinstance(current, dict):
            if isinstance(value, dict):
                _merge(current, value)
        elif isinstance(current, bool):
            if isinstance(value, bool):
                base[key] = value
        elif isinstance(current, (int, float)):
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                base[key] = value
        elif isinstance(current, list):
            if value is None:
                base[key] = None
            elif isinstance(value, list) and all(isinstance(x, str) for x in value):
                base[key] = value
        elif isinstance(current, str):
            if isinstance(value, str):
                base[key] = value
    return base


def default_path():
    return os.environ.get("HEALTHWATCH_CONFIG") or os.path.join(util.config_dir(), "config.json")


def load_config(path=None):
    """Trả (config, lỗi_hoặc_None). File thiếu = dùng mặc định, file hỏng = mặc định + báo lỗi."""
    config = copy.deepcopy(DEFAULTS)
    path = path or default_path()
    try:
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
    except FileNotFoundError:
        return config, None
    except (OSError, ValueError) as error:
        return config, f"Không đọc được {path}: {error}"
    if not isinstance(raw, dict):
        return config, f"{path} phải là một object JSON"
    config = _merge(config, raw)
    # Danh sách người dùng bổ sung, nhưng các tiến trình nền mặc định luôn được bảo vệ.
    default_protect = DEFAULTS["actions"]["relieve_memory"]["protect"]
    configured_protect = config["actions"]["relieve_memory"].get("protect") or []
    config["actions"]["relieve_memory"]["protect"] = list(dict.fromkeys(default_protect + configured_protect))
    warning = None
    notify_raw = raw.get("notify")
    if isinstance(notify_raw, dict) and notify_raw.get("command") is not None:
        command = notify_raw["command"]
        if isinstance(command, list) and command and all(isinstance(item, str) and item for item in command):
            config["notify"]["command"] = command
        else:  # _merge không chép (mặc định None) → giữ None, vẫn xử lý phần còn lại của file
            config["notify"]["command"] = None
            warning = "notify.command phải là một list không rỗng gồm các chuỗi; bỏ qua cấu hình này"
    if isinstance(notify_raw, dict):
        recovered = notify_raw.get("recovered")
        if recovered in (True, False, "critical"):
            config["notify"]["recovered"] = recovered
        repeat_rules = notify_raw.get("repeat_rules")
        if repeat_rules is None or (isinstance(repeat_rules, list) and all(isinstance(x, str) for x in repeat_rules)):
            config["notify"]["repeat_rules"] = repeat_rules
        minimum = notify_raw.get("min_severity")
        if minimum in ("info", "warning", "critical"):
            config["notify"]["min_severity"] = minimum
    # Tương thích cấu hình cũ; khóa mới trong storage được ưu tiên nếu có mặt.
    if "recording" not in raw or not isinstance(raw.get("recording"), dict) or "normal_seconds" not in raw["recording"]:
        if "record_every_seconds" in raw and isinstance(raw["record_every_seconds"], (int, float)):
            config["recording"]["normal_seconds"] = config["record_every_seconds"]
    if not isinstance(raw.get("storage"), dict) or "retention_days" not in raw["storage"]:
        if "retention_days" in raw:
            config["storage"]["retention_days"] = config["retention_days"]
    config["retention_days"] = config["storage"]["retention_days"]
    return config, warning
