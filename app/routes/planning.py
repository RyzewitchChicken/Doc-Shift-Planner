import calendar
from datetime import date, datetime, timezone
import secrets

from flask import Blueprint, flash, make_response, redirect, render_template, request, url_for
from flask_login import current_user

from app.models import (
    DraftShiftAssignment,
    Holiday,
    MonthPublication,
    ShiftAssignment,
    ShiftTypeConfig,
    User,
    db,
)
from app.routes.utils import (
    MONTH_NAMES_ES,
    admin_required,
    build_month_context,
    build_month_days,
    build_planning_area_tables,
    cancel_swaps_for_assignment_ids,
    compute_day_coverage_summary,
    compute_doctor_month_hours,
    parse_iso_date,
    parse_year_month,
    validate_cell_for_model,
)
from app.scheduling.constants import (
    ALL_ACTIVE_SHIFT_CODES,
    ALL_WORK_SHIFTS,
    WEEKDAY_SHORT_ES,
    WORK_NIGHT_SHIFTS,
    compute_monthly_target_hours,
    has_part_time_in_month,
    is_blocked_outside_part_time,
)
from app.scheduling.generator import (
    batch_assign_group_to_draft,
    build_draft_compliance_report,
    generate_month_schedule,
)

planning_bp = Blueprint("planning", __name__, url_prefix="/planeamiento")


@planning_bp.route("")
@planning_bp.route("/")
@admin_required
def index():
    year, month = parse_year_month(request.args)
    ctx = build_month_context(year, month, use_draft=True)
    verified = request.args.get("verified") == "1"
    compliance_report = build_draft_compliance_report(year, month) if ctx["draft_count"] > 0 else None
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    draft_rows_month = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all()
    batch_group_count = len(
        {
            r.batch_group_id
            for r in draft_rows_month
            if r.batch_group_id and not r.batch_group_id.startswith(("pair:", "ipair:"))
        }
    )
    is_partial_draft = (
        batch_group_count > 0
        and ctx["draft_count"] < max(len(ctx["doctors"]) * 6, 1)
    )
    doctors_by_id = {d.id: d for d in ctx["doctors"]}
    area_tables = build_planning_area_tables(ctx["days"], draft_rows_month, doctors_by_id)
    return render_template(
        "planning/index.html",
        verified=verified,
        compliance_report=compliance_report,
        batch_group_count=batch_group_count,
        is_partial_draft=is_partial_draft,
        area_tables=area_tables,
        weekday_labels=list(enumerate(WEEKDAY_SHORT_ES)),
        **ctx,
    )


@planning_bp.route("/areas")
@admin_required
def area_tables_fragment():
    year, month = parse_year_month(request.args)
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    days = build_month_days(year, month)
    doctors_by_id = {
        d.id: d
        for d in User.query.filter_by(role="doctor", is_active_doctor=True).all()
    }
    draft_rows_month = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day,
        DraftShiftAssignment.date <= last_day,
    ).all()
    return render_template(
        "planning/_area_tables.html",
        area_tables=build_planning_area_tables(days, draft_rows_month, doctors_by_id),
        days=days,
        today=date.today(),
        draft_count=len(draft_rows_month),
        month_name=MONTH_NAMES_ES[month],
        year=year,
    )


