"""排班、工时、工薪的纯计算逻辑。

这个模块刻意不依赖 AstrBot，方便单独运行测试：
    python -m tests.test_planner
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
REST_MODE_CHOICES = (4, 6, 8)

_TIME_RE = re.compile(r"^(\d{1,2})\s*[:：时点]\s*(\d{1,2})?$")
_MONTH_RE = re.compile(r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*月?$")


# --------------------------------------------------------------------------- #
# 基础类型
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Profile:
    """一个用户（员工）的排班与薪资设置。"""

    rest_mode: int = 4
    shift_start: str = "09:00"
    shift_end: str = "18:00"
    break_minutes: int = 60
    prefer_weekend: bool = True
    hourly_rate: float = 0.0
    monthly_salary: float = 0.0
    pay_mode: str = "hourly"
    overtime_rate: float = 1.5
    overtime_enabled: bool = True
    standard_hours: float = 8.0
    absence_deduction: bool = False
    rest_day_as_overtime: bool = True
    employment_stage: str = "regular"  # intern / regular

    def normalized(self) -> "Profile":
        """把非法值收敛到可用范围，避免用户输入把统计算崩。"""
        rest_mode = int(self.rest_mode) if str(self.rest_mode).isdigit() else 4
        if rest_mode not in REST_MODE_CHOICES:
            rest_mode = 4
        break_minutes = max(0, min(int(self.break_minutes or 0), 480))
        hourly = max(0.0, float(self.hourly_rate or 0.0))
        monthly = max(0.0, float(self.monthly_salary or 0.0))
        pay_mode = "monthly" if str(self.pay_mode or "").lower() == "monthly" else "hourly"
        if pay_mode == "monthly" and monthly <= 0:
            pay_mode = "hourly"
        overtime = max(1.0, float(self.overtime_rate or 1.0))
        standard_hours = max(1.0, min(float(self.standard_hours or 8.0), 24.0))
        stage = str(self.employment_stage or "regular").strip().lower()
        if stage not in {"intern", "regular"}:
            stage = "regular"
        return Profile(
            rest_mode=rest_mode,
            shift_start=normalize_hhmm(self.shift_start, "09:00"),
            shift_end=normalize_hhmm(self.shift_end, "18:00"),
            break_minutes=break_minutes,
            prefer_weekend=bool(self.prefer_weekend),
            hourly_rate=hourly,
            monthly_salary=monthly,
            pay_mode=pay_mode,
            overtime_rate=overtime,
            overtime_enabled=bool(self.overtime_enabled),
            standard_hours=standard_hours,
            absence_deduction=bool(self.absence_deduction),
            rest_day_as_overtime=bool(self.rest_day_as_overtime),
            employment_stage=stage,
        )

    @property
    def daily_minutes(self) -> int:
        return shift_minutes(self.shift_start, self.shift_end, self.break_minutes)


@dataclass(slots=True)
class DaySlot:
    """排班表中的一天。"""

    day: str  # ISO 日期，YYYY-MM-DD
    kind: str  # work / rest / leave
    start: str = ""
    end: str = ""
    planned_minutes: int = 0
    weekday: int = 0

    @property
    def is_work(self) -> bool:
        return self.kind == "work"


@dataclass(slots=True)
class Punch:
    """一条打卡记录（一个工作段）。"""

    day: str
    start: str
    end: str | None
    minutes: int
    note: str = ""
    punch_id: int | None = None

    @property
    def is_open(self) -> bool:
        return self.end is None


@dataclass(slots=True)
class DayStats:
    day: str
    weekday: int
    kind: str
    start: str
    end: str
    planned_minutes: int
    actual_minutes: int
    normal_minutes: int
    overtime_minutes: int
    attended: bool
    absent: bool
    is_today: bool
    is_future: bool
    punches: list[Punch] = field(default_factory=list)
    live_minutes: int = 0
    special_name: str = ""
    special_mode: str = ""
    special_amount: float = 0.0
    special_hourly: float = 0.0
    special_pay: float = 0.0
    special_bonus: float = 0.0
    special_planned_bonus: float = 0.0

    @property
    def status(self) -> str:
        if self.kind == "leave":
            return "leave"
        if self.kind == "prejob":
            return "done" if self.attended else "prejob"
        if self.kind == "rest":
            return "overtime" if self.actual_minutes else "rest"
        if self.attended:
            return "done"
        if self.absent:
            return "absent"
        if self.is_future:
            return "planned"
        return "missed"


# --------------------------------------------------------------------------- #
# 时间与日期工具
# --------------------------------------------------------------------------- #
def parse_hhmm(value: object, default: str = "09:00") -> int:
    """把 '09:00' / '9点' / '930' 解析成距零点的分钟数。"""
    if isinstance(value, (int, float)):
        hour = int(value)
        if 0 <= hour <= 23:
            return hour * 60
        value = default
    text = str(value or "").strip() or default
    match = _TIME_RE.match(text)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    digits = re.sub(r"\D", "", text)
    if len(digits) in (3, 4):
        hour = int(digits[:-2])
        minute = int(digits[-2:])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    hour_only = re.match(r"^(\d{1,2})$", text)
    if hour_only and 0 <= int(hour_only.group(1)) <= 23:
        return int(hour_only.group(1)) * 60
    if default and text != default:
        return parse_hhmm(default, "09:00") if default != "09:00" else 9 * 60
    return 9 * 60


def normalize_hhmm(value: object, default: str = "09:00") -> str:
    return format_hhmm(parse_hhmm(value, default))


def format_hhmm(minutes: int) -> str:
    minutes = int(minutes) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def shift_minutes(start: str, end: str, break_minutes: int = 60) -> int:
    """一个班次的实际工作分钟数，支持跨天夜班，饭休按规则扣除。"""
    start_min = parse_hhmm(start, "09:00")
    end_min = parse_hhmm(end, "18:00")
    if end_min <= start_min:
        end_min += 24 * 60
    total = end_min - start_min
    # 4 小时以下的短班不扣饭休，避免被扣成 0
    if total >= 240 and break_minutes:
        total -= int(break_minutes)
    return max(0, total)


def human_minutes(minutes: int | float) -> str:
    """把分钟数变成 '8.0h' 这种带一位小数的写法。"""
    return f"{float(minutes or 0) / 60:.1f}h"


def human_hours_long(minutes: int | float) -> str:
    minutes = int(round(float(minutes or 0)))
    hours, mins = divmod(minutes, 60)
    if mins:
        return f"{hours}小时{mins}分"
    return f"{hours}小时"


def parse_month(value: object, fallback: date | None = None) -> str:
    """把各种月份写法统一成 YYYY-MM。"""
    fallback = fallback or date.today()
    text = str(value or "").strip()
    if not text:
        return f"{fallback.year:04d}-{fallback.month:02d}"
    if text in {"本月", "这个月", "当月", "current"}:
        return f"{fallback.year:04d}-{fallback.month:02d}"
    if text in {"下个月", "下月", "next"}:
        index = fallback.year * 12 + fallback.month
        return f"{index // 12:04d}-{index % 12 + 1:02d}"
    if text in {"上个月", "上月", "prev", "last"}:
        index = fallback.year * 12 + fallback.month - 2
        return f"{index // 12:04d}-{index % 12 + 1:02d}"
    match = _MONTH_RE.match(text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
    if re.match(r"^\d{1,2}$", text):
        month = int(text)
        if 1 <= month <= 12:
            return f"{fallback.year:04d}-{month:02d}"
    month_only = re.match(r"^(\d{1,2})\s*月$", text)
    if month_only:
        month = int(month_only.group(1))
        if 1 <= month <= 12:
            return f"{fallback.year:04d}-{month:02d}"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return text[:7]
    return f"{fallback.year:04d}-{fallback.month:02d}"


def month_bounds(month: str) -> tuple[date, date]:
    year, mon = int(month[:4]), int(month[5:7])
    first = date(year, mon, 1)
    last = date(year, mon, calendar.monthrange(year, mon)[1])
    return first, last


def shift_month(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_label(month: str) -> str:
    return f"{int(month[:4])}年{int(month[5:7])}月"


# --------------------------------------------------------------------------- #
# 排班算法
# --------------------------------------------------------------------------- #
def _weekend_rests(year: int, month: int, count: int) -> list[int]:
    """尽量把休息日排到真实的周六/周日。返回 1-based 的日期列表。"""
    days_in_month = calendar.monthrange(year, month)[1]
    sundays = [
        day for day in range(1, days_in_month + 1) if date(year, month, day).weekday() == 6
    ]
    pairs = [
        (day, day + 1)
        for day in range(1, days_in_month)
        if date(year, month, day).weekday() == 5
        and date(year, month, day + 1).weekday() == 6
    ]

    picks: list[int] = []
    if count == 4:
        # 单休：每周日，月内 4 或 5 个周日，居中取 4 个
        if len(sundays) >= 4:
            start = (len(sundays) - 4) // 2
            picks = sundays[start : start + 4]
        else:
            picks = list(sundays)
    elif count >= 6 and count % 2 == 0:
        # 双休/大小周：按完整的周末对取，居中
        need = count // 2
        if len(pairs) >= need:
            start = (len(pairs) - need) // 2
            for pair in pairs[start : start + need]:
                picks.extend(pair)

    used = set(picks)
    if len(used) < count:
        # 周末日不够时用离月中最近的周末补齐
        extras = [
            day
            for day in range(1, days_in_month + 1)
            if date(year, month, day).weekday() >= 5 and day not in used
        ]
        extras.sort(key=lambda day: (abs(day - days_in_month / 2), day))
        for day in extras:
            used.add(day)
            if len(used) >= count:
                break
    return sorted(used)


def rest_days_for_month(
    year: int, month: int, rest_mode: int, prefer_weekend: bool = True
) -> list[int]:
    """返回本月休息日的「几号」列表，长度严格等于 rest_mode。

    周末优先时：月休 4 天 ≈ 每周单休，月休 6 天 ≈ 三个双休周末，月休 8 天 ≈ 双休。
    关闭周末优先后，按整月均匀间隔排休。
    """
    days_in_month = calendar.monthrange(year, month)[1]
    count = max(0, min(int(rest_mode or 0), days_in_month))
    if count == 0:
        return []

    if prefer_weekend:
        weekend_picks = _weekend_rests(year, month, count)
        if len(weekend_picks) >= count:
            return sorted(weekend_picks[:count])

    base: list[int] = []
    for index in range(count):
        # 1-based，用区间中点让首尾留白更均匀
        target = round((index + 0.5) * days_in_month / count)
        base.append(min(max(target, 1), days_in_month))

    picks: list[int] = []
    used: set[int] = set()
    for target in base:
        choice = target
        offset = 0
        while choice in used and offset < days_in_month:
            offset += 1
            choice = ((target - 1 + offset) % days_in_month) + 1
        picks.append(choice)
        used.add(choice)

    while len(picks) < count:
        candidates = [day for day in range(1, days_in_month + 1) if day not in used]
        if not candidates:
            break
        picks.append(candidates[0])
        used.add(picks[-1])

    return sorted(used)


def shift_type_label(profile: Profile) -> str:
    """按起止时间自动判断白班 / 夜班（跨天），不需要人手工指定。"""
    profile = profile.normalized()
    start = parse_hhmm(profile.shift_start, "09:00")
    end = parse_hhmm(profile.shift_end, "18:00")
    return "夜班（跨天）" if end <= start else "白班"


# 工厂两班倒的班次预设：白班 08:00-20:00，夜班 20:00-次日 08:00。
SHIFT_PRESETS: dict[str, tuple[str, str]] = {
    "day": ("08:00", "20:00"),
    "night": ("20:00", "08:00"),
}
SHIFT_PRESET_NAMES = {
    "白班": "day",
    "早班": "day",
    "白天": "day",
    "日班": "day",
    "day": "day",
    "夜班": "night",
    "晚班": "night",
    "晚上": "night",
    "两班倒": "night",
    "night": "night",
}


def shift_preset(name: str) -> tuple[str, str] | None:
    """把「白班 / 夜班」这类说法换成固定的上下班时间。"""
    key = SHIFT_PRESET_NAMES.get(str(name or "").strip().lower())
    return SHIFT_PRESETS.get(key) if key else None


def shift_is_night(profile: Profile) -> bool:
    profile = profile.normalized()
    start = parse_hhmm(profile.shift_start, "09:00")
    end = parse_hhmm(profile.shift_end, "18:00")
    return end <= start


def shift_range_label(start: str, end: str) -> str:
    """班次的展示文案，夜班写成「20:00-次日08:00」，避免看成 12 小时倒着走。"""
    start_text = str(start or "").strip()
    end_text = str(end or "").strip()
    if not start_text or not end_text:
        return f"{start_text}-{end_text}".strip("-")
    try:
        crosses = parse_hhmm(end_text, "18:00") <= parse_hhmm(start_text, "09:00")
    except (TypeError, ValueError):
        crosses = False
    return f"{start_text}-次日{end_text}" if crosses else f"{start_text}-{end_text}"


def stage_label(stage: str) -> str:
    return "实习" if str(stage or "").lower() == "intern" else "正式"


# --------------------------------------------------------------------------- #
# 自定义壁纸：宽图（整月排班）默认用 1、3，竖图（今日考勤）默认用 2
# --------------------------------------------------------------------------- #
WALLPAPER_MODES = ("auto", "random", "fixed", "off")
WALLPAPER_MODE_NAMES = {
    "自动": "auto",
    "auto": "auto",
    "随机": "random",
    "random": "random",
    "固定": "fixed",
    "fixed": "fixed",
    "关闭": "off",
    "不用": "off",
    "off": "off",
}
WALLPAPER_WIDE_POOL = ("w1", "w3")
WALLPAPER_TALL_POOL = ("w2",)


def wallpaper_mode(name: str) -> str | None:
    """把「自动 / 随机 / 固定 / 关闭」换成内部模式名。"""
    return WALLPAPER_MODE_NAMES.get(str(name or "").strip().lower())


def wallpaper_pick(
    kind: str, setting: dict | None, available, rng=None
) -> str:
    """按图片方向与后台设置挑一张壁纸 id；空串表示这次不用壁纸。

    kind="wide" 是整月排班图（横向七列），kind="tall" 是今日考勤这类窄图。
    """
    import random as _random

    rng = rng or _random
    ids = [str(item) for item in (available or []) if str(item)]
    if not ids:
        return ""
    setting = setting if isinstance(setting, dict) else {}
    mode = str(setting.get("mode") or "auto")
    if mode not in WALLPAPER_MODES:
        mode = "auto"
    if mode == "off":
        return ""
    if mode == "fixed":
        fixed = str(setting.get("fixed") or "")
        if fixed in ids:
            return fixed
        mode = "auto"
    if mode == "random":
        return rng.choice(ids)
    pool = [item for item in ids if item in (
        WALLPAPER_WIDE_POOL if kind == "wide" else WALLPAPER_TALL_POOL
    )]
    return rng.choice(pool or ids)


def wallpaper_label(wallpaper_id: str) -> str:
    """壁纸 id 转人话：w1 → 壁纸 1，custom_xxx → 自定义壁纸。"""
    text = str(wallpaper_id or "")
    if text.startswith("w") and text[1:].isdigit():
        return f"壁纸 {text[1:]}"
    return "自定义壁纸"


def _raw_punch_interval(
    punch: Punch, now: datetime | None = None
) -> tuple[datetime, datetime] | None:
    """打卡的原始时间区间，不做「未来只算到现在」的截断。"""
    now = now or datetime.now()
    try:
        start = datetime.fromisoformat(f"{punch.day}T{punch.start}")
    except ValueError:
        return None
    if punch.is_open:
        end = now
        if start > end:
            start -= timedelta(days=1)
        return start, end
    if not punch.end:
        return None
    try:
        end = datetime.fromisoformat(f"{punch.day}T{punch.end}")
    except ValueError:
        return None
    if end <= start:
        end += timedelta(days=1)
    return start, end


def punch_interval(
    punch: Punch, now: datetime | None = None
) -> tuple[datetime, datetime, int, int] | None:
    """把一条打卡变成时间区间，并返回（开始, 结束, 有效分钟, 被扣除分钟）。

    今天已经结束但结束时间还在未来的记录只算到当前时间，避免一条
    「08:00-20:00 整段补录」在早上就把 12 小时全算进今天。
    """
    now = now or datetime.now()
    try:
        start = datetime.fromisoformat(f"{punch.day}T{punch.start}")
    except ValueError:
        return None
    if punch.is_open:
        end = now
        if start > end:
            start -= timedelta(days=1)
        raw = max(0, int((end - start).total_seconds() // 60))
        live = max(0, min(24 * 60, raw))
        return start, end, live, max(0, raw - live)
    if not punch.end:
        return None
    try:
        end = datetime.fromisoformat(f"{punch.day}T{punch.end}")
    except ValueError:
        return None
    if end <= start:
        end += timedelta(days=1)
    if end > now:
        end = now
        raw = max(0, int((end - start).total_seconds() // 60))
        return (start, end, raw, 0) if raw > 0 else None
    raw = max(0, int((end - start).total_seconds() // 60))
    if raw <= 0:
        return None
    stored = max(0, int(punch.minutes or 0))
    return start, end, min(raw, stored), max(0, raw - stored)


def overlapping_punch(
    day: str,
    start: str,
    end: str,
    punches: list[Punch],
    now: datetime | None = None,
) -> Punch | None:
    """找一条与指定时间区间重叠的已有打卡，用来拒绝重复补录。"""
    now = now or datetime.now()
    try:
        new_start = datetime.fromisoformat(f"{day}T{start}")
        new_end = datetime.fromisoformat(f"{day}T{end}")
    except ValueError:
        return None
    if new_end <= new_start:
        new_end += timedelta(days=1)
    for punch in punches:
        span = _raw_punch_interval(punch, now)
        if span is None:
            continue
        old_start, old_end = span
        if new_start < old_end and old_start < new_end:
            return punch
    return None


def covering_punch(
    punches: list[Punch], now: datetime | None = None
) -> Punch | None:
    """找一条已经结束、但时间区间仍然盖住「现在」的打卡。"""
    now = now or datetime.now()
    for punch in punches:
        if punch.is_open:
            continue
        span = _raw_punch_interval(punch, now)
        if span is None:
            continue
        start, end = span
        if start <= now < end:
            return punch
    return None


def _union_minutes(intervals: list[tuple[datetime, datetime, int, int]]) -> int:
    """把同一天重叠的打卡按时间区间去重，重叠部分只算一次。"""
    if not intervals:
        return 0
    ordered = sorted(intervals, key=lambda item: item[0])
    total = 0

    def flush(start: datetime, end: datetime, deducted: int) -> None:
        nonlocal total
        raw = max(0, int((end - start).total_seconds() // 60))
        if raw < 240:
            deducted = 0
        total += max(0, raw - max(0, deducted))

    group_start, group_end, _, group_deducted = ordered[0]
    for start, end, _, deducted in ordered[1:]:
        if start <= group_end:
            group_end = max(group_end, end)
            group_deducted = max(group_deducted, deducted)
            continue
        flush(group_start, group_end, group_deducted)
        group_start, group_end, group_deducted = start, end, deducted
    flush(group_start, group_end, group_deducted)
    return total


def _shift_window(day: str, start: str, end: str) -> tuple[datetime, datetime] | None:
    """返回某天班次的开始 / 结束时间；夜班结束自动进到次日。"""
    try:
        start_dt = datetime.fromisoformat(f"{day}T{start}")
        end_dt = datetime.fromisoformat(f"{day}T{end}")
    except ValueError:
        return None
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def billable_span(
    day: str,
    start: str,
    end: str,
    shift_start: str,
    shift_end: str,
    allow_overtime: bool = True,
) -> tuple[str, str] | None:
    """固定班次下这条打卡实际计薪的时间段。

    早到从班次开始时间起算；加班开关关闭时，晚走也截到班次结束时间。
    """
    if not shift_start or not shift_end:
        return start, end
    window = _shift_window(day, shift_start, shift_end)
    if window is None:
        return start, end
    shift_start_dt, shift_end_dt = window
    try:
        span_start = datetime.fromisoformat(f"{day}T{start}")
        span_end = datetime.fromisoformat(f"{day}T{end}")
    except ValueError:
        return start, end
    if span_end <= span_start:
        span_end += timedelta(days=1)
    if span_end <= shift_start_dt:
        return None
    new_start = max(span_start, shift_start_dt)
    new_end = span_end if allow_overtime else min(span_end, shift_end_dt)
    if new_end <= new_start:
        return None
    return new_start.strftime("%H:%M"), new_end.strftime("%H:%M")


def billable_start(
    day: str, start: str, end: str, shift_start: str, shift_end: str
) -> str | None:
    """固定班次下这条打卡从几点开始计入工时。

    整段都在上班时间之前返回 None；早到返回班次开始时间；正常 / 迟到
    返回原打卡时间。休息日没有班次，直接返回原时间。
    """
    span = billable_span(day, start, end, shift_start, shift_end)
    return span[0] if span else None


def _clamp_early_to_shift(
    span: tuple[datetime, datetime, int, int] | None,
    day: str,
    start: str,
    end: str,
    allow_overtime: bool = True,
) -> tuple[datetime, datetime, int, int] | None:
    """固定班次：早到不计工时；加班开关关闭时晚走也截到下班时间。"""
    if span is None or not start or not end:
        return span
    window = _shift_window(day, start, end)
    if window is None:
        return span
    shift_start, shift_end = window
    span_start, span_end, effective, deducted = span
    if span_end <= shift_start:
        return None
    new_start = max(span_start, shift_start)
    new_end = span_end if allow_overtime else min(span_end, shift_end)
    if new_end <= new_start:
        return None
    early = int((shift_start - span_start).total_seconds() // 60) if span_start < shift_start else 0
    late = int((span_end - shift_end).total_seconds() // 60) if span_end > shift_end else 0
    trim = max(0, early) + (max(0, late) if not allow_overtime else 0)
    return new_start, new_end, max(0, effective - trim), deducted


def build_month_schedule(
    year: int,
    month: int,
    profile: Profile,
    rest_override: list[int] | None = None,
) -> list[DaySlot]:
    """生成整月排班：休息日按模式排，其余每天按班次时间上班。

    rest_override 不为空时（用户口头指定的「几号休息」），直接按这份日期表排休，
    不再走月休 N 天的自动算法；表里没提到的日期一律算上班。
    """
    profile = profile.normalized()
    days_in_month = calendar.monthrange(year, month)[1]
    if rest_override:
        rests = {int(day) for day in rest_override if 1 <= int(day) <= days_in_month}
    else:
        rests = set(rest_days_for_month(year, month, profile.rest_mode, profile.prefer_weekend))
    daily_minutes = profile.daily_minutes

    slots: list[DaySlot] = []
    for day in range(1, days_in_month + 1):
        current = date(year, month, day)
        iso = current.isoformat()
        if day in rests:
            slots.append(DaySlot(iso, "rest", "", "", 0, current.weekday()))
        else:
            slots.append(
                DaySlot(
                    iso,
                    "work",
                    profile.shift_start,
                    profile.shift_end,
                    daily_minutes,
                    current.weekday(),
                )
            )
    return slots


def build_month_schedule_for(
    month: str, profile: Profile, rest_override: list[int] | None = None
) -> list[DaySlot]:
    return build_month_schedule(
        int(month[:4]), int(month[5:7]), profile, rest_override=rest_override
    )


def week_range(anchor: date | None = None) -> tuple[date, date]:
    anchor = anchor or date.today()
    start = anchor - timedelta(days=anchor.weekday())
    return start, start + timedelta(days=6)


def iter_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


# --------------------------------------------------------------------------- #
# 工时与工资
# --------------------------------------------------------------------------- #
def _normalized_special_rates(rates: list[dict] | None) -> list[dict]:
    """把特殊日工资记录收敛成可安全计算的格式。

    只保留日期合法、金额大于 0 的记录；日期按 ISO 字符串比较即可。
    """
    normalized: list[dict] = []
    for index, raw in enumerate(rates or []):
        if not isinstance(raw, dict):
            continue
        start = str(raw.get("start_date") or raw.get("start") or "").strip()
        end = str(raw.get("end_date") or raw.get("end") or start).strip()
        if not start or not end:
            continue
        try:
            start_date = date.fromisoformat(start)
            end_date = date.fromisoformat(end)
        except ValueError:
            continue
        if start_date > end_date:
            start_date, end_date = end_date, start_date
        mode = str(raw.get("mode") or "day").strip().lower()
        if mode not in {"day", "hour"}:
            mode = "day"
        try:
            amount = float(raw.get("amount") or 0.0)
        except (TypeError, ValueError):
            amount = 0.0
        if amount <= 0:
            continue
        normalized.append(
            {
                "id": int(raw.get("id") or index),
                "name": str(raw.get("name") or "特殊日").strip()[:20] or "特殊日",
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
                "mode": mode,
                "amount": amount,
            }
        )
    return normalized


def _special_rate_for(day: str, rates: list[dict]) -> dict | None:
    """取某一天命中的特殊日工资；重叠时后添加的优先。"""
    matched: dict | None = None
    for item in rates:
        if item["start"] <= day <= item["end"]:
            if matched is None or item["id"] >= matched["id"]:
                matched = item
    return matched


def summarize(
    slots: list[DaySlot],
    punches: list[Punch],
    profile: Profile,
    *,
    today: date | None = None,
    now: datetime | None = None,
    month_complete: bool = False,
    fine_total: float = 0.0,
    deductions: list[dict] | None = None,
    special_rates: list[dict] | None = None,
) -> dict:
    """把排班和打卡揉成一份可直接展示的统计。

    - 计划工时：排班工作日 × 每日工时
    - 标准工时：每天超过「每日标准工时」的部分算加班，默认 8 小时
    - 正常工时：每天 min(实际, 计划, 标准工时)
    - 加班工时：每天超过标准工时的部分；排休日打卡按配置整段算加班
    - 缺勤工时：已过去的工作日里完全没有打卡的那几天
    - 罚款 / 每月固定扣款：从应发里扣掉，得到最终到手
    """
    profile = profile.normalized()
    today = today or date.today()
    now = now or datetime.now()
    standard_minutes = int(round(profile.standard_hours * 60))
    grouped: dict[str, list[Punch]] = {}
    for punch in punches:
        grouped.setdefault(punch.day, []).append(punch)

    # 第一次出现打卡（含进行中）的日期；这之前的排班视为「还没上班」
    first_punch_day = min((punch.day for punch in punches), default=None)

    day_stats: list[DayStats] = []
    for slot in slots:
        current = date.fromisoformat(slot.day)
        is_today = current == today
        is_future = current > today
        day_punches = grouped.get(slot.day, [])
        fixed_work_day = bool(
            slot.kind == "work"
            and slot.start
            and slot.end
            and not (first_punch_day and slot.day < first_punch_day)
        )
        pairs = [
            (punch, punch_interval(punch, now)) for punch in day_punches
        ]
        if fixed_work_day:
            # 固定班次只从上班时间开始算，早到不计工时；
            # 加班开关打开时晚走算加班，关闭时超过下班时间的部分也不计。
            pairs = [
                (
                    punch,
                    _clamp_early_to_shift(
                        span,
                        slot.day,
                        slot.start,
                        slot.end,
                        bool(profile.overtime_enabled),
                    ),
                )
                for punch, span in pairs
            ]
        spans = [span for _, span in pairs if span is not None]
        closed_spans = [
            span for punch, span in pairs if span is not None and not punch.is_open
        ]
        # 同一天多条打卡重叠时只算一次，避免「整段补录 + 实时上班」重复计时。
        actual = _union_minutes(closed_spans)
        live = max(0, _union_minutes(spans) - actual)
        # 未上班 / 请假仍然保留原班次信息，方便展示和恢复；只是不计入有效工作日
        effective_kind = slot.kind
        if effective_kind == "work" and first_punch_day and slot.day < first_punch_day:
            effective_kind = "prejob"
        planned = slot.planned_minutes

        if effective_kind == "work":
            base = min(planned, standard_minutes)
            normal = min(actual, base)
            overtime = max(0, actual - base) if profile.overtime_enabled else 0
        elif effective_kind == "rest":
            normal = 0
            overtime = (
                actual
                if (profile.rest_day_as_overtime and profile.overtime_enabled)
                else 0
            )
        else:
            normal = 0
            overtime = 0

        attended = actual > 0
        # 今天还没下班时不算缺勤；未来、排休、未上班和请假都不算
        absent = bool(
            effective_kind == "work"
            and not is_today
            and not is_future
            and actual == 0
            and day_punches == []
            and first_punch_day is not None
            and slot.day >= first_punch_day
        )
        if not month_complete and is_today and actual == 0:
            absent = False

        day_stats.append(
            DayStats(
                day=slot.day,
                weekday=slot.weekday,
                kind=effective_kind,
                start=slot.start,
                end=slot.end,
                planned_minutes=planned,
                actual_minutes=actual,
                normal_minutes=normal,
                overtime_minutes=overtime,
                attended=attended,
                absent=absent,
                is_today=is_today,
                is_future=is_future,
                punches=day_punches,
                live_minutes=live,
            )
        )

    work_days = sum(1 for s in day_stats if s.kind == "work")
    rest_days = sum(1 for s in day_stats if s.kind == "rest")
    leave_days = sum(1 for s in day_stats if s.kind == "leave")
    prejob_days = sum(1 for s in day_stats if s.kind == "prejob")
    contract_work_days = work_days + leave_days + prejob_days
    attended_days = sum(1 for s in day_stats if s.attended)
    work_attended_days = sum(1 for s in day_stats if s.attended and s.kind == "work")
    absence_days = sum(1 for s in day_stats if s.absent)
    overtime_rest_days = sum(1 for s in day_stats if s.kind == "rest" and s.attended)

    planned_total = sum(s.planned_minutes for s in day_stats if s.kind == "work")
    # 合同口径：包含未上班和请假的原班次，用来把月薪折算成时薪和日薪
    contract_planned_total = sum(
        s.planned_minutes for s in day_stats if s.kind != "rest"
    )
    planned_elapsed = sum(
        s.planned_minutes
        for s in day_stats
        if s.kind == "work" and not s.is_future and not s.is_today
    )
    actual_total = sum(s.actual_minutes for s in day_stats)
    normal_total = sum(s.normal_minutes for s in day_stats)
    overtime_total = sum(s.overtime_minutes for s in day_stats)
    absence_minutes = sum(s.planned_minutes for s in day_stats if s.absent)
    today_stats = [s for s in day_stats if s.is_today]
    today_minutes = sum(s.actual_minutes + s.live_minutes for s in today_stats)
    today_open_start = next(
        (p.start for s in today_stats for p in s.punches if p.is_open), ""
    )
    today_open_pay_start = next(
        (
            s.start
            for s in today_stats
            if s.start and any(p.is_open for p in s.punches)
        ),
        today_open_start,
    )
    today_open_pay_end = next(
        (
            s.end
            for s in today_stats
            if s.end
            and not profile.overtime_enabled
            and any(p.is_open for p in s.punches)
        ),
        "",
    )
    today_open_minutes = sum(
        max(0, int(stat.live_minutes or 0))
        for stat in today_stats
        if any(punch.is_open for punch in stat.punches)
    )
    # 上班过程中还剩多久下班：按当前查看/正在计时的那个工作日班次结束时间算；
    # 夜班结束时间在次日，跨午夜时也能继续倒计时。
    today_remaining_minutes = 0
    today_end_label = ""
    open_punches = [p for p in punches if p.is_open]
    open_punch = (
        max(open_punches, key=lambda p: (p.day, p.start)) if open_punches else None
    )
    active_shift = next((s for s in today_stats if s.kind == "work"), None)
    if open_punch:
        active_shift = next(
            (s for s in day_stats if s.day == open_punch.day and s.kind == "work"),
            active_shift if active_shift and active_shift.day == open_punch.day else None,
        )
    if active_shift:
        window = _shift_window(active_shift.day, active_shift.start, active_shift.end)
        if window:
            shift_start, shift_end = window
            has_open = bool(open_punch and open_punch.day == active_shift.day)
            if now <= shift_end and (now >= shift_start or has_open):
                count_from = max(now, shift_start)
                today_remaining_minutes = max(
                    0, int((shift_end - count_from).total_seconds() // 60)
                )
                today_end_label = shift_end.strftime("%H:%M")

    rate = profile.hourly_rate
    overtime_rate = profile.overtime_rate
    monthly_mode = (
        profile.pay_mode == "monthly"
        and profile.monthly_salary > 0
        and contract_planned_total > 0
        and contract_work_days > 0
    )
    if monthly_mode:
        # 月薪制：按全月合同工作日折算时薪；未上班和请假的天数不计薪
        rate = profile.monthly_salary / (contract_planned_total / 60)
    monthly_daily = profile.monthly_salary / contract_work_days if monthly_mode else 0.0
    normal_pay = normal_total / 60 * rate
    overtime_pay = overtime_total / 60 * rate * overtime_rate
    # 时薪制缺勤当天本来就没有工时，不能再扣一遍；缺勤扣款只对月薪制生效
    absence_deduction = 0.0
    if monthly_mode:
        # 应发月薪按实际在职工作日比例折算，未上班 / 请假不白拿工资
        normal_pay = profile.monthly_salary * work_days / contract_work_days
        if profile.absence_deduction:
            absence_deduction = (
                profile.monthly_salary / contract_work_days * absence_days
            )

    # 特殊日工资：国庆这类日子按自定义日薪 / 时薪算，只补「比原工资多出来的部分」，
    # 这样不会把原有加班、月薪和罚款扣款重复算一遍。
    special_earned_bonus = 0.0
    special_planned_bonus_total = 0.0
    special_rest_bonus = 0.0
    special_days = 0
    special_defs = _normalized_special_rates(special_rates)
    for day in day_stats:
        special = _special_rate_for(day.day, special_defs)
        if special is None or day.kind not in {"work", "rest"}:
            continue
        special_days += 1
        day.special_name = special["name"]
        day.special_mode = special["mode"]
        day.special_amount = special["amount"]
        # 日薪按这一天的标准班次折算成小时价；时薪则直接就是每小时多少钱。
        base_minutes = (
            standard_minutes
            if day.kind == "rest"
            else min(day.planned_minutes, standard_minutes)
        )
        if base_minutes <= 0:
            base_minutes = standard_minutes or day.planned_minutes or 60
        day.special_hourly = (
            special["amount"] / (base_minutes / 60)
            if special["mode"] == "day"
            else special["amount"]
        )
        live_actual = day.actual_minutes + day.live_minutes
        if live_actual <= 0:
            # 还没上班的日子只算「如果按计划上满，能多拿多少」，给全月预计用。
            if day.kind == "work":
                planned_base = min(day.planned_minutes, standard_minutes) or standard_minutes
                if special["mode"] == "day":
                    planned_special = special["amount"]
                else:
                    planned_special = planned_base / 60 * special["amount"]
                planned_normal = (
                    monthly_daily
                    if monthly_mode
                    else planned_base / 60 * rate
                )
                day.special_planned_bonus = round(
                    max(0.0, planned_special - planned_normal), 2
                )
                special_planned_bonus_total += day.special_planned_bonus
            continue
        normal_minutes = min(live_actual, base_minutes)
        over_minutes = max(0, live_actual - base_minutes)
        if special["mode"] == "day":
            special_pay = (
                special["amount"] * normal_minutes / base_minutes
                + special["amount"] * over_minutes / base_minutes * overtime_rate
            )
        else:
            special_pay = (
                normal_minutes / 60 * special["amount"]
                + over_minutes / 60 * special["amount"] * overtime_rate
            )
        # 原来这天本来能拿多少（时薪按实际工时，月薪按一天日薪 + 加班）。
        if monthly_mode:
            normal_day_pay = (
                (monthly_daily if day.kind == "work" else 0.0)
                + over_minutes / 60 * rate * overtime_rate
            )
        else:
            normal_day_pay = (
                normal_minutes / 60 * rate
                + over_minutes / 60 * rate * overtime_rate
            )
        day.special_pay = round(special_pay, 2)
        day.special_bonus = round(max(0.0, special_pay - normal_day_pay), 2)
        special_earned_bonus += day.special_bonus
        if day.kind == "rest":
            special_rest_bonus += day.special_bonus
        if day.kind == "work":
            planned_base = min(day.planned_minutes, standard_minutes) or standard_minutes
            if special["mode"] == "day":
                planned_special = special["amount"]
            else:
                planned_special = planned_base / 60 * special["amount"]
            planned_normal = monthly_daily if monthly_mode else planned_base / 60 * rate
            day.special_planned_bonus = round(
                max(0.0, planned_special - planned_normal), 2
            )
            special_planned_bonus_total += day.special_planned_bonus

    # 月薪制全月应发要含「还没到的那几天」的特殊日加成；时薪制只认实际打卡。
    if monthly_mode:
        special_total_bonus = 0.0
        for day in day_stats:
            if not day.special_name:
                continue
            if day.actual_minutes + day.live_minutes > 0:
                special_total_bonus += day.special_bonus
            elif day.kind == "work":
                special_total_bonus += day.special_planned_bonus
    else:
        special_total_bonus = special_earned_bonus
    special_projected_bonus = special_planned_bonus_total + special_rest_bonus

    # 「今年实际收入」不是按全月预测，而是按已经发生的打卡逐天累计：
    # 月薪按每个实际出勤日加一天日薪，时薪按实际工时加钱；进行中的打卡也实时计入。
    earned_pay = 0.0
    paid_days = 0
    for day in day_stats:
        live_actual = day.actual_minutes + day.live_minutes
        if day.kind == "work" and live_actual > 0:
            paid_days += 1
            base_minutes = min(day.planned_minutes, standard_minutes)
            over_minutes = max(0, live_actual - base_minutes)
            if monthly_mode:
                earned_pay += monthly_daily
            else:
                earned_pay += min(live_actual, base_minutes) / 60 * rate
            earned_pay += over_minutes / 60 * rate * overtime_rate
        elif day.kind == "rest" and live_actual > 0 and profile.rest_day_as_overtime:
            earned_pay += live_actual / 60 * rate * overtime_rate
    earned_pay += special_earned_bonus
    fine_amount = max(0.0, float(fine_total or 0.0))
    deduction_items = [
        {
            "id": int(item.get("id") or 0),
            "name": str(item.get("name") or "其他"),
            "amount": round(max(0.0, float(item.get("amount") or 0)), 2),
            "repeat_monthly": bool(item.get("repeat_monthly", True)),
            "month": str(item.get("month") or ""),
        }
        for item in (deductions or [])
    ]
    deduction_total = round(
        sum(item["amount"] for item in deduction_items), 2
    )
    gross_pay = normal_pay + overtime_pay - absence_deduction + special_total_bonus
    pay_before_deductions = gross_pay - fine_amount
    total_pay = pay_before_deductions - deduction_total

    # 全月预测：按当前在职 / 请假口径算应得，加上加班溢价（罚款和扣款已落定）
    if monthly_mode:
        projected_pay = normal_pay + overtime_total / 60 * rate * (
            overtime_rate - 1
        )
    else:
        projected_pay = planned_total / 60 * rate + overtime_total / 60 * rate * (
            overtime_rate - 1
        )
    projected_pay += special_projected_bonus
    if profile.absence_deduction and not month_complete:
        projected_pay -= absence_deduction
    projected_pay -= fine_amount
    projected_pay -= deduction_total

    return {
        "work_days": work_days,
        "rest_days": rest_days,
        "leave_days": leave_days,
        "prejob_days": prejob_days,
        "contract_work_days": contract_work_days,
        "attended_days": attended_days,
        "work_attended_days": work_attended_days,
        "absence_days": absence_days,
        "overtime_rest_days": overtime_rest_days,
        "planned_minutes": planned_total,
        "contract_planned_minutes": contract_planned_total,
        "planned_elapsed_minutes": planned_elapsed,
        "actual_minutes": actual_total,
        "normal_minutes": normal_total,
        "overtime_minutes": overtime_total,
        "absence_minutes": absence_minutes,
        "planned_hours": round(planned_total / 60, 2),
        "actual_hours": round(actual_total / 60, 2),
        "normal_hours": round(normal_total / 60, 2),
        "overtime_hours": round(overtime_total / 60, 2),
        "absence_hours": round(absence_minutes / 60, 2),
        "completion": round(actual_total / planned_total * 100, 1) if planned_total else 0.0,
        "shift_label": shift_type_label(profile),
        "daily_minutes": profile.daily_minutes,
        "hourly_rate": round(rate, 2),
        "monthly_salary": round(profile.monthly_salary, 2),
        "pay_mode": "monthly" if monthly_mode else "hourly",
        "overtime_rate": round(overtime_rate, 2),
        "normal_pay": round(normal_pay, 2),
        "overtime_pay": round(overtime_pay, 2),
        "absence_deduction": round(absence_deduction, 2),
        "fine_total": round(fine_amount, 2),
        "deduction_items": deduction_items,
        "deduction_total": deduction_total,
        "pay_before_deductions": round(pay_before_deductions, 2),
        "gross_pay": round(gross_pay, 2),
        "total_pay": round(total_pay, 2),
        "net_pay": round(total_pay, 2),
        "earned_pay": round(earned_pay, 2),
        "earned_net": round(earned_pay - fine_amount - deduction_total, 2),
        "special_bonus_total": round(special_total_bonus, 2),
        "special_bonus_earned": round(special_earned_bonus, 2),
        "special_bonus_projected": round(special_projected_bonus, 2),
        "special_days": special_days,
        "paid_days": paid_days,
        "stage": profile.employment_stage,
        "stage_label": stage_label(profile.employment_stage),
        "today_minutes": today_minutes,
        "today_open_start": today_open_start,
        "today_open_pay_start": today_open_pay_start,
        "today_open_pay_end": today_open_pay_end,
        "today_open_minutes": today_open_minutes,
        "today_remaining_minutes": today_remaining_minutes,
        "today_end_label": today_end_label,
        "now_label": now.strftime("%H:%M"),
        "projected_pay": round(projected_pay, 2),
        "standard_hours": round(profile.standard_hours, 1),
        "standard_minutes": standard_minutes,
        "daily_pay": round(
            profile.monthly_salary / contract_work_days
            if monthly_mode
            else profile.daily_minutes / 60 * rate,
            2,
        ),
        "days": day_stats,
    }

