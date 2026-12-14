import calendar
from collections import defaultdict
from datetime import date, timedelta
from functools import wraps

from flask import abort
from flask_login import current_user, login_required

from app.models import (
    DraftShiftAssignment,
    Holiday,
    MonthPublication,
    ShiftAssignment,
    ShiftTypeConfig,
    SwapRequest,
    Unavailability,
    UrgentChangeLog,
    User,
    db,
    ensure_doctor_restrictions,
)
from app.scheduling.constants import (
    ALL_ACTIVE_SHIFT_CODES,
    ALL_WORK_SHIFTS,
    CREDIT_SHIFTS,
    MANDATORY_MORNING_MON_FRI,
    MANDATORY_MORNING_MON_SAT,
    MIN_DOCTORS_DAILY,
    MIN_GD_DAILY,
    MIN_GN_DAILY,
    MONTHLY_TARGET_HOURS,
    WORK_DAY_SHIFTS,
    WORK_MORNING_SHIFTS,
    WORK_NIGHT_SHIFTS,
    compute_monthly_target_hours,
    effective_shift_hours,
    has_part_time_in_month,
    is_blocked_outside_part_time,
)
from app.scheduling.rules import validate_assignment

MONTH_NAMES_ES = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre",
}

WEEKDAY_INITIALS_ES = ["L", "M", "X", "J", "V", "S", "D"]
WEEKDAY_NAMES_ES = [
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
    "Domingo",
]

PLANNING_AREA_TABLES: tuple[dict, ...] = (
    {"key": "alojamiento", "title": "Alojamiento", "codes": ("GD1", "GN1", "AC", "CI")},
    {"key": "intermedios", "title": "Intermedios", "codes": ("GD2", "GN2", "CI")},
    {"key": "uci", "title": "UCI", "codes": ("GD", "GN", "UCI")},
)


def build_month_days(year: int, month: int) -> list[dict]:
    """Return per-day metadata dicts (weekend and holiday flags) for `(year, month)`."""
    days_in_month = calendar.monthrange(year, month)[1]
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)
    holidays_map = {
        h.date: h.name
        for h in Holiday.query.filter(Holiday.date >= first_day, Holiday.date <= last_day).all()
    }
    days = []
    for d in range(1, days_in_month + 1):
        cur = date(year, month, d)
        wd = cur.weekday()
        days.append(
            {
                "num": d,
                "date": cur,
                "iso": cur.isoformat(),
                "weekday_initial": WEEKDAY_INITIALS_ES[wd],
                "weekday_name": WEEKDAY_NAMES_ES[wd],
                "is_weekend": wd >= 5,
                "holiday_name": holidays_map.get(cur),
            }
        )
    return days


def build_planning_area_tables(
    days: list[dict], draft_rows: list, doctors_by_id: dict[int, User]
) -> list[dict]:
    """Build grid-style monthly tables for Alojamiento, Intermedios, and UCI from draft rows."""
    tables = []
    for spec in PLANNING_AREA_TABLES:
        target_codes = set(spec["codes"])
        by_user_date: dict[int, dict[date, list[str]]] = defaultdict(dict)

        for row in draft_rows:
            if row.user_id not in doctors_by_id:
                continue
            matched: list[str] = []
            for code in (row.shift_code, row.extra_shift_code):
                if code and code in target_codes and code not in matched:
                    matched.append(code)
            if matched:
                existing = by_user_date[row.user_id].setdefault(row.date, [])
                for c in matched:
                    if c not in existing:
                        existing.append(c)

        doctor_rows = []
        total_assignments = 0
        for uid, date_map in by_user_date.items():
            doc = doctors_by_id[uid]
            shift_count = sum(len(codes) for codes in date_map.values())
            if shift_count <= 0:
                continue
            total_assignments += shift_count
            doctor_rows.append(
                {
                    "doctor": doc,
                    "cells": date_map,
                    "shift_count": shift_count,
                }
            )
        doctor_rows.sort(key=lambda item: item["doctor"].name.casefold())

        daily_counts = {
            day["iso"]: sum(1 for dr in doctor_rows if dr["cells"].get(day["date"]))
            for day in days
        }
        tables.append(
            {
                "key": spec["key"],
                "title": spec["title"],
                "codes": spec["codes"],
                "doctor_rows": doctor_rows,
                "daily_counts": daily_counts,
                "total_assignments": total_assignments,
                "unique_doctors_count": len(doctor_rows),
            }
        )
    return tables


