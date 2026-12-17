import calendar
from datetime import date

MONTHLY_TARGET_HOURS = 150
MIN_DOCTORS_DAILY = 5
MIN_DOCTORS_MON_SAT = MIN_DOCTORS_DAILY
MIN_GD_DAILY = 3
MIN_GN_DAILY = 2

WORK_DAY_SHIFTS = ("GD", "GD1", "GD2")
WORK_NIGHT_SHIFTS = ("GN", "GN1", "GN2")
WORK_MORNING_SHIFTS = ("CI", "AC", "UCI", "AD", "CN")
WEEKDAY_ONLY_SHIFTS = ("CN",)
MANDATORY_MORNING_MON_SAT = ("CI", "AC", "UCI")
MANDATORY_MORNING_MON_FRI = ("CN",)

SINGLE_SLOT_GUARD_SHIFTS = WORK_DAY_SHIFTS + WORK_NIGHT_SHIFTS
ALL_WORK_SHIFTS = ("GD", "GD1", "GD2", "GN", "GN1", "GN2", "AC", "CI", "UCI", "AD", "CN")
CREDIT_SHIFTS = ("F", "O", "V", "L", "DL")
ALL_ACTIVE_SHIFT_CODES = ALL_WORK_SHIFTS + CREDIT_SHIFTS

NIGHT_EQUIVALENT_SHIFTS = WORK_NIGHT_SHIFTS + ("N",)
DAY_EQUIVALENT_SHIFTS = WORK_DAY_SHIFTS + ("D",)
LEGACY_WORK_SHIFTS = ("M", "T", "D", "N")

WEEKDAY_SHORT_ES = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]

OFFICIAL_SHIFT_DEFS = [
    {
        "code": "GD",
        "name": "Guardia Día",
        "start_time": "08:00",
        "end_time": "20:00",
        "hours": 12,
        "weekday_required": 1,
        "weekend_holiday_required": 1,
        "color": "#198754",
    },
    {
        "code": "GD1",
        "name": "Guardia Día 1",
        "start_time": "08:00",
        "end_time": "20:00",
        "hours": 12,
        "weekday_required": 1,
        "weekend_holiday_required": 1,
        "color": "#20c997",
    },
    {
        "code": "GD2",
        "name": "Guardia Día 2",
        "start_time": "08:00",
        "end_time": "20:00",
        "hours": 12,
        "weekday_required": 1,
        "weekend_holiday_required": 1,
        "color": "#146c43",
    },
    {
        "code": "GN",
        "name": "Guardia Noche",
        "start_time": "20:00",
        "end_time": "08:00",
        "hours": 12,
        "weekday_required": 1,
        "weekend_holiday_required": 1,
        "color": "#6f42c1",
    },
    {
        "code": "GN1",
        "name": "Guardia Noche 1",
        "start_time": "20:00",
        "end_time": "08:00",
        "hours": 12,
        "weekday_required": 1,
        "weekend_holiday_required": 1,
        "color": "#59359a",
    },
    {
        "code": "GN2",
        "name": "Guardia Noche 2",
        "start_time": "20:00",
        "end_time": "08:00",
        "hours": 12,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#8540f5",
    },
    {
        "code": "CI",
        "name": "CI (Mañana)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 1,
        "weekend_holiday_required": 0,
        "color": "#0d6efd",
    },
    {
        "code": "AC",
        "name": "AC (Mañana)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 1,
        "weekend_holiday_required": 0,
        "color": "#0aa2c0",
    },
    {
        "code": "UCI",
        "name": "UCI (Mañana)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 1,
        "weekend_holiday_required": 0,
        "color": "#d63384",
    },
    {
        "code": "AD",
        "name": "AD (Mañana)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#fd7e14",
    },
    {
        "code": "CN",
        "name": "CN (Lunes a Viernes)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#0d9488",
    },
    {
        "code": "F",
        "name": "Feriado (no laborado)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#ffc107",
    },
    {
        "code": "O",
        "name": "Onomástico (Cumpleaños)",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#e83e8c",
    },
    {
        "code": "V",
        "name": "Vacaciones",
        "start_time": "08:00",
        "end_time": "13:00",
        "hours": 5,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#17a2b8",
    },
    {
        "code": "L",
        "name": "Licencia / Permiso",
        "start_time": "08:00",
        "end_time": "14:00",
        "hours": 6,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#6c757d",
    },
    {
        "code": "DL",
        "name": "Día Libre",
        "start_time": "08:00",
        "end_time": "20:00",
        "hours": 0,
        "weekday_required": 0,
        "weekend_holiday_required": 0,
        "color": "#adb5bd",
    },
]

