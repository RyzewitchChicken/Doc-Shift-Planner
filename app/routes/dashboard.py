import calendar
from collections import defaultdict
from datetime import date

from flask import Blueprint, flash, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import Holiday, ShiftAssignment, ShiftTypeConfig, SwapRequest, Unavailability, User, db
from app.routes.utils import (
    MONTH_NAMES_ES,
    WEEKDAY_INITIALS_ES,
    WEEKDAY_NAMES_ES,
    admin_required,
    parse_iso_date,
)
from app.scheduling.generator import generate_month_schedule
from app.scheduling.rules import validate_assignment

dashboard_bp = Blueprint("dashboard", __name__)


def _build_month_context(year: int, month: int) -> dict:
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

    doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True)
        .order_by(User.name)
        .all()
    )
    shift_configs = {
        cfg.code: cfg for cfg in ShiftTypeConfig.query.all()
    }
    ordered_shifts = [
        shift_configs[c] for c in ("M", "T", "D", "N") if c in shift_configs
    ]

    assignments = ShiftAssignment.query.filter(
        ShiftAssignment.date >= first_day, ShiftAssignment.date <= last_day
    ).all()
    assignment_map = {(a.user_id, a.date): a for a in assignments}

    unavail_map: dict[tuple[int, date], str] = {}
    if doctors:
        doctor_ids = [doc.id for doc in doctors]
        unavails = Unavailability.query.filter(
            Unavailability.user_id.in_(doctor_ids),
            Unavailability.start_date <= last_day,
            Unavailability.end_date >= first_day,
        ).all()
        by_doc: dict[int, list[Unavailability]] = defaultdict(list)
        for u in unavails:
            by_doc[u.user_id].append(u)
        for doc in doctors:
            for d_info in days:
                cur = d_info["date"]
                for u in by_doc[doc.id]:
                    if u.start_date <= cur <= u.end_date:
                        unavail_map[(doc.id, cur)] = u.reason
                        break

    prev_month = 12 if month == 1 else month - 1
    prev_year = year - 1 if month == 1 else year
    next_month = 1 if month == 12 else month + 1
    next_year = year + 1 if month == 12 else year

    return {
        "year": year,
        "month": month,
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
        "assignment_map": assignment_map,
        "unavail_map": unavail_map,
        "holidays_map": holidays_map,
    }


@dashboard_bp.route("/")
@login_required
def index():
    today = date.today()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month
    if month < 1 or month > 12:
        month = today.month
    if year < 2000 or year > 2100:
        year = today.year

    ctx = _build_month_context(year, month)
    return render_template("dashboard/index.html", **ctx)


@dashboard_bp.route("/grid/generate", methods=["POST"])
@admin_required
def generate():
    today = date.today()
    year = request.form.get("year", type=int) or today.year
    month = request.form.get("month", type=int) or today.month
    if month < 1 or month > 12:
        month = today.month

    doctors_count = User.query.filter_by(role="doctor", is_active_doctor=True).count()
    if doctors_count == 0:
        flash("No hay médicos activos registrados para generar turnos.", "warning")
        return redirect(url_for("dashboard.index", year=year, month=month))

    result = generate_month_schedule(year, month)
    flash(
        f"Planificación generada para {MONTH_NAMES_ES[month]} {year}: "
        f"{result['assigned_count']} turnos asignados.",
        "success",
    )
    if result["unfilled_slots"]:
        preview = ", ".join(
            f"{s['date'].strftime('%d/%m')} ({s['shift_name']})"
            for s in result["unfilled_slots"][:5]
        )
        extra = ""
        if len(result["unfilled_slots"]) > 5:
            extra = f" y {len(result['unfilled_slots']) - 5} más"
        flash(
            f"Atención: {len(result['unfilled_slots'])} puestos sin cubrir por restricciones ({preview}{extra}).",
            "warning",
        )

    return redirect(url_for("dashboard.index", year=year, month=month))