def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def parse_year_month(args) -> tuple[int, int]:
    """Extract (year, month) from request args/form, supporting month_ym='YYYY-MM'."""
    today = date.today()
    month_ym = (args.get("month_ym") or "").strip()
    if month_ym and "-" in month_ym:
        parts = month_ym.split("-", 1)
        try:
            y, m = int(parts[0]), int(parts[1])
            if 2000 <= y <= 2100 and 1 <= m <= 12:
                return y, m
        except ValueError:
            pass

    year = args.get("year", type=int) or today.year
    month = args.get("month", type=int) or today.month
    if month < 1 or month > 12:
        month = today.month
    if year < 2000 or year > 2100:
        year = today.year
    return year, month


def cancel_swaps_for_assignment_ids(assignment_ids: list[int]) -> None:
    """Cancel pending swaps and unlink FK references before deleting ShiftAssignment rows."""
    if not assignment_ids:
        return

    pending = SwapRequest.query.filter(
        SwapRequest.status.in_(("PENDING_PEER", "PENDING_ADMIN")),
        db.or_(
            SwapRequest.requester_assignment_id.in_(assignment_ids),
            SwapRequest.target_assignment_id.in_(assignment_ids),
        ),
    ).all()
    for sw in pending:
        sw.status = "CANCELLED"

    for sw in SwapRequest.query.filter(
        SwapRequest.requester_assignment_id.in_(assignment_ids)
    ).all():
        sw.requester_assignment_id = None

    for sw in SwapRequest.query.filter(
        SwapRequest.target_assignment_id.in_(assignment_ids)
    ).all():
        sw.target_assignment_id = None


def compute_day_coverage_summary(
    cur: date, day_rows: list, holidays_set: set[date]
) -> tuple[int, list[str]]:
    """Compute working doctor count and missing mandatory daily slots for one date."""
    work_codes: list[str] = []
    working_cnt = 0
    for row in day_rows:
        if row.shift_code not in CREDIT_SHIFTS:
            work_codes.append(row.shift_code)
            working_cnt += 1
        if row.extra_shift_code and row.extra_shift_code not in CREDIT_SHIFTS:
            work_codes.append(row.extra_shift_code)
    return working_cnt, _missing_mandatory_for_work_codes(cur, work_codes, working_cnt, holidays_set)


def _missing_mandatory_for_work_codes(
    cur: date, work_codes: list[str], working_cnt: int, holidays_set: set[date]
) -> list[str]:
    gd_cnt = sum(1 for c in work_codes if c in WORK_DAY_SHIFTS)
    gn_cnt = sum(1 for c in work_codes if c in WORK_NIGHT_SHIFTS)
    missing = []
    missing_gds = [c for c in WORK_DAY_SHIFTS if c not in work_codes]
    if missing_gds:
        missing.append(", ".join(missing_gds))
    if gn_cnt < MIN_GN_DAILY:
        missing.append(f"GN* ({gn_cnt}/{MIN_GN_DAILY})")
    if cur.weekday() != 6 and cur not in holidays_set:
        for mc in MANDATORY_MORNING_MON_SAT:
            if mc not in work_codes:
                missing.append(mc)
        if cur.weekday() < 5:
            for mc in MANDATORY_MORNING_MON_FRI:
                if mc not in work_codes:
                    missing.append(mc)
    if working_cnt < MIN_DOCTORS_DAILY:
        missing.append(f"<{MIN_DOCTORS_DAILY} méd.")
    return missing