@planning_bp.route("/generar", methods=["POST"])
@admin_required
def generate():
    year, month = parse_year_month(request.form)
    gen_mode = request.form.get("gen_mode", "").strip()
    if gen_mode == "keep":
        keep_existing = True
        variation_seed = 0
    elif gen_mode == "shuffle":
        keep_existing = False
        variation_seed = secrets.randbelow(1_000_000_000) + 1
    elif gen_mode == "redo":
        keep_existing = False
        variation_seed = 0
    else:
        keep_existing = request.form.get("keep_existing") == "1"
        variation_seed = 0
    preserve_groups = request.form.get("preserve_groups") == "1"

    doctors_count = User.query.filter_by(role="doctor", is_active_doctor=True).count()
    if doctors_count == 0:
        flash("No hay médicos activos registrados para generar el borrador.", "warning")
        return redirect(url_for("planning.index", year=year, month=month))

    result = generate_month_schedule(
        year,
        month,
        keep_existing=keep_existing,
        variation_seed=variation_seed,
        preserve_groups=preserve_groups,
    )
    prefix = (
        f"Borrador regenerado con turnos diferentes para {MONTH_NAMES_ES[month]} {year}"
        if gen_mode == "shuffle"
        else f"Borrador generado para {MONTH_NAMES_ES[month]} {year}"
    )
    flash(
        f"{prefix}: {result['assigned_count']} turnos asignados (meta 150 h/médico).",
        "success",
    )
    if result.get("relocated_groups"):
        reloc_desc = ", ".join(
            f"{'/'.join(g['shift_codes'])} ({g['from_date'].strftime('%d/%m')} -> {g['to_date'].strftime('%d/%m')})"
            for g in result["relocated_groups"][:4]
        )
        extra_r = (
            f" y {len(result['relocated_groups']) - 4} más"
            if len(result["relocated_groups"]) > 4
            else ""
        )
        flash(
            f"Se reubicaron grupos al mismo día de semana para encajar la programación: {reloc_desc}{extra_r}.",
            "info",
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

    return redirect(url_for("planning.index", year=year, month=month, verified=1))


@planning_bp.route("/asignar-grupo", methods=["POST"])
@admin_required
def batch_assign():
    year, month = parse_year_month(request.form)
    doctor_ids = [int(x) for x in request.form.getlist("doctor_ids") if x.isdigit()]
    shift_code = request.form.get("shift_code", "").strip()
    days_per_doctor = request.form.get("days_per_doctor", type=int) or 0
    mode = request.form.get("mode", "total")
    if mode not in ("total", "add"):
        mode = "total"
    raw_wd = [
        int(x)
        for x in request.form.getlist("batch_weekdays")
        if x in {"0", "1", "2", "3", "4", "5", "6"}
    ]
    weekday_filter = set(raw_wd) if raw_wd else None
    allow_guard_overflow = request.form.get("allow_guard_overflow") in ("1", "on", "true")
    same_day = request.form.get("same_day") in ("1", "on", "true")

    if not doctor_ids:
        flash("Debes seleccionar al menos un médico para la asignación grupal.", "danger")
        return redirect(url_for("planning.index", year=year, month=month))

    if shift_code not in ALL_WORK_SHIFTS:
        flash("Tipo de turno inválido para la asignación grupal.", "danger")
        return redirect(url_for("planning.index", year=year, month=month))

    if days_per_doctor < 1 or days_per_doctor > 31:
        flash("La cantidad de días por médico debe estar entre 1 y 31.", "danger")
        return redirect(url_for("planning.index", year=year, month=month))

    res = batch_assign_group_to_draft(
        year=year,
        month=month,
        doctor_ids=doctor_ids,
        shift_code=shift_code,
        days_per_doctor=days_per_doctor,
        mode=mode,
        weekday_filter=weekday_filter,
        allow_guard_overflow=allow_guard_overflow,
        same_day=same_day,
    )
    if res.get("error"):
        flash(res["error"], "danger")
        return redirect(url_for("planning.index", year=year, month=month))

    paired_suffix = (
        f" (+ {res['paired_gn_added']} GN* al día siguiente)"
        if res.get("paired_gn_added")
        else ""
    )
    flash(
        f"Asignación grupal: {res['total_added']} turno(s) ({shift_code}) añadidos al borrador "
        f"para {len(doctor_ids)} médico(s){paired_suffix}.",
        "success",
    )
    if res["shortfalls"]:
        details = ", ".join(
            f"{s['name']} ({s['added']}/{s['requested']})" for s in res["shortfalls"][:4]
        )
        flash(
            f"Algunos médicos no pudieron completar todos los días por restricciones o límite de 150 h: {details}.",
            "warning",
        )
    return redirect(url_for("planning.index", year=year, month=month))


@planning_bp.route("/celdas-lote", methods=["POST"])
@admin_required
def batch_cells():
    year, month = parse_year_month(request.form)
    action = request.form.get("action", "DL").strip()
    raw_cells = request.form.getlist("cells")
    if action not in ("DL", "CLEAR"):
        flash("Acción de selección múltiple inválida.", "danger")
        return redirect(url_for("planning.index", year=year, month=month))

    updated = 0
    for item in raw_cells:
        if ":" not in item:
            continue
        uid_str, date_str = item.split(":", 1)
        if not uid_str.isdigit():
            continue
        uid = int(uid_str)
        target_date = parse_iso_date(date_str)
        if not target_date:
            continue
        doc = db.session.get(User, uid)
        if not doc or doc.role != "doctor":
            continue

        existing = DraftShiftAssignment.query.filter_by(user_id=uid, date=target_date).first()
        if action == "CLEAR":
            if existing:
                db.session.delete(existing)
                updated += 1
        else:
            if existing:
                existing.shift_code = "DL"
                existing.extra_shift_code = None
                existing.batch_group_id = None
                existing.batch_weekdays = None
            else:
                db.session.add(DraftShiftAssignment(user_id=uid, date=target_date, shift_code="DL"))
            updated += 1

    db.session.commit()
    label = "Día libre (DL · 0 h)" if action == "DL" else "vacías"
    flash(f"Se actualizaron {updated} celda(s) como {label}.", "success")
    return redirect(url_for("planning.index", year=year, month=month))


@planning_bp.route("/importar-publicado", methods=["POST"])
@admin_required
def import_published():
    year, month = parse_year_month(request.form)
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    published_rows = ShiftAssignment.query.filter(
        ShiftAssignment.date >= first_day, ShiftAssignment.date <= last_day
    ).all()
    if not published_rows:
        flash("No hay turnos publicados en este mes para copiar al borrador.", "warning")
        return redirect(url_for("planning.index", year=year, month=month))

    DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day, DraftShiftAssignment.date <= last_day
    ).delete(synchronize_session=False)
    db.session.flush()

    for row in published_rows:
        db.session.add(
            DraftShiftAssignment(
                user_id=row.user_id,
                date=row.date,
                shift_code=row.shift_code,
                extra_shift_code=row.extra_shift_code,
            )
        )
    db.session.commit()
    flash(
        f"Se copiaron {len(published_rows)} turnos publicados al borrador de {MONTH_NAMES_ES[month]} {year}.",
        "info",
    )
    return redirect(url_for("planning.index", year=year, month=month))