def _validate_cell(user: User, target_date: date, shift_code: str | None) -> dict[str, list[str]]:
    existing_rows = ShiftAssignment.query.filter_by(user_id=user.id).all()
    existing_map = {r.date: r.shift_code for r in existing_rows if r.date != target_date}
    holidays_set = {h.date for h in Holiday.query.all()}
    return validate_assignment(
        user=user,
        target_date=target_date,
        shift_code=shift_code,
        existing_assignments_by_date=existing_map,
        holidays_set=holidays_set,
        unavailabilities=user.unavailabilities,
    )


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>", methods=["GET"])
@admin_required
def get_cell_modal(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    assignment = ShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [shift_configs[c] for c in ("M", "T", "D", "N") if c in shift_configs]
    current_code = assignment.shift_code if assignment else ""
    validation = _validate_cell(doctor, target_date, current_code or None)

    return render_template(
        "dashboard/_cell_modal.html",
        doctor=doctor,
        target_date=target_date,
        date_str=target_date.isoformat(),
        ordered_shifts=ordered_shifts,
        selected_code=current_code,
        validation=validation,
        show_force=False,
    )


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>/check", methods=["GET"])
@admin_required
def check_cell_validation(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.args.get("shift_code", "").strip()
    validation = _validate_cell(doctor, target_date, shift_code or None)
    return render_template("dashboard/_cell_validation.html", validation=validation)


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>", methods=["POST"])
@admin_required
def update_cell(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.form.get("shift_code", "").strip()
    force = request.form.get("force") == "1"

    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [shift_configs[c] for c in ("M", "T", "D", "N") if c in shift_configs]

    if shift_code and shift_code not in shift_configs:
        return "Turno inválido", 400

    validation = _validate_cell(doctor, target_date, shift_code or None)
    is_htmx = request.headers.get("HX-Request") == "true"

    if validation["errors"] and not force:
        if is_htmx:
            html = render_template(
                "dashboard/_cell_modal.html",
                doctor=doctor,
                target_date=target_date,
                date_str=target_date.isoformat(),
                ordered_shifts=ordered_shifts,
                selected_code=shift_code,
                validation=validation,
                show_force=True,
            )
            resp = make_response(html)
            resp.headers["HX-Retarget"] = "#cell-modal-content"
            resp.headers["HX-Reswap"] = "innerHTML"
            return resp
        flash(" ".join(validation["errors"]), "danger")
        return redirect(url_for("dashboard.index", year=target_date.year, month=target_date.month))

    assignment = ShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    if not shift_code:
        if assignment:
            pending = SwapRequest.query.filter(
                SwapRequest.status.in_(("PENDING_PEER", "PENDING_ADMIN")),
                db.or_(
                    SwapRequest.requester_assignment_id == assignment.id,
                    SwapRequest.target_assignment_id == assignment.id,
                ),
            ).all()
            for sw in pending:
                sw.status = "CANCELLED"
            for sw in SwapRequest.query.filter_by(requester_assignment_id=assignment.id).all():
                sw.requester_assignment_id = None
            for sw in SwapRequest.query.filter_by(target_assignment_id=assignment.id).all():
                sw.target_assignment_id = None
            db.session.delete(assignment)
    else:
        if assignment:
            assignment.shift_code = shift_code
        else:
            assignment = ShiftAssignment(user_id=user_id, date=target_date, shift_code=shift_code)
            db.session.add(assignment)

    db.session.commit()

    if is_htmx:
        holiday = Holiday.query.filter_by(date=target_date).first()
        unavail_reason = None
        for u in doctor.unavailabilities:
            if u.start_date <= target_date <= u.end_date:
                unavail_reason = u.reason
                break
        day_info = {
            "date": target_date,
            "iso": target_date.isoformat(),
            "is_weekend": target_date.weekday() >= 5,
            "holiday_name": holiday.name if holiday else None,
        }
        html = render_template(
            "dashboard/_cell_td.html",
            doc=doctor,
            day=day_info,
            assignment=assignment if shift_code else None,
            shift_configs=shift_configs,
            unavail_reason=unavail_reason,
            is_admin=current_user.is_admin,
        )
        resp = make_response(html)
        resp.headers["HX-Trigger"] = "closeCellModal"
        return resp

    flash("Turno actualizado.", "success")
    return redirect(url_for("dashboard.index", year=target_date.year, month=target_date.month))