def build_month_context(year: int, month: int, use_draft: bool = False) -> dict:
    """Build template context for either the published Main Page or Planeamiento draft grid."""
    days_in_month = calendar.monthrange(year, month)[1]
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)

    days = build_month_days(year, month)
    holidays_map = {d["date"]: d["holiday_name"] for d in days if d["holiday_name"]}

    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    for doc in doctors:
        ensure_doctor_restrictions(doc)
    db.session.flush()

    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs]
    work_ordered_shifts = [shift_configs[c] for c in ALL_WORK_SHIFTS if c in shift_configs]
    credit_ordered_shifts = [shift_configs[c] for c in CREDIT_SHIFTS if c in shift_configs]

    published_rows = ShiftAssignment.query.filter(
        ShiftAssignment.date >= first_day, ShiftAssignment.date <= last_day
    ).all()
    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day, DraftShiftAssignment.date <= last_day
    ).all()

    unavail_map: dict[tuple[int, date], str] = {}
    month_unavailabilities: list[Unavailability] = []
    by_doc_unavail: dict[int, list[Unavailability]] = defaultdict(list)
    if doctors:
        doctor_ids = [doc.id for doc in doctors]
        unavails = (
            Unavailability.query.join(User)
            .filter(
                Unavailability.user_id.in_(doctor_ids),
                Unavailability.start_date <= last_day,
                Unavailability.end_date >= first_day,
            )
            .order_by(Unavailability.start_date.asc(), User.name.asc())
            .all()
        )
        month_unavailabilities = unavails
        for u in unavails:
            by_doc_unavail[u.user_id].append(u)
        for doc in doctors:
            for d_info in days:
                cur = d_info["date"]
                for u in by_doc_unavail[doc.id]:
                    if u.start_date <= cur <= u.end_date:
                        unavail_map[(doc.id, cur)] = u.reason
                        break

    part_time_doc_ids = {
        doc.id
        for doc in doctors
        if has_part_time_in_month(by_doc_unavail[doc.id], year, month)
    }
    for doc in doctors:
        if doc.id in part_time_doc_ids:
            for d_info in days:
                cur = d_info["date"]
                if (doc.id, cur) not in unavail_map and is_blocked_outside_part_time(
                    cur, by_doc_unavail[doc.id]
                ):
                    unavail_map[(doc.id, cur)] = "Bloqueado (fuera de Tiempo parcial)"

    active_rows = draft_rows if use_draft else published_rows
    assignment_map = {(a.user_id, a.date): a for a in active_rows}

    holidays_set = set(holidays_map.keys())
    doctor_hours_map: dict[int, int] = {doc.id: 0 for doc in doctors}
    f_bonus_cells: set[tuple[int, date]] = set()
    codes_by_date: dict[date, list[str]] = defaultdict(list)
    working_doctors_by_date: dict[date, int] = defaultdict(int)

    for a in active_rows:
        if a.user_id in doctor_hours_map:
            doctor_hours_map[a.user_id] += effective_shift_hours(
                a.shift_code,
                a.date,
                holidays_set,
                extra_shift_code=a.extra_shift_code,
                is_part_time=(a.user_id in part_time_doc_ids),
            )
        codes_by_date[a.date].append(a.shift_code)
        if a.extra_shift_code:
            codes_by_date[a.date].append(a.extra_shift_code)
        if a.shift_code not in CREDIT_SHIFTS:
            working_doctors_by_date[a.date] += 1

    daily_working_counts: dict[str, int] = {}
    daily_missing_mandatory: dict[str, list[str]] = {}
    for d_info in days:
        cur = d_info["date"]
        iso = d_info["iso"]
        work_codes = [c for c in codes_by_date[cur] if c not in CREDIT_SHIFTS]
        working_cnt = working_doctors_by_date[cur]
        daily_working_counts[iso] = working_cnt
        daily_missing_mandatory[iso] = _missing_mandatory_for_work_codes(
            cur, work_codes, working_cnt, holidays_set
        )

    doctor_restrictions_list = []
    for doc in doctors:
        rule = doc.profile_rule
        enabled_quotas = [
            {
                "code": q.shift_code,
                "target_days": q.target_days,
                "weekdays_short": q.weekdays_short_es,
            }
            for q in doc.shift_quotas
            if q.can_work
        ]
        doctor_restrictions_list.append(
            {
                "id": doc.id,
                "name": doc.name,
                "weekdays_summary": rule.weekdays_summary_es if rule else "Toda la semana",
                "works_holidays": rule.works_holidays if rule else True,
                "morning_only": rule.morning_only if rule else False,
                "guard_target_days": rule.guard_target_days if rule else None,
                "restrictions_reviewed": rule.restrictions_reviewed if rule else False,
                "target_hours": rule.monthly_target_hours if rule else MONTHLY_TARGET_HOURS,
                "quotas": enabled_quotas,
                "birth_date": doc.birth_date,
            }
        )

    doctor_targets_map: dict[int, int] = {}
    for doc in doctors:
        doctor_targets_map[doc.id] = compute_monthly_target_hours(
            doc, by_doc_unavail[doc.id], year, month
        )

    publication = MonthPublication.query.filter_by(year=year, month=month).first()
    urgent_logs = (
        UrgentChangeLog.query.filter(
            UrgentChangeLog.date >= first_day,
            UrgentChangeLog.date <= last_day,
        )
        .order_by(UrgentChangeLog.created_at.desc())
        .all()
    )

    prev_month = 12 if month == 1 else month - 1
    prev_year = year - 1 if month == 1 else year
    next_month = 1 if month == 12 else month + 1
    next_year = year + 1 if month == 12 else year

    return {
        "year": year,
        "month": month,
        "month_ym": f"{year:04d}-{month:02d}",
        "month_name": MONTH_NAMES_ES[month],
        "today": date.today(),
        "prev_year": prev_year,
        "prev_month": prev_month,
        "next_year": next_year,
        "next_month": next_month,
        "days": days,
        "doctors": doctors,
        "shift_configs": shift_configs,
        "ordered_shifts": ordered_shifts,
        "work_ordered_shifts": work_ordered_shifts,
        "credit_ordered_shifts": credit_ordered_shifts,
        "assignment_map": assignment_map,
        "unavail_map": unavail_map,
        "month_unavailabilities": month_unavailabilities,
        "holidays_map": holidays_map,
        "doctor_hours_map": doctor_hours_map,
        "doctor_targets_map": doctor_targets_map,
        "f_bonus_cells": f_bonus_cells,
        "daily_working_counts": daily_working_counts,
        "daily_missing_mandatory": daily_missing_mandatory,
        "doctor_restrictions_list": doctor_restrictions_list,
        "monthly_target_hours": MONTHLY_TARGET_HOURS,
        "published_count": len(published_rows),
        "draft_count": len(draft_rows),
        "publication": publication,
        "urgent_logs": urgent_logs,
    }


