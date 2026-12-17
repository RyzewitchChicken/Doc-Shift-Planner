import calendar
from collections import Counter, defaultdict
from datetime import date, timedelta
import random

from app.models import (
    DoctorShiftQuota,
    DraftShiftAssignment,
    Holiday,
    ShiftAssignment,
    ShiftTypeConfig,
    Unavailability,
    User,
    db,
    ensure_doctor_restrictions,
)
from app.scheduling.constants import (
    ALL_WORK_SHIFTS,
    CREDIT_SHIFTS,
    MANDATORY_MORNING_MON_FRI,
    MANDATORY_MORNING_MON_SAT,
    MIN_DOCTORS_DAILY,
    MIN_GD_DAILY,
    MIN_GN_DAILY,
    MONTHLY_TARGET_HOURS,
    SINGLE_SLOT_GUARD_SHIFTS,
    WORK_DAY_SHIFTS,
    WORK_MORNING_SHIFTS,
    WORK_NIGHT_SHIFTS,
    compute_monthly_target_hours,
    effective_shift_hours,
    has_part_time_in_month,
    is_blocked_outside_part_time,
)
from app.scheduling.rules import (
    can_doctor_work_both_guards,
    can_doctor_work_night_guards,
    is_unrestricted_for_guards,
    validate_assignment,
)

QUOTA_FILL_ORDER = (
    "GN",
    "GN1",
    "GN2",
    "GD",
    "GD1",
    "GD2",
    "UCI",
    "CI",
    "AC",
    "AD",
    "CN",
)


def _quota_obj_map_for_doctor(doc: User) -> dict[str, DoctorShiftQuota]:
    return {q.shift_code: q for q in doc.shift_quotas}


def _has_6h_enabled(quota_map: dict[str, DoctorShiftQuota]) -> bool:
    return any(
        (code in quota_map and quota_map[code].can_work) or (code not in quota_map)
        for code in WORK_MORNING_SHIFTS
    )


def _has_any_enabled(quota_map: dict[str, DoctorShiftQuota], codes: tuple[str, ...]) -> bool:
    return any(
        (code in quota_map and quota_map[code].can_work) or (code not in quota_map)
        for code in codes
    )


def _has_fixed_guard_quota(quota_map: dict[str, DoctorShiftQuota]) -> bool:
    return any(
        (q := quota_map.get(code)) is not None and q.can_work and q.target_days and q.target_days > 0
        for code in SINGLE_SLOT_GUARD_SHIFTS
    )


def _load_month_inputs(year: int, month: int, doctors: list[User]):
    days_in_month = calendar.monthrange(year, month)[1]
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)
    prev_day = first_day - timedelta(days=1)
    next_day = last_day + timedelta(days=1)

    holidays_set = {
        h.date
        for h in Holiday.query.filter(Holiday.date >= first_day, Holiday.date <= last_day).all()
    }

    unavail_by_user: dict[int, list[Unavailability]] = defaultdict(list)
    if doctors:
        doctor_ids = [d.id for d in doctors]
        for u in Unavailability.query.filter(
            Unavailability.user_id.in_(doctor_ids),
            Unavailability.start_date <= next_day,
            Unavailability.end_date >= prev_day,
        ).all():
            unavail_by_user[u.user_id].append(u)

    return first_day, last_day, prev_day, next_day, holidays_set, unavail_by_user


def _load_boundary_rows(
    prev_day: date,
    next_day: date,
    assignments_by_user: dict[int, dict[date, str]],
    extra_by_user: dict[int, dict[date, str | None]],
) -> None:
    """Load adjacent-month boundary shifts, preferring draft of that month if any draft exists."""
    for b_day in (
        prev_day - timedelta(days=2),
        prev_day - timedelta(days=1),
        prev_day,
        next_day,
        next_day + timedelta(days=1),
        next_day + timedelta(days=2),
    ):
        b_first = date(b_day.year, b_day.month, 1)
        b_last = date(
            b_day.year, b_day.month, calendar.monthrange(b_day.year, b_day.month)[1]
        )
        has_adj_draft = (
            DraftShiftAssignment.query.filter(
                DraftShiftAssignment.date >= b_first,
                DraftShiftAssignment.date <= b_last,
            ).first()
            is not None
        )
        model = DraftShiftAssignment if has_adj_draft else ShiftAssignment
        for row in model.query.filter_by(date=b_day).all():
            assignments_by_user[row.user_id][row.date] = row.shift_code
            if row.extra_shift_code:
                extra_by_user[row.user_id][row.date] = row.extra_shift_code


