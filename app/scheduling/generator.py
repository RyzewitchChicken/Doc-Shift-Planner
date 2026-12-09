import calendar
from collections import Counter, defaultdict
from datetime import date, timedelta

from app.models import Holiday, ShiftAssignment, ShiftTypeConfig, SwapRequest, Unavailability, User, db
from app.scheduling.rules import validate_assignment

SHIFT_PRIORITY = ("N", "D", "M", "T")


def generate_month_schedule(year: int, month: int) -> dict:
    """Auto-generate a monthly shift schedule balancing hours and respecting constraints."""
    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}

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
        unavails = Unavailability.query.filter(
            Unavailability.user_id.in_(doctor_ids),
            Unavailability.start_date <= last_day,
            Unavailability.end_date >= first_day,
        ).all()
        for u in unavails:
            unavail_by_user[u.user_id].append(u)

    # Clear existing month assignments cleanly, updating any referencing swap requests
    existing_month_ids = [
        row.id
        for row in ShiftAssignment.query.filter(
            ShiftAssignment.date >= first_day, ShiftAssignment.date <= last_day
        ).all()
    ]
    if existing_month_ids:
        pending_swaps = SwapRequest.query.filter(
            SwapRequest.status.in_(("PENDING_PEER", "PENDING_ADMIN")),
            db.or_(
                SwapRequest.requester_assignment_id.in_(existing_month_ids),
                SwapRequest.target_assignment_id.in_(existing_month_ids),
            ),
        ).all()
        for sw in pending_swaps:
            sw.status = "CANCELLED"

        for sw in SwapRequest.query.filter(
            SwapRequest.requester_assignment_id.in_(existing_month_ids)
        ).all():
            sw.requester_assignment_id = None
        for sw in SwapRequest.query.filter(
            SwapRequest.target_assignment_id.in_(existing_month_ids)
        ).all():
            sw.target_assignment_id = None

        ShiftAssignment.query.filter(ShiftAssignment.id.in_(existing_month_ids)).delete(
            synchronize_session=False
        )
        db.session.flush()

    # Load boundary assignments (day before month start & day after month end)
    assignments_by_user: dict[int, dict[date, str]] = defaultdict(dict)
    boundary_rows = ShiftAssignment.query.filter(
        ShiftAssignment.date.in_([prev_day, next_day])
    ).all()
    for row in boundary_rows:
        assignments_by_user[row.user_id][row.date] = row.shift_code

    hours_by_user: dict[int, int] = defaultdict(int)
    shift_counts: dict[int, Counter] = defaultdict(Counter)
    weekend_holiday_counts: dict[int, int] = defaultdict(int)

    assigned_count = 0
    unfilled_slots: list[dict] = []

    for day_num in range(1, days_in_month + 1):
        current_date = date(year, month, day_num)
        is_weekend_or_holiday = (current_date.weekday() >= 5) or (current_date in holidays_set)

        for code in SHIFT_PRIORITY:
            cfg = shift_configs.get(code)
            if not cfg:
                continue

            needed = (
                cfg.weekend_holiday_required if is_weekend_or_holiday else cfg.weekday_required
            )
            for _ in range(needed):
                candidates = []
                for doc in doctors:
                    if current_date in assignments_by_user[doc.id]:
                        continue

                    res = validate_assignment(
                        user=doc,
                        target_date=current_date,
                        shift_code=code,
                        existing_assignments_by_date=assignments_by_user[doc.id],
                        holidays_set=holidays_set,
                        unavailabilities=unavail_by_user[doc.id],
                    )
                    if res["errors"]:
                        continue

                    warning_penalty = 1 if res["warnings"] else 0
                    score = (
                        warning_penalty,
                        hours_by_user[doc.id],
                        shift_counts[doc.id][code],
                        weekend_holiday_counts[doc.id] if is_weekend_or_holiday else 0,
                        sum(shift_counts[doc.id].values()),
                        (doc.id + day_num) % max(len(doctors), 1),
                    )
                    candidates.append((score, doc))

                if not candidates:
                    unfilled_slots.append(
                        {
                            "date": current_date,
                            "shift_code": code,
                            "shift_name": cfg.name,
                        }
                    )
                    continue

                candidates.sort(key=lambda item: item[0])
                chosen = candidates[0][1]

                assignment = ShiftAssignment(
                    user_id=chosen.id,
                    date=current_date,
                    shift_code=code,
                )
                db.session.add(assignment)

                assignments_by_user[chosen.id][current_date] = code
                hours_by_user[chosen.id] += cfg.hours
                shift_counts[chosen.id][code] += 1
                if is_weekend_or_holiday:
                    weekend_holiday_counts[chosen.id] += 1
                assigned_count += 1

    db.session.commit()
    return {
        "assigned_count": assigned_count,
        "unfilled_slots": unfilled_slots,
    }
