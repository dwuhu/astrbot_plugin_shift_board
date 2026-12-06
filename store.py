"""按用户隔离的 SQLite 存储层。

每个 QQ 用户一条 profiles 记录，排班表与打卡记录都以 user_key 为分区键，
查询时永远带上 user_key，天然做到「各人数据互不干扰」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import aiosqlite

from .planner import DaySlot, Profile, Punch

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_key             TEXT PRIMARY KEY,
    uid                  TEXT NOT NULL DEFAULT '',
    platform             TEXT NOT NULL DEFAULT '',
    nickname             TEXT NOT NULL DEFAULT '',
    rest_mode            INTEGER NOT NULL DEFAULT 4,
    shift_start          TEXT NOT NULL DEFAULT '09:00',
    shift_end            TEXT NOT NULL DEFAULT '18:00',
    break_minutes        INTEGER NOT NULL DEFAULT 60,
    prefer_weekend       INTEGER NOT NULL DEFAULT 1,
    hourly_rate          REAL NOT NULL DEFAULT 0,
    monthly_salary       REAL NOT NULL DEFAULT 0,
    pay_mode             TEXT NOT NULL DEFAULT 'hourly',
    overtime_rate        REAL NOT NULL DEFAULT 1.5,
    overtime_enabled     INTEGER NOT NULL DEFAULT 1,
    absence_deduction    INTEGER NOT NULL DEFAULT 0,
    rest_day_as_overtime INTEGER NOT NULL DEFAULT 1,
    employment_stage     TEXT NOT NULL DEFAULT 'regular',
    payday_mode          TEXT NOT NULL DEFAULT 'month_end',
    payday_day           INTEGER NOT NULL DEFAULT 15,
    payday_remind_enabled INTEGER NOT NULL DEFAULT 1,
    payday_remind_time   TEXT NOT NULL DEFAULT '17:00',
    umo                  TEXT NOT NULL DEFAULT '',
    remind_enabled       INTEGER NOT NULL DEFAULT 1,
    remind_before_start  INTEGER NOT NULL DEFAULT 30,
    remind_before_end    INTEGER NOT NULL DEFAULT 15,
    remind_in_text       TEXT NOT NULL DEFAULT '',
    remind_out_text      TEXT NOT NULL DEFAULT '',
    weather_city         TEXT NOT NULL DEFAULT '',
    weather_enabled      INTEGER NOT NULL DEFAULT 1,
    standard_hours       REAL NOT NULL DEFAULT 8.0,
    overtime_alert_enabled INTEGER NOT NULL DEFAULT 1,
    rest_reminder_enabled INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT NOT NULL DEFAULT '',
    updated_at           TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS schedules (
    user_key         TEXT NOT NULL,
    month            TEXT NOT NULL,
    day              TEXT NOT NULL,
    kind             TEXT NOT NULL,
    start            TEXT NOT NULL DEFAULT '',
    end              TEXT NOT NULL DEFAULT '',
    planned_minutes  INTEGER NOT NULL DEFAULT 0,
    weekday          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_key, day)
);

CREATE TABLE IF NOT EXISTS punches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key    TEXT NOT NULL,
    day         TEXT NOT NULL,
    start       TEXT NOT NULL,
    end         TEXT,
    minutes     INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_punches_user_day ON punches (user_key, day);
CREATE INDEX IF NOT EXISTS idx_schedules_user_month ON schedules (user_key, month);

CREATE TABLE IF NOT EXISTS reminders (
    user_key  TEXT NOT NULL,
    day       TEXT NOT NULL,
    kind      TEXT NOT NULL,
    sent_at   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_key, day, kind)
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS fines (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key   TEXT NOT NULL,
    month      TEXT NOT NULL,
    amount     REAL NOT NULL DEFAULT 0,
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_fines_user_month ON fines(user_key, month);

CREATE TABLE IF NOT EXISTS month_rests (
    user_key   TEXT NOT NULL,
    month      TEXT NOT NULL,
    days       TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_key, month)
);

CREATE TABLE IF NOT EXISTS deductions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key       TEXT NOT NULL,
    name           TEXT NOT NULL DEFAULT '',
    amount         REAL NOT NULL DEFAULT 0,
    month          TEXT NOT NULL DEFAULT '',
    repeat_monthly INTEGER NOT NULL DEFAULT 1,
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_deductions_user_month ON deductions(user_key, month);

CREATE TABLE IF NOT EXISTS salary_records (
    user_key        TEXT NOT NULL,
    month           TEXT NOT NULL,
    pay_mode        TEXT NOT NULL DEFAULT 'hourly',
    monthly_salary  REAL NOT NULL DEFAULT 0,
    hourly_rate     REAL NOT NULL DEFAULT 0,
    stage           TEXT NOT NULL DEFAULT 'regular',
    note            TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_key, month)
);

CREATE INDEX IF NOT EXISTS idx_salary_user_month ON salary_records(user_key, month);

CREATE TABLE IF NOT EXISTS salary_payouts (
    user_key       TEXT NOT NULL,
    salary_month   TEXT NOT NULL,
    amount         REAL NOT NULL DEFAULT 0,
    paid_on        TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_key, salary_month)
);

CREATE INDEX IF NOT EXISTS idx_payouts_user_month ON salary_payouts(user_key, salary_month);

CREATE TABLE IF NOT EXISTS special_rates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key    TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT 'day',
    amount      REAL NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_special_user_dates ON special_rates (user_key, start_date, end_date);
"""