@planning_bp.route("/vaciar", methods=["POST"])
@admin_required
def clear_draft():
    year, month = parse_year_month(request.form)
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    deleted = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day, DraftShiftAssignment.date <= last_day
    ).delete(synchronize_session=False)
    db.session.commit()
    flash(f"Borrador vaciado ({deleted} turnos eliminados).", "info")
    return redirect(url_for("planning.index", year=year, month=month))


@planning_bp.route("/publicar", methods=["POST"])
@admin_required
def publish():
    year, month = parse_year_month(request.form)
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day, DraftShiftAssignment.date <= last_day
    ).all()
    if not draft_rows:
        flash("El borrador está vacío. Genera o asigna turnos antes de publicar.", "warning")
        return redirect(url_for("planning.index", year=year, month=month))

    existing_pub_ids = [
        row.id
        for row in ShiftAssignment.query.filter(
            ShiftAssignment.date >= first_day, ShiftAssignment.date <= last_day
        ).all()
    ]
    if existing_pub_ids:
        cancel_swaps_for_assignment_ids(existing_pub_ids)
        ShiftAssignment.query.filter(ShiftAssignment.id.in_(existing_pub_ids)).delete(
            synchronize_session=False
        )
        db.session.flush()

    for d_row in draft_rows:
        db.session.add(
            ShiftAssignment(
                user_id=d_row.user_id,
                date=d_row.date,
                shift_code=d_row.shift_code,
                extra_shift_code=d_row.extra_shift_code,
            )
        )

    DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= first_day, DraftShiftAssignment.date <= last_day
    ).delete(synchronize_session=False)

    pub = MonthPublication.query.filter_by(year=year, month=month).first()
    if pub:
        pub.published_at = datetime.now(timezone.utc)
        pub.published_by_id = current_user.id
    else:
        db.session.add(
            MonthPublication(
                year=year,
                month=month,
                published_at=datetime.now(timezone.utc),
                published_by_id=current_user.id,
            )
        )

    db.session.commit()
    flash(
        f"Programación de {MONTH_NAMES_ES[month]} {year} publicada en la página principal "
        f"({len(draft_rows)} turnos).",
        "success",
    )
    return redirect(url_for("dashboard.index", year=year, month=month))