def _run_single_generation_pass(
    year: int,
    month: int,
    keep_existing: bool = False,
    variation_seed: int = 0,
    batch_group_keys: set[tuple[int, date]] | None = None,
    commit_result: bool = True,
) -> dict:
    """Execute one draft generation pass in DraftShiftAssignment."""
    protected_group_keys = batch_group_keys or set()
    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    for doc in doctors:
        ensure_doctor_restrictions(doc)
    db.session.flush()

    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    days_in_month = calendar.monthrange(year, month)[1]
    first_day, last_day, prev_day, next_day, holidays_set, unavail_by_user = _load_month_inputs(
        year, month, doctors
    )

    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]
    sundays = [d for d in all_dates if d.weekday() == 6]
    guard_only_dates = [d for d in all_dates if d.weekday() == 6 or d in holidays_set]
    mon_sat_dates = [d for d in all_dates if d.weekday() != 6 and d not in holidays_set]

    if not keep_existing:
        for stale_row in DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= first_day,
            DraftShiftAssignment.date <= last_day,
        ).all():
            db.session.delete(stale_row)
        db.session.flush()

    assignments_by_user: dict[int, dict[date, str]] = defaultdict(dict)
    extra_by_user: dict[int, dict[date, str | None]] = defaultdict(dict)
    _load_boundary_rows(prev_day, next_day, assignments_by_user, extra_by_user)

    quota_maps = {doc.id: _quota_obj_map_for_doctor(doc) for doc in doctors}
    part_time_doc_ids = {
        doc.id
        for doc in doctors
        if has_part_time_in_month(unavail_by_user[doc.id], year, month)
    }
    vacation_doc_ids = {
        doc.id
        for doc in doctors
        if any(
            u.reason == "Vacaciones"
            and u.start_date <= last_day
            and u.end_date >= first_day
            for u in unavail_by_user[doc.id]
        )
    }
    single_day_rest_doc_ids = part_time_doc_ids | vacation_doc_ids
    unrestricted_guard_ids = {
        doc.id
        for doc in doctors
        if is_unrestricted_for_guards(doc, is_part_time=(doc.id in part_time_doc_ids))
    }
    can_work_gn_ids = {doc.id for doc in doctors if can_doctor_work_night_guards(doc)}
    dual_guard_ids = {doc.id for doc in doctors if can_doctor_work_both_guards(doc)}

    rng = random.Random(variation_seed) if variation_seed else None
    if rng is not None:
        doc_perm = {d.id: rng.random() for d in doctors}
        date_perm = {(d.id, dt.day): rng.random() for d in doctors for dt in all_dates}
    else:
        doc_perm = {}
        date_perm = {}

    def doc_date_jitter(doc_id: int, day_num: int) -> float | int:
        if rng is not None:
            return date_perm.get((doc_id, day_num), 0.0)
        return (doc_id + day_num) % max(len(doctors), 1)

    def date_tie(doc_id: int, day_num: int) -> float | int:
        if rng is not None:
            return date_perm.get((doc_id, day_num), float(day_num))
        return day_num

    def doc_tie(doc_id: int) -> float | int:
        if rng is not None:
            return doc_perm.get(doc_id, float(doc_id))
        return doc_id
    target_hours = {
        doc.id: compute_monthly_target_hours(doc, unavail_by_user[doc.id], year, month)
        for doc in doctors
    }

    has_6h_map = {doc.id: _has_6h_enabled(quota_maps[doc.id]) for doc in doctors}

    hours_by_user: dict[int, int] = defaultdict(int)
    shift_counts: dict[int, Counter] = defaultdict(Counter)
    sundays_worked: dict[int, set[date]] = defaultdict(set)
    holidays_worked: dict[int, set[date]] = defaultdict(set)
    taken_guards_by_date: dict[date, set[str]] = defaultdict(set)
    assigned_codes_by_date: dict[date, set[str]] = defaultdict(set)
    working_count_by_date: dict[date, int] = defaultdict(int)
    row_obj_by_user_date: dict[tuple[int, date], DraftShiftAssignment] = {}

    if keep_existing:
        existing_drafts = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= first_day,
            DraftShiftAssignment.date <= last_day,
        ).all()
        for row in existing_drafts:
            row_obj_by_user_date[(row.user_id, row.date)] = row
            assignments_by_user[row.user_id][row.date] = row.shift_code
            if row.extra_shift_code:
                extra_by_user[row.user_id][row.date] = row.extra_shift_code
            hours_by_user[row.user_id] += effective_shift_hours(
                row.shift_code,
                row.date,
                holidays_set,
                extra_shift_code=row.extra_shift_code,
                is_part_time=(row.user_id in part_time_doc_ids),
            )
            shift_counts[row.user_id][row.shift_code] += 1
            assigned_codes_by_date[row.date].add(row.shift_code)
            if row.extra_shift_code:
                shift_counts[row.user_id][row.extra_shift_code] += 1
                assigned_codes_by_date[row.date].add(row.extra_shift_code)
            if row.shift_code in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards_by_date[row.date].add(row.shift_code)
            if row.extra_shift_code in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards_by_date[row.date].add(row.extra_shift_code)
            if row.shift_code not in CREDIT_SHIFTS:
                working_count_by_date[row.date] += 1
                if row.date.weekday() == 6:
                    sundays_worked[row.user_id].add(row.date)
                if row.date in holidays_set:
                    holidays_worked[row.user_id].add(row.date)

    assigned_count = 0
    unfilled_slots: list[dict] = []
    pre_existing_keys: set[tuple[int, date]] = set(row_obj_by_user_date.keys())
    mon_sat_dates_set = set(mon_sat_dates)
    mon_fri_dates = [d for d in mon_sat_dates if d.weekday() < 5]
    mon_fri_dates_set = set(mon_fri_dates)

    def mandatory_morning_codes_for_date(cur_d: date) -> tuple[str, ...]:
        if cur_d in mon_fri_dates_set:
            return MANDATORY_MORNING_MON_SAT + MANDATORY_MORNING_MON_FRI
        if cur_d in mon_sat_dates_set:
            return MANDATORY_MORNING_MON_SAT
        return ()

    def _morning_count_on_date(cur_d: date, m_code: str) -> int:
        return sum(
            1
            for uid, dmap in assignments_by_user.items()
            if dmap.get(cur_d) == m_code or extra_by_user[uid].get(cur_d) == m_code
        )

    def _is_eligible_for_holiday_f(doc: User, cur_date: date) -> bool:
        if not (first_day <= cur_date <= last_day) or cur_date not in holidays_set:
            return False
        if doc.id in part_time_doc_ids:
            return False
        if any(
            u.start_date <= cur_date <= u.end_date and u.reason != "Tiempo parcial"
            for u in unavail_by_user[doc.id]
        ):
            return False
        if (
            doc.birth_date is not None
            and doc.no_birthday
            and (cur_date.month, cur_date.day) == (doc.birth_date.month, doc.birth_date.day)
        ):
            return False
        return True

    shortfall_eligible_ids: set[int] = {
        doc.id
        for doc in doctors
        if any(
            u.reason in ("Vacaciones", "Tiempo parcial")
            and u.start_date <= last_day
            and u.end_date >= first_day
            for u in unavail_by_user[doc.id]
        )
    }

    vacation_before_dates_by_user: dict[int, set[date]] = defaultdict(set)
    vacation_after_dates_by_user: dict[int, set[date]] = defaultdict(set)
    vacation_boundary_dates_by_user: dict[int, set[date]] = defaultdict(set)
    protected_boundary_keys: set[tuple[int, date]] = set()

    def _is_eligible_for_boundary_work(doc: User, cur_d: date, is_before: bool = False) -> bool:
        if not (first_day <= cur_d <= last_day):
            return False
        if any(
            u.start_date <= cur_d <= u.end_date and u.reason != "Tiempo parcial"
            for u in unavail_by_user[doc.id]
        ):
            return False
        if is_blocked_outside_part_time(cur_d, unavail_by_user[doc.id]):
            return False
        if (
            doc.birth_date is not None
            and doc.no_birthday
            and (cur_d.month, cur_d.day) == (doc.birth_date.month, doc.birth_date.day)
        ):
            return False
        rule = doc.profile_rule
        allowed_wd = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
        if cur_d.weekday() not in allowed_wd:
            return False
        works_hol = rule.works_holidays if rule else (not doc.no_holidays)
        if not works_hol and cur_d in holidays_set:
            return False
        if cur_d.weekday() == 6 or cur_d in holidays_set:
            if is_before:
                if doc.id in can_work_gn_ids:
                    return False
                can_day_guard = _has_any_enabled(quota_maps[doc.id], WORK_DAY_SHIFTS) and (
                    not (rule and rule.morning_only and not (rule.guard_target_days and rule.guard_target_days > 0))
                )
                if not can_day_guard:
                    return False
            else:
                can_any_guard = _has_any_enabled(quota_maps[doc.id], SINGLE_SLOT_GUARD_SHIFTS) and (
                    not (rule and rule.morning_only and not (rule.guard_target_days and rule.guard_target_days > 0))
                )
                if not can_any_guard:
                    return False
        elif is_before and doc.id in can_work_gn_ids and not has_6h_map[doc.id]:
            return False
        return True

    for doc in doctors:
        for u in unavail_by_user[doc.id]:
            if u.reason != "Vacaciones":
                continue
            b_before = u.start_date - timedelta(days=1)
            b_after = u.end_date + timedelta(days=1)
            if _is_eligible_for_boundary_work(doc, b_before, is_before=True):
                vacation_before_dates_by_user[doc.id].add(b_before)
                vacation_boundary_dates_by_user[doc.id].add(b_before)
            if _is_eligible_for_boundary_work(doc, b_after, is_before=False):
                vacation_after_dates_by_user[doc.id].add(b_after)
                vacation_boundary_dates_by_user[doc.id].add(b_after)

    def is_slot_available(doc_id: int, cur_date: date) -> bool:
        existing = assignments_by_user[doc_id].get(cur_date)
        return existing is None or existing == "F"

    def _has_mandatory_post_night_rest(doc_id: int, cur_date: date) -> bool:
        offsets = (1,) if doc_id in single_day_rest_doc_ids else (1, 2)
        for off in offsets:
            p_d = cur_date - timedelta(days=off)
            if (
                assignments_by_user[doc_id].get(p_d) in WORK_NIGHT_SHIFTS
                or extra_by_user[doc_id].get(p_d) in WORK_NIGHT_SHIFTS
            ):
                return True
        return False

    def net_hour_delta(
        doc_id: int, cur_date: date, code: str, extra_code: str | None = None
    ) -> int:
        is_pt = doc_id in part_time_doc_ids
        new_h = effective_shift_hours(
            code, cur_date, holidays_set, extra_shift_code=extra_code, is_part_time=is_pt
        )
        if assignments_by_user[doc_id].get(cur_date) == "F":
            old_f = effective_shift_hours("F", cur_date, holidays_set, is_part_time=is_pt)
            return new_h - old_f
        return new_h

    def record_assignment(
        doc: User, cur_date: date, code: str, extra_code: str | None = None
    ) -> None:
        nonlocal assigned_count
        is_pt = doc.id in part_time_doc_ids
        was_tracked = cur_date in assignments_by_user[doc.id]
        existing_row = row_obj_by_user_date.get((doc.id, cur_date))
        if existing_row is None:
            existing_row = DraftShiftAssignment.query.filter_by(
                user_id=doc.id, date=cur_date
            ).first()
            if existing_row is not None:
                row_obj_by_user_date[(doc.id, cur_date)] = existing_row

        if existing_row is not None:
            old_code = existing_row.shift_code
            old_extra = existing_row.extra_shift_code
            if was_tracked:
                old_h = effective_shift_hours(
                    old_code, cur_date, holidays_set, extra_shift_code=old_extra, is_part_time=is_pt
                )
                hours_by_user[doc.id] -= old_h
                shift_counts[doc.id][old_code] -= 1
                if old_extra:
                    shift_counts[doc.id][old_extra] -= 1
                if old_code in SINGLE_SLOT_GUARD_SHIFTS:
                    taken_guards_by_date[cur_date].discard(old_code)
                if old_extra in SINGLE_SLOT_GUARD_SHIFTS:
                    taken_guards_by_date[cur_date].discard(old_extra)
                if old_code not in CREDIT_SHIFTS:
                    working_count_by_date[cur_date] -= 1
                    if cur_date.weekday() == 6:
                        sundays_worked[doc.id].discard(cur_date)
                    if cur_date in holidays_set:
                        holidays_worked[doc.id].discard(cur_date)
            extra_by_user[doc.id].pop(cur_date, None)
            existing_row.shift_code = code
            existing_row.extra_shift_code = extra_code
            if old_code != "F" and was_tracked:
                codes_here = set()
                for uid, dmap in assignments_by_user.items():
                    if uid == doc.id:
                        continue
                    if cur_date in dmap:
                        codes_here.add(dmap[cur_date])
                        if cur_date in extra_by_user[uid] and extra_by_user[uid][cur_date]:
                            codes_here.add(extra_by_user[uid][cur_date])
                assigned_codes_by_date[cur_date] = codes_here
        else:
            row = DraftShiftAssignment(
                user_id=doc.id,
                date=cur_date,
                shift_code=code,
                extra_shift_code=extra_code,
            )
            db.session.add(row)
            row_obj_by_user_date[(doc.id, cur_date)] = row

        assignments_by_user[doc.id][cur_date] = code
        if extra_code:
            extra_by_user[doc.id][cur_date] = extra_code
        hours_by_user[doc.id] += effective_shift_hours(
            code, cur_date, holidays_set, extra_shift_code=extra_code, is_part_time=is_pt
        )
        shift_counts[doc.id][code] += 1
        assigned_codes_by_date[cur_date].add(code)
        if extra_code:
            shift_counts[doc.id][extra_code] += 1
            assigned_codes_by_date[cur_date].add(extra_code)
        if code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[cur_date].add(code)
        if extra_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[cur_date].add(extra_code)
        if code not in CREDIT_SHIFTS:
            working_count_by_date[cur_date] += 1
            if cur_date.weekday() == 6:
                sundays_worked[doc.id].add(cur_date)
            if cur_date in holidays_set:
                holidays_worked[doc.id].add(cur_date)
        assigned_count += 1

    def remove_assignment(doc: User, cur_date: date, restore_holiday_f: bool = True) -> str | None:
        """Remove an in-month assignment from DB and tracking maps (used by swap repair)."""
        nonlocal assigned_count
        row = row_obj_by_user_date.pop((doc.id, cur_date), None)
        if row is None:
            return None
        old_code = row.shift_code
        old_extra = row.extra_shift_code
        is_pt = doc.id in part_time_doc_ids
        hours_by_user[doc.id] -= effective_shift_hours(
            old_code, cur_date, holidays_set, extra_shift_code=old_extra, is_part_time=is_pt
        )
        shift_counts[doc.id][old_code] -= 1
        if old_extra:
            shift_counts[doc.id][old_extra] -= 1
        assignments_by_user[doc.id].pop(cur_date, None)
        extra_by_user[doc.id].pop(cur_date, None)
        if old_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[cur_date].discard(old_code)
        if old_extra in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[cur_date].discard(old_extra)
        if old_code not in CREDIT_SHIFTS:
            working_count_by_date[cur_date] -= 1
            if cur_date.weekday() == 6:
                sundays_worked[doc.id].discard(cur_date)
            if cur_date in holidays_set:
                holidays_worked[doc.id].discard(cur_date)
        # Recompute assigned_codes_by_date[cur_date] for accuracy
        codes_here = set()
        for uid, dmap in assignments_by_user.items():
            if cur_date in dmap:
                codes_here.add(dmap[cur_date])
                if cur_date in extra_by_user[uid] and extra_by_user[uid][cur_date]:
                    codes_here.add(extra_by_user[uid][cur_date])
        assigned_codes_by_date[cur_date] = codes_here
        if row in db.session.new:
            db.session.expunge(row)
        else:
            db.session.delete(row)
            db.session.flush()
        assigned_count -= 1
        if restore_holiday_f and old_code != "F" and _is_eligible_for_holiday_f(doc, cur_date):
            record_assignment(doc, cur_date, "F")
        return old_code

    def upgrade_day_with_combo(
        doc: User, cur_date: date, new_main_code: str, new_extra_code: str
    ) -> None:
        """Upgrade an existing working shift on cur_date to Morning + Night combo."""
        is_pt = doc.id in part_time_doc_ids
        row = row_obj_by_user_date[(doc.id, cur_date)]
        old_main = row.shift_code
        old_h = effective_shift_hours(old_main, cur_date, holidays_set, is_part_time=is_pt)
        new_h = effective_shift_hours(
            new_main_code,
            cur_date,
            holidays_set,
            extra_shift_code=new_extra_code,
            is_part_time=is_pt,
        )

        row.shift_code = new_main_code
        row.extra_shift_code = new_extra_code
        assignments_by_user[doc.id][cur_date] = new_main_code
        extra_by_user[doc.id][cur_date] = new_extra_code
        hours_by_user[doc.id] += new_h - old_h

        added_code = new_extra_code if new_main_code == old_main else new_main_code
        shift_counts[doc.id][added_code] += 1
        assigned_codes_by_date[cur_date].add(added_code)
        if added_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[cur_date].add(added_code)

    enforce_weekly_now = False

    def can_assign(
        doc: User,
        cur_date: date,
        code: str,
        max_hours: int | None = None,
        enforce_weekly_guard_limit: bool | None = None,
    ) -> bool:
        if not is_slot_available(doc.id, cur_date):
            return False
        if code in SINGLE_SLOT_GUARD_SHIFTS and code in taken_guards_by_date[cur_date]:
            return False
        if code in WORK_NIGHT_SHIFTS and (
            (cur_date + timedelta(days=1)) in vacation_boundary_dates_by_user[doc.id]
            or (
                doc.id not in single_day_rest_doc_ids
                and (cur_date + timedelta(days=2)) in vacation_boundary_dates_by_user[doc.id]
            )
        ):
            return False
        if (
            code in WORK_DAY_SHIFTS
            and doc.id in can_work_gn_ids
            and cur_date in vacation_before_dates_by_user[doc.id]
        ):
            return False
        cap_h = target_hours[doc.id] if max_hours is None else max_hours
        if hours_by_user[doc.id] + net_hour_delta(doc.id, cur_date, code) > cap_h:
            return False
        res = validate_assignment(
            user=doc,
            target_date=cur_date,
            shift_code=code,
            existing_assignments_by_date=assignments_by_user[doc.id],
            holidays_set=holidays_set,
            unavailabilities=unavail_by_user[doc.id],
            other_assigned_codes_on_date=taken_guards_by_date[cur_date],
            existing_extra_by_date=extra_by_user[doc.id],
            enforce_weekly_guard_limit=(
                enforce_weekly_now
                if enforce_weekly_guard_limit is None
                else enforce_weekly_guard_limit
            ),
        )
        return len(res["errors"]) == 0

    def quota_priority(doc: User, code: str) -> int:
        q = quota_maps[doc.id].get(code)
        if q is not None and q.target_days and q.target_days > 0:
            if shift_counts[doc.id][code] < q.target_days:
                return -1 if q.allowed_weekdays_set is not None else 0
            return 2
        if code in SINGLE_SLOT_GUARD_SHIFTS and guard_pool_target(doc.id) > 0:
            if total_guard_count(doc.id) < guard_pool_target(doc.id):
                return 0
            return 2
        if q is not None and q.allowed_weekdays_set is not None:
            return 0
        return 1

    def remainder_penalty(doc: User, cur_date: date, code: str) -> int:
        delta = net_hour_delta(doc.id, cur_date, code)
        rem_after = target_hours[doc.id] - (hours_by_user[doc.id] + delta)
        if rem_after == 0:
            return 0
        if not has_6h_map[doc.id] and rem_after % 12 == 6:
            return 1
        return 0

    def reserved_weekday_conflict_penalty(doc: User, cur_date: date, code: str) -> int:
        blocked_wd = cur_date.weekday()
        next_wd = (cur_date + timedelta(days=1)).weekday()
        is_night = code in WORK_NIGHT_SHIFTS
        penalty = 0
        for q_code, q in quota_maps[doc.id].items():
            if not q.can_work or not q.target_days or q.target_days <= 0:
                continue
            if shift_counts[doc.id][q_code] >= q.target_days:
                continue
            q_days = q.allowed_weekdays_set
            if q_days is None:
                continue
            if q_code != code and blocked_wd in q_days:
                penalty += 1
            if is_night and next_wd in q_days:
                penalty += 1
        return penalty

    def guard_gd_count(doc_id: int) -> int:
        return sum(shift_counts[doc_id][c] for c in WORK_DAY_SHIFTS)

    def guard_gn_count(doc_id: int) -> int:
        return sum(shift_counts[doc_id][c] for c in WORK_NIGHT_SHIFTS)

    def guard_pool_target(doc_id: int) -> int:
        rule = doc_by_id[doc_id].profile_rule
        return rule.guard_target_days if (rule and rule.guard_target_days and rule.guard_target_days > 0) else 0

    def total_guard_count(doc_id: int) -> int:
        return guard_gd_count(doc_id) + guard_gn_count(doc_id)

    def guard_pool_reached(doc_id: int) -> bool:
        cap_g = guard_pool_target(doc_id)
        return cap_g > 0 and total_guard_count(doc_id) >= cap_g

    def week_gd_count(doc_id: int, cur_date: date) -> int:
        target_wk = cur_date.isocalendar()[:2]
        return sum(
            1
            for d, c in assignments_by_user[doc_id].items()
            if first_day <= d <= last_day
            and d.isocalendar()[:2] == target_wk
            and c in WORK_DAY_SHIFTS
        )

    def week_gn_count(doc_id: int, cur_date: date) -> int:
        target_wk = cur_date.isocalendar()[:2]
        return sum(
            1
            for d, c in assignments_by_user[doc_id].items()
            if first_day <= d <= last_day
            and d.isocalendar()[:2] == target_wk
            and (c in WORK_NIGHT_SHIFTS or extra_by_user[doc_id].get(d) in WORK_NIGHT_SHIFTS)
        )

    def weekly_guard_overflow_penalty(doc_id: int, cur_date: date, code: str) -> int:
        if code in WORK_DAY_SHIFTS:
            return week_gd_count(doc_id, cur_date)
        if code in WORK_NIGHT_SHIFTS:
            return week_gn_count(doc_id, cur_date)
        return 0

    def weekly_pair_overflow_penalty(
        doc_id: int, gd_date: date, gn_date: date
    ) -> tuple[int, int]:
        gd_ov = week_gd_count(doc_id, gd_date)
        gn_ov = week_gn_count(doc_id, gn_date)
        return (max(gd_ov, gn_ov), gd_ov + gn_ov)

    def is_post_night_second_rest_day(doc_id: int, cur_date: date) -> bool:
        if doc_id in single_day_rest_doc_ids:
            return False
        prev3_d = cur_date - timedelta(days=3)
        prev3_main = assignments_by_user[doc_id].get(prev3_d)
        prev3_ext = extra_by_user[doc_id].get(prev3_d)
        return prev3_main in WORK_NIGHT_SHIFTS or prev3_ext in WORK_NIGHT_SHIFTS

    def post_night_second_rest_penalty(doc_id: int, cur_date: date, code: str) -> int:
        if code in CREDIT_SHIFTS or doc_id in single_day_rest_doc_ids:
            return 0
        pen = 1 if is_post_night_second_rest_day(doc_id, cur_date) else 0
        if code in WORK_NIGHT_SHIFTS:
            nxt3_c = assignments_by_user[doc_id].get(cur_date + timedelta(days=3))
            if nxt3_c is not None and nxt3_c not in CREDIT_SHIFTS:
                pen += 1
        return pen

    def post_night_pair_rest_penalty(doc_id: int, gd_date: date, gn_date: date) -> int:
        return post_night_second_rest_penalty(doc_id, gd_date, "GD") + post_night_second_rest_penalty(
            doc_id, gn_date, "GN"
        )

    def doc_weekly_guard_excess(doc_id: int) -> int:
        wk_gd: dict[tuple[int, int], int] = defaultdict(int)
        wk_gn: dict[tuple[int, int], int] = defaultdict(int)
        for d in all_dates:
            wk = d.isocalendar()[:2]
            c = assignments_by_user[doc_id].get(d)
            ec = extra_by_user[doc_id].get(d)
            if c in WORK_DAY_SHIFTS:
                wk_gd[wk] += 1
            if c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS:
                wk_gn[wk] += 1
        return sum(max(0, n - 1) for n in wk_gd.values()) + sum(
            max(0, n - 1) for n in wk_gn.values()
        )

    def blank_streak_bounds(doc_id: int, cur_date: date) -> tuple[int, int]:
        dmap = assignments_by_user[doc_id]
        left_gap = 0
        probe = cur_date - timedelta(days=1)
        while probe >= first_day and dmap.get(probe) is None:
            left_gap += 1
            probe -= timedelta(days=1)
        right_gap = 0
        probe = cur_date + timedelta(days=1)
        while probe <= last_day and dmap.get(probe) is None:
            right_gap += 1
            probe += timedelta(days=1)
        return left_gap, right_gap

    def free_gap_break_score(doc_id: int, cur_date: date) -> tuple[int, int, int]:
        left_gap, right_gap = blank_streak_bounds(doc_id, cur_date)
        span = left_gap + 1 + right_gap
        return (0 if span >= 4 else 1, -span, max(left_gap, right_gap))

    def max_blank_streak(doc_id: int) -> tuple[int, date | None, date | None]:
        dmap = assignments_by_user[doc_id]
        best_len = 0
        best_start: date | None = None
        best_end: date | None = None
        cur_len = 0
        cur_start: date | None = None
        for d in all_dates:
            if dmap.get(d) is None:
                if cur_len == 0:
                    cur_start = d
                cur_len += 1
                if cur_len > best_len:
                    best_len = cur_len
                    best_start = cur_start
                    best_end = d
            else:
                cur_len = 0
                cur_start = None
        return best_len, best_start, best_end

    def max_blank_streak_sim(
        doc_id: int,
        remove_d: date | None = None,
        add_d: date | None = None,
        remove_dates: set[date] | None = None,
        add_dates: set[date] | None = None,
    ) -> int:
        rem = remove_dates if remove_dates is not None else ({remove_d} if remove_d is not None else set())
        add = add_dates if add_dates is not None else ({add_d} if add_d is not None else set())
        dmap = assignments_by_user[doc_id]
        best_len = 0
        cur_len = 0
        for d in all_dates:
            if d in add:
                cur_len = 0
            elif d in rem or dmap.get(d) is None:
                cur_len += 1
                if cur_len > best_len:
                    best_len = cur_len
            else:
                cur_len = 0
        return best_len

    def _is_basic_morning_day(doc: User, cur_d: date, allowed_wd_override: set[int] | None = None) -> bool:
        if cur_d.weekday() == 6 or cur_d in holidays_set or not is_slot_available(doc.id, cur_d):
            return False
        if is_blocked_outside_part_time(cur_d, unavail_by_user[doc.id]):
            return False
        rule = doc.profile_rule
        allowed_wd = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
        if cur_d.weekday() not in allowed_wd:
            return False
        if allowed_wd_override is not None and cur_d.weekday() not in allowed_wd_override:
            return False
        works_hol = rule.works_holidays if rule else (not doc.no_holidays)
        if not works_hol and cur_d in holidays_set:
            return False
        if doc.birth_date and doc.no_birthday and (cur_d.month, cur_d.day) == (
            doc.birth_date.month,
            doc.birth_date.day,
        ):
            return False
        if any(
            u.start_date <= cur_d <= u.end_date and u.reason != "Tiempo parcial"
            for u in unavail_by_user[doc.id]
        ):
            return False
        if _has_mandatory_post_night_rest(doc.id, cur_d):
            return False
        return True

    def max_remaining_ad_weeks(doc: User, blocked_dates: set[date] | None = None) -> int:
        q_ad = quota_maps[doc.id].get("AD")
        if not q_ad or not q_ad.can_work:
            return 0
        used_weeks = {
            d.isocalendar()[:2]
            for d, c in assignments_by_user[doc.id].items()
            if d.year == year
            and d.month == month
            and (c == "AD" or extra_by_user[doc.id].get(d) == "AD")
        }
        open_weeks: set[tuple[int, int]] = set()
        for d in mon_sat_dates:
            if blocked_dates and d in blocked_dates:
                continue
            wk = d.isocalendar()[:2]
            if wk in used_weeks or wk in open_weeks:
                continue
            if _is_basic_morning_day(doc, d, q_ad.allowed_weekdays_set):
                open_weeks.add(wk)
        return len(open_weeks)

    doc_by_id = {doc.id: doc for doc in doctors}

    def remaining_morning_quota_days(doc_id: int) -> int:
        total = 0
        doc = doc_by_id[doc_id]
        for code in WORK_MORNING_SHIFTS:
            q = quota_maps[doc_id].get(code)
            if q is not None and q.can_work and q.target_days and q.target_days > 0:
                rem_d = max(0, q.target_days - shift_counts[doc_id][code])
                if code == "AD" and rem_d > 0:
                    rem_d = min(rem_d, max_remaining_ad_weeks(doc))
                total += rem_d
        return total

    def doc_guard_free_hours(doc_id: int) -> int:
        return max(
            0,
            target_hours[doc_id] - hours_by_user[doc_id] - 6 * remaining_morning_quota_days(doc_id),
        )

    def unmet_quota_hours(doc_id: int, placing_code: str | tuple[str, ...] | None = None) -> int:
        req_h = 0
        is_pt = doc_id in part_time_doc_ids
        doc = doc_by_id[doc_id]
        if isinstance(placing_code, tuple):
            placing_list = list(placing_code)
        elif placing_code:
            placing_list = [placing_code]
        else:
            placing_list = []

        ind_guard_rem = 0
        for q_code, q in quota_maps[doc_id].items():
            if not q.can_work or not q.target_days or q.target_days <= 0:
                continue
            rem_days = max(0, q.target_days - shift_counts[doc_id][q_code])
            if q_code == "AD" and rem_days > 0:
                rem_days = min(rem_days, max_remaining_ad_weeks(doc))
            rem_days = max(0, rem_days - sum(1 for pc in placing_list if pc == q_code))
            if rem_days > 0:
                if q_code in SINGLE_SLOT_GUARD_SHIFTS:
                    ind_guard_rem += rem_days
                else:
                    req_h += rem_days * effective_shift_hours(q_code, is_part_time=is_pt)

        placing_guards = sum(1 for pc in placing_list if pc in SINGLE_SLOT_GUARD_SHIFTS)
        pool_rem = max(0, guard_pool_target(doc_id) - total_guard_count(doc_id) - placing_guards)
        req_h += 12 * max(ind_guard_rem, pool_rem)
        return req_h

    def quota_weekday_capacity_ok(
        doc: User,
        blocked_date: date,
        code: str,
        extra_blocked: set[date] | None = None,
    ) -> bool:
        """Ensure assigning code on blocked_date leaves enough eligible dates for weekday quotas."""
        blocked_set = {blocked_date}
        if extra_blocked:
            blocked_set.update(extra_blocked)
        if code in WORK_NIGHT_SHIFTS:
            blocked_set.add(blocked_date + timedelta(days=1))
            if doc.id not in single_day_rest_doc_ids:
                blocked_set.add(blocked_date + timedelta(days=2))
        rule = doc.profile_rule
        doc_weekdays = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
        doc_works_hol = rule.works_holidays if rule else (not doc.no_holidays)
        for q_code, q in quota_maps[doc.id].items():
            if not q.can_work or not q.target_days or q.target_days <= 0:
                continue
            if q_code == "AD" and code != "AD":
                cur_ad_weeks = max_remaining_ad_weeks(doc)
                after_ad_weeks = max_remaining_ad_weeks(doc, blocked_dates=blocked_set)
                rem_ad = min(max(0, q.target_days - shift_counts[doc.id]["AD"]), cur_ad_weeks)
                if after_ad_weeks < rem_ad:
                    return False
            if q.allowed_weekdays_set is None:
                continue
            rem_needed = q.target_days - shift_counts[doc.id][q_code]
            if q_code == code:
                rem_needed -= 1
            if rem_needed <= 0:
                continue
            avail_cnt = 0
            for d in all_dates:
                if d in blocked_set:
                    continue
                if d.weekday() not in q.allowed_weekdays_set or d.weekday() not in doc_weekdays:
                    continue
                if q_code in WORK_MORNING_SHIFTS and (d.weekday() == 6 or d in holidays_set):
                    continue
                if q_code == "CN" and d.weekday() >= 5:
                    continue
                if not doc_works_hol and d in holidays_set:
                    continue
                if not is_slot_available(doc.id, d):
                    continue
                if _has_mandatory_post_night_rest(doc.id, d):
                    continue
                avail_cnt += 1
                if avail_cnt >= rem_needed:
                    break
            if avail_cnt < rem_needed:
                return False
        return True

    def _open_work_days_count(doc: User, extra_blocked: set[date] | None = None) -> int:
        rule = doc.profile_rule
        allowed_wd = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
        works_hol = rule.works_holidays if rule else (not doc.no_holidays)
        cnt = 0
        for d in all_dates:
            if extra_blocked and d in extra_blocked:
                continue
            if not is_slot_available(doc.id, d) or d.weekday() not in allowed_wd:
                continue
            if not works_hol and d in holidays_set:
                continue
            if is_blocked_outside_part_time(d, unavail_by_user[doc.id]):
                continue
            if doc.birth_date and doc.no_birthday and (d.month, d.day) == (
                doc.birth_date.month,
                doc.birth_date.day,
            ):
                continue
            if any(
                ua.start_date <= d <= ua.end_date and ua.reason != "Tiempo parcial"
                for ua in unavail_by_user[doc.id]
            ):
                continue
            if _has_mandatory_post_night_rest(doc.id, d):
                continue
            cnt += 1
        return cnt

    def morning_headcount_ok_after_guard(
        guard_doc_id: int, guard_date: date, guard_code: str
    ) -> bool:
        """Keep enough eligible morning-capable doctors on affected Mon-Sat non-holiday dates for CI/AC/UCI."""
        affected: list[date] = []
        if guard_date.weekday() != 6 and guard_date not in holidays_set:
            affected.append(guard_date)
        if guard_code in WORK_NIGHT_SHIFTS:
            offsets = (1,) if guard_doc_id in single_day_rest_doc_ids else (1, 2)
            for off in offsets:
                nxt = guard_date + timedelta(days=off)
                if first_day <= nxt <= last_day and nxt.weekday() != 6 and nxt not in holidays_set:
                    affected.append(nxt)
        if not affected:
            return True

        for ms_d in affected:
            req_codes = (
                mandatory_morning_codes_for_date(ms_d)
                if len(doctors) >= 12
                else MANDATORY_MORNING_MON_SAT
            )
            needed_m = sum(
                1 for c in req_codes if c not in assigned_codes_by_date[ms_d]
            )
            if needed_m <= 0:
                continue
            avail_m_docs = 0
            prev_d = ms_d - timedelta(days=1)
            for d in doctors:
                if d.id == guard_doc_id or not has_6h_map[d.id]:
                    continue
                if not any(
                    (quota_maps[d.id].get(mc) is None or quota_maps[d.id][mc].can_work)
                    for mc in req_codes
                ):
                    continue
                if not is_slot_available(d.id, ms_d):
                    continue
                if hours_by_user[d.id] + net_hour_delta(d.id, ms_d, "CI") > target_hours[d.id]:
                    continue
                rule = d.profile_rule
                allowed_wd = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
                if ms_d.weekday() not in allowed_wd:
                    continue
                works_hol = rule.works_holidays if rule else (not d.no_holidays)
                if not works_hol and ms_d in holidays_set:
                    continue
                if d.birth_date and d.no_birthday and (ms_d.month, ms_d.day) == (
                    d.birth_date.month,
                    d.birth_date.day,
                ):
                    continue
                if any(
                    u.start_date <= ms_d <= u.end_date and u.reason != "Tiempo parcial"
                    for u in unavail_by_user[d.id]
                ):
                    continue
                if _has_mandatory_post_night_rest(d.id, ms_d):
                    continue
                avail_m_docs += 1
                if avail_m_docs >= needed_m:
                    break
            if avail_m_docs < needed_m:
                return False
        return True

    def uncovered_mandatory_morning_hours() -> int:
        missing = 0
        for ms_date in mon_sat_dates:
            req_codes = (
                mandatory_morning_codes_for_date(ms_date)
                if len(doctors) >= 12
                else MANDATORY_MORNING_MON_SAT
            )
            for code in req_codes:
                if code not in assigned_codes_by_date[ms_date]:
                    missing += 1
        return 6 * missing

    def remaining_optional_morning_quota_hours() -> int:
        total = 0
        for doc in doctors:
            for code in ("AD",):
                q = quota_maps[doc.id].get(code)
                if q is not None and q.can_work and q.target_days and q.target_days > 0:
                    rem_d = max(0, q.target_days - shift_counts[doc.id][code])
                    if code == "AD" and rem_d > 0:
                        rem_d = min(rem_d, max_remaining_ad_weeks(doc))
                    total += rem_d
        return 6 * total

    def reserved_morning_hours() -> int:
        return uncovered_mandatory_morning_hours() + remaining_optional_morning_quota_hours()

    def morning_capable_free_hours() -> int:
        total = 0
        for doc in doctors:
            if doc.id in part_time_doc_ids or not has_6h_map[doc.id]:
                continue
            rem_h = max(0, target_hours[doc.id] - hours_by_user[doc.id])
            usable_h = (
                ((rem_h + 5) // 6) * 6
                if doc.id in shortfall_eligible_ids
                else (rem_h // 6) * 6
            )
            if usable_h <= 0:
                continue
            open_ms = sum(1 for d in mon_sat_dates if _is_basic_morning_day(doc, d))
            total += min(usable_h, open_ms * 6)
        return total

    def available_guard_budget() -> int:
        return morning_capable_free_hours() - reserved_morning_hours()

    def budget_allows_delta(doc_id: int, delta: int) -> bool:
        m_cost = delta if has_6h_map[doc_id] else 0
        return (morning_capable_free_hours() - m_cost) >= reserved_morning_hours()

    def can_assign_guard_pair(
        doc: User,
        gd_date: date,
        gd_code: str,
        gn_date: date,
        gn_code: str,
        enforce_budget: bool = True,
    ) -> bool:
        if gd_date == gn_date:
            return False
        if not can_assign(doc, gd_date, gd_code):
            return False
        if not is_slot_available(doc.id, gn_date):
            return False
        if (
            (gn_date + timedelta(days=1)) in vacation_boundary_dates_by_user[doc.id]
            or (
                doc.id not in single_day_rest_doc_ids
                and (gn_date + timedelta(days=2)) in vacation_boundary_dates_by_user[doc.id]
            )
        ):
            return False
        if gn_code in taken_guards_by_date[gn_date]:
            return False

        d1 = net_hour_delta(doc.id, gd_date, gd_code)
        d2 = net_hour_delta(doc.id, gn_date, gn_code)
        if hours_by_user[doc.id] + d1 + d2 + unmet_quota_hours(doc.id, (gd_code, gn_code)) > target_hours[doc.id]:
            return False
        if enforce_budget and not budget_allows_delta(doc.id, d1 + d2):
            return False
        gn_blocked = {
            gn_date,
            gn_date + timedelta(days=1),
        }
        if doc.id not in single_day_rest_doc_ids:
            gn_blocked.add(gn_date + timedelta(days=2))
        if not quota_weekday_capacity_ok(
            doc, gd_date, gd_code, extra_blocked=gn_blocked
        ) or not quota_weekday_capacity_ok(doc, gn_date, gn_code, extra_blocked={gd_date}):
            return False
        if doc.id not in part_time_doc_ids and doc.profile_rule and not doc.profile_rule.whole_week:
            rem_h_after = target_hours[doc.id] - (hours_by_user[doc.id] + d1 + d2)
            open_after = _open_work_days_count(
                doc,
                extra_blocked={gd_date} | gn_blocked,
            )
            max_per_day = (
                6
                if (guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 >= guard_pool_target(doc.id))
                else 12
            )
            if rem_h_after > open_after * max_per_day:
                return False
        if enforce_budget and (
            not morning_headcount_ok_after_guard(doc.id, gd_date, gd_code)
            or not morning_headcount_ok_after_guard(doc.id, gn_date, gn_code)
        ):
            return False

        prev_gd = assignments_by_user[doc.id].get(gd_date)
        assignments_by_user[doc.id][gd_date] = gd_code
        taken_guards_by_date[gd_date].add(gd_code)
        res = validate_assignment(
            user=doc,
            target_date=gn_date,
            shift_code=gn_code,
            existing_assignments_by_date=assignments_by_user[doc.id],
            holidays_set=holidays_set,
            unavailabilities=unavail_by_user[doc.id],
            other_assigned_codes_on_date=taken_guards_by_date[gn_date],
            existing_extra_by_date=extra_by_user[doc.id],
            enforce_weekly_guard_limit=enforce_weekly_now,
        )
        taken_guards_by_date[gd_date].discard(gd_code)
        if prev_gd is None:
            assignments_by_user[doc.id].pop(gd_date, None)
        else:
            assignments_by_user[doc.id][gd_date] = prev_gd
        return len(res["errors"]) == 0

    # ------------------------------------------------------------------
    # Phase 1: Non-working Credits (V, DL for Otro/outside Tiempo parcial, L, O) & Holiday F
    # Note: Part-time doctors ("Tiempo parcial" in this month) get NO F credit and are
    #       blocked (DL = 0h) outside their Tiempo parcial range(s).
    # ------------------------------------------------------------------
    for doc in doctors:
        is_pt = doc.id in part_time_doc_ids
        for cur_date in all_dates:
            if cur_date in assignments_by_user[doc.id]:
                continue
            matched_full = None
            for u in unavail_by_user[doc.id]:
                if u.start_date <= cur_date <= u.end_date and u.reason != "Tiempo parcial":
                    matched_full = u
                    break
            if matched_full is not None:
                if matched_full.reason == "Vacaciones":
                    credit_code = "V"
                elif matched_full.reason == "Otro":
                    credit_code = "DL"
                else:
                    credit_code = "L"
                record_assignment(doc, cur_date, credit_code)
            elif (
                doc.birth_date is not None
                and doc.no_birthday
                and (cur_date.month, cur_date.day) == (doc.birth_date.month, doc.birth_date.day)
            ):
                record_assignment(doc, cur_date, "O")
            elif is_pt and is_blocked_outside_part_time(cur_date, unavail_by_user[doc.id]):
                record_assignment(doc, cur_date, "DL")
            elif cur_date in holidays_set and not is_pt:
                record_assignment(doc, cur_date, "F")

    # ------------------------------------------------------------------
    # Phase 1.5: Tiempo parcial ranges (prioritize GD*/GN*, complete with mornings & M+N combos)
    # ------------------------------------------------------------------
    for doc in doctors:
        for u in unavail_by_user[doc.id]:
            if u.reason != "Tiempo parcial" or not u.part_time_hours or u.part_time_hours <= 0:
                continue
            range_dates = [d for d in all_dates if u.start_date <= d <= u.end_date]
            if not range_dates:
                continue
            cap = min(u.part_time_hours, target_hours[doc.id])

            def pt_used() -> int:
                return sum(
                    effective_shift_hours(
                        assignments_by_user[doc.id][d],
                        d,
                        holidays_set,
                        extra_shift_code=extra_by_user[doc.id].get(d),
                        is_part_time=True,
                    )
                    for d in range_dates
                    if d in assignments_by_user[doc.id]
                )

            range_dates_set = set(range_dates)
            doc_needs_gn = doc.id in can_work_gn_ids

            def _pt_pack_metrics(placed_dates_codes: list[tuple[date, str]]) -> tuple[int, int]:
                """Return (pack_tier, sun_preserve) after placing placed_dates_codes."""
                blocked: set[date] = set()
                placed_map: dict[date, str] = {}
                placed_delta = 0
                for pd, pc in placed_dates_codes:
                    blocked.add(pd)
                    placed_map[pd] = pc
                    placed_delta += net_hour_delta(doc.id, pd, pc)
                    if pc in WORK_NIGHT_SHIFTS:
                        blocked.add(pd + timedelta(days=1))
                open_after: list[date] = []
                rule = doc.profile_rule
                allowed_wd = rule.allowed_weekdays_set if rule else {0, 1, 2, 3, 4, 5, 6}
                works_hol = rule.works_holidays if rule else (not doc.no_holidays)
                for rd in range_dates:
                    if rd in blocked or not is_slot_available(doc.id, rd):
                        continue
                    if rd.weekday() not in allowed_wd:
                        continue
                    if not works_hol and rd in holidays_set:
                        continue
                    if doc.birth_date and doc.no_birthday and (rd.month, rd.day) == (
                        doc.birth_date.month,
                        doc.birth_date.day,
                    ):
                        continue
                    if any(
                        ua.start_date <= rd <= ua.end_date and ua.reason != "Tiempo parcial"
                        for ua in unavail_by_user[doc.id]
                    ):
                        continue
                    if any(
                        (
                            placed_map.get(rd - timedelta(days=off)) in WORK_NIGHT_SHIFTS
                            or assignments_by_user[doc.id].get(rd - timedelta(days=off))
                            in WORK_NIGHT_SHIFTS
                            or extra_by_user[doc.id].get(rd - timedelta(days=off))
                            in WORK_NIGHT_SHIFTS
                        )
                        for off in (1,)
                    ):
                        continue
                    open_after.append(rd)

                rem_after = max(0, cap - pt_used() - placed_delta)
                upgradable_gn_h = 6 * sum(
                    1
                    for rd in range_dates
                    if rd.weekday() != 6
                    and rd not in holidays_set
                    and (
                        (
                            rd not in placed_map
                            and assignments_by_user[doc.id].get(rd) in WORK_NIGHT_SHIFTS
                            and rd not in extra_by_user[doc.id]
                        )
                        or placed_map.get(rd) in WORK_NIGHT_SHIFTS
                    )
                )
                def _dp_max_hours(allow_combos: bool) -> int:
                    n = len(range_dates)
                    dp = [0] * (n + 4)

                    def _gn_slot_open(dt: date) -> bool:
                        if not doc_needs_gn:
                            return False
                        return not any(
                            (dt + timedelta(days=off)) in placed_map
                            or (
                                assignments_by_user[doc.id].get(dt + timedelta(days=off))
                                not in (None, *CREDIT_SHIFTS)
                            )
                            for off in (1,)
                        )

                    for i in range(n - 1, -1, -1):
                        d = range_dates[i]
                        best = dp[i + 1]
                        if d in open_set:
                            is_ms = d.weekday() != 6 and d not in holidays_set
                            if is_ms:
                                best = max(best, 6 + dp[i + 1])
                            if not doc_needs_gn:
                                best = max(best, 12 + dp[i + 1])
                            elif _gn_slot_open(d):
                                gn_h = 18 if (allow_combos and is_ms) else 12
                                best = max(best, gn_h + dp[i + 2])
                            if (
                                doc_needs_gn
                                and i + 1 < n
                                and range_dates[i + 1] in open_set
                                and _gn_slot_open(range_dates[i + 1])
                            ):
                                nd = range_dates[i + 1]
                                n_ms = nd.weekday() != 6 and nd not in holidays_set
                                pair_h = 12 + (18 if (allow_combos and n_ms) else 12)
                                best = max(best, pair_h + dp[i + 3])
                        dp[i] = best
                    return dp[0]

                open_set = set(open_after)
                max_no_combo = _dp_max_hours(False)
                max_with_combos = upgradable_gn_h + _dp_max_hours(True)
                if max_no_combo >= rem_after:
                    pack_tier = 0
                elif max_with_combos >= rem_after:
                    pack_tier = 1
                else:
                    pack_tier = 2

                sun_preserve = 0
                if (
                    rem_after % 12 == 6
                    and not any(pd.weekday() != 6 and pd not in holidays_set for pd, _ in placed_dates_codes)
                    and upgradable_gn_h == 0
                ):
                    if not any(d.weekday() != 6 and d not in holidays_set for d in open_after):
                        sun_preserve = 1
                return pack_tier, sun_preserve

            # Stage A) Prioritize 12h guards:
            # - If doctor can work GN* and needs an odd standalone GN*, place 1 on first_day if available
            #   (fills first_day's night guard instead of consuming an in-month d->d+1 pair slot).
            # - Pair GD* -> next-day GN* (24h), then fill remaining >=12h with GN* only.
            # - If GN* are all disabled in doctor restrictions, fall back to standalone GD*.
            if doc_needs_gn and first_day in range_dates_set and (cap - pt_used()) % 24 >= 12:
                if not guard_pool_target(doc.id) or total_guard_count(doc.id) < guard_pool_target(doc.id):
                    for gn_code in ("GN", "GN1", "GN2"):
                        if not can_assign(doc, first_day, gn_code):
                            continue
                        delta = net_hour_delta(doc.id, first_day, gn_code)
                        if pt_used() + delta <= cap and budget_allows_delta(doc.id, delta):
                            record_assignment(doc, first_day, gn_code)
                            break

            if doc_needs_gn:
                while cap - pt_used() >= 24:
                    if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 > guard_pool_target(doc.id):
                        break
                    best_pair = None
                    best_score = None
                    for cur_date in range_dates:
                        nxt_date = cur_date + timedelta(days=1)
                        if nxt_date not in range_dates_set:
                            continue
                        for gd_code in ("GD", "GD1", "GD2"):
                            if gd_code in taken_guards_by_date[cur_date]:
                                continue
                            gn_pref = gd_code.replace("D", "N")
                            gn_order = [gn_pref] + [c for c in ("GN", "GN1", "GN2") if c != gn_pref]
                            for gn_code in gn_order:
                                if gn_code in taken_guards_by_date[nxt_date]:
                                    continue
                                if not can_assign_guard_pair(
                                    doc, cur_date, gd_code, nxt_date, gn_code
                                ):
                                    continue
                                d_pair = net_hour_delta(doc.id, cur_date, gd_code) + net_hour_delta(
                                    doc.id, nxt_date, gn_code
                                )
                                if pt_used() + d_pair > cap:
                                    continue
                                pack_tier, sun_preserve = _pt_pack_metrics(
                                    [(cur_date, gd_code), (nxt_date, gn_code)]
                                )
                                prev_adj_c = assignments_by_user[doc.id].get(
                                    cur_date - timedelta(days=1)
                                )
                                adj = (
                                    1
                                    if (prev_adj_c is not None and prev_adj_c not in CREDIT_SHIFTS)
                                    else 0
                                )
                                hol_hits = (
                                    (1 if cur_date in holidays_set else 0)
                                    + (1 if nxt_date in holidays_set else 0)
                                )
                                nxt_no_combo = (
                                    1
                                    if (
                                        pack_tier >= 1
                                        and (nxt_date.weekday() == 6 or nxt_date in holidays_set)
                                    )
                                    else 0
                                )
                                score = (
                                    min(quota_priority(doc, gd_code), quota_priority(doc, gn_code)),
                                    pack_tier,
                                    sun_preserve,
                                    nxt_no_combo,
                                    hol_hits,
                                    reserved_weekday_conflict_penalty(doc, cur_date, gd_code)
                                    + reserved_weekday_conflict_penalty(doc, nxt_date, gn_code),
                                    adj,
                                    working_count_by_date[cur_date] + working_count_by_date[nxt_date],
                                    cur_date.day,
                                )
                                if best_score is None or score < best_score:
                                    best_score = score
                                    best_pair = (cur_date, gd_code, nxt_date, gn_code)
                    if best_pair is None:
                        break
                    record_assignment(doc, best_pair[0], best_pair[1])
                    record_assignment(doc, best_pair[2], best_pair[3])

            while cap - pt_used() >= 12:
                if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) >= guard_pool_target(doc.id):
                    break
                if doc.id in dual_guard_ids:
                    gd_c = guard_gd_count(doc.id)
                    gn_c = guard_gn_count(doc.id)
                    # Dual-capable part-timer: avoid 0 GD / 2+ GN or excess GN without GD
                    candidate_codes: list[str] = []
                    if gn_c <= gd_c:
                        candidate_codes.extend(["GN", "GN1", "GN2"])
                    if gd_c <= gn_c:
                        candidate_codes.extend(["GD", "GD1", "GD2"])
                    if not candidate_codes:
                        break
                else:
                    candidate_codes = (
                        ["GN", "GN1", "GN2"]
                        if doc_needs_gn
                        else ["GD", "GD1", "GD2", "GN", "GN1", "GN2"]
                    )
                best = None
                best_score = None
                for cur_date in range_dates:
                    for code in candidate_codes:
                        if doc.id in dual_guard_ids:
                            gd_c = guard_gd_count(doc.id)
                            gn_c = guard_gn_count(doc.id)
                            if code in WORK_DAY_SHIFTS and not (
                                cur_date == last_day and gd_c <= gn_c
                            ):
                                continue
                            if code in WORK_NIGHT_SHIFTS and (
                                (gd_c == 0 and gn_c >= 1) or gn_c > gd_c
                            ):
                                continue
                        if not can_assign(doc, cur_date, code):
                            continue
                        delta = net_hour_delta(doc.id, cur_date, code)
                        if pt_used() + delta > cap or not budget_allows_delta(doc.id, delta):
                            continue
                        pack_tier, sun_preserve = _pt_pack_metrics([(cur_date, code)])
                        mid_night_cost = (
                            1
                            if (
                                code in WORK_NIGHT_SHIFTS
                                and (cur_date + timedelta(days=1)) in range_dates
                                and is_slot_available(doc.id, cur_date + timedelta(days=1))
                            )
                            else 0
                        )
                        boundary_prio = (
                            0
                            if (cur_date == first_day and code in WORK_NIGHT_SHIFTS)
                            or (cur_date == last_day and code in WORK_DAY_SHIFTS)
                            else 1
                        )
                        adj = 1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0
                        score = (
                            quota_priority(doc, code),
                            boundary_prio,
                            pack_tier,
                            sun_preserve,
                            reserved_weekday_conflict_penalty(doc, cur_date, code),
                            mid_night_cost,
                            adj,
                            working_count_by_date[cur_date],
                            cur_date.day,
                        )
                        if best_score is None or score < best_score:
                            best_score = score
                            best = (cur_date, code)
                if best is None:
                    break
                record_assignment(doc, best[0], best[1])

            # Stage B) Place 6h morning shifts inside the range (uncovered CI/AC/UCI first; non-Sun/non-Hol only)
            while cap - pt_used() >= 6:
                best = None
                best_score = None
                for cur_date in range_dates:
                    for code in WORK_MORNING_SHIFTS:
                        if not can_assign(doc, cur_date, code):
                            continue
                        need_mandatory = (
                            0
                            if (
                                cur_date.weekday() != 6
                                and cur_date not in holidays_set
                                and code in MANDATORY_MORNING_MON_SAT
                                and code not in assigned_codes_by_date[cur_date]
                            )
                            else 1
                        )
                        score = (
                            quota_priority(doc, code),
                            need_mandatory,
                            working_count_by_date[cur_date],
                            cur_date.day,
                        )
                        if best_score is None or score < best_score:
                            best_score = score
                            best = (cur_date, code)
                if best is None:
                    break
                record_assignment(doc, best[0], best[1])

            # Stage C1) Complete remaining >=12h by upgrading Morning (6h) -> Morning + GN* (18h)
            while cap - pt_used() >= 12:
                upgraded = False
                for cur_date in range_dates:
                    cur_code = assignments_by_user[doc.id].get(cur_date)
                    if (
                        cur_code in WORK_MORNING_SHIFTS
                        and cur_date not in extra_by_user[doc.id]
                        and cur_date.weekday() != 6
                        and cur_date not in holidays_set
                        and hours_by_user[doc.id] + 12 <= target_hours[doc.id]
                        and budget_allows_delta(doc.id, 12)
                    ):
                        for n_code in WORK_NIGHT_SHIFTS:
                            if n_code in taken_guards_by_date[cur_date]:
                                continue
                            res = validate_assignment(
                                doc,
                                cur_date,
                                cur_code,
                                assignments_by_user[doc.id],
                                holidays_set,
                                unavail_by_user[doc.id],
                                other_assigned_codes_on_date=taken_guards_by_date[cur_date],
                                extra_shift_code=n_code,
                                existing_extra_by_date=extra_by_user[doc.id],
                            )
                            if not res["errors"]:
                                upgrade_day_with_combo(doc, cur_date, cur_code, n_code)
                                upgraded = True
                                break
                    if upgraded:
                        break
                if not upgraded:
                    break

            # Stage C2) Complete remaining >=6h by adding Morning to existing Mon-Sat non-holiday GN* (18h)
            while cap - pt_used() >= 6:
                upgraded = False
                for cur_date in range_dates:
                    cur_code = assignments_by_user[doc.id].get(cur_date)
                    if (
                        cur_code in WORK_NIGHT_SHIFTS
                        and cur_date not in extra_by_user[doc.id]
                        and cur_date.weekday() != 6
                        and cur_date not in holidays_set
                        and hours_by_user[doc.id] + 6 <= target_hours[doc.id]
                    ):
                        for m_code in WORK_MORNING_SHIFTS:
                            res = validate_assignment(
                                doc,
                                cur_date,
                                m_code,
                                assignments_by_user[doc.id],
                                holidays_set,
                                unavail_by_user[doc.id],
                                other_assigned_codes_on_date=(
                                    taken_guards_by_date[cur_date] - {cur_code}
                                ),
                                extra_shift_code=cur_code,
                                existing_extra_by_date=extra_by_user[doc.id],
                            )
                            if not res["errors"]:
                                upgrade_day_with_combo(doc, cur_date, m_code, cur_code)
                                upgraded = True
                                break
                    if upgraded:
                        break
                if not upgraded:
                    break

            # Stage C3) Only when GN* is disabled: convert standalone Mon-Sat non-holiday GD* -> Morning + GN*
            if not doc_needs_gn:
                while cap - pt_used() >= 6:
                    converted = False
                    for cur_date in reversed(range_dates):
                        cur_code = assignments_by_user[doc.id].get(cur_date)
                        if (
                            cur_code in WORK_DAY_SHIFTS
                            and cur_date not in extra_by_user[doc.id]
                            and cur_date.weekday() != 6
                            and cur_date not in holidays_set
                            and hours_by_user[doc.id] + 6 <= target_hours[doc.id]
                        ):
                            q_gd = quota_maps[doc.id].get(cur_code)
                            if (
                                q_gd is not None
                                and q_gd.target_days
                                and shift_counts[doc.id][cur_code] <= q_gd.target_days
                            ):
                                continue
                            old_gd = remove_assignment(doc, cur_date)
                            if old_gd is None:
                                continue
                            placed_combo = None
                            for n_code in WORK_NIGHT_SHIFTS:
                                if n_code in taken_guards_by_date[cur_date]:
                                    continue
                                for m_code in WORK_MORNING_SHIFTS:
                                    res = validate_assignment(
                                        doc,
                                        cur_date,
                                        m_code,
                                        assignments_by_user[doc.id],
                                        holidays_set,
                                        unavail_by_user[doc.id],
                                        other_assigned_codes_on_date=taken_guards_by_date[cur_date],
                                        extra_shift_code=n_code,
                                        existing_extra_by_date=extra_by_user[doc.id],
                                    )
                                    if not res["errors"]:
                                        placed_combo = (m_code, n_code)
                                        break
                                if placed_combo:
                                    break
                            if placed_combo:
                                record_assignment(doc, cur_date, placed_combo[0], extra_code=placed_combo[1])
                                converted = True
                                break
                            else:
                                record_assignment(doc, cur_date, old_gd)
                    if not converted:
                        break

    # ------------------------------------------------------------------
    # Phase 1.75: Guard-Only Vacation Boundary Shifts (day before V start / day after V end)
    # Places boundary shifts on Sundays/Holidays or guard-only doctors before main guard fills.
    # ------------------------------------------------------------------
    for doc in doctors:
        if not vacation_boundary_dates_by_user[doc.id]:
            continue
        for b_day in sorted(vacation_boundary_dates_by_user[doc.id]):
            cur_val = assignments_by_user[doc.id].get(b_day)
            if cur_val is not None and cur_val != "F":
                protected_boundary_keys.add((doc.id, b_day))
                continue
            if b_day.weekday() != 6 and b_day not in holidays_set and has_6h_map[doc.id]:
                continue
            is_before = b_day in vacation_before_dates_by_user[doc.id]
            placed_b = False
            if is_before:
                if doc.id not in can_work_gn_ids:
                    for g_c in WORK_DAY_SHIFTS:
                        if can_assign(doc, b_day, g_c) and quota_weekday_capacity_ok(doc, b_day, g_c):
                            record_assignment(doc, b_day, g_c)
                            placed_b = True
                            break
            else:
                nxt_b = b_day + timedelta(days=1)
                if doc.id in can_work_gn_ids and nxt_b <= last_day:
                    for gd_c, gn_c in (("GD", "GN"), ("GD1", "GN1"), ("GD2", "GN2")):
                        if can_assign_guard_pair(doc, b_day, gd_c, nxt_b, gn_c, enforce_budget=False):
                            record_assignment(doc, b_day, gd_c)
                            record_assignment(doc, nxt_b, gn_c)
                            placed_b = True
                            break
                if not placed_b:
                    if doc.id in can_work_gn_ids and b_day < last_day:
                        g_candidates = WORK_NIGHT_SHIFTS
                    else:
                        g_candidates = WORK_DAY_SHIFTS + WORK_NIGHT_SHIFTS
                    for g_c in g_candidates:
                        if can_assign(doc, b_day, g_c) and quota_weekday_capacity_ok(doc, b_day, g_c):
                            record_assignment(doc, b_day, g_c)
                            placed_b = True
                            break
            if placed_b:
                protected_boundary_keys.add((doc.id, b_day))

    # ------------------------------------------------------------------
    # Phase 2A: Restricted Doctors' Explicit Guard Quotas
    # ------------------------------------------------------------------
    def _night_workday_squeeze_penalty(doc: User, cur_date: date, code: str) -> int:
        """Avoid burning scarce working days via post-night rest on day-constrained doctors."""
        if code not in WORK_NIGHT_SHIFTS:
            return 0
        lost_days = 0
        rest_offsets = (1,) if doc.id in single_day_rest_doc_ids else (1, 2)
        for off in rest_offsets:
            nxt = cur_date + timedelta(days=off)
            if nxt <= last_day and _is_basic_morning_day(doc, nxt):
                lost_days += 1
        if lost_days == 0:
            return 0
        rem_h = max(0, target_hours[doc.id] - hours_by_user[doc.id] - net_hour_delta(doc.id, cur_date, code))
        rem_days_after = max(0, _open_work_days_count(doc) - 1 - lost_days)
        if rem_h > rem_days_after * 6:
            return 1
        return 0

    def score_guard_candidate(doc: User, cur_date: date, code: str) -> tuple:
        is_sunday = cur_date.weekday() == 6
        consec_sunday = (
            1 if (is_sunday and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
        )
        sun_count = len(sundays_worked[doc.id]) if is_sunday else 0
        hol_count = len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
        allowed_cnt = len(doc.profile_rule.allowed_weekdays_set) if doc.profile_rule else 7
        return (
            weekly_guard_overflow_penalty(doc.id, cur_date, code),
            post_night_second_rest_penalty(doc.id, cur_date, code),
            sun_count,
            consec_sunday,
            hol_count,
            _night_workday_squeeze_penalty(doc, cur_date, code),
            reserved_weekday_conflict_penalty(doc, cur_date, code),
            quota_priority(doc, code),
            remainder_penalty(doc, cur_date, code),
            hours_by_user[doc.id],
            allowed_cnt,
            shift_counts[doc.id][code],
            doc_date_jitter(doc.id, cur_date.day),
        )

    for code in ("GD", "GD1", "GD2", "GN", "GN1", "GN2"):
        restricted_docs = [
            d
            for d in doctors
            if d.id not in unrestricted_guard_ids
            and (q := quota_maps[d.id].get(code)) is not None
            and q.can_work
            and q.target_days
            and q.target_days > 0
        ]
        restricted_docs.sort(
            key=lambda d: (
                0 if quota_maps[d.id][code].allowed_weekdays_set is not None else 1,
                len(quota_maps[d.id][code].allowed_weekdays_set or range(7)),
                d.id,
            )
        )
        for doc in restricted_docs:
            q = quota_maps[doc.id][code]
            needs_gn_pair = code in WORK_DAY_SHIFTS and doc.id in can_work_gn_ids
            while shift_counts[doc.id][code] < q.target_days:
                if hours_by_user[doc.id] >= target_hours[doc.id]:
                    break
                if needs_gn_pair:
                    best_pair = None
                    best_score = None
                    gn_pref = code.replace("D", "N")
                    gn_order = [gn_pref] + [c for c in WORK_NIGHT_SHIFTS if c != gn_pref]
                    for cur_date in all_dates[:-1]:
                        nxt_date = cur_date + timedelta(days=1)
                        is_sun = cur_date.weekday() == 6 or nxt_date.weekday() == 6
                        sun_hits = (len(sundays_worked[doc.id]) if cur_date.weekday() == 6 else 0) + (
                            len(sundays_worked[doc.id]) if nxt_date.weekday() == 6 else 0
                        )
                        consec_sun = (
                            1
                            if (
                                (
                                    cur_date.weekday() == 6
                                    and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]
                                )
                                or (
                                    nxt_date.weekday() == 6
                                    and (nxt_date - timedelta(days=7)) in sundays_worked[doc.id]
                                )
                            )
                            else 0
                        )
                        hol_hits = (
                            len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
                        ) + (len(holidays_worked[doc.id]) if nxt_date in holidays_set else 0)
                        for gn_c in gn_order:
                            if not can_assign_guard_pair(doc, cur_date, code, nxt_date, gn_c):
                                continue
                            q_gn = quota_maps[doc.id].get(gn_c)
                            helps_gn_quota = (
                                0
                                if (
                                    q_gn is not None
                                    and q_gn.can_work
                                    and q_gn.target_days
                                    and shift_counts[doc.id][gn_c] < q_gn.target_days
                                )
                                else 1
                            )
                            adj = 1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0
                            score = (
                                weekly_pair_overflow_penalty(doc.id, cur_date, nxt_date),
                                post_night_pair_rest_penalty(doc.id, cur_date, nxt_date),
                                helps_gn_quota,
                                0 if gn_c == gn_pref else 1,
                                reserved_weekday_conflict_penalty(doc, cur_date, code)
                                + reserved_weekday_conflict_penalty(doc, nxt_date, gn_c),
                                sun_hits if is_sun else 0,
                                consec_sun,
                                hol_hits,
                                remainder_penalty(doc, cur_date, code),
                                working_count_by_date[cur_date] + working_count_by_date[nxt_date],
                                adj,
                                date_tie(doc.id, cur_date.day),
                            )
                            if best_score is None or score < best_score:
                                best_score = score
                                best_pair = (cur_date, nxt_date, gn_c)
                    if best_pair is not None:
                        record_assignment(doc, best_pair[0], code)
                        record_assignment(doc, best_pair[1], best_pair[2])
                        continue
                    # Fall back to last_day standalone GD* only if no GD*->GN* pair fit
                    if can_assign(doc, last_day, code):
                        delta = net_hour_delta(doc.id, last_day, code)
                        if budget_allows_delta(doc.id, delta):
                            record_assignment(doc, last_day, code)
                            continue
                    break

                best_day = None
                best_score = None
                for cur_date in all_dates:
                    if not can_assign(doc, cur_date, code):
                        continue
                    delta = net_hour_delta(doc.id, cur_date, code)
                    if not budget_allows_delta(doc.id, delta):
                        continue
                    is_sun = cur_date.weekday() == 6
                    consec_sun = (
                        1 if (is_sun and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
                    )
                    hol_hits = len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
                    adj = (
                        (1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                        + (1 if (cur_date + timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                    )
                    score = (
                        weekly_guard_overflow_penalty(doc.id, cur_date, code),
                        post_night_second_rest_penalty(doc.id, cur_date, code),
                        reserved_weekday_conflict_penalty(doc, cur_date, code),
                        len(sundays_worked[doc.id]) if is_sun else 0,
                        consec_sun,
                        hol_hits,
                        remainder_penalty(doc, cur_date, code),
                        working_count_by_date[cur_date],
                        adj,
                        date_tie(doc.id, cur_date.day),
                    )
                    if best_score is None or score < best_score:
                        best_score = score
                        best_day = cur_date
                if best_day is None:
                    break
                record_assignment(doc, best_day, code)

    # ------------------------------------------------------------------
    # Phase 2A-Pool: Pooled Guard Days (guard_target_days across enabled GD*/GN*)
    # Distributes guard_target_days evenly across all active GD/GD1/GD2/GN/GN1/GN2 options.
    # ------------------------------------------------------------------
    pool_guard_docs = [
        d
        for d in doctors
        if guard_pool_target(d.id) > 0 and d.id not in part_time_doc_ids
    ]
    def _pool_family_priority(doc: User) -> int:
        qmap = quota_maps[doc.id]
        has_gd = any(qmap.get(c) is None or qmap[c].can_work for c in ("GD", "GD1", "GD2"))
        has_gn = any(qmap.get(c) is None or qmap[c].can_work for c in ("GN", "GN1", "GN2"))
        if has_gn and not has_gd:
            return 0  # GN-only runs first so GD-only can absorb (d) before (d+1) GN*
        if has_gd and has_gn:
            return 1
        return 2

    pool_guard_docs.sort(
        key=lambda d: (
            _pool_family_priority(d),
            len(d.profile_rule.allowed_weekdays_set) if d.profile_rule else 7,
            doc_tie(d.id),
        )
    )
    for doc in pool_guard_docs:
        pool_target = guard_pool_target(doc.id)
        enabled_gd = [
            c
            for c in ("GD", "GD1", "GD2")
            if quota_maps[doc.id].get(c) is None or quota_maps[doc.id][c].can_work
        ]
        enabled_gn = [
            c
            for c in ("GN", "GN1", "GN2")
            if quota_maps[doc.id].get(c) is None or quota_maps[doc.id][c].can_work
        ]
        if not enabled_gd and not enabled_gn:
            continue

        while total_guard_count(doc.id) < pool_target and hours_by_user[doc.id] < target_hours[doc.id]:
            rem_g = pool_target - total_guard_count(doc.id)
            if enabled_gd and enabled_gn:
                if rem_g >= 2:
                    best_pair = None
                    best_score = None
                    for cur_date in all_dates[:-1]:
                        nxt_date = cur_date + timedelta(days=1)
                        is_sun = cur_date.weekday() == 6 or nxt_date.weekday() == 6
                        sun_hits = (
                            (len(sundays_worked[doc.id]) if cur_date.weekday() == 6 else 0)
                            + (len(sundays_worked[doc.id]) if nxt_date.weekday() == 6 else 0)
                        )
                        consec_sun = (
                            1
                            if (
                                (
                                    cur_date.weekday() == 6
                                    and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]
                                )
                                or (
                                    nxt_date.weekday() == 6
                                    and (nxt_date - timedelta(days=7)) in sundays_worked[doc.id]
                                )
                            )
                            else 0
                        )
                        hol_hits = (
                            (len(holidays_worked[doc.id]) if cur_date in holidays_set else 0)
                            + (len(holidays_worked[doc.id]) if nxt_date in holidays_set else 0)
                        )
                        adj = (
                            (1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                            + (1 if (nxt_date + timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                        )
                        for gd_c in enabled_gd:
                            if gd_c in taken_guards_by_date[cur_date]:
                                continue
                            for gn_c in enabled_gn:
                                if gn_c in taken_guards_by_date[nxt_date]:
                                    continue
                                if not can_assign_guard_pair(doc, cur_date, gd_c, nxt_date, gn_c):
                                    continue
                                balance_score = (
                                    shift_counts[doc.id][gd_c] + shift_counts[doc.id][gn_c],
                                    max(shift_counts[doc.id][gd_c], shift_counts[doc.id][gn_c]),
                                    0 if gn_c == gd_c.replace("D", "N") else 1,
                                )
                                score = (
                                    weekly_pair_overflow_penalty(doc.id, cur_date, nxt_date),
                                    post_night_pair_rest_penalty(doc.id, cur_date, nxt_date),
                                    reserved_weekday_conflict_penalty(doc, cur_date, gd_c)
                                    + reserved_weekday_conflict_penalty(doc, nxt_date, gn_c),
                                    balance_score,
                                    sun_hits if is_sun else 0,
                                    consec_sun,
                                    hol_hits,
                                    working_count_by_date[cur_date] + working_count_by_date[nxt_date],
                                    adj,
                                    date_tie(doc.id, cur_date.day),
                                )
                                if best_score is None or score < best_score:
                                    best_score = score
                                    best_pair = (cur_date, gd_c, nxt_date, gn_c)
                    if best_pair is not None:
                        record_assignment(doc, best_pair[0], best_pair[1])
                        record_assignment(doc, best_pair[2], best_pair[3])
                        continue
                # Rem == 1 (odd target) or no pair fit: try odd boundary last_day GD* first
                if rem_g == 1 and guard_gd_count(doc.id) <= guard_gn_count(doc.id):
                    placed_last_gd = False
                    gd_sorted = sorted(enabled_gd, key=lambda c: shift_counts[doc.id][c])
                    for gd_c in gd_sorted:
                        if not can_assign(doc, last_day, gd_c):
                            continue
                        delta = net_hour_delta(doc.id, last_day, gd_c)
                        if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, gd_c) > target_hours[doc.id]:
                            continue
                        if not budget_allows_delta(doc.id, delta):
                            continue
                        if not quota_weekday_capacity_ok(doc, last_day, gd_c):
                            continue
                        record_assignment(doc, last_day, gd_c)
                        placed_last_gd = True
                        break
                    if placed_last_gd:
                        continue

                # Fall back to standalone GN* only if it preserves balance (prefer first_day)
                if guard_gn_count(doc.id) > guard_gd_count(doc.id) or (
                    guard_gd_count(doc.id) == 0 and guard_gn_count(doc.id) >= 1
                ):
                    break
                best_one = None
                best_one_score = None
                for cur_date in all_dates:
                    is_sun = cur_date.weekday() == 6
                    consec_sun = (
                        1 if (is_sun and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
                    )
                    hol_hits = len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
                    adj = (
                        (1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                        + (1 if (cur_date + timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                    )
                    for gn_c in enabled_gn:
                        if not can_assign(doc, cur_date, gn_c):
                            continue
                        delta = net_hour_delta(doc.id, cur_date, gn_c)
                        if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, gn_c) > target_hours[doc.id]:
                            continue
                        if not budget_allows_delta(doc.id, delta):
                            continue
                        score = (
                            0 if cur_date == first_day else 1,
                            weekly_guard_overflow_penalty(doc.id, cur_date, gn_c),
                            reserved_weekday_conflict_penalty(doc, cur_date, gn_c),
                            shift_counts[doc.id][gn_c],
                            len(sundays_worked[doc.id]) if is_sun else 0,
                            consec_sun,
                            hol_hits,
                            remainder_penalty(doc, cur_date, gn_c),
                            working_count_by_date[cur_date],
                            adj,
                            date_tie(doc.id, cur_date.day),
                        )
                        if best_one_score is None or score < best_one_score:
                            best_one_score = score
                            best_one = (cur_date, gn_c)
                if best_one is None:
                    break
                record_assignment(doc, best_one[0], best_one[1])
            else:
                active_codes = enabled_gd if enabled_gd else enabled_gn
                best_one = None
                best_one_score = None
                for cur_date in all_dates:
                    is_sun = cur_date.weekday() == 6
                    consec_sun = (
                        1 if (is_sun and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
                    )
                    hol_hits = len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
                    adj = (
                        (1 if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                        + (1 if (cur_date + timedelta(days=1)) in assignments_by_user[doc.id] else 0)
                    )
                    for g_c in active_codes:
                        if not can_assign(doc, cur_date, g_c):
                            continue
                        delta = net_hour_delta(doc.id, cur_date, g_c)
                        if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, g_c) > target_hours[doc.id]:
                            continue
                        if not budget_allows_delta(doc.id, delta):
                            continue
                        if g_c in WORK_DAY_SHIFTS and not enabled_gn:
                            nxt_d = cur_date + timedelta(days=1)
                            absorb_prio = (
                                0
                                if (
                                    cur_date < last_day
                                    and any(c in WORK_NIGHT_SHIFTS for c in taken_guards_by_date[nxt_d])
                                )
                                else 1
                            )
                        else:
                            # Reserve first_day GN* slots needed for prev_day GD* -> first_day GN* carryovers
                            if cur_date == first_day and g_c in WORK_NIGHT_SHIFTS:
                                carry_needed = sum(
                                    1
                                    for d_other in doctors
                                    if d_other.id != doc.id
                                    and d_other.id in can_work_gn_ids
                                    and assignments_by_user[d_other.id].get(prev_day) in WORK_DAY_SHIFTS
                                    and is_slot_available(d_other.id, first_day)
                                    and assignments_by_user[d_other.id].get(first_day) not in WORK_NIGHT_SHIFTS
                                )
                                used_gn_first = sum(
                                    1 for cg in taken_guards_by_date[first_day] if cg in WORK_NIGHT_SHIFTS
                                )
                                if used_gn_first + 1 + carry_needed > 3:
                                    continue
                            absorb_prio = 0 if (cur_date == first_day and g_c in WORK_NIGHT_SHIFTS) else 1
                        gn_only_non_workday_prio = (
                            0
                            if (
                                not enabled_gd
                                and g_c in WORK_NIGHT_SHIFTS
                                and (cur_date.weekday() in (4, 5, 6) or cur_date in holidays_set)
                            )
                            else 1
                        )
                        score = (
                            reserved_weekday_conflict_penalty(doc, cur_date, g_c),
                            absorb_prio,
                            _night_workday_squeeze_penalty(doc, cur_date, g_c),
                            gn_only_non_workday_prio,
                            weekly_guard_overflow_penalty(doc.id, cur_date, g_c),
                            post_night_second_rest_penalty(doc.id, cur_date, g_c),
                            shift_counts[doc.id][g_c],
                            len(sundays_worked[doc.id]) if is_sun else 0,
                            consec_sun,
                            hol_hits,
                            remainder_penalty(doc, cur_date, g_c),
                            working_count_by_date[cur_date],
                            adj,
                            date_tie(doc.id, cur_date.day),
                        )
                        if best_one_score is None or score < best_one_score:
                            best_one_score = score
                            best_one = (cur_date, g_c)
                if best_one is None:
                    break
                record_assignment(doc, best_one[0], best_one[1])

    # ------------------------------------------------------------------
    # Phase 2B: Complete any prior-day GD* -> GN* for all GN-capable docs
    # (prev_day across month boundary or keep_existing pre-filled GD*)
    # ------------------------------------------------------------------
    for doc in doctors:
        if doc.id not in can_work_gn_ids:
            continue
        prev_code = assignments_by_user[doc.id].get(prev_day)
        if prev_code in WORK_DAY_SHIFTS and is_slot_available(doc.id, first_day):
            for gn_code in WORK_NIGHT_SHIFTS:
                if can_assign(doc, first_day, gn_code):
                    delta = net_hour_delta(doc.id, first_day, gn_code)
                    if budget_allows_delta(doc.id, delta):
                        record_assignment(doc, first_day, gn_code)
                        break

        for cur_date in all_dates[:-1]:
            if assignments_by_user[doc.id].get(cur_date) in WORK_DAY_SHIFTS:
                nxt = cur_date + timedelta(days=1)
                nxt_val = assignments_by_user[doc.id].get(nxt)
                if nxt_val in WORK_NIGHT_SHIFTS or extra_by_user[doc.id].get(nxt) in WORK_NIGHT_SHIFTS:
                    continue
                if is_slot_available(doc.id, nxt):
                    day_c = assignments_by_user[doc.id][cur_date]
                    pref = day_c.replace("D", "N")
                    order = [pref] + [c for c in WORK_NIGHT_SHIFTS if c != pref]
                    for gn_code in order:
                        if can_assign(doc, nxt, gn_code):
                            delta = net_hour_delta(doc.id, nxt, gn_code)
                            if budget_allows_delta(doc.id, delta):
                                record_assignment(doc, nxt, gn_code)
                                break

    # ------------------------------------------------------------------
    # Phase 2C: Balanced GD* -> next-day GN* chains for unrestricted
    # (and pair-capable non-morning_only restricted doctors)
    # ------------------------------------------------------------------
    def resolve_pair_codes_for_doc(
        doc: User, gd_date: date, gd_code: str, gn_date: date, gn_code: str
    ) -> tuple[str | None, str | None]:
        """Resolve guard codes a doctor can actually work (e.g. GD1/GN1 when GD/GN is disabled)."""
        q_gd = quota_maps[doc.id].get(gd_code)
        if q_gd is None or q_gd.can_work:
            r_gd = gd_code
        else:
            r_gd = next(
                (
                    c
                    for c in ("GD1", "GD2", "GD")
                    if c not in taken_guards_by_date[gd_date]
                    and (quota_maps[doc.id].get(c) is None or quota_maps[doc.id][c].can_work)
                ),
                None,
            )
        q_gn = quota_maps[doc.id].get(gn_code)
        if q_gn is None or q_gn.can_work:
            r_gn = gn_code
        else:
            gn_taken_d = sum(
                1 for c in taken_guards_by_date[gn_date] if c in WORK_NIGHT_SHIFTS
            )
            allow_gn2_fb = gn_taken_d < MIN_GN_DAILY and (
                gn_code != "GN" or "GN1" in taken_guards_by_date[gn_date]
            )
            r_gn = next(
                (
                    c
                    for c in ("GN1", "GN2", "GN")
                    if c not in taken_guards_by_date[gn_date]
                    and (c != "GN2" or allow_gn2_fb)
                    and (quota_maps[doc.id].get(c) is None or quota_maps[doc.id][c].can_work)
                ),
                None,
            )
        return r_gd, r_gn

    full_unrestricted = [
        d
        for d in doctors
        if d.id in unrestricted_guard_ids
        and not any(u.reason != "Tiempo parcial" for u in unavail_by_user[d.id])
    ]
    partial_unrestricted = [
        d
        for d in doctors
        if d.id in unrestricted_guard_ids
        and any(u.reason != "Tiempo parcial" for u in unavail_by_user[d.id])
    ]
    pair_restricted = [
        d
        for d in doctors
        if d.id not in unrestricted_guard_ids
        and d.id in dual_guard_ids
        and not (d.profile_rule and d.profile_rule.morning_only)
        and guard_pool_target(d.id) == 0
        and d.id not in part_time_doc_ids
        and not _has_fixed_guard_quota(quota_maps[d.id])
    ]

    pair_pool_docs = full_unrestricted + partial_unrestricted + pair_restricted
    pair_pool_ids = {d.id for d in pair_pool_docs}

    def estimate_track_pairs_needed() -> int:
        # Tracks 1 & 2 open slots across the month (GD+GN, GD1+GN1)
        open_t1 = sum(
            1
            for d in all_dates
            if "GD" not in taken_guards_by_date[d] or "GN" not in taken_guards_by_date[d]
        )
        open_t2 = sum(
            1
            for d in all_dates
            if "GD1" not in taken_guards_by_date[d] or "GN1" not in taken_guards_by_date[d]
        )
        return open_t1 + open_t2

    def compute_uniform_k_and_total_pairs() -> tuple[int, int]:
        max_track_pairs = estimate_track_pairs_needed()
        avail_h = available_guard_budget()
        if max_track_pairs <= 0 or avail_h < 24 or not pair_pool_docs:
            return 0, 0

        best_k = 0
        best_total = 0
        max_k_cap = max((doc_guard_free_hours(d.id) // 24) for d in pair_pool_docs)
        for k in range(1, max_k_cap + 1):
            cost_h = 0
            pairs_at_k = 0
            full_can_all = True
            for doc in full_unrestricted:
                need_p = max(0, k - guard_gd_count(doc.id))
                if need_p * 24 > doc_guard_free_hours(doc.id):
                    full_can_all = False
                    break
                if doc_guard_free_hours(doc.id) < need_p * 24:
                    full_can_all = False
                    break
                cost_h += need_p * 24
                pairs_at_k += need_p
            if not full_can_all:
                break
            for doc in partial_unrestricted + pair_restricted:
                cap_p = doc_guard_free_hours(doc.id) // 24
                need_p = min(cap_p, max(0, k - guard_gd_count(doc.id)))
                if has_6h_map[doc.id]:
                    cost_h += need_p * 24
                pairs_at_k += need_p

            if cost_h <= avail_h and pairs_at_k <= 3 * days_in_month:
                best_k = k
                best_total = min(pairs_at_k, max_track_pairs)
            else:
                break

        if best_k == 0 and not full_unrestricted:
            best_total = min(max_track_pairs, avail_h // 24)
            best_k = 1
        return best_k, best_total

    def build_track_links(
        primary_gd: str, primary_gn: str, target_count: int
    ) -> list[tuple[date, str, date, str]]:
        """Build contiguous chain links ending at last_day plus wrap link (last_day GD* -> start GN*)."""
        if target_count <= 0:
            return []
        m = min(days_in_month, target_count)
        start_idx = days_in_month - m
        span_dates = all_dates[start_idx:]

        def pick_open_gd(cur_d: date) -> str | None:
            for c in [primary_gd] + [x for x in ("GD2", "GD1", "GD") if x != primary_gd]:
                if c not in taken_guards_by_date[cur_d]:
                    return c
            return None

        def pick_open_gn(cur_d: date) -> str | None:
            if primary_gn not in taken_guards_by_date[cur_d]:
                return primary_gn
            gn_taken = sum(1 for c in taken_guards_by_date[cur_d] if c in WORK_NIGHT_SHIFTS)
            if (
                primary_gn != "GN2"
                and gn_taken < MIN_GN_DAILY
                and "GN2" not in taken_guards_by_date[cur_d]
            ):
                if primary_gn == "GN" and "GN1" not in taken_guards_by_date[cur_d]:
                    return None
                return "GN2"
            return None

        links: list[tuple[date, str, date, str]] = []
        # Reserve wrap endpoints first or generate forward links [0..m-2] + wrap (last -> start)
        for idx in range(len(span_dates) - 1):
            cur_d = span_dates[idx]
            nxt_d = span_dates[idx + 1]
            gd_c = pick_open_gd(cur_d)
            gn_c = pick_open_gn(nxt_d)
            if gd_c and gn_c:
                links.append((cur_d, gd_c, nxt_d, gn_c))

        if (
            len(span_dates) >= 2
            and span_dates[0] == first_day
            and primary_gn not in taken_guards_by_date[span_dates[0]]
        ):
            wrap_gd = pick_open_gd(span_dates[-1])
            wrap_gn = pick_open_gn(span_dates[0])
            if wrap_gd and wrap_gn:
                links.append((span_dates[-1], wrap_gd, span_dates[0], wrap_gn))
        return links

    k_target, total_pairs_planned = compute_uniform_k_and_total_pairs()
    placed_pair_history: list[tuple[User, date, str, date, str]] = []

    def place_guard_pair(
        doc: User, gd_date: date, gd_code: str, gn_date: date, gn_code: str
    ) -> None:
        record_assignment(doc, gd_date, gd_code)
        record_assignment(doc, gn_date, gn_code)
        placed_pair_history.append((doc, gd_date, gd_code, gn_date, gn_code))

    def doc_pair_score(doc: User, gd_date: date, gd_code: str, gn_date: date, gn_code: str) -> tuple:
        tier = (
            0
            if doc.id in full_unrestricted_ids
            else (1 if doc.id in unrestricted_guard_ids else 2)
        )
        cur_p = guard_gd_count(doc.id)
        below_k = 0 if cur_p < k_target else 1
        sun_hits = len(sundays_worked[doc.id]) if (gd_date.weekday() == 6 or gn_date.weekday() == 6) else 0
        consec_sun = 0
        if gd_date.weekday() == 6 and (gd_date - timedelta(days=7)) in sundays_worked[doc.id]:
            consec_sun += 1
        if gn_date.weekday() == 6 and (gn_date - timedelta(days=7)) in sundays_worked[doc.id]:
            consec_sun += 1
        hol_hits = (
            (len(holidays_worked[doc.id]) if gd_date in holidays_set else 0)
            + (len(holidays_worked[doc.id]) if gn_date in holidays_set else 0)
        )
        conflict = reserved_weekday_conflict_penalty(doc, gd_date, gd_code) + reserved_weekday_conflict_penalty(
            doc, gn_date, gn_code
        )
        squeeze = _night_workday_squeeze_penalty(doc, gn_date, gn_code)
        workday_rest_loss = (
            1
            if (
                doc.profile_rule
                and not doc.profile_rule.whole_week
                and any(
                    gn_date + timedelta(days=off) <= last_day
                    and _is_basic_morning_day(doc, gn_date + timedelta(days=off))
                    for off in ((1,) if doc.id in single_day_rest_doc_ids else (1, 2))
                )
            )
            else 0
        )
        # Prefer balancing GD/GN gap if any prior asymmetry existed (e.g. prev_day GD->first_day GN)
        asym = abs(guard_gd_count(doc.id) - guard_gn_count(doc.id))
        day_restricted_doc = bool(doc.profile_rule and not doc.profile_rule.whole_week)
        avoid_rest_loss = 1 if (day_restricted_doc and workday_rest_loss == 1) else 0
        avoid_last_day_gn = (
            1
            if (day_restricted_doc and gn_date == last_day and _is_basic_morning_day(doc, last_day))
            else 0
        )
        preserve_free_day_prio = (
            0
            if (below_k == 0 and day_restricted_doc and workday_rest_loss == 0 and avoid_last_day_gn == 0)
            else 1
        )
        vac_guard_deprio = (
            1 if (doc.id in vacation_doc_ids and has_6h_map[doc.id] and cur_p >= 1) else 0
        )
        above_k1 = 1 if cur_p >= k_target + 1 else 0
        return (
            vac_guard_deprio,
            below_k,
            above_k1,
            avoid_rest_loss,
            preserve_free_day_prio,
            weekly_pair_overflow_penalty(doc.id, gd_date, gn_date),
            1 if sun_hits >= 2 else 0,
            consec_sun,
            post_night_pair_rest_penalty(doc.id, gd_date, gn_date),
            cur_p,
            tier,
            asym,
            squeeze,
            workday_rest_loss,
            avoid_last_day_gn,
            sun_hits,
            consec_sun,
            hol_hits,
            conflict,
            hours_by_user[doc.id],
            doc_date_jitter(doc.id, gd_date.day),
        )

    full_unrestricted_ids = {d.id for d in full_unrestricted}

    def assign_links_balanced(links: list[tuple[date, str, date, str]]) -> None:
        iter_links = list(links)
        if rng is not None:
            rng.shuffle(iter_links)
        for gd_date, gd_code, gn_date, gn_code in iter_links:
            if gd_code in taken_guards_by_date[gd_date] or gn_code in taken_guards_by_date[gn_date]:
                continue
            if not any(guard_gd_count(d.id) < k_target for d in pair_pool_docs):
                # Check if unrestricted doctors still have headroom vs remaining pool
                if all(guard_gd_count(d.id) >= k_target for d in full_unrestricted):
                    break

            cands = []
            for doc in pair_pool_docs:
                if guard_gd_count(doc.id) >= k_target:
                    continue
                d_gd, d_gn = resolve_pair_codes_for_doc(doc, gd_date, gd_code, gn_date, gn_code)
                if not d_gd or not d_gn:
                    continue
                if can_assign_guard_pair(doc, gd_date, d_gd, gn_date, d_gn):
                    cands.append((doc_pair_score(doc, gd_date, d_gd, gn_date, d_gn), doc, d_gd, d_gn))
            if not cands:
                continue
            cands.sort(key=lambda item: item[0])
            _, chosen, ch_gd, ch_gn = cands[0]
            place_guard_pair(chosen, gd_date, ch_gd, gn_date, ch_gn)

        # 1-step swap repair if any full_unrestricted doctor ended below k_target
        under_full = [d for d in full_unrestricted if guard_gd_count(d.id) < k_target]
        if not under_full:
            return
        # Find leftover open links that didn't get assigned OR reassign if another donor has >= k_target
        for target_doc in under_full:
            if guard_gd_count(target_doc.id) >= k_target:
                continue
            # First try any remaining unused link directly
            placed_direct = False
            for gd_date, gd_code, gn_date, gn_code in links:
                if gd_code in taken_guards_by_date[gd_date] or gn_code in taken_guards_by_date[gn_date]:
                    continue
                if can_assign_guard_pair(target_doc, gd_date, gd_code, gn_date, gn_code):
                    place_guard_pair(target_doc, gd_date, gd_code, gn_date, gn_code)
                    placed_direct = True
                    break
            if placed_direct:
                continue
            # Swap with a pair_restricted or higher-tier donor who took an earlier link
            repaired = False
            for idx, (donor, gd_d, gd_c, gn_d, gn_c) in enumerate(list(placed_pair_history)):
                if donor.id == target_doc.id or guard_gd_count(donor.id) <= guard_gd_count(target_doc.id):
                    continue
                # Temporarily free donor's pair
                remove_assignment(donor, gd_d)
                remove_assignment(donor, gn_d)
                ok_target = can_assign_guard_pair(
                    target_doc, gd_d, gd_c, gn_d, gn_c, enforce_budget=False
                )
                if ok_target:
                    # Can donor take any OTHER unassigned link instead?
                    donor_alt = None
                    for l_gd, l_gdc, l_gn, l_gnc in links:
                        if (l_gd == gd_d and l_gdc == gd_c) or (l_gn == gn_d and l_gnc == gn_c):
                            continue
                        if l_gdc in taken_guards_by_date[l_gd] or l_gnc in taken_guards_by_date[l_gn]:
                            continue
                        if can_assign_guard_pair(
                            donor, l_gd, l_gdc, l_gn, l_gnc, enforce_budget=False
                        ):
                            donor_alt = (l_gd, l_gdc, l_gn, l_gnc)
                            break
                    if donor_alt is not None or (
                        donor.id not in full_unrestricted_ids
                        and (donor.profile_rule is None or donor.profile_rule.whole_week)
                    ):
                        placed_pair_history.pop(idx)
                        place_guard_pair(target_doc, gd_d, gd_c, gn_d, gn_c)
                        if donor_alt is not None:
                            place_guard_pair(donor, *donor_alt)
                        repaired = True
                        break
                # Restore donor if swap failed
                record_assignment(donor, gd_d, gd_c)
                record_assignment(donor, gn_d, gn_c)
            if not repaired:
                continue

    if k_target > 0 and total_pairs_planned > 0:
        t1_count = min(days_in_month, total_pairs_planned)
        t1_links = build_track_links("GD", "GN", t1_count)
        assign_links_balanced(t1_links)

        remaining_planned = max(0, total_pairs_planned - len(t1_links))
        if remaining_planned > 0:
            t2_links = build_track_links("GD1", "GN1", remaining_planned)
            assign_links_balanced(t2_links)

    # Top up partial_unrestricted / pair_restricted docs whose active window didn't align with track spans
    rem_gd_for_topup = sum(
        max(0, MIN_GD_DAILY - sum(1 for c in taken_guards_by_date[d] if c in WORK_DAY_SHIFTS))
        for d in all_dates
    )
    rem_gn_for_topup = sum(
        max(0, MIN_GN_DAILY - sum(1 for c in taken_guards_by_date[d] if c in WORK_NIGHT_SHIFTS))
        for d in all_dates
    )
    allow_surplus_3rd_gn_in_topup = (
        available_guard_budget() >= max(rem_gd_for_topup, rem_gn_for_topup) * 24
    )
    for doc in partial_unrestricted + pair_restricted:
        is_day_restricted = bool(doc.profile_rule and not doc.profile_rule.whole_week)
        while doc_guard_free_hours(doc.id) >= 24:
            need_k = guard_gd_count(doc.id) < max(k_target, 1)
            need_day_hours = is_day_restricted and (
                (target_hours[doc.id] - hours_by_user[doc.id]) > _open_work_days_count(doc) * 6
            )
            if not need_k and not need_day_hours:
                break
            best_pair = None
            best_score = None
            for cur_d in all_dates[:-1]:
                nxt_d = cur_d + timedelta(days=1)
                if (
                    not allow_surplus_3rd_gn_in_topup
                    and sum(1 for c in taken_guards_by_date[nxt_d] if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
                ):
                    continue
                for gd_c in WORK_DAY_SHIFTS:
                    if gd_c in taken_guards_by_date[cur_d]:
                        continue
                    for gn_c in WORK_NIGHT_SHIFTS:
                        if gn_c in taken_guards_by_date[nxt_d]:
                            continue
                        if can_assign_guard_pair(doc, cur_d, gd_c, nxt_d, gn_c):
                            sc = (
                                doc_pair_score(doc, cur_d, gd_c, nxt_d, gn_c),
                                date_tie(doc.id, cur_d.day),
                            )
                            if best_score is None or sc < best_score:
                                best_score = sc
                                best_pair = (cur_d, gd_c, nxt_d, gn_c)
                            break
                    if best_pair and best_pair[0] == cur_d:
                        break
            if best_pair is None:
                break
            if not need_k and is_day_restricted and best_score[0][1] == 1:
                break
            place_guard_pair(doc, *best_pair)

    # ------------------------------------------------------------------
    # Phase 2D: Restricted Docs absorb remaining GD2/GD*/GN* slots, then
    # complete all remaining daily 3 GD + 2 GN slots ONLY when budget suffices
    # ------------------------------------------------------------------
    def date_guard_deficits(cur_date: date) -> tuple[list[str], list[str]]:
        day_taken = [c for c in taken_guards_by_date[cur_date] if c in WORK_DAY_SHIFTS]
        night_taken = [c for c in taken_guards_by_date[cur_date] if c in WORK_NIGHT_SHIFTS]
        missing_gd = []
        missing_gn = []
        for c in ("GD2", "GD", "GD1"):
            if len(day_taken) + len(missing_gd) >= MIN_GD_DAILY:
                break
            if c not in taken_guards_by_date[cur_date] and c not in missing_gd:
                missing_gd.append(c)
        for c in ("GN", "GN1", "GN2"):
            if len(night_taken) + len(missing_gn) >= MIN_GN_DAILY:
                break
            if c not in taken_guards_by_date[cur_date] and c not in missing_gn:
                missing_gn.append(c)
        return missing_gd, missing_gn

    # Step 2D.1: Restricted docs (exempt from equal-GD/GN & pair_restricted pool) absorb standalone deficits
    # Prioritize missing mandatory GN*/GD/GD1 pairs before optional GD2 so keep_existing GN gaps get covered first
    pair_restricted_ids = {d.id for d in pair_restricted}
    restricted_fill_docs = [
        d
        for d in doctors
        if d.id not in unrestricted_guard_ids
        and d.id not in pair_restricted_ids
        and not (d.profile_rule and d.profile_rule.morning_only)
    ]

    def _assign_restricted_slot(cur_date: date, g_code: str) -> None:
        if g_code in taken_guards_by_date[cur_date]:
            return
        if g_code in WORK_DAY_SHIFTS and cur_date < last_day:
            nxt_d = cur_date + timedelta(days=1)
            gn_pref = g_code.replace("D", "N")
            gn_order = [gn_pref] + [c for c in WORK_NIGHT_SHIFTS if c != gn_pref]
            pair_cands = []
            solo_cands = []
            for doc in restricted_fill_docs:
                if guard_pool_reached(doc.id):
                    continue
                if cur_date.weekday() == 6 and len(sundays) >= 2 and len(sundays_worked[doc.id]) >= len(sundays) - 1:
                    continue
                if doc.id in can_work_gn_ids:
                    if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 > guard_pool_target(doc.id):
                        continue
                    if nxt_d.weekday() == 6 and len(sundays) >= 2 and len(sundays_worked[doc.id]) >= len(sundays) - 1:
                        continue
                    for gn_c in gn_order:
                        if gn_c in taken_guards_by_date[nxt_d]:
                            continue
                        if not can_assign_guard_pair(doc, cur_date, g_code, nxt_d, gn_c):
                            continue
                        d_pair = net_hour_delta(doc.id, cur_date, g_code) + net_hour_delta(
                            doc.id, nxt_d, gn_c
                        )
                        if hours_by_user[doc.id] + d_pair + unmet_quota_hours(doc.id, g_code) > target_hours[doc.id]:
                            continue
                        if _night_workday_squeeze_penalty(doc, nxt_d, gn_c) > 0:
                            continue
                        pair_cands.append(
                            (
                                (
                                    weekly_pair_overflow_penalty(doc.id, cur_date, nxt_d),
                                    0 if gn_c == gn_pref else 1,
                                    score_guard_candidate(doc, cur_date, g_code),
                                ),
                                doc,
                                gn_c,
                            )
                        )
                else:
                    if not can_assign(doc, cur_date, g_code):
                        continue
                    delta = net_hour_delta(doc.id, cur_date, g_code)
                    if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, g_code) > target_hours[doc.id]:
                        continue
                    if _night_workday_squeeze_penalty(doc, cur_date, g_code) > 0:
                        continue
                    if not quota_weekday_capacity_ok(doc, cur_date, g_code):
                        continue
                    if not morning_headcount_ok_after_guard(doc.id, cur_date, g_code):
                        continue
                    if not budget_allows_delta(doc.id, delta):
                        continue
                    solo_cands.append((score_guard_candidate(doc, cur_date, g_code), doc))
            if pair_cands:
                pair_cands.sort(key=lambda item: item[0])
                _, chosen_doc, chosen_gn = pair_cands[0]
                record_assignment(chosen_doc, cur_date, g_code)
                record_assignment(chosen_doc, nxt_d, chosen_gn)
                return
            if solo_cands:
                solo_cands.sort(key=lambda item: item[0])
                record_assignment(solo_cands[0][1], cur_date, g_code)
            return

        cands = []
        for doc in restricted_fill_docs:
            if guard_pool_reached(doc.id):
                continue
            if cur_date.weekday() == 6 and len(sundays) >= 2 and len(sundays_worked[doc.id]) >= len(sundays) - 1:
                continue
            if g_code in WORK_DAY_SHIFTS and doc.id in can_work_gn_ids and cur_date < last_day:
                continue
            if doc.id in dual_guard_ids:
                gd_c = guard_gd_count(doc.id)
                gn_c = guard_gn_count(doc.id)
                if g_code in WORK_NIGHT_SHIFTS and not (
                    gd_c > gn_c or (cur_date == first_day and gd_c >= 1 and gn_c == gd_c)
                ):
                    continue
                if g_code in WORK_DAY_SHIFTS and cur_date == last_day and gd_c > gn_c:
                    continue
            if not can_assign(doc, cur_date, g_code):
                continue
            delta = net_hour_delta(doc.id, cur_date, g_code)
            if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, g_code) > target_hours[doc.id]:
                continue
            if _night_workday_squeeze_penalty(doc, cur_date, g_code) > 0:
                continue
            if not quota_weekday_capacity_ok(doc, cur_date, g_code):
                continue
            if not morning_headcount_ok_after_guard(doc.id, cur_date, g_code):
                continue
            if not budget_allows_delta(doc.id, delta):
                continue
            cands.append((score_guard_candidate(doc, cur_date, g_code), doc))
        if cands:
            cands.sort(key=lambda item: item[0])
            record_assignment(cands[0][1], cur_date, g_code)

    for cur_date in guard_only_dates + mon_sat_dates:
        if cur_date == last_day:
            continue
        m_gds, _ = date_guard_deficits(cur_date)
        for g_code in m_gds:
            _assign_restricted_slot(cur_date, g_code)

    for cur_date in guard_only_dates + mon_sat_dates:
        if cur_date == last_day:
            continue
        _, m_gns = date_guard_deficits(cur_date)
        for g_code in m_gns:
            _assign_restricted_slot(cur_date, g_code)

    # Step 2D.2a: Finish any remaining Track 1 (GD/GN) or Track 2 (GD1/GN1) slots as balanced pairs
    for primary_gd, primary_gn in (("GD", "GN"), ("GD1", "GN1")):
        missing_track_days = [
            d
            for d in all_dates
            if primary_gd not in taken_guards_by_date[d]
            or primary_gn not in taken_guards_by_date[d]
        ]
        if missing_track_days and available_guard_budget() >= len(missing_track_days) * 24:
            # Build links only across missing days or full remaining pairs
            for idx in range(len(missing_track_days)):
                cur_d = missing_track_days[idx]
                nxt_d = cur_d + timedelta(days=1)
                if primary_gd not in taken_guards_by_date[cur_d]:
                    if cur_d == last_day and primary_gn in taken_guards_by_date[first_day]:
                        continue
                    gn_target_day = nxt_d if cur_d < last_day else first_day
                    gn_taken_target = sum(
                        1 for c in taken_guards_by_date[gn_target_day] if c in WORK_NIGHT_SHIFTS
                    )
                    gn_priority = [primary_gn] + [
                        c
                        for c in ("GN", "GN1", "GN2")
                        if c != primary_gn and (c != "GN2" or gn_taken_target < MIN_GN_DAILY)
                    ]
                    gn_opt = next(
                        (c for c in gn_priority if c not in taken_guards_by_date[gn_target_day]),
                        None,
                    )
                    if gn_opt:
                        cands = [
                            (doc_pair_score(doc, cur_d, primary_gd, gn_target_day, gn_opt), doc)
                            for doc in pair_pool_docs
                            if can_assign_guard_pair(doc, cur_d, primary_gd, gn_target_day, gn_opt)
                        ]
                        if cands:
                            cands.sort(key=lambda item: item[0])
                            place_guard_pair(cands[0][1], cur_d, primary_gd, gn_target_day, gn_opt)

                if primary_gn not in taken_guards_by_date[cur_d]:
                    prev_d = cur_d - timedelta(days=1)
                    candidate_gd_days = ([prev_d] if cur_d > first_day else []) + [last_day]
                    placed_gn_pair = False
                    for gd_day in candidate_gd_days:
                        if gd_day == cur_d:
                            continue
                        gd_opts = [
                            c
                            for c in ("GD2", primary_gd, "GD1", "GD")
                            if c not in taken_guards_by_date[gd_day]
                        ]
                        for gd_opt in gd_opts:
                            cands = [
                                (doc_pair_score(doc, gd_day, gd_opt, cur_d, primary_gn), doc)
                                for doc in pair_pool_docs
                                if can_assign_guard_pair(doc, gd_day, gd_opt, cur_d, primary_gn)
                            ]
                            if cands:
                                cands.sort(key=lambda item: item[0])
                                place_guard_pair(cands[0][1], gd_day, gd_opt, cur_d, primary_gn)
                                placed_gn_pair = True
                                break
                        if placed_gn_pair:
                            break

    # Step 2D.2b: Pair remaining GD2/daily guard deficits across unrestricted doctors
    # ONLY when remaining deficits can be 100% completed inside available guard budget
    unfilled_pair_days = []
    for cur_date in all_dates:
        m_gds, m_gns = date_guard_deficits(cur_date)
        if m_gds or m_gns:
            unfilled_pair_days.append((cur_date, m_gds, m_gns))

    needed_extra_pairs = sum(max(len(gds), len(gns)) for _, gds, gns in unfilled_pair_days)
    holiday_f_savings = 6 * sum(
        (1 if d in holidays_set else 0) + (1 if (d + timedelta(days=1)) in holidays_set else 0)
        for d, gds, _ in unfilled_pair_days
        for _ in gds
    )
    avail_after_d1 = available_guard_budget()
    can_complete_all_guards = needed_extra_pairs > 0 and (
        avail_after_d1 + holiday_f_savings
    ) >= needed_extra_pairs * 24
    needed_gd_slots = sum(len(gds) for _, gds, _ in unfilled_pair_days)
    holiday_f_savings_solo = 6 * sum(
        len(gds) + len(gns) for d, gds, gns in unfilled_pair_days if d in holidays_set
    )
    use_standalone_3rd_gd_mode = (
        not can_complete_all_guards
        and needed_gd_slots > 0
        and len(doctors) >= 14
        and (avail_after_d1 + holiday_f_savings_solo) >= 12
    )
    allow_extra_guard_pairs = can_complete_all_guards or (
        not use_standalone_3rd_gd_mode
        and len(doctors) >= 14
        and (avail_after_d1 + holiday_f_savings) >= 24
    )

    if allow_extra_guard_pairs:
        # Pair remaining missing GD* on days 1..D-1 with next-day GN*
        for cur_date in all_dates[:-1]:
            if not can_complete_all_guards and available_guard_budget() < 36:
                break
            m_gds, _ = date_guard_deficits(cur_date)
            nxt = cur_date + timedelta(days=1)
            for gd_code in m_gds:
                if not can_complete_all_guards and available_guard_budget() < 36:
                    break
                if gd_code in taken_guards_by_date[cur_date]:
                    continue
                gn_pref = gd_code.replace("D", "N")
                gn_options = [gn_pref] + [c for c in ("GN", "GN1", "GN2") if c != gn_pref]
                chosen_gn = next(
                    (c for c in gn_options if c not in taken_guards_by_date[nxt]), None
                )
                if not chosen_gn:
                    continue
                cands = [
                    (doc_pair_score(doc, cur_date, gd_code, nxt, chosen_gn), doc)
                    for doc in pair_pool_docs
                    if can_assign_guard_pair(doc, cur_date, gd_code, nxt, chosen_gn)
                ]
                if cands:
                    cands.sort(key=lambda item: item[0])
                    place_guard_pair(cands[0][1], cur_date, gd_code, nxt, chosen_gn)

        # Pair any remaining missing GN* on days 2..D with prior-day GD*
        for cur_date in all_dates[1:]:
            if not can_complete_all_guards and available_guard_budget() < 36:
                break
            _, m_gns = date_guard_deficits(cur_date)
            prv = cur_date - timedelta(days=1)
            for gn_code in m_gns:
                if not can_complete_all_guards and available_guard_budget() < 36:
                    break
                if gn_code in taken_guards_by_date[cur_date]:
                    continue
                chosen_gd = next(
                    (c for c in ("GD2", "GD1", "GD") if c not in taken_guards_by_date[prv]), None
                )
                if not chosen_gd:
                    continue
                cands = [
                    (doc_pair_score(doc, prv, chosen_gd, cur_date, gn_code), doc)
                    for doc in pair_pool_docs
                    if can_assign_guard_pair(doc, prv, chosen_gd, cur_date, gn_code)
                ]
                if cands:
                    cands.sort(key=lambda item: item[0])
                    place_guard_pair(cands[0][1], prv, chosen_gd, cur_date, gn_code)

        # If last_day still needs GD2/GD1/GD:
        # 1) First pair (last_day GD*, first_day/deficit GN*) if any GN* deficit day exists
        m_last_gds, _ = date_guard_deficits(last_day)
        if m_last_gds and (can_complete_all_guards or available_guard_budget() >= 36):
            _, first_day_gns = date_guard_deficits(first_day)
            other_deficit_gn_days = [
                d for d in all_dates[1:-1] if date_guard_deficits(d)[1]
            ]
            gn_candidate_days = ([first_day] if first_day_gns else []) + other_deficit_gn_days
            for gd_code in m_last_gds:
                if not can_complete_all_guards and available_guard_budget() < 36:
                    break
                if gd_code in taken_guards_by_date[last_day]:
                    continue
                placed_last = False
                for gn_day in gn_candidate_days:
                    _, gn_deficits_on_day = date_guard_deficits(gn_day)
                    gn_cands = [
                        c
                        for c in gn_deficits_on_day
                        if c not in taken_guards_by_date[gn_day]
                    ]
                    for gn_code in gn_cands:
                        cands = [
                            (doc_pair_score(doc, last_day, gd_code, gn_day, gn_code), doc)
                            for doc in pair_pool_docs
                            if can_assign_guard_pair(doc, last_day, gd_code, gn_day, gn_code)
                        ]
                        if cands:
                            cands.sort(key=lambda item: item[0])
                            place_guard_pair(cands[0][1], last_day, gd_code, gn_day, gn_code)
                            placed_last = True
                            break
                    if placed_last:
                        break

    # 1b) 1-step guard pair hand-off repair for any still-open GD* (d<last_day) or GN* (d>first_day)
    #     deficits when no free doctor has >=24h but an existing pair donor can shift to the deficit slot
    #     and another dual-capable doctor with >=24h left can absorb the donor's old pair.
    if allow_extra_guard_pairs:
        for cur_date in all_dates[:-1]:
            m_gds, _ = date_guard_deficits(cur_date)
            nxt = cur_date + timedelta(days=1)
            for gd_code in m_gds:
                if gd_code in taken_guards_by_date[cur_date]:
                    continue
                gn_pref = gd_code.replace("D", "N")
                gn_opts = [gn_pref] + [c for c in ("GN", "GN1", "GN2") if c != gn_pref]
                open_gns = [c for c in gn_opts if c not in taken_guards_by_date[nxt]]
                if not open_gns:
                    continue
                # Try direct assignment first (in case an earlier Step 2D.2b placement freed budget/slots)
                if can_complete_all_guards or available_guard_budget() >= 36:
                    direct_cands = []
                    for gn_code in open_gns:
                        for doc in pair_pool_docs:
                            if can_assign_guard_pair(doc, cur_date, gd_code, nxt, gn_code):
                                direct_cands.append(
                                    (doc_pair_score(doc, cur_date, gd_code, nxt, gn_code), doc, gn_code)
                                )
                    if direct_cands:
                        direct_cands.sort(key=lambda item: item[0])
                        place_guard_pair(direct_cands[0][1], cur_date, gd_code, nxt, direct_cands[0][2])
                        continue

                repaired_gd = False
                for idx, (donor, gd_d, gd_c, gn_d, gn_c) in enumerate(list(placed_pair_history)):
                    if (donor.id, gd_d) in pre_existing_keys or (donor.id, gn_d) in pre_existing_keys:
                        continue
                    remove_assignment(donor, gd_d)
                    remove_assignment(donor, gn_d)
                    chosen_pair_for_donor = None
                    for gn_code in open_gns:
                        if can_assign_guard_pair(
                            donor, cur_date, gd_code, nxt, gn_code, enforce_budget=False
                        ):
                            chosen_pair_for_donor = gn_code
                            break
                    if chosen_pair_for_donor is not None:
                        recv_cands = [
                            (
                                (guard_gd_count(r.id), hours_by_user[r.id], doc_tie(r.id)),
                                r,
                            )
                            for r in pair_pool_docs
                            if r.id != donor.id
                            and can_assign_guard_pair(r, gd_d, gd_c, gn_d, gn_c, enforce_budget=True)
                        ]
                        if recv_cands:
                            recv_cands.sort(key=lambda item: item[0])
                            receiver = recv_cands[0][1]
                            placed_pair_history.pop(idx)
                            place_guard_pair(receiver, gd_d, gd_c, gn_d, gn_c)
                            place_guard_pair(donor, cur_date, gd_code, nxt, chosen_pair_for_donor)
                            repaired_gd = True
                            break
                    record_assignment(donor, gd_d, gd_c)
                    record_assignment(donor, gn_d, gn_c)
                if repaired_gd:
                    continue

        for cur_date in all_dates[1:]:
            _, m_gns = date_guard_deficits(cur_date)
            prv = cur_date - timedelta(days=1)
            for gn_code in m_gns:
                if gn_code in taken_guards_by_date[cur_date]:
                    continue
                open_gds = [c for c in ("GD2", "GD1", "GD") if c not in taken_guards_by_date[prv]]
                if not open_gds:
                    continue
                direct_cands = []
                for gd_code in open_gds:
                    for doc in pair_pool_docs:
                        if can_assign_guard_pair(doc, prv, gd_code, cur_date, gn_code):
                            direct_cands.append(
                                (doc_pair_score(doc, prv, gd_code, cur_date, gn_code), doc, gd_code)
                            )
                if direct_cands:
                    direct_cands.sort(key=lambda item: item[0])
                    place_guard_pair(direct_cands[0][1], prv, direct_cands[0][2], cur_date, gn_code)
                    continue

                for idx, (donor, gd_d, gd_c, gn_d, gn_c) in enumerate(list(placed_pair_history)):
                    if (donor.id, gd_d) in pre_existing_keys or (donor.id, gn_d) in pre_existing_keys:
                        continue
                    remove_assignment(donor, gd_d)
                    remove_assignment(donor, gn_d)
                    chosen_gd_for_donor = None
                    for gd_code in open_gds:
                        if can_assign_guard_pair(
                            donor, prv, gd_code, cur_date, gn_code, enforce_budget=False
                        ):
                            chosen_gd_for_donor = gd_code
                            break
                    if chosen_gd_for_donor is not None:
                        recv_cands = [
                            (
                                (guard_gd_count(r.id), hours_by_user[r.id], doc_tie(r.id)),
                                r,
                            )
                            for r in pair_pool_docs
                            if r.id != donor.id
                            and can_assign_guard_pair(r, gd_d, gd_c, gn_d, gn_c, enforce_budget=True)
                        ]
                        if recv_cands:
                            recv_cands.sort(key=lambda item: item[0])
                            receiver = recv_cands[0][1]
                            placed_pair_history.pop(idx)
                            place_guard_pair(receiver, gd_d, gd_c, gn_d, gn_c)
                            place_guard_pair(donor, prv, chosen_gd_for_donor, cur_date, gn_code)
                            break
                    record_assignment(donor, gd_d, gd_c)
                    record_assignment(donor, gn_d, gn_c)

    # Step 2D.2c: On tight rosters where 3 GD* + 3 GN* pairs exceed department hours
    # (use_standalone_3rd_gd_mode=True), guarantee >= 2 GN* on every day first, then fill
    # every remaining GD, GD1, GD2 slot across the month as standalone 12h Day Guards.
    if use_standalone_3rd_gd_mode:
        # Sub-step A: Guarantee >= 2 GN* on every day (pair with prv GD* if open, else standalone GN*)
        for cur_date in all_dates:
            _, m_gns = date_guard_deficits(cur_date)
            prv = cur_date - timedelta(days=1) if cur_date > first_day else last_day
            for gn_code in m_gns:
                if gn_code in taken_guards_by_date[cur_date]:
                    continue
                placed_gn = False
                if prv != cur_date:
                    open_prv_gds = [
                        c for c in ("GD2", "GD1", "GD") if c not in taken_guards_by_date[prv]
                    ]
                    for gd_c in open_prv_gds:
                        p_cands = [
                            (doc_pair_score(doc, prv, gd_c, cur_date, gn_code), doc)
                            for doc in pair_pool_docs
                            if can_assign_guard_pair(doc, prv, gd_c, cur_date, gn_code)
                        ]
                        if p_cands:
                            p_cands.sort(key=lambda item: item[0])
                            place_guard_pair(p_cands[0][1], prv, gd_c, cur_date, gn_code)
                            placed_gn = True
                            break
                if placed_gn:
                    continue
                solo_gn_cands = []
                for doc in pair_pool_docs:
                    if not can_assign(doc, cur_date, gn_code):
                        continue
                    delta = net_hour_delta(doc.id, cur_date, gn_code)
                    if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, gn_code) > target_hours[doc.id]:
                        continue
                    if not budget_allows_delta(doc.id, delta):
                        continue
                    if not quota_weekday_capacity_ok(doc, cur_date, gn_code):
                        continue
                    if not morning_headcount_ok_after_guard(doc.id, cur_date, gn_code):
                        continue
                    solo_gn_cands.append((score_guard_candidate(doc, cur_date, gn_code), doc))
                if solo_gn_cands:
                    solo_gn_cands.sort(key=lambda item: item[0])
                    record_assignment(solo_gn_cands[0][1], cur_date, gn_code)

        # Sub-step B: Cover every missing GD, GD1, GD2 as standalone 12h Day Guards
        standalone_gd_docs = [
            d
            for d in doctors
            if d.id not in part_time_doc_ids
            and not (d.profile_rule and d.profile_rule.morning_only)
            and guard_pool_target(d.id) == 0
            and not _has_fixed_guard_quota(quota_maps[d.id])
            and _has_any_enabled(quota_maps[d.id], WORK_DAY_SHIFTS)
        ]
        placed_standalone_gds: list[tuple[User, date, str]] = []

        def _can_place_standalone_gd(
            doc: User, cur_d: date, gd_c: str, enforce_budget: bool = True
        ) -> bool:
            if not can_assign(doc, cur_d, gd_c):
                return False
            delta = net_hour_delta(doc.id, cur_d, gd_c)
            if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, gd_c) > target_hours[doc.id]:
                return False
            if enforce_budget and not budget_allows_delta(doc.id, delta):
                return False
            if not quota_weekday_capacity_ok(doc, cur_d, gd_c):
                return False
            if doc.profile_rule and not doc.profile_rule.whole_week:
                rem_after = target_hours[doc.id] - (hours_by_user[doc.id] + delta)
                if rem_after > _open_work_days_count(doc, extra_blocked={cur_d}) * 12:
                    return False
            if enforce_budget and not morning_headcount_ok_after_guard(doc.id, cur_d, gd_c):
                return False
            return True

        def _score_standalone_gd(doc: User, cur_d: date, gd_c: str) -> tuple:
            gd_cnt = guard_gd_count(doc.id)
            gn_cnt = guard_gn_count(doc.id)
            is_sun = cur_d.weekday() == 6
            sun_hits = len(sundays_worked[doc.id]) if is_sun else 0
            consec_sun = (
                1 if (is_sun and (cur_d - timedelta(days=7)) in sundays_worked[doc.id]) else 0
            )
            hol_hits = len(holidays_worked[doc.id]) if cur_d in holidays_set else 0
            adj_gd = (
                1
                if (
                    assignments_by_user[doc.id].get(cur_d - timedelta(days=1)) in WORK_DAY_SHIFTS
                    or assignments_by_user[doc.id].get(cur_d + timedelta(days=1)) in WORK_DAY_SHIFTS
                )
                else 0
            )
            return (
                weekly_guard_overflow_penalty(doc.id, cur_d, gd_c),
                0 if gd_cnt < gn_cnt else 1,
                max(0, gd_cnt - gn_cnt),
                adj_gd,
                1 if (is_sun and sun_hits >= 2) else 0,
                consec_sun,
                post_night_second_rest_penalty(doc.id, cur_d, gd_c),
                gd_cnt,
                sun_hits,
                hol_hits,
                reserved_weekday_conflict_penalty(doc, cur_d, gd_c),
                hours_by_user[doc.id],
                doc_date_jitter(doc.id, cur_d.day),
            )

        gd_fill_order = (
            [d for d in guard_only_dates if d in holidays_set]
            + [d for d in guard_only_dates if d not in holidays_set]
            + mon_sat_dates
        )
        for cur_date in gd_fill_order:
            m_gds, _ = date_guard_deficits(cur_date)
            for gd_code in m_gds:
                if gd_code in taken_guards_by_date[cur_date]:
                    continue
                cands = [
                    (_score_standalone_gd(doc, cur_date, gd_code), doc)
                    for doc in standalone_gd_docs
                    if _can_place_standalone_gd(doc, cur_date, gd_code, enforce_budget=True)
                ]
                if cands:
                    cands.sort(key=lambda item: item[0])
                    chosen = cands[0][1]
                    record_assignment(chosen, cur_date, gd_code)
                    placed_standalone_gds.append((chosen, cur_date, gd_code))

        # Sub-step C: 1-step hand-off repair for any still-open GD, GD1, or GD2 slot
        for cur_date in gd_fill_order:
            m_gds, _ = date_guard_deficits(cur_date)
            for gd_code in m_gds:
                if gd_code in taken_guards_by_date[cur_date]:
                    continue
                direct = [
                    (_score_standalone_gd(doc, cur_date, gd_code), doc)
                    for doc in standalone_gd_docs
                    if _can_place_standalone_gd(doc, cur_date, gd_code, enforce_budget=True)
                ]
                if direct:
                    direct.sort(key=lambda item: item[0])
                    chosen = direct[0][1]
                    record_assignment(chosen, cur_date, gd_code)
                    placed_standalone_gds.append((chosen, cur_date, gd_code))
                    continue

                # 1) Try relocating an existing placed standalone GD* to cur_date while receiver takes old slot
                moved_gd = False
                for idx, (donor, old_d, old_c) in enumerate(list(placed_standalone_gds)):
                    if (
                        (donor.id, old_d) in pre_existing_keys
                        or (donor.id, old_d) in protected_group_keys
                        or (donor.id, old_d) in protected_boundary_keys
                        or assignments_by_user[donor.id].get(old_d) != old_c
                    ):
                        continue
                    remove_assignment(donor, old_d)
                    if _can_place_standalone_gd(donor, cur_date, gd_code, enforce_budget=False):
                        recv_cands = [
                            (_score_standalone_gd(r, old_d, old_c), r)
                            for r in standalone_gd_docs
                            if r.id != donor.id
                            and _can_place_standalone_gd(r, old_d, old_c, enforce_budget=True)
                        ]
                        if recv_cands:
                            recv_cands.sort(key=lambda item: item[0])
                            recv = recv_cands[0][1]
                            placed_standalone_gds.pop(idx)
                            record_assignment(recv, old_d, old_c)
                            record_assignment(donor, cur_date, gd_code)
                            placed_standalone_gds.append((recv, old_d, old_c))
                            placed_standalone_gds.append((donor, cur_date, gd_code))
                            moved_gd = True
                            break
                    record_assignment(donor, old_d, old_c)
                if moved_gd:
                    continue

                # 2) Try handing off a pair from placed_pair_history to a receiver so donor covers cur_date gd_code
                for idx, (donor, gd_d, gd_c, gn_d, gn_c) in enumerate(list(placed_pair_history)):
                    if (
                        (donor.id, gd_d) in pre_existing_keys
                        or (donor.id, gn_d) in pre_existing_keys
                        or (donor.id, gd_d) in protected_group_keys
                        or (donor.id, gn_d) in protected_group_keys
                        or (donor.id, gd_d) in protected_boundary_keys
                        or (donor.id, gn_d) in protected_boundary_keys
                        or assignments_by_user[donor.id].get(gd_d) != gd_c
                        or assignments_by_user[donor.id].get(gn_d) != gn_c
                    ):
                        continue
                    remove_assignment(donor, gd_d)
                    remove_assignment(donor, gn_d)
                    if can_assign(donor, cur_date, gd_code) and quota_weekday_capacity_ok(
                        donor, cur_date, gd_code
                    ):
                        recv_cands = [
                            (
                                (guard_gd_count(r.id), hours_by_user[r.id], doc_tie(r.id)),
                                r,
                            )
                            for r in pair_pool_docs
                            if r.id != donor.id
                            and can_assign_guard_pair(r, gd_d, gd_c, gn_d, gn_c, enforce_budget=True)
                        ]
                        if recv_cands:
                            recv_cands.sort(key=lambda item: item[0])
                            recv = recv_cands[0][1]
                            place_guard_pair(recv, gd_d, gd_c, gn_d, gn_c)
                            if budget_allows_delta(donor.id, net_hour_delta(donor.id, cur_date, gd_code)):
                                placed_pair_history.pop(idx)
                                record_assignment(donor, cur_date, gd_code)
                                placed_standalone_gds.append((donor, cur_date, gd_code))
                                break
                            remove_assignment(recv, gd_d)
                            remove_assignment(recv, gn_d)
                    record_assignment(donor, gd_d, gd_c)
                    record_assignment(donor, gn_d, gn_c)

    # 2) For any remaining last_day GD* deficits, assign standalone last_day GD* to an eligible
    #    dual-guard doctor (allowing odd 3 GD / 2 GN etc. with GD* on last_day -> next month 1st GN*)
    #    when overall guard budget permits completing daily guards (do not starve scarce 10-doc mornings).
    m_last_gds_solo, _ = date_guard_deficits(last_day)
    all_prev_days_guards_complete = all(
        not date_guard_deficits(d)[0] and not date_guard_deficits(d)[1] for d in all_dates[:-1]
    )
    if m_last_gds_solo and (
        allow_extra_guard_pairs
        or (all_prev_days_guards_complete and available_guard_budget() >= len(m_last_gds_solo) * 12)
    ):
        for gd_code in m_last_gds_solo:
            if gd_code in taken_guards_by_date[last_day]:
                continue
            solo_cands = []
            for doc in pair_pool_docs:
                gd_c = guard_gd_count(doc.id)
                gn_c = guard_gn_count(doc.id)
                if gd_c > gn_c:
                    continue
                if not can_assign(doc, last_day, gd_code):
                    continue
                delta = net_hour_delta(doc.id, last_day, gd_code)
                if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, gd_code) > target_hours[doc.id]:
                    continue
                if not budget_allows_delta(doc.id, delta):
                    continue
                if not quota_weekday_capacity_ok(doc, last_day, gd_code):
                    continue
                if not morning_headcount_ok_after_guard(doc.id, last_day, gd_code):
                    continue
                tier = (
                    0
                    if doc.id in full_unrestricted_ids
                    else (1 if doc.id in unrestricted_guard_ids else 2)
                )
                rebalance_prio = 0 if gd_c < gn_c else 1
                needs_odd_guard = (
                    0
                    if (
                        doc.profile_rule
                        and not doc.profile_rule.whole_week
                        and gd_c == gn_c
                        and (target_hours[doc.id] - hours_by_user[doc.id] - 6 * _open_work_days_count(doc)) % 12 == 6
                    )
                    else 1
                )
                sun_hits = len(sundays_worked[doc.id]) if last_day.weekday() == 6 else 0
                hol_hits = len(holidays_worked[doc.id]) if last_day in holidays_set else 0
                solo_score = (
                    rebalance_prio,
                    needs_odd_guard,
                    gd_c,
                    tier,
                    sun_hits,
                    hol_hits,
                    hours_by_user[doc.id],
                    doc_date_jitter(doc.id, last_day.day),
                )
                solo_cands.append((solo_score, doc))
            if solo_cands:
                solo_cands.sort(key=lambda item: item[0])
                record_assignment(solo_cands[0][1], last_day, gd_code)

    # Now let restricted docs fill any still-open last_day deficit if needed
    m_last_gds_after, m_last_gns_after = date_guard_deficits(last_day)
    for g_code in m_last_gns_after + m_last_gds_after:
        _assign_restricted_slot(last_day, g_code)

    # Record any genuinely unfillable daily guard slots
    for cur_date in all_dates:
        m_gds, m_gns = date_guard_deficits(cur_date)
        for code in m_gds + m_gns:
            unfilled_slots.append(
                {"date": cur_date, "shift_code": code, "shift_name": f"Guardia {code}"}
            )

    # ------------------------------------------------------------------
    # Phase 2E: Weekly Guard De-clumping Swap
    # Spread paired (GD*, GN*) assignments across distinct ISO weeks whenever
    # mathematically possible without altering guard coverage, quotas, or holidays.
    # ------------------------------------------------------------------
    def _consec_sunday_hits(d_id: int, gd_d: date, gn_d: date) -> int:
        hits = 0
        for dt in (gd_d, gn_d):
            if dt.weekday() == 6:
                if (dt - timedelta(days=7)) in sundays_worked[d_id]:
                    hits += 1
                if (dt + timedelta(days=7)) in sundays_worked[d_id]:
                    hits += 1
        return hits

    def _collect_swappable_guard_pairs() -> list[tuple[User, date, str, date, str]]:
        pairs: list[tuple[User, date, str, date, str]] = []
        for doc in doctors:
            if (
                doc.id in part_time_doc_ids
                or doc.id not in dual_guard_ids
                or guard_pool_target(doc.id) > 0
                or _has_fixed_guard_quota(quota_maps[doc.id])
            ):
                continue
            dmap = assignments_by_user[doc.id]
            for d in all_dates[:-1]:
                gd_c = dmap.get(d)
                if gd_c not in WORK_DAY_SHIFTS or d in holidays_set:
                    continue
                nxt = d + timedelta(days=1)
                gn_c = dmap.get(nxt)
                if gn_c not in WORK_NIGHT_SHIFTS or nxt in holidays_set:
                    continue
                if (doc.id, d) in pre_existing_keys or (doc.id, nxt) in pre_existing_keys:
                    continue
                if (doc.id, d) in protected_group_keys or (doc.id, nxt) in protected_group_keys:
                    continue
                if (doc.id, d) in protected_boundary_keys or (doc.id, nxt) in protected_boundary_keys:
                    continue
                pairs.append((doc, d, gd_c, nxt, gn_c))
        return pairs

    def _sim_excess_after_pair_swap(
        doc_a_id: int,
        gd_a: date,
        gn_a: date,
        doc_b_id: int,
        gd_b: date,
        gn_b: date,
    ) -> int:
        def _sim_doc_excess(d_id: int, rem_gd: date, rem_gn: date, add_gd: date, add_gn: date) -> int:
            wk_gd: dict[tuple[int, int], int] = defaultdict(int)
            wk_gn: dict[tuple[int, int], int] = defaultdict(int)
            for dt in all_dates:
                wk = dt.isocalendar()[:2]
                c = assignments_by_user[d_id].get(dt)
                ec = extra_by_user[d_id].get(dt)
                if c in WORK_DAY_SHIFTS and dt != rem_gd:
                    wk_gd[wk] += 1
                if (c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS) and dt != rem_gn:
                    wk_gn[wk] += 1
            wk_gd[add_gd.isocalendar()[:2]] += 1
            wk_gn[add_gn.isocalendar()[:2]] += 1
            return sum(max(0, n - 1) for n in wk_gd.values()) + sum(
                max(0, n - 1) for n in wk_gn.values()
            )

        return _sim_doc_excess(doc_a_id, gd_a, gn_a, gd_b, gn_b) + _sim_doc_excess(
            doc_b_id, gd_b, gn_b, gd_a, gn_a
        )

    for allow_consec_sun in (False, True):
        for _ in range(60):
            swapped_2e = False
            live_pairs = _collect_swappable_guard_pairs()
            for idx_a, (doc_a, gd_a, gd_ca, gn_a, gn_ca) in enumerate(live_pairs):
                if (
                    assignments_by_user[doc_a.id].get(gd_a) != gd_ca
                    or assignments_by_user[doc_a.id].get(gn_a) != gn_ca
                ):
                    continue
                if week_gd_count(doc_a.id, gd_a) <= 1 and week_gn_count(doc_a.id, gn_a) <= 1:
                    continue

                wks_a = {gd_a.isocalendar()[:2], gn_a.isocalendar()[:2]}
                # 2E-Swap: trade pair between two doctors when both reduce total weekly excess
                for idx_b, (doc_b, gd_b, gd_cb, gn_b, gn_cb) in enumerate(live_pairs):
                    if idx_a == idx_b or doc_b.id == doc_a.id:
                        continue
                    if (
                        assignments_by_user[doc_b.id].get(gd_b) != gd_cb
                        or assignments_by_user[doc_b.id].get(gn_b) != gn_cb
                    ):
                        continue
                    wks_b = {gd_b.isocalendar()[:2], gn_b.isocalendar()[:2]}
                    if wks_a == wks_b:
                        continue
                    if (
                        (gd_b not in (gd_a, gn_a) and assignments_by_user[doc_a.id].get(gd_b) is not None)
                        or (gn_b not in (gd_a, gn_a) and assignments_by_user[doc_a.id].get(gn_b) is not None)
                        or (gd_a not in (gd_b, gn_b) and assignments_by_user[doc_b.id].get(gd_a) is not None)
                        or (gn_a not in (gd_b, gn_b) and assignments_by_user[doc_b.id].get(gn_a) is not None)
                    ):
                        continue

                    old_excess = doc_weekly_guard_excess(doc_a.id) + doc_weekly_guard_excess(doc_b.id)
                    if _sim_excess_after_pair_swap(doc_a.id, gd_a, gn_a, doc_b.id, gd_b, gn_b) >= old_excess:
                        continue
                    old_cs = _consec_sunday_hits(doc_a.id, gd_a, gn_a) + _consec_sunday_hits(
                        doc_b.id, gd_b, gn_b
                    )

                    remove_assignment(doc_a, gd_a)
                    remove_assignment(doc_a, gn_a)
                    remove_assignment(doc_b, gd_b)
                    remove_assignment(doc_b, gn_b)

                    accepted = False
                    if (
                        can_assign_guard_pair(doc_a, gd_b, gd_cb, gn_b, gn_cb, enforce_budget=False)
                        and quota_weekday_capacity_ok(doc_a, gd_b, gd_cb, extra_blocked={gn_b})
                        and quota_weekday_capacity_ok(doc_a, gn_b, gn_cb)
                        and morning_headcount_ok_after_guard(doc_a.id, gd_b, gd_cb)
                        and morning_headcount_ok_after_guard(doc_a.id, gn_b, gn_cb)
                    ):
                        record_assignment(doc_a, gd_b, gd_cb)
                        record_assignment(doc_a, gn_b, gn_cb)
                        if (
                            can_assign_guard_pair(doc_b, gd_a, gd_ca, gn_a, gn_ca, enforce_budget=False)
                            and quota_weekday_capacity_ok(doc_b, gd_a, gd_ca, extra_blocked={gn_a})
                            and quota_weekday_capacity_ok(doc_b, gn_a, gn_ca)
                            and morning_headcount_ok_after_guard(doc_b.id, gd_a, gd_ca)
                            and morning_headcount_ok_after_guard(doc_b.id, gn_a, gn_ca)
                        ):
                            record_assignment(doc_b, gd_a, gd_ca)
                            record_assignment(doc_b, gn_a, gn_ca)
                            new_excess = doc_weekly_guard_excess(doc_a.id) + doc_weekly_guard_excess(
                                doc_b.id
                            )
                            new_cs = _consec_sunday_hits(doc_a.id, gd_b, gn_b) + _consec_sunday_hits(
                                doc_b.id, gd_a, gn_a
                            )
                            sun_ok = (
                                (new_cs <= old_cs)
                                if not allow_consec_sun
                                else (
                                    len(sundays) < 2
                                    or (
                                        len(sundays_worked[doc_a.id]) < len(sundays)
                                        and len(sundays_worked[doc_b.id]) < len(sundays)
                                    )
                                )
                            )
                            if new_excess < old_excess and sun_ok:
                                accepted = True
                                swapped_2e = True
                            else:
                                remove_assignment(doc_b, gd_a)
                                remove_assignment(doc_b, gn_a)
                        if not accepted:
                            remove_assignment(doc_a, gd_b)
                            remove_assignment(doc_a, gn_b)

                    if not accepted:
                        record_assignment(doc_a, gd_a, gd_ca)
                        record_assignment(doc_a, gn_a, gn_ca)
                        record_assignment(doc_b, gd_b, gd_cb)
                        record_assignment(doc_b, gn_b, gn_cb)
                    else:
                        break
                if swapped_2e:
                    break

                # 2E-Transfer: move an extra-in-week pair from doc_a to an eligible doc_b with 0 in those weeks
                if (
                    (doc_a.profile_rule and not doc_a.profile_rule.whole_week)
                    or (hours_by_user[doc_a.id] - 24 + (_open_work_days_count(doc_a) + 2) * 6 < target_hours[doc_a.id])
                ):
                    continue
                cand_recipients = sorted(
                    [
                        d
                        for d in doctors
                        if d.id != doc_a.id
                        and d.id in dual_guard_ids
                        and d.id not in part_time_doc_ids
                        and guard_pool_target(d.id) == 0
                        and not _has_fixed_guard_quota(quota_maps[d.id])
                        and guard_gd_count(d.id) < guard_gd_count(doc_a.id)
                        and week_gd_count(d.id, gd_a) == 0
                        and week_gn_count(d.id, gn_a) == 0
                        and assignments_by_user[d.id].get(gd_a) is None
                        and assignments_by_user[d.id].get(gn_a) is None
                        and hours_by_user[d.id] + 24 + unmet_quota_hours(d.id) <= target_hours[d.id]
                    ],
                    key=lambda d: (guard_gd_count(d.id), hours_by_user[d.id], doc_tie(d.id)),
                )
                if cand_recipients:
                    old_cs_a = _consec_sunday_hits(doc_a.id, gd_a, gn_a)
                    remove_assignment(doc_a, gd_a)
                    remove_assignment(doc_a, gn_a)
                    transferred = False
                    for doc_b in cand_recipients:
                        sun_ok_b = (
                            (_consec_sunday_hits(doc_b.id, gd_a, gn_a) <= old_cs_a)
                            if not allow_consec_sun
                            else (
                                len(sundays) < 2
                                or (
                                    len(sundays_worked[doc_b.id])
                                    + (1 if (gd_a.weekday() == 6 or gn_a.weekday() == 6) else 0)
                                )
                                < len(sundays)
                            )
                        )
                        if (
                            can_assign_guard_pair(doc_b, gd_a, gd_ca, gn_a, gn_ca, enforce_budget=False)
                            and quota_weekday_capacity_ok(doc_b, gd_a, gd_ca, extra_blocked={gn_a})
                            and quota_weekday_capacity_ok(doc_b, gn_a, gn_ca)
                            and morning_headcount_ok_after_guard(doc_b.id, gd_a, gd_ca)
                            and morning_headcount_ok_after_guard(doc_b.id, gn_a, gn_ca)
                            and sun_ok_b
                        ):
                            record_assignment(doc_b, gd_a, gd_ca)
                            record_assignment(doc_b, gn_a, gn_ca)
                            transferred = True
                            swapped_2e = True
                            break
                    if not transferred:
                        record_assignment(doc_a, gd_a, gd_ca)
                        record_assignment(doc_a, gn_a, gn_ca)
                    else:
                        break
                if swapped_2e:
                    break

                # 2E-Unblock: if a recipient doc_b has 0 in gd_a's week but is blocked only by
                # Sunday limit or a same-week GN in gn_a's week, swap doc_b's blocking pair with a doc_c
                # (preserving <= old_excess for doc_b & doc_c), then transfer (gd_a, gn_a) -> doc_b.
                unblocked_2e = False
                is_sun_pair_a = gd_a.weekday() == 6 or gn_a.weekday() == 6
                unblock_b_cands = sorted(
                    [
                        d
                        for d in doctors
                        if d.id != doc_a.id
                        and d.id in dual_guard_ids
                        and d.id not in part_time_doc_ids
                        and guard_pool_target(d.id) == 0
                        and not _has_fixed_guard_quota(quota_maps[d.id])
                        and guard_gd_count(d.id) < guard_gd_count(doc_a.id)
                        and guard_gd_count(d.id) < 5
                        and week_gd_count(d.id, gd_a) == 0
                        and assignments_by_user[d.id].get(gd_a) is None
                        and assignments_by_user[d.id].get(gn_a) is None
                        and hours_by_user[d.id] + 24 + unmet_quota_hours(d.id) <= target_hours[d.id]
                    ],
                    key=lambda d: (guard_gd_count(d.id), hours_by_user[d.id], doc_tie(d.id)),
                )
                for doc_b in unblock_b_cands:
                    need_wk_gn_clear = week_gn_count(doc_b.id, gn_a) > 0
                    need_sun_clear = (
                        is_sun_pair_a
                        and len(sundays) >= 2
                        and len(sundays_worked[doc_b.id]) >= len(sundays) - 1
                    )
                    if not need_wk_gn_clear and not need_sun_clear:
                        continue
                    b_block_pairs = [
                        p
                        for p in live_pairs
                        if p[0].id == doc_b.id
                        and assignments_by_user[doc_b.id].get(p[1]) == p[2]
                        and assignments_by_user[doc_b.id].get(p[3]) == p[4]
                        and (
                            (need_wk_gn_clear and (p[1].isocalendar()[:2] == gn_a.isocalendar()[:2] or p[3].isocalendar()[:2] == gn_a.isocalendar()[:2]))
                            or (not need_wk_gn_clear and need_sun_clear and (p[1].weekday() == 6 or p[3].weekday() == 6))
                        )
                    ]
                    for _, gd_b, gd_cb, gn_b, gn_cb in b_block_pairs:
                        for doc_c, gd_c, gd_cc, gn_c, gn_cc in live_pairs:
                            if doc_c.id in (doc_a.id, doc_b.id):
                                continue
                            if (
                                assignments_by_user[doc_c.id].get(gd_c) != gd_cc
                                or assignments_by_user[doc_c.id].get(gn_c) != gn_cc
                            ):
                                continue
                            if (
                                assignments_by_user[doc_b.id].get(gd_c) is not None
                                or assignments_by_user[doc_b.id].get(gn_c) is not None
                                or assignments_by_user[doc_c.id].get(gd_b) is not None
                                or assignments_by_user[doc_c.id].get(gn_b) is not None
                            ):
                                continue
                            if gd_c.isocalendar()[:2] == gd_a.isocalendar()[:2] or gn_c.isocalendar()[:2] == gn_a.isocalendar()[:2]:
                                continue
                            old_ex_b = doc_weekly_guard_excess(doc_b.id)
                            old_ex_c = doc_weekly_guard_excess(doc_c.id)
                            old_ex_bc = old_ex_b + old_ex_c
                            if _sim_excess_after_pair_swap(doc_b.id, gd_b, gn_b, doc_c.id, gd_c, gn_c) > old_ex_bc:
                                continue
                            old_cs_bc = _consec_sunday_hits(doc_b.id, gd_b, gn_b) + _consec_sunday_hits(
                                doc_c.id, gd_c, gn_c
                            )
                            remove_assignment(doc_a, gd_a)
                            remove_assignment(doc_a, gn_a)
                            remove_assignment(doc_b, gd_b)
                            remove_assignment(doc_b, gn_b)
                            remove_assignment(doc_c, gd_c)
                            remove_assignment(doc_c, gn_c)
                            ok_3way = False
                            if (
                                can_assign_guard_pair(doc_b, gd_c, gd_cc, gn_c, gn_cc, enforce_budget=False)
                                and quota_weekday_capacity_ok(doc_b, gd_c, gd_cc, extra_blocked={gn_c})
                                and quota_weekday_capacity_ok(doc_b, gn_c, gn_cc)
                                and morning_headcount_ok_after_guard(doc_b.id, gd_c, gd_cc)
                                and morning_headcount_ok_after_guard(doc_b.id, gn_c, gn_cc)
                                and can_assign_guard_pair(doc_c, gd_b, gd_cb, gn_b, gn_cb, enforce_budget=False)
                                and quota_weekday_capacity_ok(doc_c, gd_b, gd_cb, extra_blocked={gn_b})
                                and quota_weekday_capacity_ok(doc_c, gn_b, gn_cb)
                                and morning_headcount_ok_after_guard(doc_c.id, gd_b, gd_cb)
                                and morning_headcount_ok_after_guard(doc_c.id, gn_b, gn_cb)
                            ):
                                record_assignment(doc_b, gd_c, gd_cc)
                                record_assignment(doc_b, gn_c, gn_cc)
                                record_assignment(doc_c, gd_b, gd_cb)
                                record_assignment(doc_c, gn_b, gn_cb)
                                sun_ok_bc = (
                                    (_consec_sunday_hits(doc_b.id, gd_c, gn_c) + _consec_sunday_hits(doc_c.id, gd_b, gn_b) <= old_cs_bc)
                                    if not allow_consec_sun
                                    else (
                                        len(sundays) < 2
                                        or (
                                            len(sundays_worked[doc_b.id]) < len(sundays)
                                            and len(sundays_worked[doc_c.id]) < len(sundays)
                                        )
                                    )
                                )
                                sun_ok_b_new = (
                                    (_consec_sunday_hits(doc_b.id, gd_a, gn_a) <= 0)
                                    if not allow_consec_sun
                                    else (
                                        len(sundays) < 2
                                        or (
                                            len(sundays_worked[doc_b.id])
                                            + (1 if is_sun_pair_a else 0)
                                        )
                                        < len(sundays)
                                    )
                                )
                                if (
                                    sun_ok_bc
                                    and sun_ok_b_new
                                    and doc_weekly_guard_excess(doc_b.id) <= old_ex_b
                                    and doc_weekly_guard_excess(doc_c.id) <= old_ex_c
                                    and week_gd_count(doc_b.id, gd_a) == 0
                                    and week_gn_count(doc_b.id, gn_a) == 0
                                    and can_assign_guard_pair(doc_b, gd_a, gd_ca, gn_a, gn_ca, enforce_budget=False)
                                    and quota_weekday_capacity_ok(doc_b, gd_a, gd_ca, extra_blocked={gn_a})
                                    and quota_weekday_capacity_ok(doc_b, gn_a, gn_ca)
                                    and morning_headcount_ok_after_guard(doc_b.id, gd_a, gd_ca)
                                    and morning_headcount_ok_after_guard(doc_b.id, gn_a, gn_ca)
                                ):
                                    record_assignment(doc_b, gd_a, gd_ca)
                                    record_assignment(doc_b, gn_a, gn_ca)
                                    ok_3way = True
                                    unblocked_2e = True
                                    swapped_2e = True
                                if not ok_3way:
                                    remove_assignment(doc_b, gd_c)
                                    remove_assignment(doc_b, gn_c)
                                    remove_assignment(doc_c, gd_b)
                                    remove_assignment(doc_c, gn_b)
                            if not ok_3way:
                                record_assignment(doc_a, gd_a, gd_ca)
                                record_assignment(doc_a, gn_a, gn_ca)
                                record_assignment(doc_b, gd_b, gd_cb)
                                record_assignment(doc_b, gn_b, gn_cb)
                                record_assignment(doc_c, gd_c, gd_cc)
                                record_assignment(doc_c, gn_c, gn_cc)
                            else:
                                break
                        if unblocked_2e:
                            break
                    if unblocked_2e:
                        break
                if swapped_2e:
                    break
            if not swapped_2e:
                break

    # ------------------------------------------------------------------
    # Phase 2E.2: Strict Weekly Guard Cap Enforcement (<= 1 GD*, <= 1 GN* / ISO week)
    # After Phase 2E global de-clumping, enable hard weekly guard caps for all subsequent
    # phases and trim any leftover excess non-part-time guards (removing full pairs on
    # Night-capable doctors so GD* -> GN* remains intact).
    # ------------------------------------------------------------------
    enforce_weekly_now = True
    month_iso_weeks = len({d.isocalendar()[:2] for d in all_dates})
    protected_weekly_keys = pre_existing_keys | protected_group_keys | protected_boundary_keys
    for doc in doctors:
        if doc.id in part_time_doc_ids:
            continue
        q_doc = quota_maps[doc.id]
        explicit_gd_days = sum(
            q_doc[qc].target_days
            for qc in WORK_DAY_SHIFTS
            if q_doc.get(qc) is not None
            and q_doc[qc].can_work
            and q_doc[qc].target_days
            and q_doc[qc].target_days > 0
        )
        explicit_gn_days = sum(
            q_doc[qc].target_days
            for qc in WORK_NIGHT_SHIFTS
            if q_doc.get(qc) is not None
            and q_doc[qc].can_work
            and q_doc[qc].target_days
            and q_doc[qc].target_days > 0
        )
        any_gd_en = any(q_doc.get(qc) is None or q_doc[qc].can_work for qc in WORK_DAY_SHIFTS)
        any_gn_en = any(q_doc.get(qc) is None or q_doc[qc].can_work for qc in WORK_NIGHT_SHIFTS)
        pool_g = guard_pool_target(doc.id)
        gd_quota_exceeds = (explicit_gd_days > month_iso_weeks) or bool(
            pool_g and not any_gn_en and pool_g > month_iso_weeks
        )
        gn_quota_exceeds = (explicit_gn_days > month_iso_weeks) or bool(
            pool_g and not any_gd_en and pool_g > month_iso_weeks
        )
        if gd_quota_exceeds and gn_quota_exceeds:
            continue

        while True:
            wk_gd_dates: dict[tuple[int, int], list[date]] = defaultdict(list)
            wk_gn_dates: dict[tuple[int, int], list[date]] = defaultdict(list)
            for dt in all_dates:
                c = assignments_by_user[doc.id].get(dt)
                ec = extra_by_user[doc.id].get(dt)
                wk = dt.isocalendar()[:2]
                if c in WORK_DAY_SHIFTS:
                    wk_gd_dates[wk].append(dt)
                if c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS:
                    wk_gn_dates[wk].append(dt)

            excess_gd_wks = (
                set() if gd_quota_exceeds else {wk for wk, ds in wk_gd_dates.items() if len(ds) > 1}
            )
            excess_gn_wks = (
                set() if gn_quota_exceeds else {wk for wk, ds in wk_gn_dates.items() if len(ds) > 1}
            )
            if not excess_gd_wks and not excess_gn_wks:
                break

            trim_cands: list[tuple[tuple, list[date]]] = []
            seen_rem_sets: set[tuple[date, ...]] = set()
            for dt in all_dates:
                wk = dt.isocalendar()[:2]
                c = assignments_by_user[doc.id].get(dt)
                if c is None:
                    continue
                is_gd_ex = c in WORK_DAY_SHIFTS and wk in excess_gd_wks
                is_gn_ex = c in WORK_NIGHT_SHIFTS and wk in excess_gn_wks
                if not is_gd_ex and not is_gn_ex:
                    continue

                rem_dates: list[date] = []
                gd_ref_c = c if c in WORK_DAY_SHIFTS else None
                if is_gd_ex:
                    nxt = dt + timedelta(days=1)
                    if (
                        doc.id in can_work_gn_ids
                        and nxt <= last_day
                        and assignments_by_user[doc.id].get(nxt) in WORK_NIGHT_SHIFTS
                    ):
                        rem_dates = [dt, nxt]
                    else:
                        rem_dates = [dt]
                else:
                    prv = dt - timedelta(days=1)
                    prv_c = assignments_by_user[doc.id].get(prv)
                    if prv >= first_day and prv_c in WORK_DAY_SHIFTS:
                        rem_dates = [prv, dt]
                        gd_ref_c = prv_c
                    else:
                        rem_dates = [dt]

                key_tuple = tuple(rem_dates)
                if key_tuple in seen_rem_sets:
                    continue
                seen_rem_sets.add(key_tuple)
                if any((doc.id, rd) in protected_weekly_keys for rd in rem_dates):
                    continue

                drops_below_min = 0
                for rd in rem_dates:
                    rc = assignments_by_user[doc.id].get(rd)
                    if rc in WORK_DAY_SHIFTS:
                        cur_gd = sum(1 for x in taken_guards_by_date[rd] if x in WORK_DAY_SHIFTS)
                        if cur_gd <= MIN_GD_DAILY:
                            drops_below_min = 1
                    elif rc in WORK_NIGHT_SHIFTS:
                        cur_gn = sum(1 for x in taken_guards_by_date[rd] if x in WORK_NIGHT_SHIFTS)
                        if cur_gn <= MIN_GN_DAILY:
                            drops_below_min = 1
                if use_standalone_3rd_gd_mode and drops_below_min:
                    continue
                reduces_both = (
                    1
                    if (
                        len(rem_dates) == 2
                        and rem_dates[0].isocalendar()[:2] in excess_gd_wks
                        and rem_dates[1].isocalendar()[:2] in excess_gn_wks
                    )
                    else 0
                )
                hol_hit = 1 if any(rd in holidays_set for rd in rem_dates) else 0
                taken_tot = sum(len(taken_guards_by_date[rd]) for rd in rem_dates)
                sc = (
                    drops_below_min,
                    -reduces_both,
                    hol_hit,
                    0 if gd_ref_c == "GD2" else 1,
                    -taken_tot,
                    rem_dates[0].day,
                )
                trim_cands.append((sc, rem_dates))

            if not trim_cands:
                break
            trim_cands.sort(key=lambda item: item[0])
            for rd in trim_cands[0][1]:
                remove_assignment(doc, rd, restore_holiday_f=True)

    # ------------------------------------------------------------------
    # Phase 2E.3: Post-Trim Weekly-Compliant Guard Pair Refill
    # Closes any open (GD*, next-day GN*) deficit created by Phase 2E.2
    # using doctors with 0 guards in that week under enforce_weekly_now=True.
    # ------------------------------------------------------------------
    if allow_extra_guard_pairs:
        for _ in range(2):
            refilled_2e3 = False
            for cur_date in all_dates[:-1]:
                if not can_complete_all_guards and available_guard_budget() < 36:
                    break
                m_gds, _ = date_guard_deficits(cur_date)
                nxt = cur_date + timedelta(days=1)
                for gd_code in m_gds:
                    if gd_code in taken_guards_by_date[cur_date]:
                        continue
                    if not can_complete_all_guards and available_guard_budget() < 36:
                        break
                    gn_pref = gd_code.replace("D", "N")
                    gn_opts = [gn_pref] + [c for c in ("GN", "GN1", "GN2") if c != gn_pref]
                    open_gns = [c for c in gn_opts if c not in taken_guards_by_date[nxt]]
                    if not open_gns:
                        continue
                    refill_cands = []
                    for gn_code in open_gns:
                        for doc in pair_pool_docs:
                            if can_assign_guard_pair(doc, cur_date, gd_code, nxt, gn_code):
                                refill_cands.append(
                                    (doc_pair_score(doc, cur_date, gd_code, nxt, gn_code), doc, gn_code)
                                )
                    if refill_cands:
                        refill_cands.sort(key=lambda item: item[0])
                        _, chosen_doc, chosen_gn = refill_cands[0]
                        place_guard_pair(chosen_doc, cur_date, gd_code, nxt, chosen_gn)
                        refilled_2e3 = True
                        continue

                    # 1-step donor hand-off fallback under enforce_weekly_now=True
                    donor_pairs: list[tuple[User, date, str, date, str]] = []
                    for p_doc in pair_pool_docs:
                        pmap = assignments_by_user[p_doc.id]
                        for d_cand in all_dates[:-1]:
                            if d_cand == cur_date:
                                continue
                            c_gd = pmap.get(d_cand)
                            if c_gd not in WORK_DAY_SHIFTS:
                                continue
                            d_gn = d_cand + timedelta(days=1)
                            c_gn = pmap.get(d_gn)
                            if c_gn not in WORK_NIGHT_SHIFTS:
                                continue
                            if (p_doc.id, d_cand) in protected_weekly_keys or (
                                p_doc.id,
                                d_gn,
                            ) in protected_weekly_keys:
                                continue
                            donor_pairs.append((p_doc, d_cand, c_gd, d_gn, c_gn))

                    repaired_2e3 = False
                    for donor, gd_d, gd_c, gn_d, gn_c in donor_pairs:
                        if (
                            assignments_by_user[donor.id].get(gd_d) != gd_c
                            or assignments_by_user[donor.id].get(gn_d) != gn_c
                        ):
                            continue
                        remove_assignment(donor, gd_d)
                        remove_assignment(donor, gn_d)
                        chosen_gn_donor = None
                        for gn_code in open_gns:
                            if can_assign_guard_pair(
                                donor, cur_date, gd_code, nxt, gn_code, enforce_budget=False
                            ):
                                chosen_gn_donor = gn_code
                                break
                        if chosen_gn_donor is not None:
                            recv_cands = [
                                (
                                    doc_pair_score(r, gd_d, gd_c, gn_d, gn_c),
                                    r,
                                )
                                for r in pair_pool_docs
                                if r.id != donor.id
                                and can_assign_guard_pair(
                                    r, gd_d, gd_c, gn_d, gn_c, enforce_budget=True
                                )
                            ]
                            if recv_cands:
                                recv_cands.sort(key=lambda item: item[0])
                                receiver = recv_cands[0][1]
                                place_guard_pair(receiver, gd_d, gd_c, gn_d, gn_c)
                                place_guard_pair(donor, cur_date, gd_code, nxt, chosen_gn_donor)
                                repaired_2e3 = True
                                refilled_2e3 = True
                                break
                        record_assignment(donor, gd_d, gd_c)
                        record_assignment(donor, gn_d, gn_c)
            if not refilled_2e3:
                break

    # ------------------------------------------------------------------
    # Phase 2E.4: Unrestricted Guard-Count Balance
    # Ensures fully unrestricted doctors (without unavailabilities/birthday F/O) stay
    # within max(GD*) - min(GD*) <= 1 under strict enforce_weekly_now=True.
    # ------------------------------------------------------------------
    bal_docs = [
        d
        for d in doctors
        if d.id in full_unrestricted_ids
        and not unavail_by_user[d.id]
        and not (d.birth_date and d.no_birthday)
    ]
    while len(bal_docs) >= 2:
        gd_cnts = {d.id: guard_gd_count(d.id) for d in bal_docs}
        hi = max(gd_cnts.values())
        lo = min(gd_cnts.values())
        if hi - lo <= 1:
            break
        hi_docs = [d for d in bal_docs if gd_cnts[d.id] == hi]
        lo_docs = [d for d in bal_docs if gd_cnts[d.id] == lo]
        transferred_2e4 = False
        for h_doc in hi_docs:
            h_map = assignments_by_user[h_doc.id]
            for gd_d in all_dates[:-1]:
                if gd_d in holidays_set:
                    continue
                gd_c = h_map.get(gd_d)
                if gd_c not in WORK_DAY_SHIFTS:
                    continue
                gn_d = gd_d + timedelta(days=1)
                if gn_d in holidays_set:
                    continue
                gn_c = h_map.get(gn_d)
                if gn_c not in WORK_NIGHT_SHIFTS:
                    continue
                if (h_doc.id, gd_d) in protected_weekly_keys or (
                    h_doc.id,
                    gn_d,
                ) in protected_weekly_keys:
                    continue
                remove_assignment(h_doc, gd_d)
                remove_assignment(h_doc, gn_d)
                chosen_lo = next(
                    (
                        l_doc
                        for l_doc in lo_docs
                        if can_assign_guard_pair(
                            l_doc, gd_d, gd_c, gn_d, gn_c, enforce_budget=False
                        )
                    ),
                    None,
                )
                if chosen_lo is not None:
                    place_guard_pair(chosen_lo, gd_d, gd_c, gn_d, gn_c)
                    transferred_2e4 = True
                    break
                record_assignment(h_doc, gd_d, gd_c)
                record_assignment(h_doc, gn_d, gn_c)
            if transferred_2e4:
                break
        if not transferred_2e4:
            break

    # ------------------------------------------------------------------
    # Phase 2F: Mon-Sat Vacation Boundary Shifts (day before V start / day after V end)
    # Ensures every doctor with Vacaciones works on start-1 and end+1 (when eligible in-month).
    # ------------------------------------------------------------------
    for doc in doctors:
        if not vacation_boundary_dates_by_user[doc.id]:
            continue
        for b_day in sorted(vacation_boundary_dates_by_user[doc.id]):
            cur_val = assignments_by_user[doc.id].get(b_day)
            if cur_val is not None and cur_val != "F":
                protected_boundary_keys.add((doc.id, b_day))
                continue
            if b_day not in mon_sat_dates_set or not has_6h_map[doc.id]:
                continue

            req_on_b = set(mandatory_morning_codes_for_date(b_day))
            best_m = None
            best_m_score = None
            for relax_cap in (False, True):
                if relax_cap and not (
                    doc.id in shortfall_eligible_ids and hours_by_user[doc.id] < target_hours[doc.id]
                ):
                    continue
                for m_code in WORK_MORNING_SHIFTS:
                    if not is_slot_available(doc.id, b_day):
                        continue
                    delta = net_hour_delta(doc.id, b_day, m_code)
                    if not relax_cap and hours_by_user[doc.id] + delta > target_hours[doc.id]:
                        continue
                    if not relax_cap and hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, m_code) > target_hours[doc.id]:
                        continue
                    res_v = validate_assignment(
                        user=doc,
                        target_date=b_day,
                        shift_code=m_code,
                        existing_assignments_by_date=assignments_by_user[doc.id],
                        holidays_set=holidays_set,
                        unavailabilities=unavail_by_user[doc.id],
                        other_assigned_codes_on_date=taken_guards_by_date[b_day],
                        existing_extra_by_date=extra_by_user[doc.id],
                    )
                    if res_v["errors"] or not quota_weekday_capacity_ok(doc, b_day, m_code):
                        continue
                    m_cnt = _morning_count_on_date(b_day, m_code)
                    sc = (
                        0 if m_cnt < 2 else 1,
                        0 if (m_code in req_on_b and m_code not in assigned_codes_by_date[b_day]) else 1,
                        m_cnt,
                        quota_priority(doc, m_code),
                        shift_counts[doc.id][m_code],
                    )
                    if best_m_score is None or sc < best_m_score:
                        best_m_score = sc
                        best_m = m_code
                if best_m is not None:
                    break
            if best_m is not None:
                record_assignment(doc, b_day, best_m)
                protected_boundary_keys.add((doc.id, b_day))

    # Pre-Phase 3: Place needed (GD*, GN*) pairs for day-restricted dual-guard doctors whose
    # remaining hours cannot be covered by 6h morning shifts alone (before Phase 3/4 mornings fill open weekdays).
    for doc in doctors:
        if (
            doc.id in single_day_rest_doc_ids
            or doc.id not in dual_guard_ids
            or not (doc.profile_rule and not doc.profile_rule.whole_week)
        ):
            continue
        while (
            (rem_pre := target_hours[doc.id] - hours_by_user[doc.id]) >= 24
            and rem_pre > _open_work_days_count(doc) * 6
        ):
            if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 > guard_pool_target(doc.id):
                break
            best_pre_pair = None
            best_pre_score = None
            for cur_date in all_dates[:-1]:
                nxt = cur_date + timedelta(days=1)
                for gd_c, gn_c in (("GD2", "GN2"), ("GD1", "GN1"), ("GD", "GN")):
                    if can_assign_guard_pair(doc, cur_date, gd_c, nxt, gn_c, enforce_budget=False):
                        sc = (
                            _night_workday_squeeze_penalty(doc, nxt, gn_c),
                            shift_counts[doc.id][gd_c] + shift_counts[doc.id][gn_c],
                            date_tie(doc.id, cur_date.day),
                        )
                        if best_pre_score is None or sc < best_pre_score:
                            best_pre_score = sc
                            best_pre_pair = (cur_date, gd_c, nxt, gn_c)
            if best_pre_pair is None:
                break
            place_guard_pair(doc, *best_pre_pair)

    # ------------------------------------------------------------------
    # Phase 3: Mandatory Mon-Sat Morning Shifts (CI, AC, UCI) & Mon-Fri CN
    # Cover CI/AC/UCI first across scarce dates, then mandatory Mon-Fri CN.
    # ------------------------------------------------------------------
    def _eligible_morning_pool_size(ms_d: date) -> int:
        cnt = 0
        for d in doctors:
            if not has_6h_map[d.id]:
                continue
            if _is_basic_morning_day(d, ms_d):
                cnt += 1
        return cnt

    scarce_first_mon_sat = sorted(
        mon_sat_dates,
        key=lambda d: (
            _eligible_morning_pool_size(d),
            0 if d.weekday() == 5 else 1,
            d.day,
        ),
    )
    scarce_first_mon_fri = sorted(
        mon_fri_dates,
        key=lambda d: (_eligible_morning_pool_size(d), d.day),
    )

    def _assign_mandatory_morning_slot(ms_date: date, code: str) -> None:
        if code in assigned_codes_by_date[ms_date]:
            return
        candidates = []
        for doc in doctors:
            if not can_assign(doc, ms_date, code):
                continue
            delta = net_hour_delta(doc.id, ms_date, code)
            if hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, code) > target_hours[doc.id]:
                continue
            if not quota_weekday_capacity_ok(doc, ms_date, code):
                continue
            allowed_cnt = len(doc.profile_rule.allowed_weekdays_set) if doc.profile_rule else 7
            prefer_restricted = 0 if doc.id not in unrestricted_guard_ids else 1
            nxt_ms = ms_date + timedelta(days=1)
            pre_gn_penalty = (
                1
                if (
                    doc.id in can_work_gn_ids
                    and (
                        assignments_by_user[doc.id].get(nxt_ms) in WORK_NIGHT_SHIFTS
                        or extra_by_user[doc.id].get(nxt_ms) in WORK_NIGHT_SHIFTS
                    )
                )
                else 0
            )
            left_g, right_g = blank_streak_bounds(doc.id, ms_date)
            score = (
                quota_priority(doc, code),
                reserved_weekday_conflict_penalty(doc, ms_date, code),
                post_night_second_rest_penalty(doc.id, ms_date, code),
                pre_gn_penalty,
                remainder_penalty(doc, ms_date, code),
                allowed_cnt,
                prefer_restricted,
                0 if (left_g + 1 + right_g) >= 5 else 1,
                hours_by_user[doc.id],
                free_gap_break_score(doc.id, ms_date),
                shift_counts[doc.id][code],
                doc_date_jitter(doc.id, ms_date.day),
            )
            candidates.append((score, doc))
        if not candidates:
            cfg = shift_configs.get(code)
            unfilled_slots.append(
                {
                    "date": ms_date,
                    "shift_code": code,
                    "shift_name": cfg.name if cfg else code,
                }
            )
            return
        candidates.sort(key=lambda item: item[0])
        record_assignment(candidates[0][1], ms_date, code)

    for ms_date in scarce_first_mon_sat:
        for code in MANDATORY_MORNING_MON_SAT:
            _assign_mandatory_morning_slot(ms_date, code)

    for mf_date in scarce_first_mon_fri:
        for code in MANDATORY_MORNING_MON_FRI:
            _assign_mandatory_morning_slot(mf_date, code)

    # ------------------------------------------------------------------
    # Phase 4: Fulfill remaining per-doctor explicit morning quotas (UCI, CI, AC, AD, CN)
    # ------------------------------------------------------------------
    for code in ("UCI", "CI", "AC", "AD", "CN"):
        docs_for_code = sorted(
            doctors,
            key=lambda d: (
                0
                if (
                    quota_maps[d.id].get(code)
                    and quota_maps[d.id][code].allowed_weekdays_set is not None
                )
                else 1,
                len(
                    quota_maps[d.id][code].allowed_weekdays_set
                    if (
                        quota_maps[d.id].get(code)
                        and quota_maps[d.id][code].allowed_weekdays_set is not None
                    )
                    else range(7)
                ),
                d.id,
            ),
        )
        for doc in docs_for_code:
            q = quota_maps[doc.id].get(code)
            if not q or not q.can_work or not q.target_days or q.target_days <= 0:
                continue
            while shift_counts[doc.id][code] < q.target_days:
                if hours_by_user[doc.id] >= target_hours[doc.id]:
                    break
                best_day = None
                best_score = None
                for cur_date in all_dates:
                    if not can_assign(doc, cur_date, code):
                        continue
                    need_min5 = 0 if working_count_by_date[cur_date] < MIN_DOCTORS_DAILY else 1
                    adj_penalty = 0
                    if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id]:
                        adj_penalty += 1
                    if (cur_date + timedelta(days=1)) in assignments_by_user[doc.id]:
                        adj_penalty += 1
                    nxt_q = cur_date + timedelta(days=1)
                    pre_gn_q = (
                        1
                        if (
                            doc.id in can_work_gn_ids
                            and (
                                assignments_by_user[doc.id].get(nxt_q) in WORK_NIGHT_SHIFTS
                                or extra_by_user[doc.id].get(nxt_q) in WORK_NIGHT_SHIFTS
                            )
                        )
                        else 0
                    )
                    late_week_ad_pen = (
                        1
                        if (
                            code == "AD"
                            and doc.id in dual_guard_ids
                            and doc.profile_rule
                            and not doc.profile_rule.whole_week
                            and week_gd_count(doc.id, cur_date) == 0
                            and cur_date.weekday() >= 3
                        )
                        else 0
                    )
                    score = (
                        need_min5,
                        pre_gn_q,
                        late_week_ad_pen,
                        reserved_weekday_conflict_penalty(doc, cur_date, code),
                        post_night_second_rest_penalty(doc.id, cur_date, code),
                        remainder_penalty(doc, cur_date, code),
                        free_gap_break_score(doc.id, cur_date),
                        working_count_by_date[cur_date],
                        adj_penalty,
                        date_tie(doc.id, cur_date.day),
                    )
                    if best_score is None or score < best_score:
                        best_score = score
                        best_day = cur_date
                if best_day is None:
                    break
                record_assignment(doc, best_day, code)

    # ------------------------------------------------------------------
    # Phase 5A: Ensure minimum 5 working doctors every day (Mon-Sun)
    # Unrestricted doctors only take 6h morning shifts here; GN-capable restricted doctors never take solo GD*
    # ------------------------------------------------------------------
    for cur_date in all_dates:
        while working_count_by_date[cur_date] < MIN_DOCTORS_DAILY:
            candidates = []
            for doc in doctors:
                if hours_by_user[doc.id] >= target_hours[doc.id]:
                    continue
                if (
                    doc.id in unrestricted_guard_ids
                    or doc.id in dual_guard_ids
                    or (guard_pool_reached(doc.id) and has_6h_map[doc.id])
                ):
                    allowed_codes = WORK_MORNING_SHIFTS
                elif doc.id in can_work_gn_ids:
                    allowed_codes = WORK_MORNING_SHIFTS + WORK_NIGHT_SHIFTS
                else:
                    allowed_codes = ALL_WORK_SHIFTS
                for code in allowed_codes:
                    if guard_pool_reached(doc.id) and code in SINGLE_SLOT_GUARD_SHIFTS:
                        continue
                    if not can_assign(doc, cur_date, code):
                        continue
                    delta = net_hour_delta(doc.id, cur_date, code)
                    if delta <= 0:
                        continue
                    if (
                        hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, code)
                        > target_hours[doc.id]
                    ):
                        continue
                    q_prio = quota_priority(doc, code)
                    is_morning = 0 if code in WORK_MORNING_SHIFTS else 1
                    missing_mandatory_prio = (
                        0
                        if (
                            code in mandatory_morning_codes_for_date(cur_date)
                            and code not in assigned_codes_by_date[cur_date]
                        )
                        else 1
                    )
                    repeat_cap_penalty = (
                        1 if (code in WORK_MORNING_SHIFTS and _morning_count_on_date(cur_date, code) >= 2) else 0
                    )
                    already_on_date = 1 if code in assigned_codes_by_date[cur_date] else 0
                    score = (
                        missing_mandatory_prio,
                        repeat_cap_penalty,
                        q_prio,
                        post_night_second_rest_penalty(doc.id, cur_date, code),
                        remainder_penalty(doc, cur_date, code),
                        already_on_date,
                        free_gap_break_score(doc.id, cur_date),
                        hours_by_user[doc.id],
                        is_morning,
                        shift_counts[doc.id][code],
                        doc_date_jitter(doc.id, cur_date.day),
                    )
                    candidates.append((score, doc, code))
            if not candidates:
                unfilled_slots.append(
                    {
                        "date": cur_date,
                        "shift_code": "MIN5",
                        "shift_name": f"Mínimo {MIN_DOCTORS_DAILY} médicos (actual: {working_count_by_date[cur_date]})",
                    }
                )
                break
            candidates.sort(key=lambda item: item[0])
            _, chosen_doc, chosen_code = candidates[0]
            record_assignment(chosen_doc, cur_date, chosen_code)

    # Ensure every non-working full-time doctor carries holiday F credit before Phase 5B top-ups
    for doc in doctors:
        for h_d in holidays_set:
            if assignments_by_user[doc.id].get(h_d) is None and _is_eligible_for_holiday_f(doc, h_d):
                record_assignment(doc, h_d, "F")

    # ------------------------------------------------------------------
    # Phase 5B: Top up every active doctor to target_hours (150h)
    # Unrestricted doctors strictly use 6h morning shifts here (preserving equal GD/GN)
    # ------------------------------------------------------------------
    while True:
        under_doctors = [
            doc for doc in doctors if hours_by_user[doc.id] < target_hours[doc.id]
        ]
        if not under_doctors:
            break
        under_doctors.sort(
            key=lambda d: (
                -(target_hours[d.id] - hours_by_user[d.id]),
                len(d.profile_rule.allowed_weekdays_set) if d.profile_rule else 7,
                doc_tie(d.id),
            )
        )

        progressed = False
        for doc in under_doctors:
            rem = target_hours[doc.id] - hours_by_user[doc.id]
            best_move = None
            best_score = None
            if (
                doc.id in unrestricted_guard_ids
                or doc.id in dual_guard_ids
                or (guard_pool_reached(doc.id) and has_6h_map[doc.id])
            ):
                allowed_codes = WORK_MORNING_SHIFTS
            elif doc.id in can_work_gn_ids:
                allowed_codes = WORK_MORNING_SHIFTS + WORK_NIGHT_SHIFTS
            else:
                allowed_codes = ALL_WORK_SHIFTS

            for cur_date in all_dates:
                is_sun = cur_date.weekday() == 6
                consec_sun = (
                    1 if (is_sun and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
                )
                hol_hits = len(holidays_worked[doc.id]) if cur_date in holidays_set else 0
                for code in allowed_codes:
                    if guard_pool_reached(doc.id) and code in SINGLE_SLOT_GUARD_SHIFTS:
                        continue
                    if not can_assign(doc, cur_date, code):
                        continue
                    delta = net_hour_delta(doc.id, cur_date, code)
                    if delta <= 0:
                        continue
                    if (
                        hours_by_user[doc.id] + delta + unmet_quota_hours(doc.id, code)
                        > target_hours[doc.id]
                    ):
                        continue
                    rem_after = rem - delta
                    exact_finish = 0 if rem_after == 0 else 1
                    squeeze = _night_workday_squeeze_penalty(doc, cur_date, code)
                    missing_mandatory_prio = (
                        0
                        if (
                            code in mandatory_morning_codes_for_date(cur_date)
                            and code not in assigned_codes_by_date[cur_date]
                        )
                        else 1
                    )
                    repeat_cap_penalty = (
                        1 if (code in WORK_MORNING_SHIFTS and _morning_count_on_date(cur_date, code) >= 2) else 0
                    )
                    already_on_date = 1 if code in assigned_codes_by_date[cur_date] else 0
                    score = (
                        missing_mandatory_prio,
                        repeat_cap_penalty,
                        quota_priority(doc, code),
                        squeeze,
                        remainder_penalty(doc, cur_date, code),
                        post_night_second_rest_penalty(doc.id, cur_date, code),
                        already_on_date,
                        1 if is_sun else 0,
                        len(sundays_worked[doc.id]) if is_sun else 0,
                        consec_sun,
                        hol_hits,
                        free_gap_break_score(doc.id, cur_date),
                        working_count_by_date[cur_date],
                        exact_finish,
                        shift_counts[doc.id][code],
                        date_tie(doc.id, cur_date.day),
                    )
                    if best_score is None or score < best_score:
                        best_score = score
                        best_move = (cur_date, code)

            if best_move is not None:
                record_assignment(doc, best_move[0], best_move[1])
                progressed = True
                break

        if not progressed:
            break

    # Fallback: if any GN-capable non-part-time doctor still has >=24h left, try a balanced (GD*, GN*) pair,
    # then for dual-guard doctors with >=12h left try an odd boundary last_day GD* or balancing GN*.
    for doc in doctors:
        if doc.id not in can_work_gn_ids or doc.id in part_time_doc_ids:
            continue
        if (
            doc.id in vacation_doc_ids
            and has_6h_map[doc.id]
            and _open_work_days_count(doc) * 6 >= (target_hours[doc.id] - hours_by_user[doc.id])
        ):
            continue
        while target_hours[doc.id] - hours_by_user[doc.id] >= 24:
            if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 > guard_pool_target(doc.id):
                break
            best_fb_pair = None
            best_fb_score = None
            for cur_date in all_dates[:-1]:
                nxt = cur_date + timedelta(days=1)
                if (
                    use_standalone_3rd_gd_mode
                    and sum(1 for c in taken_guards_by_date[nxt] if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
                ):
                    continue
                for gd_c, gn_c in (("GD2", "GN2"), ("GD1", "GN1"), ("GD", "GN")):
                    if can_assign_guard_pair(
                        doc, cur_date, gd_c, nxt, gn_c, enforce_budget=False
                    ):
                        squeeze = _night_workday_squeeze_penalty(doc, nxt, gn_c)
                        sc = (
                            weekly_pair_overflow_penalty(doc.id, cur_date, nxt),
                            squeeze,
                            shift_counts[doc.id][gd_c] + shift_counts[doc.id][gn_c],
                            date_tie(doc.id, cur_date.day),
                        )
                        if best_fb_score is None or sc < best_fb_score:
                            best_fb_score = sc
                            best_fb_pair = (cur_date, gd_c, nxt, gn_c)
            if best_fb_pair is None:
                break
            place_guard_pair(doc, *best_fb_pair)

        if (
            doc.id in dual_guard_ids
            and not guard_pool_reached(doc.id)
            and target_hours[doc.id] - hours_by_user[doc.id] >= 12
        ):
            gd_c = guard_gd_count(doc.id)
            gn_c = guard_gn_count(doc.id)
            if gd_c <= gn_c and is_slot_available(doc.id, last_day):
                for gd_code in sorted(("GD2", "GD1", "GD"), key=lambda c: shift_counts[doc.id][c]):
                    if can_assign(doc, last_day, gd_code) and quota_weekday_capacity_ok(
                        doc, last_day, gd_code
                    ):
                        record_assignment(doc, last_day, gd_code)
                        break
            elif gd_c > gn_c:
                placed_gn = False
                for cur_date in all_dates:
                    for gn_code in sorted(("GN", "GN1", "GN2"), key=lambda c: shift_counts[doc.id][c]):
                        if (
                            can_assign(doc, cur_date, gn_code)
                            and quota_weekday_capacity_ok(doc, cur_date, gn_code)
                        ):
                            record_assignment(doc, cur_date, gn_code)
                            placed_gn = True
                            break
                    if placed_gn:
                        break

    # ------------------------------------------------------------------
    # Phase 5C: Single-shift 6h Morning -> 12h guard upgrade (+6h net) for restricted non-part-time doctors
    # GN-capable doctors upgrade to GD* (if d+1 already has GN*) or GN* (respecting post-night rest);
    # non-GN doctors upgrade to GD*. If cur_code is sole mandatory Mon-Sat holder, hand it off if possible.
    # ------------------------------------------------------------------
    def _hand_off_mandatory_morning(holder_id: int, cur_date: date, m_code: str) -> bool:
        other_holders = sum(
            1
            for other_id, omap in assignments_by_user.items()
            if other_id != holder_id
            and (omap.get(cur_date) == m_code or extra_by_user[other_id].get(cur_date) == m_code)
        )
        if other_holders >= 1:
            return True
        # Try another doctor on cur_date holding an optional/duplicate morning shift (same 6h swap)
        for alt_doc in doctors:
            if alt_doc.id == holder_id or cur_date in extra_by_user[alt_doc.id]:
                continue
            if (alt_doc.id, cur_date) in protected_group_keys:
                continue
            alt_cur = assignments_by_user[alt_doc.id].get(cur_date)
            if alt_cur not in WORK_MORNING_SHIFTS or alt_cur == m_code:
                continue
            q_alt = quota_maps[alt_doc.id].get(alt_cur)
            if q_alt is not None and q_alt.target_days and shift_counts[alt_doc.id][alt_cur] <= q_alt.target_days:
                continue
            if alt_cur in mandatory_morning_codes_for_date(cur_date):
                alt_dups = sum(
                    1
                    for oid, omap in assignments_by_user.items()
                    if oid != alt_doc.id and (omap.get(cur_date) == alt_cur or extra_by_user[oid].get(cur_date) == alt_cur)
                )
                if alt_dups < 1:
                    continue
            old_alt = remove_assignment(alt_doc, cur_date)
            if old_alt is None:
                continue
            if can_assign(alt_doc, cur_date, m_code):
                record_assignment(alt_doc, cur_date, m_code)
                return True
            record_assignment(alt_doc, cur_date, old_alt)
        return False

    for doc in doctors:
        if doc.id in unrestricted_guard_ids or doc.id in part_time_doc_ids or guard_pool_reached(doc.id):
            continue
        doc_needs_gn = doc.id in can_work_gn_ids
        is_dual = doc.id in dual_guard_ids

        def _is_upgradable_morning(cur_d: date) -> bool:
            if (doc.id, cur_d) in protected_group_keys:
                return False
            c_code = assignments_by_user[doc.id].get(cur_d)
            if c_code not in WORK_MORNING_SHIFTS or cur_d in extra_by_user[doc.id]:
                return False
            q_m = quota_maps[doc.id].get(c_code)
            if q_m is not None and q_m.target_days and shift_counts[doc.id][c_code] <= q_m.target_days:
                return False
            return True

        def _can_release_mandatory(cur_d: date, m_code: str) -> bool:
            if m_code not in mandatory_morning_codes_for_date(cur_d):
                return True
            others = sum(
                1
                for oid, omap in assignments_by_user.items()
                if oid != doc.id and (omap.get(cur_d) == m_code or extra_by_user[oid].get(cur_d) == m_code)
            )
            return others >= 1 or _hand_off_mandatory_morning(doc.id, cur_d, m_code)

        # Dual-guard doctors: first upgrade consecutive morning pairs (d, d+1) -> (GD*, GN*) (+12h)
        if is_dual:
            while target_hours[doc.id] - hours_by_user[doc.id] >= 12:
                if guard_pool_target(doc.id) > 0 and total_guard_count(doc.id) + 2 > guard_pool_target(doc.id):
                    break
                pair_candidates = []
                for cur_date in mon_sat_dates:
                    nxt = cur_date + timedelta(days=1)
                    if nxt > last_day or not _is_upgradable_morning(cur_date) or not _is_upgradable_morning(nxt):
                        continue
                    nxt2 = nxt + timedelta(days=1)
                    nxt3 = nxt + timedelta(days=2)
                    nxt2_code = assignments_by_user[doc.id].get(nxt2)
                    nxt3_code = assignments_by_user[doc.id].get(nxt3)
                    if (nxt2_code is not None and nxt2_code not in CREDIT_SHIFTS) or (
                        doc.id not in single_day_rest_doc_ids
                        and nxt3_code is not None
                        and nxt3_code not in CREDIT_SHIFTS
                    ):
                        continue
                    rest_free = 0 if (nxt2 > last_day or not _is_basic_morning_day(doc, nxt2)) else 1
                    pair_candidates.append((rest_free, date_tie(doc.id, cur_date.day), cur_date, nxt))
                pair_candidates.sort(key=lambda item: (item[0], item[1]))
                upgraded_pair = False
                for _, _, cur_date, nxt in pair_candidates:
                    c1 = assignments_by_user[doc.id][cur_date]
                    c2 = assignments_by_user[doc.id][nxt]
                    if not _can_release_mandatory(cur_date, c1) or not _can_release_mandatory(nxt, c2):
                        continue
                    old1 = remove_assignment(doc, cur_date)
                    old2 = remove_assignment(doc, nxt)
                    if old1 is None or old2 is None:
                        if old1 is not None:
                            record_assignment(doc, cur_date, old1)
                        if old2 is not None:
                            record_assignment(doc, nxt, old2)
                        continue
                    chosen_pair = None
                    for gd_c, gn_c in (("GD2", "GN2"), ("GD1", "GN1"), ("GD", "GN")):
                        if can_assign_guard_pair(doc, cur_date, gd_c, nxt, gn_c, enforce_budget=False):
                            chosen_pair = (gd_c, gn_c)
                            break
                    if chosen_pair is not None:
                        place_guard_pair(doc, cur_date, chosen_pair[0], nxt, chosen_pair[1])
                        upgraded_pair = True
                        break
                    record_assignment(doc, cur_date, old1)
                    record_assignment(doc, nxt, old2)
                if not upgraded_pair:
                    break

            if (
                target_hours[doc.id] - hours_by_user[doc.id] == 6
                and not guard_pool_reached(doc.id)
                and (
                    guard_pool_target(doc.id) == 0
                    or total_guard_count(doc.id) + 2 <= guard_pool_target(doc.id)
                )
            ):
                triple_candidates = []
                for cur_date in mon_sat_dates:
                    nxt = cur_date + timedelta(days=1)
                    nxt2 = nxt + timedelta(days=1)
                    if (
                        nxt2 > last_day
                        or not _is_upgradable_morning(cur_date)
                        or not _is_upgradable_morning(nxt)
                    ):
                        continue
                    nxt3 = nxt + timedelta(days=2)
                    nxt3_code = assignments_by_user[doc.id].get(nxt3)
                    if (
                        doc.id not in single_day_rest_doc_ids
                        and nxt3_code is not None
                        and nxt3_code not in CREDIT_SHIFTS
                    ):
                        continue
                    if _is_upgradable_morning(nxt2):
                        triple_candidates.append(
                            (0, date_tie(doc.id, cur_date.day), cur_date, nxt, nxt2, None)
                        )
                    elif (
                        assignments_by_user[doc.id].get(nxt2) == "AD"
                        and (doc.id, nxt2) not in protected_group_keys
                        and (doc.id, nxt2) not in pre_existing_keys
                        and (doc.id, nxt2) not in protected_boundary_keys
                    ):
                        d_prev = cur_date - timedelta(days=1)
                        if (
                            d_prev in mon_sat_dates_set
                            and d_prev.isocalendar()[:2] == nxt2.isocalendar()[:2]
                            and (doc.id, d_prev) not in pre_existing_keys
                            and (doc.id, d_prev) not in protected_boundary_keys
                            and _is_upgradable_morning(d_prev)
                        ):
                            triple_candidates.append(
                                (1, date_tie(doc.id, cur_date.day), cur_date, nxt, nxt2, d_prev)
                            )
                triple_candidates.sort(key=lambda item: (item[0], item[1]))
                for _, _, cur_date, nxt, nxt2, d_prev in triple_candidates:
                    c1 = assignments_by_user[doc.id][cur_date]
                    c2 = assignments_by_user[doc.id][nxt]
                    c3 = assignments_by_user[doc.id][nxt2]
                    if d_prev is None:
                        if (
                            not _can_release_mandatory(cur_date, c1)
                            or not _can_release_mandatory(nxt, c2)
                            or not _can_release_mandatory(nxt2, c3)
                        ):
                            continue
                        old1 = remove_assignment(doc, cur_date)
                        old2 = remove_assignment(doc, nxt)
                        old3 = remove_assignment(doc, nxt2)
                        if old1 is None or old2 is None or old3 is None:
                            if old1 is not None:
                                record_assignment(doc, cur_date, old1)
                            if old2 is not None:
                                record_assignment(doc, nxt, old2)
                            if old3 is not None:
                                record_assignment(doc, nxt2, old3)
                            continue
                        chosen_pair = None
                        for gd_c, gn_c in (("GD2", "GN2"), ("GD1", "GN1"), ("GD", "GN")):
                            if can_assign_guard_pair(doc, cur_date, gd_c, nxt, gn_c, enforce_budget=False):
                                chosen_pair = (gd_c, gn_c)
                                break
                        if chosen_pair is not None:
                            place_guard_pair(doc, cur_date, chosen_pair[0], nxt, chosen_pair[1])
                            break
                        record_assignment(doc, cur_date, old1)
                        record_assignment(doc, nxt, old2)
                        record_assignment(doc, nxt2, old3)
                    else:
                        c_prev = assignments_by_user[doc.id][d_prev]
                        if (
                            not _can_release_mandatory(d_prev, c_prev)
                            or not _can_release_mandatory(cur_date, c1)
                            or not _can_release_mandatory(nxt, c2)
                        ):
                            continue
                        old_prev = remove_assignment(doc, d_prev)
                        old1 = remove_assignment(doc, cur_date)
                        old2 = remove_assignment(doc, nxt)
                        old3 = remove_assignment(doc, nxt2)
                        if old_prev is None or old1 is None or old2 is None or old3 is None:
                            if old_prev is not None:
                                record_assignment(doc, d_prev, old_prev)
                            if old1 is not None:
                                record_assignment(doc, cur_date, old1)
                            if old2 is not None:
                                record_assignment(doc, nxt, old2)
                            if old3 is not None:
                                record_assignment(doc, nxt2, old3)
                            continue
                        placed_reloc = False
                        if can_assign(doc, d_prev, "AD") and quota_weekday_capacity_ok(doc, d_prev, "AD"):
                            record_assignment(doc, d_prev, "AD")
                            for gd_c, gn_c in (("GD2", "GN2"), ("GD1", "GN1"), ("GD", "GN")):
                                if can_assign_guard_pair(doc, cur_date, gd_c, nxt, gn_c, enforce_budget=False):
                                    place_guard_pair(doc, cur_date, gd_c, nxt, gn_c)
                                    placed_reloc = True
                                    break
                            if not placed_reloc:
                                remove_assignment(doc, d_prev)
                        if placed_reloc:
                            break
                        record_assignment(doc, d_prev, old_prev)
                        record_assignment(doc, cur_date, old1)
                        record_assignment(doc, nxt, old2)
                        record_assignment(doc, nxt2, old3)

        while target_hours[doc.id] - hours_by_user[doc.id] >= 6 and not guard_pool_reached(doc.id):
            upgraded = False
            candidate_dates = sorted(
                mon_sat_dates,
                key=lambda d: (0 if d == last_day else (1 if d == first_day else 2), d.day),
            ) if is_dual else mon_sat_dates
            for cur_date in candidate_dates:
                if not _is_upgradable_morning(cur_date):
                    continue
                cur_code = assignments_by_user[doc.id][cur_date]

                if is_dual:
                    gd_c = guard_gd_count(doc.id)
                    gn_c = guard_gn_count(doc.id)
                    nxt_c = assignments_by_user[doc.id].get(cur_date + timedelta(days=1))
                    nxt_e = extra_by_user[doc.id].get(cur_date + timedelta(days=1))
                    has_next_gn = (nxt_c in WORK_NIGHT_SHIFTS) or (nxt_e in WORK_NIGHT_SHIFTS)
                    targets: list[str] = []
                    if (cur_date == last_day and gd_c <= gn_c) or (gd_c < gn_c and has_next_gn):
                        targets.extend(["GD2", "GD1", "GD"])
                    if gd_c > gn_c or (cur_date == first_day and gd_c >= 1 and gn_c == gd_c):
                        targets.extend(["GN2", "GN1", "GN"])
                    if not targets:
                        continue
                    upgrade_targets = tuple(targets)
                elif doc_needs_gn:
                    nxt_c = assignments_by_user[doc.id].get(cur_date + timedelta(days=1))
                    nxt_e = extra_by_user[doc.id].get(cur_date + timedelta(days=1))
                    has_next_gn = (nxt_c in WORK_NIGHT_SHIFTS) or (nxt_e in WORK_NIGHT_SHIFTS)
                    if has_next_gn or cur_date == last_day:
                        upgrade_targets = ("GD2", "GD1", "GD", "GN2", "GN1", "GN")
                    else:
                        upgrade_targets = ("GN2", "GN1", "GN")
                else:
                    upgrade_targets = ("GD2", "GD1", "GD")

                if not _can_release_mandatory(cur_date, cur_code):
                    continue

                old_m = remove_assignment(doc, cur_date)
                if old_m is None:
                    continue
                placed_g = None
                for g_c in upgrade_targets:
                    if can_assign(doc, cur_date, g_c):
                        placed_g = g_c
                        break
                if placed_g:
                    record_assignment(doc, cur_date, placed_g)
                    upgraded = True
                    break
                else:
                    record_assignment(doc, cur_date, old_m)
            if not upgraded:
                break

    # ------------------------------------------------------------------
    # Phase 5D: Mandatory Mon-Sat Morning (CI, AC, UCI) & Mon-Fri CN Repair
    # Ensures every non-holiday Mon-Sat covers CI/AC/UCI and Mon-Fri covers CN
    # via direct fill, same-day re-labeling, relocation, or 2-step swap.
    # ------------------------------------------------------------------
    def _is_non_quota_single_morning(doc: User, cur_d: date) -> bool:
        if (doc.id, cur_d) in protected_group_keys:
            return False
        cur_c = assignments_by_user[doc.id].get(cur_d)
        if cur_c not in WORK_MORNING_SHIFTS or cur_d in extra_by_user[doc.id]:
            return False
        q_m = quota_maps[doc.id].get(cur_c)
        if q_m is not None and q_m.target_days and shift_counts[doc.id][cur_c] <= q_m.target_days:
            return False
        return True

    def _is_movable_morning(doc: User, cur_d: date) -> bool:
        if (doc.id, cur_d) in protected_boundary_keys:
            return False
        if not _is_non_quota_single_morning(doc, cur_d):
            return False
        cur_c = assignments_by_user[doc.id][cur_d]
        if cur_c in mandatory_morning_codes_for_date(cur_d) and _morning_count_on_date(cur_d, cur_c) < 2:
            return False
        if working_count_by_date[cur_d] - 1 < MIN_DOCTORS_DAILY:
            return False
        return True

    def _repair_mandatory_morning(
        ms_date: date, missing_m: str, allow_guard_demotion: bool = True
    ) -> None:
        if missing_m in assigned_codes_by_date[ms_date]:
            return

        # Tier 1: Direct assignment if a doctor has >=6h left (or shortfall-eligible < target_hours)
        t1_cands = []
        for doc in doctors:
            delta_m = net_hour_delta(doc.id, ms_date, missing_m)
            is_sf = (
                doc.id in shortfall_eligible_ids
                and hours_by_user[doc.id] < target_hours[doc.id]
            )
            cap_t1 = target_hours[doc.id] + (5 if is_sf else 0)
            if hours_by_user[doc.id] + delta_m > cap_t1:
                continue
            if not can_assign(doc, ms_date, missing_m, max_hours=cap_t1):
                continue
            if not quota_weekday_capacity_ok(doc, ms_date, missing_m):
                continue
            t1_cands.append(
                (
                    (
                        1 if hours_by_user[doc.id] + delta_m > target_hours[doc.id] else 0,
                        quota_priority(doc, missing_m),
                        post_night_second_rest_penalty(doc.id, ms_date, missing_m),
                        hours_by_user[doc.id],
                        doc_date_jitter(doc.id, ms_date.day),
                    ),
                    doc,
                )
            )
        if t1_cands:
            t1_cands.sort(key=lambda item: item[0])
            record_assignment(t1_cands[0][1], ms_date, missing_m)
            return

        # Tier 2: Re-label a non-sole, non-quota morning on the SAME date (0h net change)
        t2_cands = []
        for doc in doctors:
            if not _is_non_quota_single_morning(doc, ms_date):
                continue
            cur_c = assignments_by_user[doc.id][ms_date]
            if cur_c == missing_m:
                continue
            if cur_c in mandatory_morning_codes_for_date(ms_date) and _morning_count_on_date(ms_date, cur_c) < 2:
                continue
            t2_cands.append(
                (
                    (
                        1 if (doc.id, ms_date) in pre_existing_keys else 0,
                        doc_tie(doc.id),
                    ),
                    doc,
                )
            )
        t2_cands.sort(key=lambda item: item[0])
        for _, doc in t2_cands:
            prev_h = hours_by_user[doc.id]
            old_c = remove_assignment(doc, ms_date)
            if old_c is None:
                continue
            if can_assign(
                doc, ms_date, missing_m, max_hours=max(target_hours[doc.id], prev_h)
            ) and quota_weekday_capacity_ok(doc, ms_date, missing_m):
                record_assignment(doc, ms_date, missing_m)
                return
            record_assignment(doc, ms_date, old_c)

        # Tier 3: Relocate a movable duplicate/optional morning from another date -> ms_date
        t3_cands = []
        for doc in doctors:
            if not is_slot_available(doc.id, ms_date):
                continue
            for other_d in mon_sat_dates:
                if other_d == ms_date or not _is_movable_morning(doc, other_d):
                    continue
                t3_cands.append(
                    (
                        (
                            1 if (doc.id, other_d) in pre_existing_keys else 0,
                            post_night_second_rest_penalty(doc.id, ms_date, missing_m),
                            -working_count_by_date[other_d],
                            doc_tie(doc.id),
                            date_tie(doc.id, other_d.day),
                        ),
                        doc,
                        other_d,
                    )
                )
        t3_cands.sort(key=lambda item: item[0])
        for _, doc, other_d in t3_cands:
            prev_h = hours_by_user[doc.id]
            old_c = remove_assignment(doc, other_d)
            if old_c is None:
                continue
            if can_assign(
                doc, ms_date, missing_m, max_hours=max(target_hours[doc.id], prev_h)
            ) and quota_weekday_capacity_ok(doc, ms_date, missing_m):
                record_assignment(doc, ms_date, missing_m)
                return
            record_assignment(doc, other_d, old_c)

        # Tier 4: 2-step swap across two doctors
        b_opts = []
        for doc_b in doctors:
            if not is_slot_available(doc_b.id, ms_date):
                continue
            for swap_d in mon_sat_dates:
                if (
                    swap_d == ms_date
                    or (doc_b.id, swap_d) in protected_boundary_keys
                    or not _is_non_quota_single_morning(doc_b, swap_d)
                ):
                    continue
                b_opts.append(
                    (
                        (1 if (doc_b.id, swap_d) in pre_existing_keys else 0, doc_tie(doc_b.id), swap_d.day),
                        doc_b,
                        swap_d,
                    )
                )
        b_opts.sort(key=lambda item: item[0])
        for _, doc_b, swap_d in b_opts:
            swap_c = assignments_by_user[doc_b.id][swap_d]
            prev_h_b = hours_by_user[doc_b.id]
            old_b = remove_assignment(doc_b, swap_d)
            if old_b is None:
                continue
            if can_assign(
                doc_b, ms_date, missing_m, max_hours=max(target_hours[doc_b.id], prev_h_b)
            ) and quota_weekday_capacity_ok(
                doc_b, ms_date, missing_m
            ):
                a_opts = []
                for doc_a in doctors:
                    if doc_a.id == doc_b.id or not is_slot_available(doc_a.id, swap_d):
                        continue
                    for other_d in mon_sat_dates:
                        if other_d in (swap_d, ms_date) or not _is_movable_morning(doc_a, other_d):
                            continue
                        a_opts.append(
                            (
                                (
                                    1 if (doc_a.id, other_d) in pre_existing_keys else 0,
                                    -working_count_by_date[other_d],
                                    doc_tie(doc_a.id),
                                    other_d.day,
                                ),
                                doc_a,
                                other_d,
                            )
                        )
                a_opts.sort(key=lambda item: item[0])
                for _, doc_a, other_d in a_opts:
                    prev_h_a = hours_by_user[doc_a.id]
                    old_a = remove_assignment(doc_a, other_d)
                    if old_a is None:
                        continue
                    if can_assign(
                        doc_a, swap_d, swap_c, max_hours=max(target_hours[doc_a.id], prev_h_a)
                    ) and quota_weekday_capacity_ok(
                        doc_a, swap_d, swap_c
                    ):
                        record_assignment(doc_a, swap_d, swap_c)
                        record_assignment(doc_b, ms_date, missing_m)
                        return
                    record_assignment(doc_a, other_d, old_a)
            record_assignment(doc_b, swap_d, old_b)

        if not allow_guard_demotion:
            return

        # Tier 5: On tight rosters (where full daily guards already don't fit), convert one
        # surplus guard pair (GD*, GN* on a day with >=3 GN*) of a morning-capable doctor into
        # covering missing_m on ms_date plus 3 valid Mon-Sat mornings to recover exact hours.
        if not can_complete_all_guards:
            t5_cands = []
            for doc in doctors:
                if (
                    doc.id in part_time_doc_ids
                    or not has_6h_map[doc.id]
                    or guard_pool_target(doc.id) > 0
                    or _has_fixed_guard_quota(quota_maps[doc.id])
                ):
                    continue
                if not is_slot_available(doc.id, ms_date):
                    continue
                dmap = assignments_by_user[doc.id]
                for gd_d in all_dates[:-1]:
                    gn_d = gd_d + timedelta(days=1)
                    if gd_d == ms_date or gn_d == ms_date:
                        continue
                    if gd_d in holidays_set or gn_d in holidays_set:
                        continue
                    gd_c = dmap.get(gd_d)
                    gn_c = dmap.get(gn_d)
                    if gd_c not in WORK_DAY_SHIFTS or gn_c not in WORK_NIGHT_SHIFTS:
                        continue
                    if (
                        (doc.id, gd_d) in pre_existing_keys
                        or (doc.id, gn_d) in pre_existing_keys
                        or (doc.id, gd_d) in protected_group_keys
                        or (doc.id, gn_d) in protected_group_keys
                        or (doc.id, gd_d) in protected_boundary_keys
                        or (doc.id, gn_d) in protected_boundary_keys
                    ):
                        continue
                    gn_count_d = sum(
                        1 for c in taken_guards_by_date[gn_d] if c in WORK_NIGHT_SHIFTS
                    )
                    if gn_count_d < MIN_GN_DAILY + 1:
                        continue
                    if (
                        working_count_by_date[gd_d] - 1 < MIN_DOCTORS_DAILY
                        or working_count_by_date[gn_d] - 1 < MIN_DOCTORS_DAILY
                    ):
                        continue
                    gd_count_d = sum(
                        1 for c in taken_guards_by_date[gd_d] if c in WORK_DAY_SHIFTS
                    )
                    if use_standalone_3rd_gd_mode and gd_count_d < MIN_GD_DAILY + 1:
                        continue
                    t5_cands.append(
                        (
                            (
                                0 if gd_count_d > MIN_GD_DAILY else 1,
                                0 if gd_c == "GD2" else 1,
                                -gn_count_d,
                                doc_tie(doc.id),
                                gd_d.day,
                            ),
                            doc,
                            gd_d,
                            gd_c,
                            gn_d,
                            gn_c,
                        )
                    )
            t5_cands.sort(key=lambda item: item[0])
            for _, doc, gd_d, gd_c, gn_d, gn_c in t5_cands:
                prev_h = hours_by_user[doc.id]
                cap_h = max(target_hours[doc.id], prev_h)
                remove_assignment(doc, gd_d)
                remove_assignment(doc, gn_d)
                added_dates: list[date] = []
                if can_assign(doc, ms_date, missing_m, max_hours=cap_h) and quota_weekday_capacity_ok(
                    doc, ms_date, missing_m
                ):
                    record_assignment(doc, ms_date, missing_m)
                    added_dates.append(ms_date)
                    # Refill remaining 18h (up to prev_h) using 3 valid Mon-Sat mornings
                    while hours_by_user[doc.id] < prev_h:
                        best_fill = None
                        best_fill_sc = None
                        for fm_d in mon_sat_dates:
                            if fm_d == ms_date or not is_slot_available(doc.id, fm_d):
                                continue
                            req_here = set(mandatory_morning_codes_for_date(fm_d))
                            for fm_c in WORK_MORNING_SHIFTS:
                                if not can_assign(doc, fm_d, fm_c, max_hours=cap_h):
                                    continue
                                if not quota_weekday_capacity_ok(doc, fm_d, fm_c):
                                    continue
                                m_cnt = _morning_count_on_date(fm_d, fm_c)
                                sc = (
                                    0
                                    if (fm_c in req_here and fm_c not in assigned_codes_by_date[fm_d])
                                    else 1,
                                    0 if m_cnt < 2 else 1,
                                    post_night_second_rest_penalty(doc.id, fm_d, fm_c),
                                    m_cnt,
                                    free_gap_break_score(doc.id, fm_d),
                                    working_count_by_date[fm_d],
                                    shift_counts[doc.id][fm_c],
                                    date_tie(doc.id, fm_d.day),
                                )
                                if best_fill_sc is None or sc < best_fill_sc:
                                    best_fill_sc = sc
                                    best_fill = (fm_d, fm_c)
                        if best_fill is None:
                            break
                        record_assignment(doc, best_fill[0], best_fill[1])
                        added_dates.append(best_fill[0])
                    if hours_by_user[doc.id] >= prev_h:
                        return
                for a_d in added_dates:
                    remove_assignment(doc, a_d)
                record_assignment(doc, gd_d, gd_c)
                record_assignment(doc, gn_d, gn_c)

        # Tier 5b: On tight standalone-3rd-GD rosters, convert one surplus standalone GD* (no
        # next-day GN*) into covering missing_m on ms_date plus 1 valid Mon-Sat morning.
        if use_standalone_3rd_gd_mode:
            t5b_cands = []
            for doc in doctors:
                if (
                    doc.id in part_time_doc_ids
                    or not has_6h_map[doc.id]
                    or guard_pool_target(doc.id) > 0
                    or _has_fixed_guard_quota(quota_maps[doc.id])
                    or not is_slot_available(doc.id, ms_date)
                ):
                    continue
                dmap = assignments_by_user[doc.id]
                for gd_d in all_dates:
                    if gd_d == ms_date or gd_d in holidays_set:
                        continue
                    gd_c = dmap.get(gd_d)
                    if gd_c not in WORK_DAY_SHIFTS:
                        continue
                    nxt_d = gd_d + timedelta(days=1)
                    if nxt_d <= last_day and (
                        dmap.get(nxt_d) in WORK_NIGHT_SHIFTS
                        or extra_by_user[doc.id].get(nxt_d) in WORK_NIGHT_SHIFTS
                    ):
                        continue
                    if (
                        (doc.id, gd_d) in pre_existing_keys
                        or (doc.id, gd_d) in protected_group_keys
                        or (doc.id, gd_d) in protected_boundary_keys
                    ):
                        continue
                    if working_count_by_date[gd_d] - 1 < MIN_DOCTORS_DAILY:
                        continue
                    t5b_cands.append(((doc_tie(doc.id), gd_d.day), doc, gd_d, gd_c))
            t5b_cands.sort(key=lambda item: item[0])
            for _, doc, gd_d, gd_c in t5b_cands:
                prev_h = hours_by_user[doc.id]
                cap_h = max(target_hours[doc.id], prev_h)
                remove_assignment(doc, gd_d)
                added_dates_b: list[date] = []
                if can_assign(doc, ms_date, missing_m, max_hours=cap_h) and quota_weekday_capacity_ok(
                    doc, ms_date, missing_m
                ):
                    record_assignment(doc, ms_date, missing_m)
                    added_dates_b.append(ms_date)
                    best_fill_b = None
                    best_fill_bsc = None
                    for fm_d in mon_sat_dates:
                        if fm_d == ms_date or not is_slot_available(doc.id, fm_d):
                            continue
                        req_here = set(mandatory_morning_codes_for_date(fm_d))
                        for fm_c in WORK_MORNING_SHIFTS:
                            if not can_assign(doc, fm_d, fm_c, max_hours=cap_h):
                                continue
                            if not quota_weekday_capacity_ok(doc, fm_d, fm_c):
                                continue
                            m_cnt = _morning_count_on_date(fm_d, fm_c)
                            sc = (
                                0
                                if (fm_c in req_here and fm_c not in assigned_codes_by_date[fm_d])
                                else 1,
                                0 if m_cnt < 2 else 1,
                                post_night_second_rest_penalty(doc.id, fm_d, fm_c),
                                m_cnt,
                                free_gap_break_score(doc.id, fm_d),
                                working_count_by_date[fm_d],
                                shift_counts[doc.id][fm_c],
                                date_tie(doc.id, fm_d.day),
                            )
                            if best_fill_bsc is None or sc < best_fill_bsc:
                                best_fill_bsc = sc
                                best_fill_b = (fm_d, fm_c)
                    if best_fill_b is not None:
                        record_assignment(doc, best_fill_b[0], best_fill_b[1])
                        added_dates_b.append(best_fill_b[0])
                    if hours_by_user[doc.id] >= prev_h:
                        return
                for a_d in added_dates_b:
                    remove_assignment(doc, a_d)
                record_assignment(doc, gd_d, gd_c)

    for ms_date in mon_sat_dates:
        for missing_m in MANDATORY_MORNING_MON_SAT:
            _repair_mandatory_morning(ms_date, missing_m, allow_guard_demotion=False)

    for mf_date in mon_fri_dates:
        for missing_m in MANDATORY_MORNING_MON_FRI:
            _repair_mandatory_morning(mf_date, missing_m, allow_guard_demotion=False)

    # ------------------------------------------------------------------
    # Phase 5D.5: Vacation & Part-Time Shortfall Morning Top-Up
    # If a doctor with Vacaciones or Tiempo parcial still sits below target_hours,
    # add a morning shift (6h) on any valid day where that shift code has < 2/day.
    # ------------------------------------------------------------------
    for doc in doctors:
        if doc.id not in shortfall_eligible_ids or not has_6h_map[doc.id]:
            continue
        while hours_by_user[doc.id] < target_hours[doc.id]:
            best_topup = None
            best_topup_score = None
            for max_rep in (2, 99):
                for cur_date in mon_sat_dates:
                    if not is_slot_available(doc.id, cur_date):
                        continue
                    if doc.id in part_time_doc_ids and is_blocked_outside_part_time(
                        cur_date, unavail_by_user[doc.id]
                    ):
                        continue
                    req_here = set(mandatory_morning_codes_for_date(cur_date))
                    for m_code in WORK_MORNING_SHIFTS:
                        m_cnt = _morning_count_on_date(cur_date, m_code)
                        if m_cnt >= max_rep:
                            continue
                        res_v = validate_assignment(
                            user=doc,
                            target_date=cur_date,
                            shift_code=m_code,
                            existing_assignments_by_date=assignments_by_user[doc.id],
                            holidays_set=holidays_set,
                            unavailabilities=unavail_by_user[doc.id],
                            other_assigned_codes_on_date=taken_guards_by_date[cur_date],
                            existing_extra_by_date=extra_by_user[doc.id],
                        )
                        if res_v["errors"] or not quota_weekday_capacity_ok(doc, cur_date, m_code):
                            continue
                        sc = (
                            0 if cur_date in vacation_boundary_dates_by_user[doc.id] else 1,
                            0 if (m_code in req_here and m_code not in assigned_codes_by_date[cur_date]) else 1,
                            post_night_second_rest_penalty(doc.id, cur_date, m_code),
                            m_cnt,
                            quota_priority(doc, m_code),
                            free_gap_break_score(doc.id, cur_date),
                            working_count_by_date[cur_date],
                            shift_counts[doc.id][m_code],
                            date_tie(doc.id, cur_date.day),
                        )
                        if best_topup_score is None or sc < best_topup_score:
                            best_topup_score = sc
                            best_topup = (cur_date, m_code)
                if best_topup is not None:
                    break
            if best_topup is None:
                break
            record_assignment(doc, best_topup[0], best_topup[1])

    # Run a final mandatory morning repair pass after Phase 5D.5 shortfall top-ups
    for ms_date in mon_sat_dates:
        for missing_m in MANDATORY_MORNING_MON_SAT:
            _repair_mandatory_morning(ms_date, missing_m)

    for mf_date in mon_fri_dates:
        for missing_m in MANDATORY_MORNING_MON_FRI:
            _repair_mandatory_morning(mf_date, missing_m)

    # ------------------------------------------------------------------
    # Phase 5D.6: Zero-hour surplus-morning -> missing-GD* recovery
    # On tight rosters where 2 extra optional mornings sit unused for a needed 3rd GD*,
    # trade 1 (on F) or 2 non-quota mornings for the missing GD/GD1/GD2 at 0h delta.
    # ------------------------------------------------------------------
    if use_standalone_3rd_gd_mode:
        gd_recover_dates = (
            [d for d in guard_only_dates if d in holidays_set]
            + [d for d in guard_only_dates if d not in holidays_set]
            + mon_sat_dates
        )

        def _gd_recovery_base_ok(d: User, gd_code: str) -> bool:
            if (
                d.id in part_time_doc_ids
                or (d.profile_rule and d.profile_rule.morning_only)
                or guard_pool_target(d.id) > 0
                or _has_fixed_guard_quota(quota_maps[d.id])
            ):
                return False
            q_gd = quota_maps[d.id].get(gd_code)
            return q_gd is None or q_gd.can_work

        def _eligible_gd_recovery_docs(gd_code: str, cur_date: date) -> list[User]:
            cands = [
                d
                for d in doctors
                if _gd_recovery_base_ok(d, gd_code) and is_slot_available(d.id, cur_date)
            ]
            cands.sort(
                key=lambda d: (
                    week_gd_count(d.id, cur_date),
                    guard_gd_count(d.id),
                    hours_by_user[d.id],
                    doc_tie(d.id),
                )
            )
            return cands

        def _same_day_morning_gd_recovery_docs(gd_code: str, cur_date: date) -> list[User]:
            cands = [
                d
                for d in doctors
                if _gd_recovery_base_ok(d, gd_code)
                and (d.id, cur_date) not in pre_existing_keys
                and (d.id, cur_date) not in protected_group_keys
                and _is_movable_morning(d, cur_date)
            ]
            cands.sort(
                key=lambda d: (
                    1 if d.id in vacation_doc_ids else 0,
                    week_gd_count(d.id, cur_date),
                    guard_gd_count(d.id),
                    hours_by_user[d.id],
                    doc_tie(d.id),
                )
            )
            return cands

        for cur_date in gd_recover_dates:
            m_gds, _ = date_guard_deficits(cur_date)
            for gd_code in m_gds:
                if gd_code in taken_guards_by_date[cur_date]:
                    continue
                recovered = False
                el_docs = _eligible_gd_recovery_docs(gd_code, cur_date)
                same_day_docs = _same_day_morning_gd_recovery_docs(gd_code, cur_date)

                for enforce_wk_5d6 in (True, False):
                    # Case 0: Same-day 0h upgrade (swap cur_date morning + another movable morning -> gd_code)
                    for doc_a in same_day_docs:
                        other_mov = [
                            d
                            for d in mon_sat_dates
                            if d != cur_date
                            and (doc_a.id, d) not in pre_existing_keys
                            and (doc_a.id, d) not in protected_group_keys
                            and _is_movable_morning(doc_a, d)
                        ]
                        for d_m in other_mov:
                            prev_ha = hours_by_user[doc_a.id]
                            c_cur = remove_assignment(doc_a, cur_date)
                            c_m = remove_assignment(doc_a, d_m)
                            if (
                                c_cur is not None
                                and c_m is not None
                                and can_assign(
                                    doc_a,
                                    cur_date,
                                    gd_code,
                                    max_hours=max(target_hours[doc_a.id], prev_ha),
                                    enforce_weekly_guard_limit=enforce_wk_5d6,
                                )
                                and quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                            ):
                                record_assignment(doc_a, cur_date, gd_code)
                                recovered = True
                                break
                            if c_cur is not None:
                                record_assignment(doc_a, cur_date, c_cur)
                            if c_m is not None:
                                record_assignment(doc_a, d_m, c_m)
                        if recovered:
                            break
                    if recovered:
                        break

                    # Case A: Same doctor has `need_cnt` movable mornings to trade
                    for doc_a in el_docs:
                        need_cnt = 1 if assignments_by_user[doc_a.id].get(cur_date) == "F" else 2
                        mov_a = [
                            d
                            for d in mon_sat_dates
                            if d != cur_date
                            and (doc_a.id, d) not in pre_existing_keys
                            and _is_movable_morning(doc_a, d)
                        ]
                        if len(mov_a) < need_cnt:
                            continue
                        prev_ha = hours_by_user[doc_a.id]
                        picked = mov_a[:need_cnt]
                        removed = [(d, remove_assignment(doc_a, d)) for d in picked]
                        if (
                            all(c is not None for _, c in removed)
                            and can_assign(
                                doc_a,
                                cur_date,
                                gd_code,
                                max_hours=max(target_hours[doc_a.id], prev_ha),
                                enforce_weekly_guard_limit=enforce_wk_5d6,
                            )
                            and quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                        ):
                            record_assignment(doc_a, cur_date, gd_code)
                            recovered = True
                            break
                        for d_old, c_old in removed:
                            if c_old is not None:
                                record_assignment(doc_a, d_old, c_old)
                    if recovered:
                        break

                    # Case B: General 0h hand-off allowing donor(s) to absorb non-movable mornings
                    for doc_a in el_docs:
                        need_cnt = 1 if assignments_by_user[doc_a.id].get(cur_date) == "F" else 2
                        cand_m_a = [
                            d
                            for d in mon_sat_dates
                            if d != cur_date
                            and (doc_a.id, d) not in pre_existing_keys
                            and (doc_a.id, d) not in protected_boundary_keys
                            and _is_non_quota_single_morning(doc_a, d)
                        ]
                        if len(cand_m_a) < need_cnt:
                            continue
                        is_mov_map = {d: _is_movable_morning(doc_a, d) for d in cand_m_a}
                        cand_m_a.sort(key=lambda d: (0 if is_mov_map[d] else 1, d.day))
                        if need_cnt == 1:
                            combos_a = [(d,) for d in cand_m_a]
                        else:
                            combos_a = [
                                (cand_m_a[i], cand_m_a[j])
                                for i in range(len(cand_m_a))
                                for j in range(i + 1, len(cand_m_a))
                            ]
                        for combo in combos_a:
                            prev_ha = hours_by_user[doc_a.id]
                            removed = [(d, remove_assignment(doc_a, d)) for d in combo]
                            if (
                                any(c is None for _, c in removed)
                                or not can_assign(
                                    doc_a,
                                    cur_date,
                                    gd_code,
                                    max_hours=max(target_hours[doc_a.id], prev_ha),
                                    enforce_weekly_guard_limit=enforce_wk_5d6,
                                )
                                or not quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                            ):
                                for d_old, c_old in removed:
                                    if c_old is not None:
                                        record_assignment(doc_a, d_old, c_old)
                                continue

                            donor_moves: list[tuple[User, date, str, date]] = []
                            handoff_ok = True
                            for d_r, c_r in removed:
                                if is_mov_map[d_r]:
                                    continue
                                found_donor = False
                                for doc_b in doctors:
                                    if doc_b.id == doc_a.id or not is_slot_available(doc_b.id, d_r):
                                        continue
                                    mov_b = [
                                        d
                                        for d in mon_sat_dates
                                        if d != d_r
                                        and d != cur_date
                                        and (doc_b.id, d) not in pre_existing_keys
                                        and _is_movable_morning(doc_b, d)
                                    ]
                                    for d_b in mov_b:
                                        prev_hb = hours_by_user[doc_b.id]
                                        old_b = remove_assignment(doc_b, d_b)
                                        if old_b is None:
                                            continue
                                        if (
                                            can_assign(
                                                doc_b,
                                                d_r,
                                                c_r,
                                                max_hours=max(target_hours[doc_b.id], prev_hb),
                                            )
                                            and quota_weekday_capacity_ok(doc_b, d_r, c_r)
                                        ):
                                            record_assignment(doc_b, d_r, c_r)
                                            donor_moves.append((doc_b, d_b, old_b, d_r))
                                            found_donor = True
                                            break
                                        record_assignment(doc_b, d_b, old_b)
                                    if found_donor:
                                        break
                                if not found_donor:
                                    handoff_ok = False
                                    break

                            if handoff_ok:
                                record_assignment(doc_a, cur_date, gd_code)
                                recovered = True
                                break

                            for doc_b, d_b, old_b, d_r in reversed(donor_moves):
                                remove_assignment(doc_b, d_r)
                                record_assignment(doc_b, d_b, old_b)
                            for d_old, c_old in removed:
                                record_assignment(doc_a, d_old, c_old)
                        if recovered:
                            break
                    if recovered:
                        break
                if recovered:
                    break

                if not recovered:
                    # Case C: Last-resort +6h 1-morning -> missing GD* upgrade when total hours are -6h short
                    case_c_docs = sorted(
                        el_docs,
                        key=lambda d: (
                            1 if d.id in vacation_doc_ids else 0,
                            week_gd_count(d.id, cur_date),
                            guard_gd_count(d.id),
                            hours_by_user[d.id],
                            doc_tie(d.id),
                        ),
                    )
                    non_vac_c = [d for d in case_c_docs if d.id not in vacation_doc_ids]
                    vac_c = [d for d in case_c_docs if d.id in vacation_doc_ids]
                    non_vac_sd = [d for d in same_day_docs if d.id not in vacation_doc_ids]
                    vac_sd = [d for d in same_day_docs if d.id in vacation_doc_ids]
                    for group_sd, group_docs in ((non_vac_sd, non_vac_c), (vac_sd, vac_c)):
                        if not group_sd and not group_docs:
                            continue
                        for enforce_wk_5d6 in (True, False):
                            # C0: Same-day +6h upgrade (cur_date movable morning -> gd_code)
                            for doc_a in group_sd:
                                prev_ha = hours_by_user[doc_a.id]
                                c_cur = remove_assignment(doc_a, cur_date)
                                if c_cur is None:
                                    continue
                                if (
                                    can_assign(
                                        doc_a,
                                        cur_date,
                                        gd_code,
                                        max_hours=max(target_hours[doc_a.id], prev_ha) + 6,
                                        enforce_weekly_guard_limit=enforce_wk_5d6,
                                    )
                                    and quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                                ):
                                    record_assignment(doc_a, cur_date, gd_code)
                                    recovered = True
                                    break
                                record_assignment(doc_a, cur_date, c_cur)
                            if recovered:
                                break

                            # C1: 1 directly movable morning on doc_a
                            for doc_a in group_docs:
                                mov_a = [
                                    d
                                    for d in mon_sat_dates
                                    if d != cur_date
                                    and (doc_a.id, d) not in pre_existing_keys
                                    and _is_movable_morning(doc_a, d)
                                ]
                                for d_m in mov_a:
                                    prev_ha = hours_by_user[doc_a.id]
                                    c_old = remove_assignment(doc_a, d_m)
                                    if c_old is None:
                                        continue
                                    if (
                                        can_assign(
                                            doc_a,
                                            cur_date,
                                            gd_code,
                                            max_hours=max(target_hours[doc_a.id], prev_ha) + 6,
                                            enforce_weekly_guard_limit=enforce_wk_5d6,
                                        )
                                        and quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                                    ):
                                        record_assignment(doc_a, cur_date, gd_code)
                                        recovered = True
                                        break
                                    record_assignment(doc_a, d_m, c_old)
                                if recovered:
                                    break
                            if recovered:
                                break

                            # C2: 1 non-quota single morning on doc_a handed off to donor doc_b
                            for doc_a in group_docs:
                                cand_m_a = [
                                    d
                                    for d in mon_sat_dates
                                    if d != cur_date
                                    and (doc_a.id, d) not in pre_existing_keys
                                    and (doc_a.id, d) not in protected_boundary_keys
                                    and _is_non_quota_single_morning(doc_a, d)
                                ]
                                for d_r in cand_m_a:
                                    prev_ha = hours_by_user[doc_a.id]
                                    c_r = remove_assignment(doc_a, d_r)
                                    if c_r is None:
                                        continue
                                    if (
                                        not can_assign(
                                            doc_a,
                                            cur_date,
                                            gd_code,
                                            max_hours=max(target_hours[doc_a.id], prev_ha) + 6,
                                            enforce_weekly_guard_limit=enforce_wk_5d6,
                                        )
                                        or not quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                                    ):
                                        record_assignment(doc_a, d_r, c_r)
                                        continue
                                    found_donor = False
                                    for doc_b in doctors:
                                        if doc_b.id == doc_a.id or not is_slot_available(doc_b.id, d_r):
                                            continue
                                        mov_b = [
                                            d
                                            for d in mon_sat_dates
                                            if d != d_r
                                            and (doc_b.id, d) not in pre_existing_keys
                                            and _is_movable_morning(doc_b, d)
                                        ]
                                        for d_b in mov_b:
                                            prev_hb = hours_by_user[doc_b.id]
                                            old_b = remove_assignment(doc_b, d_b)
                                            if old_b is None:
                                                continue
                                            if (
                                                can_assign(
                                                    doc_b,
                                                    d_r,
                                                    c_r,
                                                    max_hours=max(target_hours[doc_b.id], prev_hb),
                                                )
                                                and quota_weekday_capacity_ok(doc_b, d_r, c_r)
                                            ):
                                                record_assignment(doc_b, d_r, c_r)
                                                found_donor = True
                                                break
                                            record_assignment(doc_b, d_b, old_b)
                                        if found_donor:
                                            break
                                    if found_donor:
                                        record_assignment(doc_a, cur_date, gd_code)
                                        recovered = True
                                        break
                                    record_assignment(doc_a, d_r, c_r)
                                if recovered:
                                    break
                            if recovered:
                                break

                            # C3: Direct +12h last-resort placement when all 0h and +6h trades fail
                            for doc_a in group_docs:
                                prev_ha = hours_by_user[doc_a.id]
                                if (
                                    can_assign(
                                        doc_a,
                                        cur_date,
                                        gd_code,
                                        max_hours=max(target_hours[doc_a.id], prev_ha) + 12,
                                        enforce_weekly_guard_limit=enforce_wk_5d6,
                                    )
                                    and quota_weekday_capacity_ok(doc_a, cur_date, gd_code)
                                ):
                                    record_assignment(doc_a, cur_date, gd_code)
                                    recovered = True
                                    break
                            if recovered:
                                break
                        if recovered:
                            break

    # ------------------------------------------------------------------
    # Phase 5E: Consecutive Free-Day Streak Smoothing
    # Relocates or swaps existing single morning shifts (0h delta, 0 coverage loss)
    # to break up blank unassigned stretches >= 4 days for non-part-time doctors.
    # ------------------------------------------------------------------
    for _ in range(3):
        smoothed_any = False
        stretch_docs = sorted(
            [d for d in doctors if d.id not in part_time_doc_ids and has_6h_map[d.id]],
            key=lambda d: (-max_blank_streak(d.id)[0], doc_tie(d.id)),
        )
        for doc in stretch_docs:
            min_streak_to_break = 3 if doc.id in vacation_doc_ids else 4
            while True:
                old_len, s_start, s_end = max_blank_streak(doc.id)
                if old_len < min_streak_to_break or s_start is None or s_end is None:
                    break
                target_dates = [
                    d
                    for d in mon_sat_dates
                    if s_start <= d <= s_end and assignments_by_user[doc.id].get(d) is None
                ]
                target_dates.sort(
                    key=lambda d: (
                        1 if is_post_night_second_rest_day(doc.id, d) else 0,
                        max((d - s_start).days, (s_end - d).days),
                        d.day,
                    )
                )
                if not target_dates:
                    break

                improved = False

                # Move A: Relocate a movable morning shift from outside [s_start..s_end] -> target_d
                src_dates = [
                    d
                    for d in mon_sat_dates
                    if not (s_start <= d <= s_end)
                    and (doc.id, d) not in pre_existing_keys
                    and (doc.id, d) not in protected_group_keys
                    and _is_movable_morning(doc, d)
                ]
                for src_d in src_dates:
                    old_c = assignments_by_user[doc.id].get(src_d)
                    if old_c is None:
                        continue
                    non_d3_tgts = [
                        td
                        for td in target_dates
                        if not is_post_night_second_rest_day(doc.id, td)
                        and max_blank_streak_sim(doc.id, remove_d=src_d, add_d=td) < old_len
                    ]
                    if non_d3_tgts:
                        valid_tgts = non_d3_tgts
                    elif old_len >= 5:
                        valid_tgts = [
                            td
                            for td in target_dates
                            if max_blank_streak_sim(doc.id, remove_d=src_d, add_d=td) < old_len
                        ]
                    else:
                        valid_tgts = []
                    if not valid_tgts:
                        continue
                    q_old = quota_maps[doc.id].get(old_c)
                    has_fixed_q = bool(q_old is not None and q_old.target_days and q_old.target_days > 0)
                    cand_codes = (
                        [old_c]
                        if has_fixed_q
                        else ([old_c] + [c for c in WORK_MORNING_SHIFTS if c != old_c])
                    )
                    prev_h_5e = hours_by_user[doc.id]
                    if remove_assignment(doc, src_d) is None:
                        continue
                    for tgt_d in valid_tgts:
                        ordered_codes = sorted(
                            cand_codes,
                            key=lambda c: (
                                0 if c == old_c else 1,
                                0 if _morning_count_on_date(tgt_d, c) < 2 else 1,
                                0 if c not in assigned_codes_by_date[tgt_d] else 1,
                            ),
                        )
                        for new_c in ordered_codes:
                            if not can_assign(
                                doc, tgt_d, new_c, max_hours=max(target_hours[doc.id], prev_h_5e)
                            ):
                                continue
                            if not quota_weekday_capacity_ok(doc, tgt_d, new_c):
                                continue
                            record_assignment(doc, tgt_d, new_c)
                            improved = True
                            break
                        if improved:
                            break
                    if improved:
                        smoothed_any = True
                        break
                    record_assignment(doc, src_d, old_c)

                if improved:
                    continue

                # Move B: 2-doctor morning swap preserving exact hours & exact daily coverage
                swap_src_dates = [
                    d
                    for d in mon_sat_dates
                    if not (s_start <= d <= s_end)
                    and (doc.id, d) not in pre_existing_keys
                    and (doc.id, d) not in protected_group_keys
                    and (doc.id, d) not in protected_boundary_keys
                    and d not in extra_by_user[doc.id]
                    and assignments_by_user[doc.id].get(d) in WORK_MORNING_SHIFTS
                ]
                has_non_d3_tgt = any(
                    not is_post_night_second_rest_day(doc.id, td) for td in target_dates
                )
                for tgt_d in target_dates:
                    if is_post_night_second_rest_day(doc.id, tgt_d) and (
                        old_len <= 4 or has_non_d3_tgt
                    ):
                        continue
                    cand_src_for_tgt = [
                        sd
                        for sd in swap_src_dates
                        if max_blank_streak_sim(doc.id, remove_d=sd, add_d=tgt_d) < old_len
                    ]
                    if not cand_src_for_tgt:
                        continue
                    for doc_b in doctors:
                        if doc_b.id == doc.id or doc_b.id in part_time_doc_ids:
                            continue
                        if (
                            (doc_b.id, tgt_d) in pre_existing_keys
                            or (doc_b.id, tgt_d) in protected_group_keys
                            or (doc_b.id, tgt_d) in protected_boundary_keys
                        ):
                            continue
                        if tgt_d in extra_by_user[doc_b.id]:
                            continue
                        code_b = assignments_by_user[doc_b.id].get(tgt_d)
                        if code_b not in WORK_MORNING_SHIFTS:
                            continue
                        old_len_b = max_blank_streak(doc_b.id)[0]

                        for src_d in cand_src_for_tgt:
                            if is_post_night_second_rest_day(doc_b.id, src_d):
                                continue
                            if assignments_by_user[doc_b.id].get(src_d) is not None:
                                continue
                            if max_blank_streak_sim(doc_b.id, remove_d=tgt_d, add_d=src_d) > max(3, old_len_b):
                                continue
                            code_a = assignments_by_user[doc.id].get(src_d)
                            if code_a not in WORK_MORNING_SHIFTS:
                                continue
                            if code_a != code_b:
                                qa = quota_maps[doc.id].get(code_a)
                                if qa is not None and qa.target_days and shift_counts[doc.id][code_a] <= qa.target_days:
                                    continue
                                qb = quota_maps[doc_b.id].get(code_b)
                                if qb is not None and qb.target_days and shift_counts[doc_b.id][code_b] <= qb.target_days:
                                    continue

                            prev_h_a5e = hours_by_user[doc.id]
                            prev_h_b5e = hours_by_user[doc_b.id]
                            remove_assignment(doc, src_d)
                            remove_assignment(doc_b, tgt_d)
                            swapped_ok = False
                            if (
                                can_assign(
                                    doc, tgt_d, code_b, max_hours=max(target_hours[doc.id], prev_h_a5e)
                                )
                                and quota_weekday_capacity_ok(doc, tgt_d, code_b)
                                and can_assign(
                                    doc_b, src_d, code_a, max_hours=max(target_hours[doc_b.id], prev_h_b5e)
                                )
                                and quota_weekday_capacity_ok(doc_b, src_d, code_a)
                            ):
                                record_assignment(doc, tgt_d, code_b)
                                record_assignment(doc_b, src_d, code_a)
                                swapped_ok = True
                            if not swapped_ok:
                                record_assignment(doc, src_d, code_a)
                                record_assignment(doc_b, tgt_d, code_b)
                            else:
                                improved = True
                                smoothed_any = True
                                break
                        if improved:
                            break
                    if improved:
                        break

                if not improved and not _has_fixed_guard_quota(quota_maps[doc.id]):
                    # Move C: 2-doctor 0h guard-pair (GD*,GN*) or standalone GD* swap when no mornings can break streak
                    def _try_guard_block_swap(
                        dates_a: list[date],
                        doc_b: User,
                        dates_b: list[date],
                        enforce_wk: bool,
                    ) -> bool:
                        if set(dates_a) & set(dates_b):
                            return False
                        if any(d in holidays_set for d in dates_a) or any(d in holidays_set for d in dates_b):
                            return False
                        for d in dates_a:
                            if (
                                (doc.id, d) in pre_existing_keys
                                or (doc.id, d) in protected_group_keys
                                or (doc.id, d) in protected_boundary_keys
                                or d in extra_by_user[doc.id]
                            ):
                                return False
                        for d in dates_b:
                            if (
                                (doc_b.id, d) in pre_existing_keys
                                or (doc_b.id, d) in protected_group_keys
                                or (doc_b.id, d) in protected_boundary_keys
                                or d in extra_by_user[doc_b.id]
                            ):
                                return False
                        codes_a = [assignments_by_user[doc.id].get(d) for d in dates_a]
                        codes_b = [assignments_by_user[doc_b.id].get(d) for d in dates_b]
                        if any(c is None for c in codes_a) or any(c is None for c in codes_b):
                            return False
                        if (
                            max_blank_streak_sim(
                                doc.id, remove_dates=set(dates_a), add_dates=set(dates_b)
                            )
                            >= old_len
                        ):
                            return False
                        old_len_b = max_blank_streak(doc_b.id)[0]
                        max_b_allowed = 3 if doc_b.id in vacation_doc_ids else max(3, old_len_b)
                        if (
                            max_blank_streak_sim(
                                doc_b.id, remove_dates=set(dates_b), add_dates=set(dates_a)
                            )
                            > max_b_allowed
                        ):
                            return False

                        prev_h_a5c = hours_by_user[doc.id]
                        prev_h_b5c = hours_by_user[doc_b.id]
                        for d in dates_a:
                            remove_assignment(doc, d, restore_holiday_f=False)
                        for d in dates_b:
                            remove_assignment(doc_b, d, restore_holiday_f=False)

                        added_a: list[date] = []
                        added_b: list[date] = []
                        ok = True
                        for d_tgt, c_b in zip(dates_b, codes_b):
                            if c_b is None or not (
                                can_assign(
                                    doc,
                                    d_tgt,
                                    c_b,
                                    max_hours=max(target_hours[doc.id], prev_h_a5c),
                                    enforce_weekly_guard_limit=enforce_wk,
                                )
                                and quota_weekday_capacity_ok(doc, d_tgt, c_b)
                            ):
                                ok = False
                                break
                            record_assignment(doc, d_tgt, c_b)
                            added_a.append(d_tgt)
                        if ok:
                            for d_src, c_a in zip(dates_a, codes_a):
                                if c_a is None or not (
                                    can_assign(
                                        doc_b,
                                        d_src,
                                        c_a,
                                        max_hours=max(target_hours[doc_b.id], prev_h_b5c),
                                        enforce_weekly_guard_limit=enforce_wk,
                                    )
                                    and quota_weekday_capacity_ok(doc_b, d_src, c_a)
                                ):
                                    ok = False
                                    break
                                record_assignment(doc_b, d_src, c_a)
                                added_b.append(d_src)
                        if ok:
                            return True

                        for d in added_a:
                            remove_assignment(doc, d, restore_holiday_f=False)
                        for d in added_b:
                            remove_assignment(doc_b, d, restore_holiday_f=False)
                        for d, c in zip(dates_a, codes_a):
                            if c is not None:
                                record_assignment(doc, d, c)
                        for d, c in zip(dates_b, codes_b):
                            if c is not None:
                                record_assignment(doc_b, d, c)
                        return False

                    pair_srcs = [
                        d
                        for d in all_dates[:-1]
                        if not (s_start <= d <= s_end or s_start <= (d + timedelta(days=1)) <= s_end)
                        and assignments_by_user[doc.id].get(d) in WORK_DAY_SHIFTS
                        and assignments_by_user[doc.id].get(d + timedelta(days=1)) in WORK_NIGHT_SHIFTS
                    ]
                    solo_gd_srcs = [
                        d
                        for d in all_dates
                        if not (s_start <= d <= s_end)
                        and assignments_by_user[doc.id].get(d) in WORK_DAY_SHIFTS
                        and assignments_by_user[doc.id].get(d + timedelta(days=1)) not in WORK_NIGHT_SHIFTS
                    ]
                    wk_modes = (
                        (True, False)
                        if (use_standalone_3rd_gd_mode or (doc.id in vacation_doc_ids and old_len >= 4))
                        else (True,)
                    )
                    for enforce_wk_5c in wk_modes:
                        # C1: Swap 2-day (GD*, GN*) guard pairs
                        for src_d in pair_srcs:
                            d_pair_a = [src_d, src_d + timedelta(days=1)]
                            for doc_b in doctors:
                                if (
                                    doc_b.id == doc.id
                                    or doc_b.id in part_time_doc_ids
                                    or _has_fixed_guard_quota(quota_maps[doc_b.id])
                                ):
                                    continue
                                for tgt_d in all_dates[:-1]:
                                    nxt_t = tgt_d + timedelta(days=1)
                                    if not (s_start <= tgt_d <= s_end or s_start <= nxt_t <= s_end):
                                        continue
                                    if (
                                        assignments_by_user[doc_b.id].get(tgt_d) in WORK_DAY_SHIFTS
                                        and assignments_by_user[doc_b.id].get(nxt_t) in WORK_NIGHT_SHIFTS
                                    ):
                                        if _try_guard_block_swap(
                                            d_pair_a, doc_b, [tgt_d, nxt_t], enforce_wk_5c
                                        ):
                                            improved = True
                                            smoothed_any = True
                                            break
                                if improved:
                                    break
                            if improved:
                                break
                        if improved:
                            break

                        # C2: Swap standalone GD* when pair swap unavailable
                        for src_d in solo_gd_srcs:
                            for doc_b in doctors:
                                if (
                                    doc_b.id == doc.id
                                    or doc_b.id in part_time_doc_ids
                                    or _has_fixed_guard_quota(quota_maps[doc_b.id])
                                ):
                                    continue
                                for tgt_d in all_dates:
                                    if not (s_start <= tgt_d <= s_end):
                                        continue
                                    if (
                                        assignments_by_user[doc_b.id].get(tgt_d) in WORK_DAY_SHIFTS
                                        and assignments_by_user[doc_b.id].get(tgt_d + timedelta(days=1))
                                        not in WORK_NIGHT_SHIFTS
                                    ):
                                        if _try_guard_block_swap(
                                            [src_d], doc_b, [tgt_d], enforce_wk_5c
                                        ):
                                            improved = True
                                            smoothed_any = True
                                            break
                                if improved:
                                    break
                            if improved:
                                break
                        if improved:
                            break

                if not improved:
                    break
        if not smoothed_any:
            break

    # ------------------------------------------------------------------
    # Phase 5F: Post-Night 2nd-Day Rest Polish Pass (prefer >= 2 days rest after GN*)
    # Relocates or swaps morning shifts placed on d + 2 after a Night guard (0h delta,
    # preserving coverage, quotas, boundaries, and streak limits <= 4 days).
    # ------------------------------------------------------------------
    for _ in range(2):
        improved_2day = False
        for doc in doctors:
            if doc.id in single_day_rest_doc_ids or not has_6h_map[doc.id]:
                continue
            for src_d in list(mon_sat_dates):
                code_a = assignments_by_user[doc.id].get(src_d)
                if code_a not in WORK_MORNING_SHIFTS or src_d in extra_by_user[doc.id]:
                    continue
                if not is_post_night_second_rest_day(doc.id, src_d):
                    continue
                if (
                    (doc.id, src_d) in pre_existing_keys
                    or (doc.id, src_d) in protected_group_keys
                    or (doc.id, src_d) in protected_boundary_keys
                ):
                    continue

                old_len_doc = max_blank_streak(doc.id)[0]
                moved_2d = False

                # Move 1: Relocate a movable morning shift to another open day not on d + 2
                if _is_movable_morning(doc, src_d):
                    q_old = quota_maps[doc.id].get(code_a)
                    has_fixed_q = bool(q_old is not None and q_old.target_days and q_old.target_days > 0)
                    cand_codes = (
                        [code_a]
                        if has_fixed_q
                        else ([code_a] + [c for c in WORK_MORNING_SHIFTS if c != code_a])
                    )
                    tgt_cands = sorted(
                        [
                            td
                            for td in mon_sat_dates
                            if td != src_d
                            and is_slot_available(doc.id, td)
                            and not is_post_night_second_rest_day(doc.id, td)
                            and max_blank_streak_sim(doc.id, remove_d=src_d, add_d=td) <= max(4, old_len_doc)
                        ],
                        key=lambda td: (working_count_by_date[td], td.day),
                    )
                    prev_h_5f = hours_by_user[doc.id]
                    if tgt_cands and remove_assignment(doc, src_d) is not None:
                        for td in tgt_cands:
                            ordered_codes = sorted(
                                cand_codes,
                                key=lambda c: (
                                    0 if c == code_a else 1,
                                    0 if _morning_count_on_date(td, c) < 2 else 1,
                                    0 if c not in assigned_codes_by_date[td] else 1,
                                ),
                            )
                            for new_c in ordered_codes:
                                if can_assign(
                                    doc, td, new_c, max_hours=max(target_hours[doc.id], prev_h_5f)
                                ) and quota_weekday_capacity_ok(doc, td, new_c):
                                    record_assignment(doc, td, new_c)
                                    moved_2d = True
                                    improved_2day = True
                                    break
                            if moved_2d:
                                break
                        if not moved_2d:
                            record_assignment(doc, src_d, code_a)

                if moved_2d:
                    continue

                # Move 2: 2-doctor morning swap preserving exact daily coverage & 0h delta
                for tgt_d in mon_sat_dates:
                    if tgt_d == src_d or assignments_by_user[doc.id].get(tgt_d) is not None:
                        continue
                    if is_post_night_second_rest_day(doc.id, tgt_d):
                        continue
                    if max_blank_streak_sim(doc.id, remove_d=src_d, add_d=tgt_d) > max(4, old_len_doc):
                        continue
                    for doc_b in doctors:
                        if doc_b.id == doc.id or doc_b.id in single_day_rest_doc_ids:
                            continue
                        if (
                            (doc_b.id, tgt_d) in pre_existing_keys
                            or (doc_b.id, tgt_d) in protected_group_keys
                            or (doc_b.id, tgt_d) in protected_boundary_keys
                        ):
                            continue
                        if tgt_d in extra_by_user[doc_b.id]:
                            continue
                        code_b = assignments_by_user[doc_b.id].get(tgt_d)
                        if code_b not in WORK_MORNING_SHIFTS:
                            continue
                        if assignments_by_user[doc_b.id].get(src_d) is not None:
                            continue
                        if is_post_night_second_rest_day(doc_b.id, src_d):
                            continue
                        old_len_b = max_blank_streak(doc_b.id)[0]
                        if max_blank_streak_sim(doc_b.id, remove_d=tgt_d, add_d=src_d) > max(4, old_len_b):
                            continue
                        if code_a != code_b:
                            qa = quota_maps[doc.id].get(code_a)
                            if qa is not None and qa.target_days and shift_counts[doc.id][code_a] <= qa.target_days:
                                continue
                            qb = quota_maps[doc_b.id].get(code_b)
                            if qb is not None and qb.target_days and shift_counts[doc_b.id][code_b] <= qb.target_days:
                                continue

                        prev_h_a5f = hours_by_user[doc.id]
                        prev_h_b5f = hours_by_user[doc_b.id]
                        remove_assignment(doc, src_d)
                        remove_assignment(doc_b, tgt_d)
                        swapped_2d = False
                        if (
                            can_assign(
                                doc, tgt_d, code_b, max_hours=max(target_hours[doc.id], prev_h_a5f)
                            )
                            and quota_weekday_capacity_ok(doc, tgt_d, code_b)
                            and can_assign(
                                doc_b, src_d, code_a, max_hours=max(target_hours[doc_b.id], prev_h_b5f)
                            )
                            and quota_weekday_capacity_ok(doc_b, src_d, code_a)
                        ):
                            record_assignment(doc, tgt_d, code_b)
                            record_assignment(doc_b, src_d, code_a)
                            swapped_2d = True
                        if not swapped_2d:
                            record_assignment(doc, src_d, code_a)
                            record_assignment(doc_b, tgt_d, code_b)
                        else:
                            moved_2d = True
                            improved_2day = True
                            break
                    if moved_2d:
                        break
        if not improved_2day:
            break

    # Rebuild unfilled_slots accurately from the final post-repair draft state
    unfilled_slots = []
    for cur_date in all_dates:
        m_gds, m_gns = date_guard_deficits(cur_date)
        for g_code in m_gds + m_gns:
            unfilled_slots.append(
                {"date": cur_date, "shift_code": g_code, "shift_name": f"Guardia {g_code}"}
            )
        for m_code in mandatory_morning_codes_for_date(cur_date):
            if m_code not in assigned_codes_by_date[cur_date]:
                cfg = shift_configs.get(m_code)
                unfilled_slots.append(
                    {
                        "date": cur_date,
                        "shift_code": m_code,
                        "shift_name": cfg.name if cfg else m_code,
                    }
                )
        if working_count_by_date[cur_date] < MIN_DOCTORS_DAILY:
            unfilled_slots.append(
                {
                    "date": cur_date,
                    "shift_code": "MIN5",
                    "shift_name": f"Mínimo {MIN_DOCTORS_DAILY} médicos (actual: {working_count_by_date[cur_date]})",
                }
            )

    dual_unbalanced_count = 0
    for doc in doctors:
        if doc.id not in dual_guard_ids or doc.id in part_time_doc_ids:
            continue
        gd_c = sum(shift_counts[doc.id][c] for c in WORK_DAY_SHIFTS)
        gn_c = sum(shift_counts[doc.id][c] for c in WORK_NIGHT_SHIFTS)
        if abs(gd_c - gn_c) > 1:
            dual_unbalanced_count += 1
        elif gd_c == gn_c + 1:
            if assignments_by_user[doc.id].get(last_day) not in WORK_DAY_SHIFTS:
                dual_unbalanced_count += 1
        elif gn_c == gd_c + 1:
            if (
                assignments_by_user[doc.id].get(first_day) not in WORK_NIGHT_SHIFTS
                and extra_by_user[doc.id].get(first_day) not in WORK_NIGHT_SHIFTS
            ):
                dual_unbalanced_count += 1

    if commit_result:
        db.session.commit()
    else:
        db.session.flush()
    report = build_draft_compliance_report(year, month)
    return {
        "assigned_count": assigned_count,
        "unfilled_slots": unfilled_slots,
        "report": report,
        "dual_unbalanced_count": dual_unbalanced_count,
    }


def _snapshot_from_draft_rows(rows: list[DraftShiftAssignment]) -> list[dict]:
    return [
        {
            "user_id": r.user_id,
            "date": r.date,
            "shift_code": r.shift_code,
            "extra_shift_code": r.extra_shift_code,
            "batch_group_id": r.batch_group_id,
            "batch_weekdays": r.batch_weekdays,
        }
        for r in rows
    ]


def _apply_snapshot_to_draft(snapshot_rows: list[dict], first_day: date, last_day: date) -> None:
    stale_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all()
    for stale in stale_rows:
        db.session.delete(stale)
    db.session.flush()
    for r in snapshot_rows:
        db.session.add(
            DraftShiftAssignment(
                user_id=r["user_id"],
                date=r["date"],
                shift_code=r["shift_code"],
                extra_shift_code=r.get("extra_shift_code"),
                batch_group_id=r.get("batch_group_id"),
                batch_weekdays=r.get("batch_weekdays"),
            )
        )
    db.session.flush()


def _extract_batch_groups_from_snapshot(
    rows: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    non_group: list[dict] = []
    primary_by_key: dict[tuple[str, date], list[dict]] = defaultdict(list)
    pair_by_key: dict[tuple[int, date, str], dict] = {}

    for r in rows:
        gid = r.get("batch_group_id")
        if not gid:
            non_group.append(dict(r))
        elif gid.startswith("pair:") or gid.startswith("ipair:"):
            pair_by_key[(r["user_id"], r["date"], gid)] = dict(r)
        else:
            primary_by_key[(gid, r["date"])].append(dict(r))

    used_pair_keys: set[tuple[int, date, str]] = set()
    groups: list[dict] = []
    for (gid, grp_date), p_rows in sorted(primary_by_key.items(), key=lambda x: (x[0][1], x[0][0])):
        allowed_wds: set[int] = set()
        for r in p_rows:
            bw = r.get("batch_weekdays") or ""
            for part in bw.split(","):
                part = part.strip()
                if part.isdigit():
                    allowed_wds.add(int(part))
        if not allowed_wds:
            allowed_wds = {grp_date.weekday()}

        pair_gid = None
        if gid.startswith("same:"):
            pair_gid = "pair:" + gid[5:]
        elif gid.startswith("ind:"):
            pair_gid = "ipair:" + gid[4:]

        members = []
        nxt_d = grp_date + timedelta(days=1)
        for r in p_rows:
            paired_gn = None
            paired_wd = None
            if pair_gid is not None:
                pk = (r["user_id"], nxt_d, pair_gid)
                pr = pair_by_key.get(pk)
                if pr is not None:
                    paired_gn = pr["shift_code"]
                    paired_wd = pr.get("batch_weekdays")
                    used_pair_keys.add(pk)
            members.append(
                {
                    "user_id": r["user_id"],
                    "shift_code": r["shift_code"],
                    "extra_shift_code": r.get("extra_shift_code"),
                    "batch_weekdays": r.get("batch_weekdays"),
                    "paired_gn": paired_gn,
                    "paired_wd": paired_wd,
                }
            )
        groups.append(
            {
                "group_id": gid,
                "pair_gid": pair_gid,
                "orig_date": grp_date,
                "current_date": grp_date,
                "allowed_weekdays": allowed_wds,
                "members": members,
            }
        )

    orphan_group_rows = [
        dict(r) for k, r in pair_by_key.items() if k not in used_pair_keys
    ]
    return non_group, groups, orphan_group_rows


def _build_snapshot_from_groups(
    non_group: list[dict],
    groups: list[dict],
    orphan_group_rows: list[dict],
) -> tuple[list[dict], set[tuple[int, date]]]:
    group_cells: set[tuple[int, date]] = set()
    for g in groups:
        cur_d = g["current_date"]
        nxt_d = cur_d + timedelta(days=1)
        for m in g["members"]:
            group_cells.add((m["user_id"], cur_d))
            if m["paired_gn"]:
                group_cells.add((m["user_id"], nxt_d))

    snapshot: list[dict] = []
    seen_keys: set[tuple[int, date]] = set()
    for r in non_group:
        k = (r["user_id"], r["date"])
        if k in group_cells or k in seen_keys:
            continue
        seen_keys.add(k)
        snapshot.append(dict(r))

    for r in orphan_group_rows:
        k = (r["user_id"], r["date"])
        if k in group_cells or k in seen_keys:
            continue
        seen_keys.add(k)
        snapshot.append(dict(r))

    for g in groups:
        cur_d = g["current_date"]
        nxt_d = cur_d + timedelta(days=1)
        default_wd_csv = ",".join(str(w) for w in sorted(g["allowed_weekdays"]))
        for m in g["members"]:
            k = (m["user_id"], cur_d)
            if k not in seen_keys:
                seen_keys.add(k)
                snapshot.append(
                    {
                        "user_id": m["user_id"],
                        "date": cur_d,
                        "shift_code": m["shift_code"],
                        "extra_shift_code": m.get("extra_shift_code"),
                        "batch_group_id": g["group_id"],
                        "batch_weekdays": m.get("batch_weekdays") or default_wd_csv,
                    }
                )
            if m["paired_gn"]:
                pk = (m["user_id"], nxt_d)
                if pk not in seen_keys:
                    seen_keys.add(pk)
                    snapshot.append(
                        {
                            "user_id": m["user_id"],
                            "date": nxt_d,
                            "shift_code": m["paired_gn"],
                            "extra_shift_code": None,
                            "batch_group_id": g["pair_gid"],
                            "batch_weekdays": str(nxt_d.weekday()),
                        }
                    )

    protected_keys = {
        (r["user_id"], r["date"]) for r in snapshot if r.get("batch_group_id")
    }
    return snapshot, protected_keys


def _can_place_batch_group_on_date(
    group: dict,
    cand_date: date,
    last_day: date,
    non_group: list[dict],
    other_groups: list[dict],
    orphan_group_rows: list[dict],
    boundary_assigns: dict[int, dict[date, str]],
    boundary_extras: dict[int, dict[date, str | None]],
    doc_by_id: dict[int, User],
    holidays_set: set[date],
    unavail_by_user: dict[int, list[Unavailability]],
) -> bool:
    if cand_date.weekday() not in group["allowed_weekdays"]:
        return False
    if any(m["paired_gn"] for m in group["members"]) and cand_date == last_day:
        return False

    occ_by_user: dict[int, dict[date, str]] = defaultdict(dict)
    extra_by_user: dict[int, dict[date, str | None]] = defaultdict(dict)
    taken_guards: dict[date, set[str]] = defaultdict(set)

    for uid, dmap in boundary_assigns.items():
        for dt, code in dmap.items():
            occ_by_user[uid][dt] = code
            if code in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards[dt].add(code)
    for uid, emap in boundary_extras.items():
        for dt, ecode in emap.items():
            if ecode:
                extra_by_user[uid][dt] = ecode
                if ecode in SINGLE_SLOT_GUARD_SHIFTS:
                    taken_guards[dt].add(ecode)

    for r in non_group + orphan_group_rows:
        if r["shift_code"] == "F":
            continue
        uid = r["user_id"]
        dt = r["date"]
        occ_by_user[uid][dt] = r["shift_code"]
        if r.get("extra_shift_code"):
            extra_by_user[uid][dt] = r["extra_shift_code"]
            if r["extra_shift_code"] in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards[dt].add(r["extra_shift_code"])
        if r["shift_code"] in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards[dt].add(r["shift_code"])

    for og in other_groups:
        og_d = og["current_date"]
        og_nxt = og_d + timedelta(days=1)
        for m in og["members"]:
            uid = m["user_id"]
            occ_by_user[uid][og_d] = m["shift_code"]
            if m["shift_code"] in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards[og_d].add(m["shift_code"])
            if m["paired_gn"]:
                occ_by_user[uid][og_nxt] = m["paired_gn"]
                if m["paired_gn"] in SINGLE_SLOT_GUARD_SHIFTS:
                    taken_guards[og_nxt].add(m["paired_gn"])

    nxt_d = cand_date + timedelta(days=1)
    for m in group["members"]:
        uid = m["user_id"]
        doc = doc_by_id.get(uid)
        if doc is None:
            return False
        s_code = m["shift_code"]
        if cand_date in occ_by_user[uid]:
            return False
        if s_code in SINGLE_SLOT_GUARD_SHIFTS and s_code in taken_guards[cand_date]:
            return False
        res = validate_assignment(
            user=doc,
            target_date=cand_date,
            shift_code=s_code,
            existing_assignments_by_date=occ_by_user[uid],
            holidays_set=holidays_set,
            unavailabilities=unavail_by_user[uid],
            other_assigned_codes_on_date=taken_guards[cand_date],
            existing_extra_by_date=extra_by_user[uid],
        )
        if res["errors"]:
            return False
        occ_by_user[uid][cand_date] = s_code
        if s_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards[cand_date].add(s_code)

        p_gn = m["paired_gn"]
        if p_gn:
            if nxt_d in occ_by_user[uid] or p_gn in taken_guards[nxt_d]:
                return False
            res_p = validate_assignment(
                user=doc,
                target_date=nxt_d,
                shift_code=p_gn,
                existing_assignments_by_date=occ_by_user[uid],
                holidays_set=holidays_set,
                unavailabilities=unavail_by_user[uid],
                other_assigned_codes_on_date=taken_guards[nxt_d],
                existing_extra_by_date=extra_by_user[uid],
            )
            if res_p["errors"]:
                return False
            occ_by_user[uid][nxt_d] = p_gn
            if p_gn in SINGLE_SLOT_GUARD_SHIFTS:
                taken_guards[nxt_d].add(p_gn)

    return True


def _fit_score_for_generation(pass_res: dict) -> tuple[int, int, int, int]:
    rep = pass_res["report"]
    unfilled = len(pass_res["unfilled_slots"])
    unmet_hours = sum(1 for ds in rep["doctor_summaries"] if not ds["hours_met"])
    unmet_quotas = sum(
        1 for ds in rep["doctor_summaries"] if any(not q["met"] for q in ds["quotas"])
    )
    unbalanced = int(pass_res.get("dual_unbalanced_count", 0))
    return (unfilled, unmet_hours, unmet_quotas, unbalanced)


def generate_month_schedule(
    year: int,
    month: int,
    keep_existing: bool = False,
    variation_seed: int = 0,
    preserve_groups: bool = False,
) -> dict:
    """Auto-generate a monthly 150-hour draft shift schedule in DraftShiftAssignment.

    When existing batch-assigned group blocks are preserved (keep_existing=True or
    preserve_groups=True), pre-assigned groups stay protected on their chosen shift
    and are automatically relocated to another calendar date of the exact same
    selected weekday if needed to fit global coverage, quotas, and hour targets.
    """
    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    for doc in doctors:
        ensure_doctor_restrictions(doc)
    db.session.flush()

    days_in_month = calendar.monthrange(year, month)[1]
    first_day, last_day, prev_day, next_day, holidays_set, unavail_by_user = _load_month_inputs(
        year, month, doctors
    )
    existing_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all()
    has_groups = any(r.batch_group_id is not None for r in existing_rows)

    if (not keep_existing and not preserve_groups) or not has_groups:
        res = _run_single_generation_pass(
            year,
            month,
            keep_existing=keep_existing,
            variation_seed=variation_seed,
            batch_group_keys=set(),
            commit_result=True,
        )
        res["relocated_groups"] = []
        return res

    baseline_rows = _snapshot_from_draft_rows(
        existing_rows
        if keep_existing
        else [r for r in existing_rows if r.batch_group_id is not None]
    )
    non_group, groups, orphan_group_rows = _extract_batch_groups_from_snapshot(baseline_rows)
    if not groups:
        res = _run_single_generation_pass(
            year,
            month,
            keep_existing=keep_existing,
            variation_seed=variation_seed,
            batch_group_keys=set(),
            commit_result=True,
        )
        res["relocated_groups"] = []
        return res

    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]
    doc_by_id = {d.id: d for d in doctors}
    boundary_assigns: dict[int, dict[date, str]] = defaultdict(dict)
    boundary_extras: dict[int, dict[date, str | None]] = defaultdict(dict)
    _load_boundary_rows(prev_day, next_day, boundary_assigns, boundary_extras)
    rng = random.Random(variation_seed) if variation_seed else None

    initial_orig_dates = [g["orig_date"] for g in groups]

    # Step A: Pre-pass conflict relocation (still strictly within allowed_weekdays)
    for idx, g in enumerate(groups):
        others = [og for j, og in enumerate(groups) if j != idx]
        if _can_place_batch_group_on_date(
            g,
            g["current_date"],
            last_day,
            non_group,
            others,
            orphan_group_rows,
            boundary_assigns,
            boundary_extras,
            doc_by_id,
            holidays_set,
            unavail_by_user,
        ):
            continue
        cand_dates = [
            d
            for d in all_dates
            if d != g["current_date"] and d.weekday() in g["allowed_weekdays"]
        ]
        if rng is not None:
            rng.shuffle(cand_dates)
        for cand_d in cand_dates:
            if _can_place_batch_group_on_date(
                g,
                cand_d,
                last_day,
                non_group,
                others,
                orphan_group_rows,
                boundary_assigns,
                boundary_extras,
                doc_by_id,
                holidays_set,
                unavail_by_user,
            ):
                g["current_date"] = cand_d
                break

    def _run_trial(trial_groups: list[dict]) -> tuple[dict, tuple[int, int, int, int], list[dict]]:
        snap, prot_keys = _build_snapshot_from_groups(non_group, trial_groups, orphan_group_rows)
        _apply_snapshot_to_draft(snap, first_day, last_day)
        pass_res = _run_single_generation_pass(
            year,
            month,
            keep_existing=True,
            variation_seed=variation_seed,
            batch_group_keys=prot_keys,
            commit_result=False,
        )
        final_rows = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= first_day,
            DraftShiftAssignment.date <= last_day,
        ).all()
        return pass_res, _fit_score_for_generation(pass_res), _snapshot_from_draft_rows(final_rows)

    best_res, best_score, best_snapshot = _run_trial(groups)
    best_group_dates = [g["current_date"] for g in groups]
    last_snapshot_was_best = True

    if best_score > (0, 0, 0, 0):
        unfilled_dates = {slot["date"] for slot in best_res["unfilled_slots"]}
        bad_doc_ids = {
            ds["id"]
            for ds in best_res["report"]["doctor_summaries"]
            if not ds["hours_met"] or any(not q["met"] for q in ds["quotas"])
        }
        group_order = list(range(len(groups)))
        group_order.sort(
            key=lambda i: (
                0 if groups[i]["current_date"] in unfilled_dates else 1,
                0 if any(m["user_id"] in bad_doc_ids for m in groups[i]["members"]) else 1,
                i,
            )
        )

        candidate_moves: list[tuple[int, date]] = []
        for g_idx in group_order:
            g = groups[g_idx]
            others = [og for j, og in enumerate(groups) if j != g_idx]
            alt_dates = [
                d
                for d in all_dates
                if d != g["current_date"] and d.weekday() in g["allowed_weekdays"]
            ]
            if rng is not None:
                rng.shuffle(alt_dates)
            alt_dates.sort(
                key=lambda d: (
                    1 if d in unfilled_dates else 0,
                    0 if d.weekday() == g["current_date"].weekday() else 1,
                    0 if d.day <= 3 else 1,
                )
            )
            for cand_d in alt_dates:
                if _can_place_batch_group_on_date(
                    g,
                    cand_d,
                    last_day,
                    non_group,
                    others,
                    orphan_group_rows,
                    boundary_assigns,
                    boundary_extras,
                    doc_by_id,
                    holidays_set,
                    unavail_by_user,
                ):
                    candidate_moves.append((g_idx, cand_d))

        max_extra_trials = 7
        for g_idx, cand_d in candidate_moves[:max_extra_trials]:
            trial_groups = [
                {
                    **g,
                    "current_date": cand_d if i == g_idx else g["current_date"],
                }
                for i, g in enumerate(groups)
            ]
            t_res, t_score, t_snap = _run_trial(trial_groups)
            if t_score < best_score:
                best_res = t_res
                best_score = t_score
                best_snapshot = t_snap
                best_group_dates = [g["current_date"] for g in trial_groups]
                last_snapshot_was_best = True
                if best_score == (0, 0, 0, 0):
                    break
            else:
                last_snapshot_was_best = False

    if not last_snapshot_was_best:
        _apply_snapshot_to_draft(best_snapshot, first_day, last_day)
        db.session.commit()
        best_res["report"] = build_draft_compliance_report(year, month)
    else:
        db.session.commit()

    relocated_groups = []
    for idx, g in enumerate(groups):
        if best_group_dates[idx] != initial_orig_dates[idx]:
            relocated_groups.append(
                {
                    "group_id": g["group_id"],
                    "shift_codes": sorted({m["shift_code"] for m in g["members"]}),
                    "doctor_count": len(g["members"]),
                    "from_date": initial_orig_dates[idx],
                    "to_date": best_group_dates[idx],
                }
            )
    best_res["relocated_groups"] = relocated_groups
    return best_res


def batch_assign_group_to_draft(
    year: int,
    month: int,
    doctor_ids: list[int],
    shift_code: str,
    days_per_doctor: int,
    mode: str = "total",
    weekday_filter: set[int] | None = None,
    allow_guard_overflow: bool = True,
    same_day: bool = False,
    random_seed: int | None = None,
) -> dict:
    """Batch-assign a shift type for a selected group of doctors into DraftShiftAssignment."""
    if shift_code not in ALL_WORK_SHIFTS or days_per_doctor < 1:
        return {"total_added": 0, "per_doctor": [], "shortfalls": []}

    selected_doctors = (
        User.query.filter(
            User.id.in_(doctor_ids),
            User.role == "doctor",
            User.is_active_doctor.is_(True),
        )
        .order_by(User.name)
        .all()
    )
    if not selected_doctors:
        return {"total_added": 0, "per_doctor": [], "shortfalls": []}

    if same_day and shift_code in SINGLE_SLOT_GUARD_SHIFTS and len(selected_doctors) > 3:
        return {
            "total_added": 0,
            "per_doctor": [],
            "shortfalls": [],
            "error": "Para guardias (GD o GN) en el mismo día puedes seleccionar máximo 3 médicos a la vez.",
        }

    all_active_doctors = User.query.filter_by(role="doctor", is_active_doctor=True).all()
    for doc in all_active_doctors:
        ensure_doctor_restrictions(doc)
    db.session.flush()

    days_in_month = calendar.monthrange(year, month)[1]
    first_day, last_day, prev_day, next_day, holidays_set, unavail_by_user = _load_month_inputs(
        year, month, all_active_doctors
    )
    part_time_doc_ids = {
        doc.id
        for doc in all_active_doctors
        if has_part_time_in_month(unavail_by_user[doc.id], year, month)
    }
    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]
    candidate_dates = [
        d for d in all_dates if weekday_filter is None or d.weekday() in weekday_filter
    ]

    if same_day and shift_code in WORK_DAY_SHIFTS:
        candidate_codes: tuple[str, ...] = tuple(
            [shift_code] + [c for c in WORK_DAY_SHIFTS if c != shift_code]
        )
    elif same_day and shift_code in WORK_NIGHT_SHIFTS:
        candidate_codes = tuple(
            [shift_code] + [c for c in WORK_NIGHT_SHIFTS if c != shift_code]
        )
    elif allow_guard_overflow and shift_code == "GD":
        candidate_codes = ("GD", "GD1", "GD2")
    elif allow_guard_overflow and shift_code == "GN":
        candidate_codes = ("GN", "GN1", "GN2")
    else:
        candidate_codes = (shift_code,)

    assignments_by_user: dict[int, dict[date, str]] = defaultdict(dict)
    extra_by_user: dict[int, dict[date, str | None]] = defaultdict(dict)
    _load_boundary_rows(prev_day, next_day, assignments_by_user, extra_by_user)

    hours_by_user: dict[int, int] = defaultdict(int)
    sundays_worked: dict[int, set[date]] = defaultdict(set)
    taken_guards_by_date: dict[date, set[str]] = defaultdict(set)
    working_count_by_date: dict[date, int] = defaultdict(int)
    existing_code_count: Counter = Counter()
    row_obj_by_user_date: dict[tuple[int, date], DraftShiftAssignment] = {}

    for row in DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all():
        row_obj_by_user_date[(row.user_id, row.date)] = row
        assignments_by_user[row.user_id][row.date] = row.shift_code
        if row.extra_shift_code:
            extra_by_user[row.user_id][row.date] = row.extra_shift_code
        hours_by_user[row.user_id] += effective_shift_hours(
            row.shift_code,
            row.date,
            holidays_set,
            extra_shift_code=row.extra_shift_code,
            is_part_time=(row.user_id in part_time_doc_ids),
        )
        if row.shift_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[row.date].add(row.shift_code)
        if row.extra_shift_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[row.date].add(row.extra_shift_code)
        if row.shift_code not in CREDIT_SHIFTS:
            working_count_by_date[row.date] += 1
            if row.date.weekday() == 6:
                sundays_worked[row.user_id].add(row.date)
        if row.shift_code in candidate_codes:
            existing_code_count[row.user_id] += 1

    target_hours = {
        doc.id: compute_monthly_target_hours(doc, unavail_by_user[doc.id], year, month)
        for doc in selected_doctors
    }
    needed: dict[int, int] = {}
    for doc in selected_doctors:
        if mode == "add":
            needed[doc.id] = days_per_doctor
        else:
            needed[doc.id] = max(0, days_per_doctor - existing_code_count[doc.id])

    def _can_batch_assign(doc: User, cur_date: date, c_code: str, temp_taken: set[str]) -> bool:
        existing = assignments_by_user[doc.id].get(cur_date)
        if existing is not None and existing != "F":
            return False
        if c_code in SINGLE_SLOT_GUARD_SHIFTS and (
            c_code in taken_guards_by_date[cur_date] or c_code in temp_taken
        ):
            return False
        is_pt = doc.id in part_time_doc_ids
        old_f = (
            effective_shift_hours("F", cur_date, holidays_set, is_part_time=is_pt)
            if existing == "F"
            else 0
        )
        delta = (
            effective_shift_hours(c_code, cur_date, holidays_set, is_part_time=is_pt) - old_f
        )
        if hours_by_user[doc.id] + delta > target_hours[doc.id]:
            return False
        res = validate_assignment(
            user=doc,
            target_date=cur_date,
            shift_code=c_code,
            existing_assignments_by_date=assignments_by_user[doc.id],
            holidays_set=holidays_set,
            unavailabilities=unavail_by_user[doc.id],
            other_assigned_codes_on_date=taken_guards_by_date[cur_date] | temp_taken,
            existing_extra_by_date=extra_by_user[doc.id],
        )
        return len(res["errors"]) == 0

    def _pick_paired_gn(
        doc: User,
        cur_date: date,
        gd_code: str,
        temp_taken_gd: set[str],
        temp_taken_gn: set[str],
    ) -> str | None:
        """Return a valid next-day GN* code for (doc, cur_date, gd_code), '' if no pairing needed, or None if infeasible."""
        if gd_code not in WORK_DAY_SHIFTS or not can_doctor_work_night_guards(doc) or cur_date >= last_day:
            return ""
        nxt_date = cur_date + timedelta(days=1)
        existing_nxt = assignments_by_user[doc.id].get(nxt_date)
        if existing_nxt is not None and existing_nxt != "F":
            return None

        is_pt = doc.id in part_time_doc_ids
        existing_cur = assignments_by_user[doc.id].get(cur_date)
        old_f_cur = (
            effective_shift_hours("F", cur_date, holidays_set, is_part_time=is_pt)
            if existing_cur == "F"
            else 0
        )
        old_f_nxt = (
            effective_shift_hours("F", nxt_date, holidays_set, is_part_time=is_pt)
            if existing_nxt == "F"
            else 0
        )
        d1 = effective_shift_hours(gd_code, cur_date, holidays_set, is_part_time=is_pt) - old_f_cur

        gn_pref = gd_code.replace("D", "N")
        gn_order = [gn_pref] + [c for c in WORK_NIGHT_SHIFTS if c != gn_pref]

        # Temporarily place GD* on cur_date to validate next-day GN*
        prev_taken = gd_code in taken_guards_by_date[cur_date]
        assignments_by_user[doc.id][cur_date] = gd_code
        taken_guards_by_date[cur_date].add(gd_code)
        chosen_gn = None
        try:
            for gn_code in gn_order:
                if (
                    gn_code in taken_guards_by_date[nxt_date]
                    or gn_code in temp_taken_gn
                ):
                    continue
                d2 = effective_shift_hours(gn_code, nxt_date, holidays_set, is_part_time=is_pt) - old_f_nxt
                if hours_by_user[doc.id] + d1 + d2 > target_hours[doc.id]:
                    continue
                res = validate_assignment(
                    user=doc,
                    target_date=nxt_date,
                    shift_code=gn_code,
                    existing_assignments_by_date=assignments_by_user[doc.id],
                    holidays_set=holidays_set,
                    unavailabilities=unavail_by_user[doc.id],
                    other_assigned_codes_on_date=taken_guards_by_date[nxt_date] | temp_taken_gn,
                    existing_extra_by_date=extra_by_user[doc.id],
                )
                if not res["errors"]:
                    chosen_gn = gn_code
                    break
        finally:
            if not prev_taken:
                taken_guards_by_date[cur_date].discard(gd_code)
            if existing_cur is None:
                assignments_by_user[doc.id].pop(cur_date, None)
            else:
                assignments_by_user[doc.id][cur_date] = existing_cur

        return chosen_gn

    rng = random.Random(random_seed) if random_seed is not None else random.SystemRandom()
    batch_token = f"{rng.randrange(16**8):08x}"
    wd_csv = (
        ",".join(str(wd) for wd in sorted(weekday_filter))
        if weekday_filter
        else "0,1,2,3,4,5,6"
    )

    def _place_batch_row(
        doc: User,
        chosen_date: date,
        chosen_code: str,
        group_id: str | None = None,
        allowed_wd_csv: str | None = None,
    ) -> None:
        is_pt = doc.id in part_time_doc_ids
        existing_row = row_obj_by_user_date.get((doc.id, chosen_date))
        if existing_row is not None and existing_row.shift_code == "F":
            hours_by_user[doc.id] -= effective_shift_hours(
                "F", chosen_date, holidays_set, is_part_time=is_pt
            )
            existing_row.shift_code = chosen_code
            existing_row.batch_group_id = group_id
            existing_row.batch_weekdays = allowed_wd_csv
        else:
            row = DraftShiftAssignment(
                user_id=doc.id,
                date=chosen_date,
                shift_code=chosen_code,
                batch_group_id=group_id,
                batch_weekdays=allowed_wd_csv,
            )
            db.session.add(row)
            row_obj_by_user_date[(doc.id, chosen_date)] = row

        assignments_by_user[doc.id][chosen_date] = chosen_code
        hours_by_user[doc.id] += effective_shift_hours(
            chosen_code, chosen_date, holidays_set, is_part_time=is_pt
        )
        if chosen_code in SINGLE_SLOT_GUARD_SHIFTS:
            taken_guards_by_date[chosen_date].add(chosen_code)
        working_count_by_date[chosen_date] += 1
        if chosen_date.weekday() == 6:
            sundays_worked[doc.id].add(chosen_date)

    added: Counter = Counter()
    total_added = 0
    paired_gn_added = 0

    if same_day:
        rounds_needed = max(needed.values(), default=0)
        for round_idx in range(rounds_needed):
            best_day = None
            best_assignments = None
            best_score = None
            date_rand = {d: rng.random() for d in candidate_dates}

            for cur_date in candidate_dates:
                temp_taken: set[str] = set()
                temp_taken_next: set[str] = set()
                day_plan = []
                feasible = True
                for doc in selected_doctors:
                    if added[doc.id] >= needed[doc.id]:
                        continue
                    picked = None
                    picked_gn = ""
                    for c_code in candidate_codes:
                        if not _can_batch_assign(doc, cur_date, c_code, temp_taken):
                            continue
                        paired_gn = _pick_paired_gn(
                            doc, cur_date, c_code, temp_taken, temp_taken_next
                        )
                        if paired_gn is None:
                            continue
                        picked = c_code
                        picked_gn = paired_gn
                        break
                    if picked is None:
                        feasible = False
                        break
                    day_plan.append((doc, picked, picked_gn))
                    if picked in SINGLE_SLOT_GUARD_SHIFTS:
                        temp_taken.add(picked)
                    if picked_gn:
                        temp_taken_next.add(picked_gn)

                if not feasible or not day_plan:
                    continue

                def _batch_week_guard_ov(doc_obj: User, dt: date, g_code: str) -> int:
                    wk = dt.isocalendar()[:2]
                    if g_code in WORK_DAY_SHIFTS:
                        return sum(
                            1
                            for d_k, c_v in assignments_by_user[doc_obj.id].items()
                            if first_day <= d_k <= last_day
                            and d_k.isocalendar()[:2] == wk
                            and c_v in WORK_DAY_SHIFTS
                        )
                    if g_code in WORK_NIGHT_SHIFTS:
                        return sum(
                            1
                            for d_k, c_v in assignments_by_user[doc_obj.id].items()
                            if first_day <= d_k <= last_day
                            and d_k.isocalendar()[:2] == wk
                            and (
                                c_v in WORK_NIGHT_SHIFTS
                                or extra_by_user[doc_obj.id].get(d_k) in WORK_NIGHT_SHIFTS
                            )
                        )
                    return 0

                is_sun = cur_date.weekday() == 6
                unpaired_last = 1 if (cur_date == last_day and any(can_doctor_work_night_guards(d) and p in WORK_DAY_SHIFTS for d, p, _ in day_plan)) else 0
                wk_guard_penalty = sum(
                    _batch_week_guard_ov(d, cur_date, p)
                    + (_batch_week_guard_ov(d, cur_date + timedelta(days=1), pgn) if pgn else 0)
                    for d, p, pgn in day_plan
                )
                sun_penalty = sum(len(sundays_worked[d.id]) for d, _, _ in day_plan) if is_sun else 0
                adj_penalty = sum(
                    1
                    for d, _, _ in day_plan
                    if (cur_date - timedelta(days=1)) in assignments_by_user[d.id]
                    or (cur_date + timedelta(days=1)) in assignments_by_user[d.id]
                )
                score = (unpaired_last, wk_guard_penalty, sun_penalty, adj_penalty, date_rand[cur_date], working_count_by_date[cur_date])
                if best_score is None or score < best_score:
                    best_score = score
                    best_day = cur_date
                    best_assignments = day_plan

            if best_day is None or best_assignments is None:
                break

            grp_id = f"same:{batch_token}:{round_idx}"
            pair_grp_id = f"pair:{batch_token}:{round_idx}"
            grp_wd_csv = wd_csv or str(best_day.weekday())
            for doc, chosen_code, paired_gn in best_assignments:
                _place_batch_row(
                    doc,
                    best_day,
                    chosen_code,
                    group_id=grp_id,
                    allowed_wd_csv=grp_wd_csv,
                )
                added[doc.id] += 1
                total_added += 1
                if paired_gn:
                    _place_batch_row(
                        doc,
                        best_day + timedelta(days=1),
                        paired_gn,
                        group_id=pair_grp_id,
                        allowed_wd_csv=str((best_day + timedelta(days=1)).weekday()),
                    )
                    paired_gn_added += 1
    else:
        ind_round = 0
        while True:
            progressed = False
            ind_round += 1
            for doc in selected_doctors:
                if added[doc.id] >= needed[doc.id]:
                    continue

                best_choice = None
                best_score = None

                for cur_date in candidate_dates:
                    existing = assignments_by_user[doc.id].get(cur_date)
                    if existing is not None and existing != "F":
                        continue
                    is_sun = cur_date.weekday() == 6
                    consec_sun = (
                        1 if (is_sun and (cur_date - timedelta(days=7)) in sundays_worked[doc.id]) else 0
                    )
                    adj_dist = 0
                    if (cur_date - timedelta(days=1)) in assignments_by_user[doc.id]:
                        adj_dist += 2
                    if (cur_date + timedelta(days=1)) in assignments_by_user[doc.id]:
                        adj_dist += 2
                    if (cur_date - timedelta(days=2)) in assignments_by_user[doc.id]:
                        adj_dist += 1
                    if (cur_date + timedelta(days=2)) in assignments_by_user[doc.id]:
                        adj_dist += 1

                    for c_code in candidate_codes:
                        if not _can_batch_assign(doc, cur_date, c_code, set()):
                            continue
                        paired_gn = _pick_paired_gn(doc, cur_date, c_code, set(), set())
                        if paired_gn is None:
                            continue
                        unpaired_last = (
                            1
                            if (cur_date == last_day and c_code in WORK_DAY_SHIFTS and can_doctor_work_night_guards(doc))
                            else 0
                        )
                        wk_ov = 0
                        if c_code in WORK_DAY_SHIFTS:
                            wk_ov += sum(
                                1
                                for d_k, c_v in assignments_by_user[doc.id].items()
                                if first_day <= d_k <= last_day
                                and d_k.isocalendar()[:2] == cur_date.isocalendar()[:2]
                                and c_v in WORK_DAY_SHIFTS
                            )
                        elif c_code in WORK_NIGHT_SHIFTS:
                            wk_ov += sum(
                                1
                                for d_k, c_v in assignments_by_user[doc.id].items()
                                if first_day <= d_k <= last_day
                                and d_k.isocalendar()[:2] == cur_date.isocalendar()[:2]
                                and (
                                    c_v in WORK_NIGHT_SHIFTS
                                    or extra_by_user[doc.id].get(d_k) in WORK_NIGHT_SHIFTS
                                )
                            )
                        if paired_gn:
                            nxt_wk = (cur_date + timedelta(days=1)).isocalendar()[:2]
                            wk_ov += sum(
                                1
                                for d_k, c_v in assignments_by_user[doc.id].items()
                                if first_day <= d_k <= last_day
                                and d_k.isocalendar()[:2] == nxt_wk
                                and (
                                    c_v in WORK_NIGHT_SHIFTS
                                    or extra_by_user[doc.id].get(d_k) in WORK_NIGHT_SHIFTS
                                )
                            )
                        score = (
                            unpaired_last,
                            wk_ov,
                            0 if c_code == shift_code else 1,
                            len(sundays_worked[doc.id]) if is_sun else 0,
                            consec_sun,
                            adj_dist,
                            rng.random(),
                            working_count_by_date[cur_date],
                        )
                        if best_score is None or score < best_score:
                            best_score = score
                            best_choice = (cur_date, c_code, paired_gn)

                if best_choice is not None:
                    grp_id = f"ind:{batch_token}:{doc.id}:{ind_round}"
                    pair_grp_id = f"ipair:{batch_token}:{doc.id}:{ind_round}"
                    grp_wd_csv = wd_csv or str(best_choice[0].weekday())
                    _place_batch_row(
                        doc,
                        best_choice[0],
                        best_choice[1],
                        group_id=grp_id,
                        allowed_wd_csv=grp_wd_csv,
                    )
                    added[doc.id] += 1
                    total_added += 1
                    if best_choice[2]:
                        _place_batch_row(
                            doc,
                            best_choice[0] + timedelta(days=1),
                            best_choice[2],
                            group_id=pair_grp_id,
                            allowed_wd_csv=str((best_choice[0] + timedelta(days=1)).weekday()),
                        )
                        paired_gn_added += 1
                    progressed = True

            if not progressed:
                break

    db.session.commit()

    per_doctor = []
    shortfalls = []
    for doc in selected_doctors:
        info = {
            "id": doc.id,
            "name": doc.name,
            "added": added[doc.id],
            "requested": needed[doc.id],
            "total_code_days": existing_code_count[doc.id] + added[doc.id],
        }
        per_doctor.append(info)
        if added[doc.id] < needed[doc.id]:
            shortfalls.append(info)

    return {
        "total_added": total_added,
        "paired_gn_added": paired_gn_added,
        "per_doctor": per_doctor,
        "shortfalls": shortfalls,
    }


def build_draft_compliance_report(year: int, month: int) -> dict:
    """Inspect current DraftShiftAssignment for (year, month) against all rules and 150h target."""
    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    days_in_month = calendar.monthrange(year, month)[1]
    first_day = date(year, month, 1)
    last_day = date(year, month, days_in_month)
    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]

    holidays_set = {
        h.date
        for h in Holiday.query.filter(Holiday.date >= first_day, Holiday.date <= last_day).all()
    }
    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all()

    by_user_rows: dict[int, list[DraftShiftAssignment]] = defaultdict(list)
    codes_by_date: dict[date, list[str]] = defaultdict(list)
    working_doctors_by_date: dict[date, int] = defaultdict(int)
    for row in draft_rows:
        by_user_rows[row.user_id].append(row)
        codes_by_date[row.date].append(row.shift_code)
        if row.extra_shift_code:
            codes_by_date[row.date].append(row.extra_shift_code)
        if row.shift_code not in CREDIT_SHIFTS:
            working_doctors_by_date[row.date] += 1

    doctor_summaries = []
    all_hours_met = True
    all_quotas_met = True
    all_restrictions_reviewed = True

    for doc in doctors:
        rule = ensure_doctor_restrictions(doc)
        if not rule.restrictions_reviewed:
            all_restrictions_reviewed = False

        is_pt = has_part_time_in_month(doc.unavailabilities, year, month)
        is_unrestricted = is_unrestricted_for_guards(doc, is_part_time=is_pt)

        total_hours = 0
        counts = Counter()
        sundays_count = 0

        for row in by_user_rows[doc.id]:
            total_hours += effective_shift_hours(
                row.shift_code,
                row.date,
                holidays_set,
                extra_shift_code=row.extra_shift_code,
                is_part_time=is_pt,
            )
            counts[row.shift_code] += 1
            if row.extra_shift_code:
                counts[row.extra_shift_code] += 1
            if row.date.weekday() == 6 and row.shift_code not in CREDIT_SHIFTS:
                sundays_count += 1

        target_h = compute_monthly_target_hours(doc, doc.unavailabilities, year, month)
        has_vac_in_month = any(
            u.reason == "Vacaciones" and u.start_date <= last_day and u.end_date >= first_day
            for u in doc.unavailabilities
        )
        hours_met = (total_hours == target_h) or (
            (has_vac_in_month or is_pt) and target_h <= total_hours < target_h + 6
        )
        if not hours_met:
            all_hours_met = False

        quotas_summary = []
        for q in doc.shift_quotas:
            if q.can_work and q.target_days and q.target_days > 0:
                assigned_d = counts[q.shift_code]
                met = assigned_d >= q.target_days
                if not met:
                    all_quotas_met = False
                quotas_summary.append(
                    {
                        "code": q.shift_code,
                        "target_days": q.target_days,
                        "assigned_days": assigned_d,
                        "weekdays_short": q.weekdays_short_es,
                        "met": met,
                    }
                )

        gd_days = sum(counts[c] for c in WORK_DAY_SHIFTS)
        gn_days = sum(counts[c] for c in WORK_NIGHT_SHIFTS)
        can_work_both = can_doctor_work_both_guards(doc)
        has_last_day_gd = any(
            r.date == last_day and r.shift_code in WORK_DAY_SHIFTS for r in by_user_rows[doc.id]
        )
        has_first_day_gn = any(
            r.date == first_day
            and (r.shift_code in WORK_NIGHT_SHIFTS or r.extra_shift_code in WORK_NIGHT_SHIFTS)
            for r in by_user_rows[doc.id]
        )
        guards_balanced = (
            (gd_days == gn_days)
            or (gd_days == gn_days + 1 and has_last_day_gd)
            or (gn_days == gd_days + 1 and has_first_day_gn)
        )

        if rule.guard_target_days and rule.guard_target_days > 0:
            pool_assigned = gd_days + gn_days
            pool_met = pool_assigned >= rule.guard_target_days
            if not pool_met:
                all_quotas_met = False
            quotas_summary.append(
                {
                    "code": "GD*/GN*",
                    "target_days": rule.guard_target_days,
                    "assigned_days": pool_assigned,
                    "weekdays_short": None,
                    "met": pool_met,
                }
            )

        doctor_summaries.append(
            {
                "id": doc.id,
                "name": doc.name,
                "total_hours": total_hours,
                "target_hours": target_h,
                "hours_met": hours_met,
                "restrictions_reviewed": rule.restrictions_reviewed,
                "weekdays_summary": rule.weekdays_summary_es,
                "works_holidays": rule.works_holidays,
                "morning_only": rule.morning_only,
                "is_unrestricted": is_unrestricted,
                "can_work_both_guards": can_work_both,
                "has_last_day_gd": has_last_day_gd,
                "has_first_day_gn": has_first_day_gn,
                "guards_balanced": guards_balanced,
                "gd_days": gd_days,
                "gn_days": gn_days,
                "quotas": quotas_summary,
                "v_days": counts["V"],
                "l_days": counts["L"],
                "o_days": counts["O"],
                "f_days": counts["F"],
                "dl_days": counts["DL"],
                "sundays_count": sundays_count,
            }
        )

    daily_issues = []
    for d in all_dates:
        work_codes = [c for c in codes_by_date[d] if c not in CREDIT_SHIFTS]
        gd_cnt = sum(1 for c in work_codes if c in WORK_DAY_SHIFTS)
        gn_cnt = sum(1 for c in work_codes if c in WORK_NIGHT_SHIFTS)
        missing = []
        missing_gds = [c for c in WORK_DAY_SHIFTS if c not in work_codes]
        if missing_gds:
            missing.append(f"Faltan {', '.join(missing_gds)}")
        if gn_cnt < MIN_GN_DAILY:
            missing.append(f"Mínimo {MIN_GN_DAILY} GN* (actual: {gn_cnt})")
        if d.weekday() != 6 and d not in holidays_set:
            for m_code in MANDATORY_MORNING_MON_SAT:
                if m_code not in work_codes:
                    missing.append(m_code)
            if d.weekday() < 5:
                for m_code in MANDATORY_MORNING_MON_FRI:
                    if m_code not in work_codes:
                        missing.append(m_code)
        elif any(c in WORK_MORNING_SHIFTS for c in work_codes):
            missing.append("Turnos de mañana no permitidos en domingo/festivo")
        if working_doctors_by_date[d] < MIN_DOCTORS_DAILY:
            missing.append(
                f"Mínimo {MIN_DOCTORS_DAILY} médicos (actual: {working_doctors_by_date[d]})"
            )
        if missing:
            daily_issues.append({"date": d, "missing": missing})

    return {
        "has_draft": len(draft_rows) > 0,
        "doctor_summaries": doctor_summaries,
        "all_hours_met": all_hours_met,
        "all_quotas_met": all_quotas_met,
        "all_restrictions_reviewed": all_restrictions_reviewed,
        "daily_issues": daily_issues,
        "daily_min_met": len(daily_issues) == 0,
    }