# 老版本数据库补齐新增列（升级时不丢数据）
_PROFILE_EXTRA_COLUMNS = {
    "umo": "TEXT NOT NULL DEFAULT ''",
    "remind_enabled": "INTEGER NOT NULL DEFAULT 1",
    "remind_before_start": "INTEGER NOT NULL DEFAULT 30",
    "remind_before_end": "INTEGER NOT NULL DEFAULT 15",
    "monthly_salary": "REAL NOT NULL DEFAULT 0",
    "pay_mode": "TEXT NOT NULL DEFAULT 'hourly'",
    "remind_in_text": "TEXT NOT NULL DEFAULT ''",
    "remind_out_text": "TEXT NOT NULL DEFAULT ''",
    "weather_city": "TEXT NOT NULL DEFAULT ''",
    "weather_enabled": "INTEGER NOT NULL DEFAULT 1",
    "standard_hours": "REAL NOT NULL DEFAULT 8.0",
    "overtime_enabled": "INTEGER NOT NULL DEFAULT 1",
    "overtime_alert_enabled": "INTEGER NOT NULL DEFAULT 1",
    "rest_reminder_enabled": "INTEGER NOT NULL DEFAULT 1",
    "employment_stage": "TEXT NOT NULL DEFAULT 'regular'",
    "payday_mode": "TEXT NOT NULL DEFAULT 'month_end'",
    "payday_day": "INTEGER NOT NULL DEFAULT 15",
    "payday_remind_enabled": "INTEGER NOT NULL DEFAULT 1",
    "payday_remind_time": "TEXT NOT NULL DEFAULT '17:00'",
}

_ALLOWED_FIELDS = {
    "nickname",
    "rest_mode",
    "shift_start",
    "shift_end",
    "break_minutes",
    "prefer_weekend",
    "hourly_rate",
    "monthly_salary",
    "pay_mode",
    "overtime_rate",
    "overtime_enabled",
    "absence_deduction",
    "rest_day_as_overtime",
    "umo",
    "remind_enabled",
    "remind_before_start",
    "remind_before_end",
    "remind_in_text",
    "remind_out_text",
    "weather_city",
    "weather_enabled",
    "standard_hours",
    "overtime_alert_enabled",
    "rest_reminder_enabled",
    "employment_stage",
    "payday_mode",
    "payday_day",
    "payday_remind_enabled",
    "payday_remind_time",
}