_BASE_HOURS_MAP = {item["code"]: item["hours"] for item in OFFICIAL_SHIFT_DEFS}
_BASE_HOURS_MAP.update({"M": 6, "T": 6, "D": 12, "N": 12})


def has_holiday_f_bonus(
    shift_code: str | None, target_date: date, holidays_set: set[date]
) -> bool:
    """Holiday F (6h) applies only to doctors who do not work on the holiday (no bonus on GD*)."""
    return False


def get_part_time_ranges_in_month(unavailabilities, year: int, month: int) -> list:
    """Return 'Tiempo parcial' unavailability records overlapping (year, month)."""
    if not unavailabilities:
        return []
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    return [
        u
        for u in unavailabilities
        if getattr(u, "reason", None) == "Tiempo parcial"
        and u.start_date <= last_day
        and u.end_date >= first_day
    ]


def has_part_time_in_month(unavailabilities, year: int, month: int) -> bool:
    """Return True if user has a 'Tiempo parcial' unavailability overlapping (year, month)."""
    return bool(get_part_time_ranges_in_month(unavailabilities, year, month))


def has_vacation_in_month(unavailabilities, year: int, month: int) -> bool:
    """Return True if user has a 'Vacaciones' unavailability overlapping (year, month)."""
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    first_day = date(year, month, 1)
    return any(
        u.reason == "Vacaciones" and u.start_date <= last_day and u.end_date >= first_day
        for u in unavailabilities
    )


def is_blocked_outside_part_time(target_date: date, unavailabilities) -> bool:
    """Return True if user has Tiempo parcial in target_date's month and target_date is outside it."""
    pt_ranges = get_part_time_ranges_in_month(unavailabilities, target_date.year, target_date.month)
    if not pt_ranges:
        return False
    return not any(u.start_date <= target_date <= u.end_date for u in pt_ranges)


def compute_monthly_target_hours(user, unavailabilities, year: int, month: int) -> int:
    """Compute monthly hour target (sum of active Tiempo parcial range caps or doctor profile)."""
    pt_ranges = get_part_time_ranges_in_month(unavailabilities, year, month)
    if pt_ranges:
        pt_sum = sum(
            u.part_time_hours
            for u in pt_ranges
            if getattr(u, "part_time_hours", None) is not None and u.part_time_hours > 0
        )
        if pt_sum > 0:
            return pt_sum
    rule = getattr(user, "profile_rule", None)
    return rule.monthly_target_hours if rule else MONTHLY_TARGET_HOURS


def effective_shift_hours(
    shift_code: str | None,
    target_date: date | None = None,
    holidays_set: set[date] | None = None,
    extra_shift_code: str | None = None,
    is_part_time: bool = False,
) -> int:
    """Return monthly hours counted for shift_code (+ optional extra_shift_code for M+N combo)."""
    if not shift_code:
        return 0
    if is_part_time and shift_code in ("F", "O"):
        total = 0
    else:
        total = _BASE_HOURS_MAP.get(shift_code, 0)
    if extra_shift_code:
        total += _BASE_HOURS_MAP.get(extra_shift_code, 0)
    return total