@planning_bp.route("/celda/<int:user_id>/<date_str>", methods=["GET"])
@admin_required
def get_cell_modal(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    assignment = DraftShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [
        shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs and c != "DL"
    ]
    night_shifts = [shift_configs[c] for c in WORK_NIGHT_SHIFTS if c in shift_configs]
    current_code = assignment.shift_code if assignment else ""
    current_extra = (assignment.extra_shift_code or "") if assignment else ""
    validation = validate_cell_for_model(
        doctor,
        target_date,
        current_code or None,
        DraftShiftAssignment,
        fallback_published_boundaries=True,
        extra_shift_code=current_extra or None,
    )

    allow_combo = has_part_time_in_month(
        doctor.unavailabilities, target_date.year, target_date.month
    ) and not is_blocked_outside_part_time(target_date, doctor.unavailabilities)

    return render_template(
        "dashboard/_cell_modal.html",
        doctor=doctor,
        target_date=target_date,
        date_str=target_date.isoformat(),
        ordered_shifts=ordered_shifts,
        night_shifts=night_shifts,
        selected_code=current_code,
        selected_extra=current_extra,
        allow_combo=allow_combo,
        validation=validation,
        show_force=False,
        save_url=url_for("planning.update_cell", user_id=doctor.id, date_str=target_date.isoformat()),
        check_url=url_for("planning.check_cell_validation", user_id=doctor.id, date_str=target_date.isoformat()),
    )


@planning_bp.route("/celda/<int:user_id>/<date_str>/check", methods=["GET"])
@admin_required
def check_cell_validation(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.args.get("shift_code", "").strip()
    extra_shift_code = request.args.get("extra_shift_code", "").strip() or None
    validation = validate_cell_for_model(
        doctor,
        target_date,
        shift_code or None,
        DraftShiftAssignment,
        fallback_published_boundaries=True,
        extra_shift_code=extra_shift_code,
    )
    return render_template("dashboard/_cell_validation.html", validation=validation)


@planning_bp.route("/celda/<int:user_id>/<date_str>", methods=["POST"])
@admin_required
def update_cell(user_id: int, date_str: str):
    target_date = parse_iso_date(date_str)
    if not target_date:
        return "Fecha inválida", 400
    doctor = db.get_or_404(User, user_id)
    shift_code = request.form.get("shift_code", "").strip()
    extra_shift_code = request.form.get("extra_shift_code", "").strip() or None
    force = request.form.get("force") == "1"

    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [
        shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs and c != "DL"
    ]
    night_shifts = [shift_configs[c] for c in WORK_NIGHT_SHIFTS if c in shift_configs]

    if shift_code and shift_code not in shift_configs:
        return "Turno inválido", 400
    if extra_shift_code and extra_shift_code not in WORK_NIGHT_SHIFTS:
        return "Turno nocturno adicional inválido", 400
    if shift_code in ("", "DL", "F", "O", "V", "L"):
        extra_shift_code = None

    validation = validate_cell_for_model(
        doctor,
        target_date,
        shift_code or None,
        DraftShiftAssignment,
        fallback_published_boundaries=True,
        extra_shift_code=extra_shift_code,
    )
    is_htmx = request.headers.get("HX-Request") == "true"

    if validation["errors"] and not force:
        if is_htmx:
            allow_combo = has_part_time_in_month(
                doctor.unavailabilities, target_date.year, target_date.month
            ) and not is_blocked_outside_part_time(target_date, doctor.unavailabilities)
            html = render_template(
                "dashboard/_cell_modal.html",
                doctor=doctor,
                target_date=target_date,
                date_str=target_date.isoformat(),
                ordered_shifts=ordered_shifts,
                night_shifts=night_shifts,
                selected_code=shift_code,
                selected_extra=extra_shift_code or "",
                allow_combo=allow_combo,
                validation=validation,
                show_force=True,
                save_url=url_for("planning.update_cell", user_id=doctor.id, date_str=target_date.isoformat()),
                check_url=url_for("planning.check_cell_validation", user_id=doctor.id, date_str=target_date.isoformat()),
            )
            resp = make_response(html)
            resp.headers["HX-Retarget"] = "#cell-modal-content"
            resp.headers["HX-Reswap"] = "innerHTML"
            return resp
        flash(" ".join(validation["errors"]), "danger")
        return redirect(url_for("planning.index", year=target_date.year, month=target_date.month))

    assignment = DraftShiftAssignment.query.filter_by(user_id=user_id, date=target_date).first()
    if not shift_code:
        if assignment:
            db.session.delete(assignment)
    else:
        if assignment:
            assignment.shift_code = shift_code
            assignment.extra_shift_code = extra_shift_code
            assignment.batch_group_id = None
            assignment.batch_weekdays = None
        else:
            assignment = DraftShiftAssignment(
                user_id=user_id,
                date=target_date,
                shift_code=shift_code,
                extra_shift_code=extra_shift_code,
            )
            db.session.add(assignment)

    db.session.commit()

    if is_htmx:
        holiday = Holiday.query.filter_by(date=target_date).first()
        unavail_reason = None
        for u in doctor.unavailabilities:
            if u.start_date <= target_date <= u.end_date:
                unavail_reason = u.reason
                break
        if unavail_reason is None and is_blocked_outside_part_time(
            target_date, doctor.unavailabilities
        ):
            unavail_reason = "Bloqueado (fuera de Tiempo parcial)"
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
            cell_edit_url=url_for("planning.get_cell_modal", user_id=doctor.id, date_str=target_date.isoformat()),
            enable_drag_select=True,
        )
        doc_hours = compute_doctor_month_hours(doctor.id, target_date, DraftShiftAssignment)
        target_h = compute_monthly_target_hours(
            doctor, doctor.unavailabilities, target_date.year, target_date.month
        )
        hours_oob = render_template(
            "dashboard/_doc_hours_td.html",
            doc_id=doctor.id,
            hours=doc_hours,
            target_hours=target_h,
            oob=True,
        )
        m_first = date(target_date.year, target_date.month, 1)
        m_last = date(
            target_date.year,
            target_date.month,
            calendar.monthrange(target_date.year, target_date.month)[1],
        )
        month_holidays = {
            h.date
            for h in Holiday.query.filter(Holiday.date >= m_first, Holiday.date <= m_last).all()
        }
        day_draft_rows = DraftShiftAssignment.query.filter_by(date=target_date).all()
        day_cnt, day_miss = compute_day_coverage_summary(
            target_date, day_draft_rows, month_holidays
        )
        daily_count_oob = render_template(
            "planning/_daily_count_td.html",
            day_iso=target_date.isoformat(),
            cnt=day_cnt,
            miss=day_miss,
            oob=True,
        )
        resp = make_response(cell_html + hours_oob + daily_count_oob)
        resp.headers["HX-Trigger"] = "closeCellModal"
        return resp

    flash("Turno de borrador actualizado.", "success")
    return redirect(url_for("planning.index", year=target_date.year, month=target_date.month))