def compute_doctor_month_hours(user_id: int, target_date: date, model_cls) -> int:
    """Compute a doctor's effective hours in target_date's month for model_cls."""
    first_day = date(target_date.year, target_date.month, 1)
    last_day = date(
        target_date.year,
        target_date.month,
        calendar.monthrange(target_date.year, target_date.month)[1],
    )
    holidays_set = {
        h.date
        for h in Holiday.query.filter(Holiday.date >= first_day, Holiday.date <= last_day).all()
    }
    unavails = Unavailability.query.filter(
        Unavailability.user_id == user_id,
        Unavailability.start_date <= last_day,
        Unavailability.end_date >= first_day,
    ).all()
    is_pt = any(u.reason == "Tiempo parcial" for u in unavails)
    rows = model_cls.query.filter(
        model_cls.user_id == user_id,
        model_cls.date >= first_day,
        model_cls.date <= last_day,
    ).all()
    return sum(
        effective_shift_hours(
            r.shift_code,
            r.date,
            holidays_set,
            extra_shift_code=r.extra_shift_code,
            is_part_time=is_pt,
        )
        for r in rows
    )


def validate_cell_for_model(
    user: User,
    target_date: date,
    shift_code: str | None,
    model_cls,
    fallback_published_boundaries: bool = False,
    extra_shift_code: str | None = None,
) -> dict[str, list[str]]:
    """Validate assigning shift_code (+ optional extra_shift_code) on target_date."""
    existing_map: dict[date, str] = {}
    existing_extra_map: dict[date, str | None] = {}
    if fallback_published_boundaries:
        for b_day in tuple(
            target_date + timedelta(days=offset) for offset in (-3, -2, -1, 1, 2, 3)
        ):
            if (b_day.year, b_day.month) == (target_date.year, target_date.month):
                continue
            b_first = date(b_day.year, b_day.month, 1)
            b_last = date(
                b_day.year,
                b_day.month,
                calendar.monthrange(b_day.year, b_day.month)[1],
            )
            has_adj_draft = (
                DraftShiftAssignment.query.filter(
                    DraftShiftAssignment.date >= b_first,
                    DraftShiftAssignment.date <= b_last,
                ).first()
                is not None
            )
            if not has_adj_draft:
                pub_row = ShiftAssignment.query.filter_by(user_id=user.id, date=b_day).first()
                if pub_row:
                    existing_map[b_day] = pub_row.shift_code
                    if pub_row.extra_shift_code:
                        existing_extra_map[b_day] = pub_row.extra_shift_code

    for r in model_cls.query.filter_by(user_id=user.id).all():
        if r.date != target_date:
            existing_map[r.date] = r.shift_code
            if r.extra_shift_code:
                existing_extra_map[r.date] = r.extra_shift_code

    other_codes = set()
    for r in model_cls.query.filter(
        model_cls.date == target_date,
        model_cls.user_id != user.id,
    ).all():
        other_codes.add(r.shift_code)
        if r.extra_shift_code:
            other_codes.add(r.extra_shift_code)

    holidays_set = {h.date for h in Holiday.query.all()}
    return validate_assignment(
        user=user,
        target_date=target_date,
        shift_code=shift_code,
        existing_assignments_by_date=existing_map,
        holidays_set=holidays_set,
        unavailabilities=user.unavailabilities,
        other_assigned_codes_on_date=other_codes,
        extra_shift_code=extra_shift_code,
        existing_extra_by_date=existing_extra_map,
    )