@dataclass(slots=True)
class UserRecord:
    user_key: str
    uid: str
    platform: str
    nickname: str
    profile: Profile
    created_at: str = ""
    updated_at: str = ""
    umo: str = ""
    remind_enabled: bool = True
    remind_before_start: int = 30
    remind_before_end: int = 15
    remind_in_text: str = ""
    remind_out_text: str = ""
    weather_city: str = ""
    weather_enabled: bool = True
    standard_hours: float = 8.0
    overtime_enabled: bool = True
    overtime_alert_enabled: bool = True
    rest_reminder_enabled: bool = True
    payday_mode: str = "month_end"
    payday_day: int = 15
    payday_remind_enabled: bool = True
    payday_remind_time: str = "17:00"

    def to_dict(self) -> dict:
        return {
            "user_key": self.user_key,
            "uid": self.uid,
            "platform": self.platform,
            "nickname": self.nickname,
            "rest_mode": self.profile.rest_mode,
            "shift_start": self.profile.shift_start,
            "shift_end": self.profile.shift_end,
            "break_minutes": self.profile.break_minutes,
            "prefer_weekend": self.profile.prefer_weekend,
            "hourly_rate": self.profile.hourly_rate,
            "monthly_salary": self.profile.monthly_salary,
            "pay_mode": self.profile.pay_mode,
            "employment_stage": self.profile.employment_stage,
            "overtime_rate": self.profile.overtime_rate,
            "overtime_enabled": self.profile.overtime_enabled,
            "absence_deduction": self.profile.absence_deduction,
            "rest_day_as_overtime": self.profile.rest_day_as_overtime,
            "daily_minutes": self.profile.daily_minutes,
            "umo": self.umo,
            "remind_enabled": self.remind_enabled,
            "remind_before_start": self.remind_before_start,
            "remind_before_end": self.remind_before_end,
            "remind_in_text": self.remind_in_text,
            "remind_out_text": self.remind_out_text,
            "weather_city": self.weather_city,
            "weather_enabled": self.weather_enabled,
            "standard_hours": self.standard_hours,
            "overtime_alert_enabled": self.overtime_alert_enabled,
            "rest_reminder_enabled": self.rest_reminder_enabled,
            "payday_mode": self.payday_mode,
            "payday_day": self.payday_day,
            "payday_remind_enabled": self.payday_remind_enabled,
            "payday_remind_time": self.payday_remind_time,
            "updated_at": self.updated_at,
        }


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class ShiftStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._ready = False

    async def init(self) -> None:
        if self._ready:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.executescript(SCHEMA)
            cursor = await conn.execute("PRAGMA table_info(profiles)")
            existing = {row[1] for row in await cursor.fetchall()}
            for column, definition in _PROFILE_EXTRA_COLUMNS.items():
                if column not in existing:
                    await conn.execute(
                        f"ALTER TABLE profiles ADD COLUMN {column} {definition}"
                    )
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.commit()
        self._ready = True

    async def _connect(self) -> aiosqlite.Connection:
        await self.init()
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        return conn

    # ------------------------------------------------------------------ #
    # 用户资料
    # ------------------------------------------------------------------ #
    async def ensure_user(
        self,
        user_key: str,
        *,
        uid: str = "",
        platform: str = "",
        nickname: str = "",
        defaults: Profile | None = None,
        umo: str = "",
        remind_defaults: dict | None = None,
        weather_city: str = "",
        weather_enabled: bool = True,
    ) -> UserRecord:
        defaults = (defaults or Profile()).normalized()
        remind_defaults = remind_defaults or {}
        remind_enabled = int(bool(remind_defaults.get("enabled", True)))
        remind_before_start = max(
            0, min(240, int(remind_defaults.get("before_start", 30)))
        )
        remind_before_end = max(
            0, min(240, int(remind_defaults.get("before_end", 15)))
        )
        now = _now()
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO profiles (
                    user_key, uid, platform, nickname, rest_mode, shift_start, shift_end,
                    break_minutes, prefer_weekend, hourly_rate, monthly_salary,
                    pay_mode, overtime_rate,
                    absence_deduction, rest_day_as_overtime, umo,
                    remind_enabled, remind_before_start, remind_before_end,
                    weather_city, weather_enabled,
                    standard_hours, overtime_alert_enabled,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_key) DO UPDATE SET
                    uid = excluded.uid,
                    platform = excluded.platform,
                    nickname = CASE WHEN excluded.nickname <> '' THEN excluded.nickname ELSE profiles.nickname END,
                    umo = CASE WHEN excluded.umo <> '' THEN excluded.umo ELSE profiles.umo END,
                    updated_at = excluded.updated_at
                """,
                (
                    user_key,
                    uid,
                    platform,
                    nickname,
                    defaults.rest_mode,
                    defaults.shift_start,
                    defaults.shift_end,
                    defaults.break_minutes,
                    int(defaults.prefer_weekend),
                    defaults.hourly_rate,
                    defaults.monthly_salary,
                    defaults.pay_mode,
                    defaults.overtime_rate,
                    int(defaults.absence_deduction),
                    int(defaults.rest_day_as_overtime),
                    umo,
                    remind_enabled,
                    remind_before_start,
                    remind_before_end,
                    weather_city,
                    int(bool(weather_enabled)),
                    float(defaults.standard_hours or 8.0),
                    1,
                    now,
                    now,
                ),
            )
            await conn.commit()
        finally:
            await conn.close()
        record = await self.get_user(user_key)
        return record or UserRecord(
            user_key, uid, platform, nickname, defaults, now, now, umo, True, 30, 15
        )

    async def get_user(self, user_key: str) -> UserRecord | None:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT * FROM profiles WHERE user_key = ?", (user_key,)
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        return self._row_to_user(row) if row else None

    async def list_users(self, limit: int = 300) -> list[UserRecord]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT * FROM profiles ORDER BY updated_at DESC, nickname LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [self._row_to_user(row) for row in rows]

    async def update_profile(self, user_key: str, **fields) -> UserRecord | None:
        payload = {k: v for k, v in fields.items() if k in _ALLOWED_FIELDS}
        if not payload:
            return await self.get_user(user_key)
        if "prefer_weekend" in payload:
            payload["prefer_weekend"] = int(bool(payload["prefer_weekend"]))
        if "absence_deduction" in payload:
            payload["absence_deduction"] = int(bool(payload["absence_deduction"]))
        if "rest_day_as_overtime" in payload:
            payload["rest_day_as_overtime"] = int(bool(payload["rest_day_as_overtime"]))
        if "rest_mode" in payload:
            payload["rest_mode"] = int(payload["rest_mode"])
        if "break_minutes" in payload:
            payload["break_minutes"] = int(payload["break_minutes"])
        if "remind_enabled" in payload:
            payload["remind_enabled"] = int(bool(payload["remind_enabled"]))
        if "remind_before_start" in payload:
            payload["remind_before_start"] = max(
                0, min(240, int(payload["remind_before_start"]))
            )
        if "remind_before_end" in payload:
            payload["remind_before_end"] = max(
                0, min(240, int(payload["remind_before_end"]))
            )
        if "remind_in_text" in payload:
            payload["remind_in_text"] = str(payload["remind_in_text"] or "").strip()[:500]
        if "remind_out_text" in payload:
            payload["remind_out_text"] = str(payload["remind_out_text"] or "").strip()[:500]
        if "weather_city" in payload:
            payload["weather_city"] = str(payload["weather_city"] or "").strip()[:40]
        if "weather_enabled" in payload:
            payload["weather_enabled"] = int(bool(payload["weather_enabled"]))
        if "overtime_alert_enabled" in payload:
            payload["overtime_alert_enabled"] = int(bool(payload["overtime_alert_enabled"]))
        if "rest_reminder_enabled" in payload:
            payload["rest_reminder_enabled"] = int(bool(payload["rest_reminder_enabled"]))
        if "standard_hours" in payload:
            payload["standard_hours"] = max(
                1.0, min(24.0, float(payload["standard_hours"] or 8.0))
            )
        if "employment_stage" in payload:
            stage = str(payload["employment_stage"] or "regular").lower()
            payload["employment_stage"] = "intern" if stage == "intern" else "regular"
        if "payday_mode" in payload:
            mode = str(payload["payday_mode"] or "month_end").lower()
            payload["payday_mode"] = (
                "next_month" if mode in {"next_month", "next", "deferred"} else "month_end"
            )
        if "payday_day" in payload:
            payload["payday_day"] = max(1, min(31, int(payload["payday_day"] or 15)))
        if "payday_remind_enabled" in payload:
            payload["payday_remind_enabled"] = int(bool(payload["payday_remind_enabled"]))
        if "payday_remind_time" in payload:
            payload["payday_remind_time"] = str(
                payload["payday_remind_time"] or "17:00"
            ).strip()[:5]
        if "payday_mode" in payload:
            mode = str(payload["payday_mode"] or "month_end").lower()
            payload["payday_mode"] = (
                "next_month" if mode in {"next_month", "deferred", "next"} else "month_end"
            )
        if "payday_day" in payload:
            payload["payday_day"] = max(1, min(31, int(payload["payday_day"] or 15)))

        payload["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in payload)
        conn = await self._connect()
        try:
            await conn.execute(
                f"UPDATE profiles SET {assignments} WHERE user_key = ?",
                (*payload.values(), user_key),
            )
            await conn.commit()
        finally:
            await conn.close()
        return await self.get_user(user_key)

    def _row_to_user(self, row: aiosqlite.Row) -> UserRecord:
        profile = Profile(
            rest_mode=int(row["rest_mode"] or 4),
            shift_start=row["shift_start"] or "09:00",
            shift_end=row["shift_end"] or "18:00",
            break_minutes=int(row["break_minutes"] or 0),
            prefer_weekend=bool(row["prefer_weekend"]),
            hourly_rate=float(row["hourly_rate"] or 0),
            monthly_salary=float(row["monthly_salary"] or 0),
            pay_mode=row["pay_mode"] or "hourly",
            overtime_rate=float(row["overtime_rate"] or 1.5),
            overtime_enabled=bool(row["overtime_enabled"]),
            standard_hours=float(row["standard_hours"] or 8.0),
            absence_deduction=bool(row["absence_deduction"]),
            rest_day_as_overtime=bool(row["rest_day_as_overtime"]),
            employment_stage=row["employment_stage"] or "regular",
        )
        return UserRecord(
            user_key=row["user_key"],
            uid=row["uid"] or "",
            platform=row["platform"] or "",
            nickname=row["nickname"] or row["user_key"],
            profile=profile,
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            umo=row["umo"] or "",
            remind_enabled=bool(row["remind_enabled"]),
            remind_before_start=int(row["remind_before_start"] or 0),
            remind_before_end=int(row["remind_before_end"] or 0),
            remind_in_text=row["remind_in_text"] or "",
            remind_out_text=row["remind_out_text"] or "",
            weather_city=row["weather_city"] or "",
            weather_enabled=bool(row["weather_enabled"]),
            standard_hours=float(row["standard_hours"] or 8.0),
            overtime_enabled=bool(row["overtime_enabled"]),
            overtime_alert_enabled=bool(row["overtime_alert_enabled"]),
            rest_reminder_enabled=bool(row["rest_reminder_enabled"]),
            payday_mode=row["payday_mode"] or "month_end",
            payday_day=int(row["payday_day"] or 15),
            payday_remind_enabled=bool(row["payday_remind_enabled"]),
            payday_remind_time=row["payday_remind_time"] or "17:00",
        )

    # ------------------------------------------------------------------ #
    # 按月工资档案
    # ------------------------------------------------------------------ #
    async def get_salary_record(self, user_key: str, month: str) -> dict | None:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT * FROM salary_records WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        return dict(row) if row else None

    async def list_salary_records(self, user_key: str, year: str = "") -> list[dict]:
        conn = await self._connect()
        try:
            if year:
                cursor = await conn.execute(
                    """
                    SELECT * FROM salary_records
                    WHERE user_key = ? AND month LIKE ?
                    ORDER BY month
                    """,
                    (user_key, f"{year}-%"),
                )
            else:
                cursor = await conn.execute(
                    "SELECT * FROM salary_records WHERE user_key = ? ORDER BY month",
                    (user_key,),
                )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [dict(row) for row in rows]

    async def save_salary_record(
        self,
        user_key: str,
        month: str,
        *,
        pay_mode: str = "hourly",
        monthly_salary: float = 0.0,
        hourly_rate: float = 0.0,
        stage: str = "regular",
        note: str = "",
    ) -> dict:
        mode = "monthly" if str(pay_mode or "").lower() == "monthly" else "hourly"
        stage_value = "intern" if str(stage or "").lower() == "intern" else "regular"
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO salary_records
                    (user_key, month, pay_mode, monthly_salary, hourly_rate, stage, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_key, month) DO UPDATE SET
                    pay_mode = excluded.pay_mode,
                    monthly_salary = excluded.monthly_salary,
                    hourly_rate = excluded.hourly_rate,
                    stage = excluded.stage,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    user_key,
                    month,
                    mode,
                    max(0.0, float(monthly_salary or 0.0)),
                    max(0.0, float(hourly_rate or 0.0)),
                    stage_value,
                    str(note or "")[:200],
                    _now(),
                ),
            )
            await conn.commit()
        finally:
            await conn.close()
        return (await self.get_salary_record(user_key, month)) or {}

    # ------------------------------------------------------------------ #
    # 发薪到账登记
    # ------------------------------------------------------------------ #
    async def get_payout(self, user_key: str, salary_month: str) -> dict | None:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT * FROM salary_payouts WHERE user_key = ? AND salary_month = ?",
                (user_key, salary_month),
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        return dict(row) if row else None

    async def list_payouts(self, user_key: str) -> list[dict]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT * FROM salary_payouts WHERE user_key = ? ORDER BY salary_month",
                (user_key,),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [dict(row) for row in rows]

    async def save_payout(
        self,
        user_key: str,
        salary_month: str,
        amount: float,
        paid_on: str = "",
        note: str = "",
    ) -> dict:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO salary_payouts
                    (user_key, salary_month, amount, paid_on, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_key, salary_month) DO UPDATE SET
                    amount = excluded.amount,
                    paid_on = excluded.paid_on,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    user_key,
                    salary_month,
                    round(max(0.0, float(amount or 0.0)), 2),
                    str(paid_on or ""),
                    str(note or "")[:200],
                    _now(),
                ),
            )
            await conn.commit()
        finally:
            await conn.close()
        return (await self.get_payout(user_key, salary_month)) or {}

    async def delete_payout(self, user_key: str, salary_month: str) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM salary_payouts WHERE user_key = ? AND salary_month = ?",
                (user_key, salary_month),
            )
            await conn.commit()
            return cursor.rowcount > 0
        finally:
            await conn.close()

    async def list_active_months(self, user_key: str, year: str = "") -> list[str]:
        """有班表或打卡的月份；年收入只遍历这些月份，避免凭空生成未来班表。"""
        conn = await self._connect()
        try:
            params: tuple[str, ...] = (user_key, user_key)
            schedule_filter = ""
            punch_filter = ""
            if year:
                schedule_filter = " AND month LIKE ?"
                punch_filter = " AND substr(day, 1, 7) LIKE ?"
                params = (user_key, f"{year}-%", user_key, f"{year}-%")
            cursor = await conn.execute(
                f"""
                SELECT month FROM schedules WHERE user_key = ?{schedule_filter}
                UNION
                SELECT substr(day, 1, 7) AS month FROM punches
                WHERE user_key = ?{punch_filter}
                """,
                params,
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return sorted({str(row[0]) for row in rows if row[0]})

    # ------------------------------------------------------------------ #
    # 排班
    # ------------------------------------------------------------------ #
    async def has_schedule(self, user_key: str, month: str) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT 1 FROM schedules WHERE user_key = ? AND month = ? LIMIT 1",
                (user_key, month),
            )
            return await cursor.fetchone() is not None
        finally:
            await conn.close()

    async def delete_user(self, user_key: str) -> dict[str, int]:
        """注销一个用户：清空该 user_key 的全部排班、打卡、工资和设置记录。"""
        tables = (
            "schedules",
            "punches",
            "reminders",
            "fines",
            "month_rests",
            "deductions",
            "salary_records",
            "salary_payouts",
            "special_rates",
            "profiles",
        )
        counts: dict[str, int] = {}
        conn = await self._connect()
        try:
            await conn.execute("BEGIN")
            for table in tables:
                cursor = await conn.execute(
                    f"DELETE FROM {table} WHERE user_key = ?", (user_key,)
                )
                counts[table] = max(0, int(cursor.rowcount or 0))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()
        return counts

    async def save_schedule(self, user_key: str, month: str, slots: list[DaySlot]) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "DELETE FROM schedules WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            await conn.executemany(
                """
                INSERT INTO schedules
                    (user_key, month, day, kind, start, end, planned_minutes, weekday)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        user_key,
                        month,
                        slot.day,
                        slot.kind,
                        slot.start,
                        slot.end,
                        slot.planned_minutes,
                        slot.weekday,
                    )
                    for slot in slots
                ],
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_schedule(self, user_key: str, month: str) -> list[DaySlot]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                SELECT day, kind, start, end, planned_minutes, weekday
                FROM schedules WHERE user_key = ? AND month = ?
                ORDER BY day
                """,
                (user_key, month),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            DaySlot(
                day=row["day"],
                kind=row["kind"],
                start=row["start"],
                end=row["end"],
                planned_minutes=int(row["planned_minutes"] or 0),
                weekday=int(row["weekday"] or 0),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # 打卡
    # ------------------------------------------------------------------ #
    async def open_punch(self, user_key: str, day: str, start: str) -> Punch:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                INSERT INTO punches (user_key, day, start, end, minutes, note, created_at)
                VALUES (?, ?, ?, NULL, 0, ?, ?)
                """,
                (user_key, day, start, "上班打卡", _now()),
            )
            await conn.commit()
            punch_id = cursor.lastrowid
        finally:
            await conn.close()
        return Punch(day=day, start=start, end=None, minutes=0, note="上班打卡", punch_id=punch_id)

    async def close_open_punch(
        self, user_key: str, day: str, end: str, minutes: int
    ) -> Punch | None:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                SELECT id, start FROM punches
                WHERE user_key = ? AND day = ? AND end IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (user_key, day),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            await conn.execute(
                "UPDATE punches SET end = ?, minutes = ?, note = ? WHERE id = ?",
                (end, max(0, int(minutes)), "上班-下班", row["id"]),
            )
            await conn.commit()
            return Punch(
                day=day,
                start=row["start"],
                end=end,
                minutes=max(0, int(minutes)),
                note="上班-下班",
                punch_id=row["id"],
            )
        finally:
            await conn.close()

    async def add_punch(
        self, user_key: str, day: str, start: str, end: str, minutes: int, note: str = "补录"
    ) -> Punch:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                INSERT INTO punches (user_key, day, start, end, minutes, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_key, day, start, end, max(0, int(minutes)), note, _now()),
            )
            await conn.commit()
            punch_id = cursor.lastrowid
        finally:
            await conn.close()
        return Punch(day, start, end, max(0, int(minutes)), note, punch_id)

    async def list_punches(self, user_key: str, start_day: str, end_day: str) -> list[Punch]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                SELECT id, day, start, end, minutes, note FROM punches
                WHERE user_key = ? AND day >= ? AND day <= ?
                ORDER BY day, id
                """,
                (user_key, start_day, end_day),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            Punch(
                day=row["day"],
                start=row["start"],
                end=row["end"],
                minutes=int(row["minutes"] or 0),
                note=row["note"] or "",
                punch_id=row["id"],
            )
            for row in rows
        ]

    async def delete_day_punches(self, user_key: str, day: str) -> int:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM punches WHERE user_key = ? AND day = ?", (user_key, day)
            )
            await conn.commit()
            return cursor.rowcount or 0
        finally:
            await conn.close()

    async def delete_punch(self, user_key: str, punch_id: int) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM punches WHERE user_key = ? AND id = ?", (user_key, punch_id)
            )
            await conn.commit()
            return bool(cursor.rowcount)
        finally:
            await conn.close()

    # ------------------------------------------------------------------ #
    # 上下班提醒
    # ------------------------------------------------------------------ #
    async def mark_reminded(self, user_key: str, day: str, kind: str) -> bool:
        """原子占位：返回 True 表示这条提醒今天还没发过。"""
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO reminders (user_key, day, kind, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_key, day, kind, _now()),
            )
            await conn.commit()
            return bool(cursor.rowcount)
        finally:
            await conn.close()

    async def prune_reminders(self, before_day: str) -> int:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM reminders WHERE day < ?", (before_day,)
            )
            await conn.commit()
            return cursor.rowcount or 0
        finally:
            await conn.close()

    async def set_umo(self, user_key: str, umo: str) -> None:
        if not umo:
            return
        await self.update_profile(user_key, umo=umo)

    # ------------------------------------------------------------------ #
    # 全局设置（背景、外观等，与具体员工无关）
    # ------------------------------------------------------------------ #
    async def get_setting(self, key: str, default: str = "") -> str:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, _now()),
            )
            await conn.commit()
        finally:
            await conn.close()

    # ------------------------------------------------------------------ #
    # 月度指定休息日（用户口头说「5、14、18、25 休息」时用）
    # ------------------------------------------------------------------ #
    async def set_month_rests(
        self, user_key: str, month: str, days: list[int]
    ) -> None:
        payload = ",".join(str(int(day)) for day in sorted(set(days)))
        conn = await self._connect()
        try:
            await conn.execute(
                """
                INSERT INTO month_rests (user_key, month, days, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(user_key, month) DO UPDATE
                SET days = excluded.days, updated_at = excluded.updated_at
                """,
                (user_key, month, payload, _now()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_month_rests(self, user_key: str, month: str) -> list[int] | None:
        """返回本月手工指定的休息日；返回 None 表示没指定，继续用月休算法。"""
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT days FROM month_rests WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        if row is None:
            return None
        days = [int(part) for part in str(row["days"] or "").split(",") if part.strip().isdigit()]
        return sorted(set(days))

    async def clear_month_rests(self, user_key: str, month: str) -> None:
        conn = await self._connect()
        try:
            await conn.execute(
                "DELETE FROM month_rests WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            await conn.commit()
        finally:
            await conn.close()

    # ------------------------------------------------------------------ #
    # 未上班 / 请假（复用 schedules.kind='leave'，保留原班次时长）
    # ------------------------------------------------------------------ #
    async def set_leave_days(
        self, user_key: str, month: str, days: list[int]
    ) -> int:
        """把本月指定工作日标成未上班/请假；休息日不处理，返回实际标记天数。"""
        if not days:
            return 0
        placeholders = ",".join("?" for _ in days)
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                f"UPDATE schedules SET kind = 'leave'"
                f" WHERE user_key = ? AND month = ? AND day IN ({placeholders})"
                f" AND kind = 'work'",
                (user_key, month, *[f"{month}-{int(day):02d}" for day in days]),
            )
            await conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            await conn.close()

    async def clear_leave_days(
        self, user_key: str, month: str, days: list[int] | None = None
    ) -> int:
        """恢复未上班/请假为正常工作日；days 为空则恢复整月。"""
        conn = await self._connect()
        try:
            if days:
                placeholders = ",".join("?" for _ in days)
                cursor = await conn.execute(
                    f"UPDATE schedules SET kind = 'work'"
                    f" WHERE user_key = ? AND month = ? AND kind = 'leave'"
                    f" AND day IN ({placeholders})",
                    (user_key, month, *[f"{month}-{int(day):02d}" for day in days]),
                )
            else:
                cursor = await conn.execute(
                    "UPDATE schedules SET kind = 'work'"
                    " WHERE user_key = ? AND month = ? AND kind = 'leave'",
                    (user_key, month),
                )
            await conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            await conn.close()

    async def get_leave_days(self, user_key: str, month: str) -> list[int]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT day FROM schedules"
                " WHERE user_key = ? AND month = ? AND kind = 'leave' ORDER BY day",
                (user_key, month),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [int(str(row["day"])[-2:]) for row in rows]

    # ------------------------------------------------------------------ #
    # 罚款（按人 + 按月累计，直接从实发工资里扣）
    # ------------------------------------------------------------------ #
    async def add_fine(
        self, user_key: str, month: str, amount: float, reason: str = ""
    ) -> dict:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "INSERT INTO fines (user_key, month, amount, reason, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (user_key, month, float(amount), str(reason or ""), _now()),
            )
            await conn.commit()
            return {
                "id": cursor.lastrowid,
                "month": month,
                "amount": round(float(amount), 2),
                "reason": str(reason or ""),
            }
        finally:
            await conn.close()

    async def list_fines(self, user_key: str, month: str) -> list[dict]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT id, month, amount, reason, created_at FROM fines"
                " WHERE user_key = ? AND month = ? ORDER BY id",
                (user_key, month),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {
                "id": row["id"],
                "month": row["month"],
                "amount": round(float(row["amount"] or 0), 2),
                "reason": row["reason"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    async def fine_total(self, user_key: str, month: str) -> float:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM fines"
                " WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            row = await cursor.fetchone()
        finally:
            await conn.close()
        return round(float(row["total"] or 0), 2) if row else 0.0

    async def clear_fines(self, user_key: str, month: str) -> int:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM fines WHERE user_key = ? AND month = ?",
                (user_key, month),
            )
            await conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            await conn.close()

    async def delete_fine(self, user_key: str, fine_id: int) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM fines WHERE user_key = ? AND id = ?",
                (user_key, int(fine_id)),
            )
            await conn.commit()
            return bool(cursor.rowcount)
        finally:
            await conn.close()

    # ------------------------------------------------------------------ #
    # 特殊日工资（国庆等日期单独设日薪 / 时薪）
    # ------------------------------------------------------------------ #
    async def list_special_rates(self, user_key: str) -> list[dict]:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT id, name, start_date, end_date, mode, amount, note, created_at"
                " FROM special_rates WHERE user_key = ?"
                " ORDER BY start_date, id",
                (user_key,),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {
                "id": row["id"],
                "name": row["name"] or "特殊日",
                "start_date": row["start_date"],
                "end_date": row["end_date"],
                "mode": "hour" if row["mode"] == "hour" else "day",
                "amount": round(float(row["amount"] or 0), 2),
                "note": row["note"] or "",
                "created_at": row["created_at"] or "",
            }
            for row in rows
        ]

    @staticmethod
    def _special_rate_dates(start_date: str, end_date: str) -> tuple[str, str]:
        try:
            start = datetime.strptime(str(start_date or ""), "%Y-%m-%d").date()
            end = datetime.strptime(str(end_date or ""), "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError("特殊日日期格式要写 YYYY-MM-DD") from exc
        if start > end:
            start, end = end, start
        return start.isoformat(), end.isoformat()

    async def _special_rate_overlap(
        self, conn: aiosqlite.Connection, user_key: str, start: str, end: str,
        exclude_id: int = 0,
    ) -> dict | None:
        cursor = await conn.execute(
            "SELECT id, name, start_date, end_date FROM special_rates"
            " WHERE user_key = ? AND id <> ?"
            " AND NOT (end_date < ? OR start_date > ?)"
            " ORDER BY id DESC LIMIT 1",
            (user_key, int(exclude_id or 0), start, end),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def add_special_rate(
        self,
        user_key: str,
        *,
        name: str,
        start_date: str,
        end_date: str,
        mode: str = "day",
        amount: float,
        note: str = "",
    ) -> dict:
        start, end = self._special_rate_dates(start_date, end_date)
        rate_mode = "hour" if str(mode or "").lower() == "hour" else "day"
        amount = round(max(0.0, float(amount)), 2)
        if amount <= 0:
            raise ValueError("特殊日金额要大于 0")
        if amount > 1000000:
            raise ValueError("特殊日金额不能超过 1000000")
        rate_name = str(name or "特殊日").strip()[:20] or "特殊日"
        conn = await self._connect()
        try:
            overlap = await self._special_rate_overlap(conn, user_key, start, end)
            if overlap:
                raise ValueError(
                    f"日期和已有特殊日「{overlap['name']}」重叠了，"
                    f"先把那一段删掉或改开"
                )
            cursor = await conn.execute(
                "INSERT INTO special_rates"
                " (user_key, name, start_date, end_date, mode, amount, note, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_key,
                    rate_name,
                    start,
                    end,
                    rate_mode,
                    amount,
                    str(note or "")[:80],
                    _now(),
                ),
            )
            await conn.commit()
            return {
                "id": int(cursor.lastrowid or 0),
                "name": rate_name,
                "start_date": start,
                "end_date": end,
                "mode": rate_mode,
                "amount": amount,
            }
        finally:
            await conn.close()

    async def update_special_rate(
        self,
        user_key: str,
        rate_id: int,
        *,
        name: str,
        start_date: str,
        end_date: str,
        mode: str = "day",
        amount: float,
        note: str = "",
    ) -> dict | None:
        start, end = self._special_rate_dates(start_date, end_date)
        rate_mode = "hour" if str(mode or "").lower() == "hour" else "day"
        amount = round(max(0.0, float(amount)), 2)
        if amount <= 0:
            raise ValueError("特殊日金额要大于 0")
        if amount > 1000000:
            raise ValueError("特殊日金额不能超过 1000000")
        rate_name = str(name or "特殊日").strip()[:20] or "特殊日"
        conn = await self._connect()
        try:
            overlap = await self._special_rate_overlap(
                conn, user_key, start, end, exclude_id=int(rate_id)
            )
            if overlap:
                raise ValueError(
                    f"日期和已有特殊日「{overlap['name']}」重叠了，"
                    f"先把那一段删掉或改开"
                )
            cursor = await conn.execute(
                "UPDATE special_rates SET name = ?, start_date = ?, end_date = ?,"
                " mode = ?, amount = ?, note = ?"
                " WHERE user_key = ? AND id = ?",
                (
                    rate_name,
                    start,
                    end,
                    rate_mode,
                    amount,
                    str(note or "")[:80],
                    user_key,
                    int(rate_id),
                ),
            )
            await conn.commit()
            if not cursor.rowcount:
                return None
            return {
                "id": int(rate_id),
                "name": rate_name,
                "start_date": start,
                "end_date": end,
                "mode": rate_mode,
                "amount": amount,
            }
        finally:
            await conn.close()

    async def delete_special_rate(self, user_key: str, rate_id: int) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM special_rates WHERE user_key = ? AND id = ?",
                (user_key, int(rate_id)),
            )
            await conn.commit()
            return bool(cursor.rowcount)
        finally:
            await conn.close()

    # ------------------------------------------------------------------ #
    # 每月固定扣款（标签自定义：社保、水电、餐费、房租…）
    # ------------------------------------------------------------------ #
    async def add_deduction(
        self,
        user_key: str,
        name: str,
        amount: float,
        month: str,
        *,
        repeat_monthly: bool = True,
        note: str = "",
    ) -> dict:
        name = str(name or "").strip()[:20]
        if not name:
            raise ValueError("扣款标签不能为空")
        amount = max(0.0, round(float(amount), 2))
        month = str(month or "")[:7]
        repeat = int(bool(repeat_monthly))
        conn = await self._connect()
        try:
            # 同一个标签重复添加时直接改金额，避免 AI 反复说“房租1500”堆成一串
            cursor = await conn.execute(
                "SELECT id FROM deductions WHERE user_key = ? AND name = ?"
                " AND repeat_monthly = ?"
                + (" AND month <= ?" if repeat else " AND month = ?")
                + " ORDER BY id DESC LIMIT 1",
                (user_key, name, repeat, month),
            )
            row = await cursor.fetchone()
            if row:
                await conn.execute(
                    "UPDATE deductions SET amount = ?, note = ? WHERE id = ?",
                    (amount, str(note or "")[:80], row["id"]),
                )
                deduction_id = int(row["id"])
            else:
                cursor = await conn.execute(
                    "INSERT INTO deductions"
                    " (user_key, name, amount, month, repeat_monthly, note, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        user_key,
                        name,
                        amount,
                        month,
                        repeat,
                        str(note or "")[:80],
                        _now(),
                    ),
                )
                deduction_id = int(cursor.lastrowid or 0)
            await conn.commit()
        finally:
            await conn.close()
        return {
            "id": deduction_id,
            "name": name,
            "amount": amount,
            "month": month,
            "repeat_monthly": bool(repeat),
        }

    async def list_deductions(self, user_key: str, month: str) -> list[dict]:
        """列出某个月生效的扣款：固定项从起始月起一直生效，单次项只落在指定月。"""
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "SELECT id, name, amount, month, repeat_monthly, note, created_at"
                " FROM deductions WHERE user_key = ?"
                " AND ((repeat_monthly = 1 AND month <= ?) OR (repeat_monthly = 0 AND month = ?))"
                " ORDER BY id",
                (user_key, month, month),
            )
            rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "amount": round(float(row["amount"] or 0), 2),
                "month": row["month"],
                "repeat_monthly": bool(row["repeat_monthly"]),
                "note": row["note"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    async def deduction_total(self, user_key: str, month: str) -> float:
        return round(
            sum(item["amount"] for item in await self.list_deductions(user_key, month)), 2
        )

    async def update_deduction(
        self,
        user_key: str,
        deduction_id: int,
        *,
        name: str,
        amount: float,
        repeat_monthly: bool,
        month: str,
        note: str = "",
    ) -> dict | None:
        name = str(name or "").strip()[:20]
        if not name:
            raise ValueError("扣款标签不能为空")
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "UPDATE deductions SET name = ?, amount = ?, month = ?,"
                " repeat_monthly = ?, note = ?"
                " WHERE user_key = ? AND id = ?",
                (
                    name,
                    round(max(0.0, float(amount)), 2),
                    str(month or "")[:7],
                    int(bool(repeat_monthly)),
                    str(note or "")[:80],
                    user_key,
                    int(deduction_id),
                ),
            )
            await conn.commit()
            if not cursor.rowcount:
                return None
            return {
                "id": int(deduction_id),
                "name": name,
                "amount": round(max(0.0, float(amount)), 2),
                "month": str(month or "")[:7],
                "repeat_monthly": bool(repeat_monthly),
            }
        finally:
            await conn.close()

    async def delete_deduction(self, user_key: str, deduction_id: int) -> bool:
        conn = await self._connect()
        try:
            cursor = await conn.execute(
                "DELETE FROM deductions WHERE user_key = ? AND id = ?",
                (user_key, int(deduction_id)),
            )
            await conn.commit()
            return bool(cursor.rowcount)
        finally:
            await conn.close()

    async def find_deduction_by_name(
        self, user_key: str, name: str, month: str
    ) -> dict | None:
        items = await self.list_deductions(user_key, month)
        target = str(name or "").strip()
        for item in reversed(items):
            if item["name"] == target:
                return item
        return None

    # ------------------------------------------------------------------ #
    # 整库备份 / 导入
    # ------------------------------------------------------------------ #
    async def export_all(self) -> dict:
        """把所有表导成一份 JSON，用于换机器、重装后恢复。"""
        conn = await self._connect()
        try:
            tables: dict[str, list[dict]] = {}
            for table in _DUMP_TABLES:
                cursor = await conn.execute(f"SELECT * FROM {table}")
                tables[table] = [dict(row) for row in await cursor.fetchall()]
        finally:
            await conn.close()
        return {
            "plugin": "astrbot_plugin_shift_board",
            "format": 1,
            "exported_at": _now(),
            "tables": tables,
        }

    async def import_all(self, payload: object, replace: bool = False) -> dict:
        """导入 export_all() 生成的备份。

        replace=True 会先清空现有数据（危险，界面上要求二次确认）；
        否则按主键合并：已有的人/班表/设置被覆盖，打卡只补不重复。
        """
        if not isinstance(payload, dict):
            raise ValueError("备份内容为空或格式不对")
        tables = payload.get("tables")
        if not isinstance(tables, dict):
            raise ValueError("这不是排班工坊的备份文件（缺少 tables）")

        conn = await self._connect()
        result: dict[str, int] = {}
        try:
            for table in _DUMP_TABLES:
                raw_rows = tables.get(table, [])
                if raw_rows is None:
                    raw_rows = []
                if not isinstance(raw_rows, list):
                    raise ValueError(f"{table} 的内容不是列表")
                if len(raw_rows) > 50000:
                    raise ValueError(f"{table} 行数过多，拒绝导入")
                cursor = await conn.execute(f"PRAGMA table_info({table})")
                columns = [row[1] for row in await cursor.fetchall()]
                if replace:
                    await conn.execute(f"DELETE FROM {table}")
                inserted = 0
                for raw in raw_rows:
                    if not isinstance(raw, dict):
                        continue
                    row = {key: raw[key] for key in columns if key in raw}
                    if not row:
                        continue
                    if table in {"punches", "fines", "deductions", "special_rates"}:
                        row.pop("id", None)
                        if not replace and await _row_exists(conn, table, row):
                            continue
                    placeholders = ", ".join("?" for _ in row)
                    await conn.execute(
                        f"INSERT OR REPLACE INTO {table} ({', '.join(row.keys())})"
                        f" VALUES ({placeholders})",
                        tuple(row.values()),
                    )
                    inserted += 1
                result[table] = inserted
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()
        return result


_DUMP_TABLES = (
    "profiles",
    "schedules",
    "punches",
    "reminders",
    "fines",
    "month_rests",
    "settings",
    "deductions",
    "salary_records",
    "salary_payouts",
    "special_rates",
)

_PUNCH_DEDUPE_COLUMNS = ("user_key", "day", "start", "end", "minutes")
_FINE_DEDUPE_COLUMNS = ("user_key", "month", "amount", "reason")
_DEDUCTION_DEDUPE_COLUMNS = (
    "user_key",
    "name",
    "amount",
    "month",
    "repeat_monthly",
)
_SPECIAL_RATE_DEDUPE_COLUMNS = ("user_key", "start_date", "end_date")


async def _row_exists(conn: aiosqlite.Connection, table: str, row: dict) -> bool:
    if table == "punches":
        columns = _PUNCH_DEDUPE_COLUMNS
    elif table == "fines":
        columns = _FINE_DEDUPE_COLUMNS
    elif table == "special_rates":
        columns = _SPECIAL_RATE_DEDUPE_COLUMNS
    else:
        columns = _DEDUCTION_DEDUPE_COLUMNS
    if any(column not in row for column in columns):
        return False
    where = " AND ".join(f"{column} = ?" for column in columns)
    cursor = await conn.execute(
        f"SELECT 1 FROM {table} WHERE {where} LIMIT 1",
        tuple(row[column] for column in columns),
    )
    return await cursor.fetchone() is not None

