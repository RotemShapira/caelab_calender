"""
Central typed accessors for configurable AppSetting values stored in SQLite:
  - Reminder send time (HH:MM, editable by Admin & Lab Manager)
  - Calendar color palette (editable by Admin)
  - Potentiostat open/weekend unlimited-channel window (editable by Admin)
  - Maximum advance booking horizon in days (default 60, editable by Admin)
  - Booking page media banner (photo or short video, editable by Admin)
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from .database import DATABASE_URL
from .models import AppSetting

# ---------------------------------------------------------------------------
# Setting keys
# ---------------------------------------------------------------------------
SETTING_REMINDER_TIME = "reminder_time"
SETTING_ALL_DAY_CONFIRM_TIME = "all_day_confirm_time"
SETTING_CONFIRM_WINDOW_HOURS = "confirm_window_hours"
SETTING_MAX_BOOKING_ADVANCE_DAYS = "max_booking_advance_days"
SETTING_DATE_FORMAT = "date_format"

SETTING_PW_MIN_LENGTH = "pw_min_length"
SETTING_PW_REQUIRE_UPPER = "pw_require_upper"
SETTING_PW_REQUIRE_SPECIAL = "pw_require_special"

DATE_FORMAT_OPTIONS: list[tuple[str, str, str]] = [
    ("DD/MM/YY", "%d/%m/%y", "DD/MM/YY — European short (e.g. 01/12/26)"),
    ("DD/MM/YYYY", "%d/%m/%Y", "DD/MM/YYYY — European full (e.g. 01/12/2026)"),
    ("MM/DD/YY", "%m/%d/%y", "MM/DD/YY — US short (e.g. 12/01/26)"),
    ("MM/DD/YYYY", "%m/%d/%Y", "MM/DD/YYYY — US full (e.g. 12/01/2026)"),
    ("YYYY-MM-DD", "%Y-%m-%d", "YYYY-MM-DD — ISO (e.g. 2026-12-01)"),
]
DATE_FORMAT_MAP: dict[str, str] = {code: fmt for code, fmt, _ in DATE_FORMAT_OPTIONS}
DEFAULT_DATE_FORMAT = "DD/MM/YY"

SETTING_POT_OPEN_ENABLED = "pot_open_enabled"
SETTING_POT_OPEN_START_DAY = "pot_open_start_day"    # 0=Mon .. 6=Sun (default 3=Thu)
SETTING_POT_OPEN_START_TIME = "pot_open_start_time"  # "HH:MM" (default "14:00")
SETTING_POT_OPEN_END_DAY = "pot_open_end_day"        # 0=Mon .. 6=Sun (default 6=Sun)
SETTING_POT_OPEN_END_TIME = "pot_open_end_time"      # "HH:MM" (default "08:00")

SETTING_MEDIA_ENABLED = "booking_media_enabled"
SETTING_MEDIA_FILENAME = "booking_media_filename"
SETTING_MEDIA_MIME = "booking_media_mime"
SETTING_MEDIA_KIND = "booking_media_kind"            # "image" | "video"
SETTING_MEDIA_CAPTION = "booking_media_caption"
SETTING_MEDIA_VERSION = "booking_media_version"

# Calendar color keys & defaults
DEFAULT_CALENDAR_COLORS: dict[str, str] = {
    "selected": "#0d6efd",          # Selected date / hour highlight
    "booked_full": "#dc3545",       # Booking calendar: booked full day (other user) & approved holiday booking
    "booked_partial": "#f1aeb5",    # Booking calendar: partially booked (other user)
    "my_booking": "#198754",        # Your own booking / approved hourly slot
    "my_partial": "#a3cfbb",        # Booking calendar: your partial booking
    "approved_allday": "#28a745",   # Approved schedules: booked all day
    "approved_partial": "#20c997",  # Approved schedules: booked partial hours
    "approved_weekend": "#fd7e14",  # Approved schedules: booked on weekend
    "weekend": "#dbe9f6",           # Weekend (Fri/Sat)
    "holiday": "#e8daef",           # Holiday
}

COLOR_SETTING_PREFIX = "cal_color_"
ALL_COLOR_SETTING_KEYS: tuple[str, ...] = tuple(
    f"{COLOR_SETTING_PREFIX}{k}" for k in DEFAULT_CALENDAR_COLORS
)

WEEKDAY_OPTIONS: list[tuple[int, str]] = [
    (6, "Sunday"),
    (0, "Monday"),
    (1, "Tuesday"),
    (2, "Wednesday"),
    (3, "Thursday"),
    (4, "Friday"),
    (5, "Saturday"),
]
WEEKDAY_NAMES: dict[int, str] = dict(WEEKDAY_OPTIONS)

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

EXPORTABLE_CUSTOM_SETTING_KEYS: tuple[str, ...] = (
    SETTING_REMINDER_TIME,
    SETTING_ALL_DAY_CONFIRM_TIME,
    SETTING_CONFIRM_WINDOW_HOURS,
    SETTING_MAX_BOOKING_ADVANCE_DAYS,
    SETTING_DATE_FORMAT,
    SETTING_PW_MIN_LENGTH,
    SETTING_PW_REQUIRE_UPPER,
    SETTING_PW_REQUIRE_SPECIAL,
    SETTING_POT_OPEN_ENABLED,
    SETTING_POT_OPEN_START_DAY,
    SETTING_POT_OPEN_START_TIME,
    SETTING_POT_OPEN_END_DAY,
    SETTING_POT_OPEN_END_TIME,
    *ALL_COLOR_SETTING_KEYS,
)


def _get_raw(db: Session, key: str, default: str = "") -> str:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row is None or row.value is None:
        return default
    return row.value


def set_raw(db: Session, key: str, value: str) -> None:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value


def is_valid_hhmm(val: str) -> bool:
    return bool(_TIME_HHMM_RE.match(val.strip()))


def is_valid_hex_color(val: str) -> bool:
    return bool(_HEX_COLOR_RE.match(val.strip()))


# ---------------------------------------------------------------------------
# 1. Reminder time (HH:MM)
# ---------------------------------------------------------------------------
def get_reminder_time_str(db: Session) -> str:
    env_hour = os.getenv("REMINDER_HOUR", "18").strip()
    try:
        h = max(0, min(23, int(env_hour)))
    except ValueError:
        h = 18
    fallback = f"{h:02d}:00"
    raw = _get_raw(db, SETTING_REMINDER_TIME, "").strip()
    return raw if is_valid_hhmm(raw) else fallback


def get_reminder_time_tuple(db: Session) -> tuple[int, int]:
    t = get_reminder_time_str(db)
    hh, mm = t.split(":")
    return int(hh), int(mm)


def get_all_day_confirm_time_str(db: Session) -> str:
    raw = _get_raw(db, SETTING_ALL_DAY_CONFIRM_TIME, "").strip()
    return raw if is_valid_hhmm(raw) else "09:00"


def get_all_day_confirm_time_tuple(db: Session) -> tuple[int, int]:
    t = get_all_day_confirm_time_str(db)
    hh, mm = t.split(":")
    return int(hh), int(mm)


def get_confirm_window_hours(db: Session) -> int:
    """
    How many hours before a session's start/cutoff time users are allowed to
    confirm their booking (default 24 hours; allowed range 1 to 720 hours).
    """
    raw = _get_raw(db, SETTING_CONFIRM_WINDOW_HOURS, "24").strip()
    try:
        val = int(raw)
        return max(1, min(720, val))
    except ValueError:
        return 24


def booking_confirmation_bounds(
    booking,
    all_day_cutoff: tuple[int, int],
    confirm_window_hours: int,
) -> tuple[datetime, datetime]:
    """
    Returns `(opens_at, deadline_at)` in server local time for a booking.
    Users can confirm once `now >= opens_at` and must confirm before `deadline_at`.
    """
    hh, mm = all_day_cutoff
    if getattr(booking, "start_time", None) and ":" in booking.start_time:
        try:
            parts = booking.start_time.split(":")
            hh, mm = int(parts[0]), int(parts[1])
        except ValueError:
            hh, mm = all_day_cutoff
    deadline_at = datetime(
        booking.start_date.year,
        booking.start_date.month,
        booking.start_date.day,
        hh,
        mm,
    )
    opens_at = deadline_at - timedelta(hours=confirm_window_hours)
    return opens_at, deadline_at


# ---------------------------------------------------------------------------
# 2. Calendar Colors
# ---------------------------------------------------------------------------
def get_calendar_colors(db: Session) -> dict[str, str]:
    keys = list(ALL_COLOR_SETTING_KEYS)
    rows = db.query(AppSetting).filter(AppSetting.key.in_(keys)).all()
    saved = {r.key: (r.value or "").strip() for r in rows}
    colors: dict[str, str] = {}
    for name, default_hex in DEFAULT_CALENDAR_COLORS.items():
        val = saved.get(f"{COLOR_SETTING_PREFIX}{name}", "")
        colors[name] = val.lower() if is_valid_hex_color(val) else default_hex
    return colors


# ---------------------------------------------------------------------------
# 3. Potentiostat Open / Weekend Unlimited-Channel Window
# ---------------------------------------------------------------------------
def get_pot_open_window_config(db: Session) -> dict[str, Any]:
    enabled_raw = _get_raw(db, SETTING_POT_OPEN_ENABLED, "1").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")

    def _int_day(key: str, default: int) -> int:
        raw = _get_raw(db, key, str(default)).strip()
        try:
            v = int(raw)
            return v if 0 <= v <= 6 else default
        except ValueError:
            return default

    start_day = _int_day(SETTING_POT_OPEN_START_DAY, 3)  # Thursday
    end_day = _int_day(SETTING_POT_OPEN_END_DAY, 6)      # Sunday

    raw_st = _get_raw(db, SETTING_POT_OPEN_START_TIME, "14:00").strip()
    start_time = raw_st if is_valid_hhmm(raw_st) else "14:00"

    raw_et = _get_raw(db, SETTING_POT_OPEN_END_TIME, "08:00").strip()
    end_time = raw_et if is_valid_hhmm(raw_et) else "08:00"

    return {
        "enabled": enabled,
        "start_day": start_day,
        "start_day_name": WEEKDAY_NAMES[start_day],
        "start_time": start_time,
        "end_day": end_day,
        "end_day_name": WEEKDAY_NAMES[end_day],
        "end_time": end_time,
    }


def get_active_pot_open_window(
    db: Session,
    now: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    """
    If the potentiostat open-booking window is enabled AND `now` is currently
    inside the weekly window (e.g., between Thursday 14:00 and Sunday 08:00),
    returns `(window_start_dt, window_end_dt)`. Otherwise returns None.

    When active, any channel that is NOT already booked can be scheduled in
    unlimited quantities by a user for times inside `[window_start, window_end)`.
    """
    cfg = get_pot_open_window_config(db)
    if not cfg["enabled"]:
        return None

    now_dt = now or datetime.now()
    sh, sm = (int(x) for x in cfg["start_time"].split(":"))
    eh, em = (int(x) for x in cfg["end_time"].split(":"))

    week_minutes = 7 * 1440
    start_wmin = cfg["start_day"] * 1440 + sh * 60 + sm
    end_wmin = cfg["end_day"] * 1440 + eh * 60 + em
    window_len = (end_wmin - start_wmin) % week_minutes
    if window_len <= 0:
        return None

    now_wmin = now_dt.weekday() * 1440 + now_dt.hour * 60 + now_dt.minute
    elapsed = (now_wmin - start_wmin) % week_minutes
    if elapsed < window_len:
        base_now = now_dt.replace(second=0, microsecond=0)
        win_start = base_now - timedelta(minutes=elapsed)
        win_end = win_start + timedelta(minutes=window_len)
        return (win_start, win_end)
    return None


# ---------------------------------------------------------------------------
# 4. Max Advance Booking Horizon (days)
# ---------------------------------------------------------------------------
def get_max_booking_advance_days(db: Session) -> int:
    raw = _get_raw(db, SETTING_MAX_BOOKING_ADVANCE_DAYS, "60").strip()
    try:
        val = int(raw)
        return max(1, min(3650, val))
    except ValueError:
        return 60


# ---------------------------------------------------------------------------
# 4b. User Password Policy (Admin-configurable)
# ---------------------------------------------------------------------------
def get_password_policy(db: Session) -> dict[str, Any]:
    raw_len = _get_raw(db, SETTING_PW_MIN_LENGTH, "8").strip()
    try:
        min_length = max(4, min(64, int(raw_len)))
    except ValueError:
        min_length = 8

    req_upper_raw = _get_raw(db, SETTING_PW_REQUIRE_UPPER, "1").strip().lower()
    require_upper = req_upper_raw not in ("0", "false", "no", "off")

    req_special_raw = _get_raw(db, SETTING_PW_REQUIRE_SPECIAL, "1").strip().lower()
    require_special = req_special_raw not in ("0", "false", "no", "off")

    return {
        "min_length": min_length,
        "require_upper": require_upper,
        "require_special": require_special,
    }


# ---------------------------------------------------------------------------
# 4c. Date Display Format (Admin-configurable, default European DD/MM/YY)
# ---------------------------------------------------------------------------
def get_date_format(db: Session) -> str:
    raw = _get_raw(db, SETTING_DATE_FORMAT, DEFAULT_DATE_FORMAT).strip().upper()
    return raw if raw in DATE_FORMAT_MAP else DEFAULT_DATE_FORMAT


def format_date_value(val: date | datetime | str | None, fmt_code: str = DEFAULT_DATE_FORMAT) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, datetime):
        d = val.date()
    elif isinstance(val, date):
        d = val
    elif isinstance(val, str):
        s = val.strip()
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            return s
    else:
        return str(val)
    py_fmt = DATE_FORMAT_MAP.get((fmt_code or DEFAULT_DATE_FORMAT).upper(), "%d/%m/%y")
    return d.strftime(py_fmt)


def format_booking_span(
    start_date: date,
    end_date: date,
    start_time: str | None,
    end_time: str | None,
    fmt_code: str = DEFAULT_DATE_FORMAT,
) -> str:
    sd = format_date_value(start_date, fmt_code)
    ed = format_date_value(end_date, fmt_code)
    if start_time and end_time:
        return f"{sd} {start_time} to {ed} {end_time}"
    if sd == ed:
        return f"{sd} (All Day)"
    return f"{sd} (All Day) to {ed} (All Day)"


# ---------------------------------------------------------------------------
# 5. Booking Page Media Bracket (writable inside /app/data/media)
# ---------------------------------------------------------------------------
MAX_MEDIA_BYTES = 25 * 1024 * 1024  # 25 MB

ALLOWED_MEDIA_SPECS: dict[str, tuple[str, str]] = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
    ".mp4": ("video", "video/mp4"),
    ".webm": ("video", "video/webm"),
    ".mov": ("video", "video/quicktime"),
}


def get_media_dir() -> Path:
    prefix = "sqlite:///"
    if DATABASE_URL.startswith(prefix):
        base_dir = Path(DATABASE_URL[len(prefix):]).parent
    else:
        base_dir = Path("/app/data")
    media_dir = base_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    return media_dir


def get_booking_media_config(db: Session) -> dict[str, Any]:
    enabled = _get_raw(db, SETTING_MEDIA_ENABLED, "0").strip() == "1"
    filename = _get_raw(db, SETTING_MEDIA_FILENAME, "").strip()
    mime = _get_raw(db, SETTING_MEDIA_MIME, "").strip()
    kind = _get_raw(db, SETTING_MEDIA_KIND, "").strip()
    caption = _get_raw(db, SETTING_MEDIA_CAPTION, "").strip()
    version = _get_raw(db, SETTING_MEDIA_VERSION, "1").strip() or "1"

    file_path: Path | None = None
    has_file = False
    if filename and "/" not in filename and "\\" not in filename and ".." not in filename:
        candidate = get_media_dir() / filename
        if candidate.is_file():
            file_path = candidate
            has_file = True

    return {
        "enabled": enabled,
        "filename": filename if has_file else "",
        "mime": mime if has_file else "",
        "kind": kind if has_file else "",
        "caption": caption,
        "version": version,
        "has_file": has_file,
        "file_path": file_path,
    }


def detect_media_signature(header: bytes, ext: str) -> bool:
    """Basic magic-byte check to prevent HTML/SVG/script spoofing."""
    if ext == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return header.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    if ext in (".mp4", ".mov"):
        return len(header) >= 8 and header[4:8] == b"ftyp"
    if ext == ".webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    return False
