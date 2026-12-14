from flask import Blueprint, flash, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import (
    Holiday,
    ShiftAssignment,
    ShiftTypeConfig,
    Unavailability,
    UrgentChangeLog,
    User,
    db,
)
from app.routes.utils import (
    admin_required,
    build_month_context,
    cancel_swaps_for_assignment_ids,
    compute_doctor_month_hours,
    parse_iso_date,
    parse_year_month,
    validate_cell_for_model,
)
from app.scheduling.constants import ALL_ACTIVE_SHIFT_CODES, has_holiday_f_bonus

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.route("/")
@login_required
def index():
    year, month = parse_year_month(request.args)
    ctx = build_month_context(year, month, use_draft=False)
    urgent_mode = current_user.is_admin and (request.args.get("urgent") == "1")
    return render_template("dashboard/index.html", urgent_mode=urgent_mode, **ctx)


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>", methods=["GET"])
@admin_required
def get_cell_modal(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    assignment = ShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [
        shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs and c != "DL"
    ]
    current_code = assignment.shift_code if assignment else ""
    validation = validate_cell_for_model(
        doctor, target_date, current_code or None, ShiftAssignment
    )

    return render_template(
        "dashboard/_urgent_cell_modal.html",
        doctor=doctor,
        target_date=target_date,
        date_str=target_date.isoformat(),
        ordered_shifts=ordered_shifts,
        selected_code=current_code,
        validation=validation,
        reason_error=None,
        selected_reason="",
        reason_detail="",
    )


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>/check", methods=["GET"])
@admin_required
def check_cell_validation(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.args.get("shift_code", "").strip()
    validation = validate_cell_for_model(
        doctor, target_date, shift_code or None, ShiftAssignment
    )
    return render_template("dashboard/_cell_validation.html", validation=validation)


@dashboard_bp.route("/grid/cell/<int:user_id>/<date_str>", methods=["POST"])
@admin_required
def update_cell(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.form.get("shift_code", "").strip()
    reason = request.form.get("reason", "").strip()
    reason_detail = request.form.get("reason_detail", "").strip()
    register_absence = request.form.get("register_absence") in ("on", "1", "true")

    full_reason = f"{reason}: {reason_detail}" if (reason and reason_detail) else reason
    full_reason = full_reason[:255]

    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [
        shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs and c != "DL"
    ]

    if shift_code and shift_code not in shift_configs:
        return "Turno inválido", 400

    validation = validate_cell_for_model(
        doctor, target_date, shift_code or None, ShiftAssignment
    )
    is_htmx = request.headers.get("HX-Request") == "true"

    reason_error = "Debes indicar el motivo del cambio urgente." if not full_reason else None

    # Main Page strictly blocks hard constraint violations (no force override) and requires reason
    if reason_error or validation["errors"]:
        if is_htmx:
            html = render_template(
                "dashboard/_urgent_cell_modal.html",
                doctor=doctor,
                target_date=target_date,
                date_str=target_date.isoformat(),
                ordered_shifts=ordered_shifts,
                selected_code=shift_code,
                validation=validation,
                reason_error=reason_error,
                selected_reason=reason,
                reason_detail=reason_detail,
            )
            resp = make_response(html)
            resp.headers["HX-Retarget"] = "#cell-modal-content"
            resp.headers["HX-Reswap"] = "innerHTML"
            return resp
        if reason_error:
            flash(reason_error, "danger")
        if validation["errors"]:
            flash(" ".join(validation["errors"]), "danger")
        return redirect(
            url_for("dashboard.index", year=target_date.year, month=target_date.month, urgent=1)
        )

    assignment = ShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    previous_shift = assignment.shift_code if assignment else None
    new_shift = shift_code or None

    if not shift_code:
        if assignment:
            cancel_swaps_for_assignment_ids([assignment.id])
            db.session.delete(assignment)
        if register_absence:
            already_unavail = any(
                u.start_date <= target_date <= u.end_date for u in doctor.unavailabilities
            )
            if not already_unavail:
                absence_label = reason or "Permiso urgente"
                if "Vacaciones" in absence_label:
                    absence_label = "Vacaciones"
                elif "Baja" in absence_label:
                    absence_label = "Baja médica"
                db.session.add(
                    Unavailability(
                        user_id=doctor.id,
                        start_date=target_date,
                        end_date=target_date,
                        reason=absence_label[:120],
                    )
                )
    else:
        if assignment:
            assignment.shift_code = shift_code
            assignment.extra_shift_code = None
        else:
            assignment = ShiftAssignment(user_id=user_id, date=target_date, shift_code=shift_code)
            db.session.add(assignment)

    if previous_shift != new_shift:
        db.session.add(
            UrgentChangeLog(
                user_id=doctor.id,
                changed_by_id=current_user.id,
                date=target_date,
                previous_shift=previous_shift,
                new_shift=new_shift,
                reason=full_reason,
            )
        )

    db.session.commit()

    if is_htmx:
        holiday = Holiday.query.filter_by(date=target_date).first()
        holidays_set = {holiday.date} if holiday else set()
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
        cell_html = render_template(
            "dashboard/_cell_td.html",
            doc=doctor,
            day=day_info,
            assignment=assignment if shift_code else None,
            shift_configs=shift_configs,
            unavail_reason=unavail_reason,
            has_f_bonus=has_holiday_f_bonus(shift_code or None, target_date, holidays_set),
            cell_edit_url=url_for(
                "dashboard.get_cell_modal", user_id=doctor.id, date_str=target_date.isoformat()
            ),
        )
        doc_hours = compute_doctor_month_hours(doctor.id, target_date, ShiftAssignment)
        target_h = doctor.profile_rule.monthly_target_hours if doctor.profile_rule else 150
        hours_oob = render_template(
            "dashboard/_doc_hours_td.html",
            doc_id=doctor.id,
            hours=doc_hours,
            target_hours=target_h,
            oob=True,
        )
        resp = make_response(cell_html + hours_oob)
        resp.headers["HX-Trigger"] = "closeCellModal"
        return resp

    flash("Cambio urgente registrado en el calendario.", "success")
    return redirect(
        url_for("dashboard.index", year=target_date.year, month=target_date.month, urgent=1)
    )
