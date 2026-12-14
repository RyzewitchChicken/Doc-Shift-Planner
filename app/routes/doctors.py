import calendar
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import (
    DoctorProfileRule,
    DoctorShiftQuota,
    DraftShiftAssignment,
    ShiftAssignment,
    ShiftTypeConfig,
    Unavailability,
    UrgentChangeLog,
    User,
    db,
    ensure_doctor_restrictions,
)
from app.routes.utils import (
    WEEKDAY_INITIALS_ES,
    admin_required,
    cancel_swaps_for_assignment_ids,
    parse_iso_date,
)
from app.scheduling.constants import (
    ALL_WORK_SHIFTS,
    MONTHLY_TARGET_HOURS,
    SINGLE_SLOT_GUARD_SHIFTS,
    WEEKDAY_SHORT_ES,
    WORK_MORNING_SHIFTS,
)

doctors_bp = Blueprint("doctors", __name__)


def _doctor_form_context(doctor: User | None):
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    work_shifts = [shift_configs[c] for c in ALL_WORK_SHIFTS if c in shift_configs]
    if doctor is not None:
        rule = ensure_doctor_restrictions(doctor)
        quotas_map = {q.shift_code: q for q in doctor.shift_quotas}
        allowed_days = rule.allowed_weekdays_set
        whole_week = rule.whole_week
        works_holidays = rule.works_holidays
        morning_only = rule.morning_only
        guard_target_days = rule.guard_target_days or ""
    else:
        rule = None
        quotas_map = {}
        allowed_days = {0, 1, 2, 3, 4, 5, 6}
        whole_week = True
        works_holidays = True
        morning_only = False
        guard_target_days = ""

    return {
        "doctor": doctor,
        "work_shifts": work_shifts,
        "work_morning_shifts": WORK_MORNING_SHIFTS,
        "quotas_map": quotas_map,
        "allowed_days": allowed_days,
        "whole_week": whole_week,
        "works_holidays": works_holidays,
        "morning_only": morning_only,
        "guard_target_days": guard_target_days,
        "weekday_labels": list(enumerate(WEEKDAY_SHORT_ES)),
        "weekday_initials": list(enumerate(WEEKDAY_INITIALS_ES)),
    }


def _apply_doctor_restrictions_from_form(doc: User) -> str | None:
    """Save DoctorProfileRule and DoctorShiftQuota from POST form. Returns Spanish error or None."""
    rule = ensure_doctor_restrictions(doc)
    submitted = request.form.get("restrictions_submitted") == "1"

    if not submitted:
        # Fallback for simplified programmatic/test calls
        weekday_only = request.form.get("weekday_only") == "on"
        no_holidays = request.form.get("no_holidays") == "on"
        doc.weekday_only = weekday_only
        doc.no_holidays = no_holidays
        doc.no_birthday = True
        rule.whole_week = not weekday_only
        rule.allowed_weekdays = "0,1,2,3,4" if weekday_only else "0,1,2,3,4,5,6"
        rule.works_holidays = not (no_holidays or weekday_only)
        rule.monthly_target_hours = MONTHLY_TARGET_HOURS
        rule.restrictions_reviewed = True
        return None

    whole_week = request.form.get("whole_week") == "1"
    weekdays = [w for w in request.form.getlist("weekdays") if w in {"0", "1", "2", "3", "4", "5", "6"}]
    unique_days = sorted(set(weekdays))

    if whole_week or unique_days == ["0", "1", "2", "3", "4", "5", "6"]:
        rule.whole_week = True
        rule.allowed_weekdays = "0,1,2,3,4,5,6"
    else:
        if not unique_days:
            return "Debes seleccionar 'Toda la semana' o al menos un día específico de trabajo."
        rule.whole_week = False
        rule.allowed_weekdays = ",".join(unique_days)

    works_holidays = request.form.get("works_holidays") == "1"
    morning_only = request.form.get("morning_only") == "1"
    guard_days_raw = request.form.get("guard_target_days", "").strip()
    if guard_days_raw:
        if not guard_days_raw.isdigit() or int(guard_days_raw) > 31:
            return "Los días totales de guardias (GD*/GN*) deben estar entre 1 y 31."
        guard_target_days = int(guard_days_raw) if int(guard_days_raw) > 0 else None
    else:
        guard_target_days = None

    rule.works_holidays = works_holidays
    rule.morning_only = morning_only
    rule.guard_target_days = guard_target_days
    rule.monthly_target_hours = MONTHLY_TARGET_HOURS
    rule.restrictions_reviewed = True

    # Sync legacy columns cleanly
    doc.no_holidays = not works_holidays
    doc.weekday_only = (not rule.whole_week and rule.allowed_weekdays == "0,1,2,3,4" and not works_holidays)
    doc.no_birthday = True

    quota_map = {q.shift_code: q for q in doc.shift_quotas}
    any_enabled = False
    morning_enabled = False
    guard_enabled = False
    ind_guard_days_sum = 0
    for code in ALL_WORK_SHIFTS:
        can_work = request.form.get(f"shift_enabled_{code}") == "1"
        if can_work:
            any_enabled = True
            if code in WORK_MORNING_SHIFTS:
                morning_enabled = True
            if code in SINGLE_SLOT_GUARD_SHIFTS:
                guard_enabled = True
        days_raw = request.form.get(f"shift_days_{code}", "").strip()
        target_days = int(days_raw) if (days_raw.isdigit() and int(days_raw) > 0) else None
        if code == "AD" and can_work and target_days and target_days > 6:
            return "Para el turno AD solo se permite 1 turno por semana (máximo 6 días al mes)."
        if code in SINGLE_SLOT_GUARD_SHIFTS and can_work and target_days:
            ind_guard_days_sum += target_days

        all_shift_days = request.form.get(f"shift_all_days_{code}") == "1"
        valid_pool = {"0", "1", "2", "3", "4", "5"} if code in WORK_MORNING_SHIFTS else {"0", "1", "2", "3", "4", "5", "6"}
        raw_swd = sorted(
            {w for w in request.form.getlist(f"shift_weekdays_{code}") if w in valid_pool}
        )
        if not can_work or all_shift_days or not raw_swd or set(raw_swd) == valid_pool:
            shift_allowed_weekdays = None
        else:
            shift_allowed_weekdays = ",".join(raw_swd)

        q = quota_map.get(code)
        if q is None:
            q = DoctorShiftQuota(user_id=doc.id, shift_code=code)
            db.session.add(q)
            doc.shift_quotas.append(q)
        q.can_work = can_work
        q.target_days = target_days if can_work else None
        q.allowed_weekdays = shift_allowed_weekdays

    if not any_enabled:
        return "Debes habilitar al menos un tipo de turno para el médico."

    if guard_target_days and not guard_enabled:
        return "Para indicar días totales de guardias (GD*/GN*), habilita al menos una guardia de día o noche."

    if guard_target_days and ind_guard_days_sum > guard_target_days:
        return "La suma de días fijos individuales en guardias no puede superar el total de días de guardias (GD*/GN*)."

    if morning_only and not morning_enabled:
        return "Al activar 'Solo mañanas (o resto en mañanas)', habilita al menos un turno de mañana (CI, AC, UCI o AD)."

    return None


@doctors_bp.route("/medicos")
@admin_required
def list_doctors():
    doctors = User.query.filter_by(role="doctor").order_by(User.name).all()
    for doc in doctors:
        ensure_doctor_restrictions(doc)
    db.session.commit()
    return render_template("doctors/list.html", doctors=doctors)


@doctors_bp.route("/medicos/nuevo", methods=["GET", "POST"])
@admin_required
def create_doctor():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        birth_date = parse_iso_date(request.form.get("birth_date"))
        is_active_doctor = request.form.get("is_active_doctor") == "on"

        if not name or not email or not password:
            flash("Nombre, correo y contraseña inicial son obligatorios.", "danger")
            return render_template("doctors/form.html", **_doctor_form_context(None))

        if User.query.filter_by(email=email).first():
            flash("Ya existe un usuario registrado con ese correo.", "danger")
            return render_template("doctors/form.html", **_doctor_form_context(None))

        doc = User(
            name=name,
            email=email,
            role="doctor",
            is_active_doctor=is_active_doctor,
            birth_date=birth_date,
            no_birthday=True,
        )
        doc.set_password(password)
        db.session.add(doc)
        err = _apply_doctor_restrictions_from_form(doc)
        if err:
            db.session.rollback()
            flash(err, "danger")
            return render_template("doctors/form.html", **_doctor_form_context(None))

        db.session.commit()
        flash(f"Médico {doc.name} creado con sus restricciones configuradas.", "success")
        return redirect(url_for("doctors.list_doctors"))

    return render_template("doctors/form.html", **_doctor_form_context(None))


@doctors_bp.route("/medicos/<int:user_id>/editar", methods=["GET", "POST"])
@admin_required
def edit_doctor(user_id: int):
    doctor = db.get_or_404(User, user_id)
    if doctor.role != "doctor":
        abort(404)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        birth_date = parse_iso_date(request.form.get("birth_date"))
        is_active_doctor = request.form.get("is_active_doctor") == "on"

        if not name or not email:
            flash("Nombre y correo son obligatorios.", "danger")
            return render_template("doctors/form.html", **_doctor_form_context(doctor))

        existing = User.query.filter(User.email == email, User.id != doctor.id).first()
        if existing:
            flash("Ya existe otro usuario con ese correo.", "danger")
            return render_template("doctors/form.html", **_doctor_form_context(doctor))

        doctor.name = name
        doctor.email = email
        doctor.birth_date = birth_date
        doctor.is_active_doctor = is_active_doctor
        if password:
            doctor.set_password(password)

        err = _apply_doctor_restrictions_from_form(doctor)
        if err:
            db.session.rollback()
            flash(err, "danger")
            return render_template("doctors/form.html", **_doctor_form_context(doctor))

        db.session.commit()
        flash(f"Datos y restricciones de {doctor.name} actualizados.", "success")
        return redirect(url_for("doctors.list_doctors"))

    return render_template("doctors/form.html", **_doctor_form_context(doctor))


@doctors_bp.route("/medicos/<int:user_id>/eliminar", methods=["POST"])
@admin_required
def delete_doctor(user_id: int):
    doctor = db.get_or_404(User, user_id)
    if doctor.role != "doctor":
        abort(403)
    name = doctor.name
    db.session.delete(doctor)
    db.session.commit()
    flash(f"Médico {name} eliminado.", "info")
    return redirect(url_for("doctors.list_doctors"))


def _handle_availability(target_user: User, redirect_endpoint: str, **redirect_kwargs):
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "preferences":
            target_user.birth_date = parse_iso_date(request.form.get("birth_date"))
            target_user.weekday_only = request.form.get("weekday_only") == "on"
            target_user.no_holidays = request.form.get("no_holidays") == "on"
            target_user.no_birthday = request.form.get("no_birthday") == "on"
            if target_user.role == "doctor":
                rule = ensure_doctor_restrictions(target_user)
                rule.whole_week = not target_user.weekday_only
                rule.allowed_weekdays = "0,1,2,3,4" if target_user.weekday_only else "0,1,2,3,4,5,6"
                rule.works_holidays = not (target_user.no_holidays or target_user.weekday_only)
            db.session.commit()
            flash("Preferencias y restricciones actualizadas.", "success")
        elif action == "add_unavailability":
            start_date = parse_iso_date(request.form.get("start_date"))
            end_date = parse_iso_date(request.form.get("end_date"))
            reason = request.form.get("reason", "Vacaciones").strip() or "Vacaciones"
            if not start_date or not end_date:
                flash("Debes indicar fecha de inicio y fin válidas.", "danger")
            elif end_date < start_date:
                flash("La fecha de fin no puede ser anterior a la de inicio.", "danger")
            else:
                db.session.add(
                    Unavailability(
                        user_id=target_user.id,
                        start_date=start_date,
                        end_date=end_date,
                        reason=reason,
                    )
                )
                db.session.commit()
                flash("Ausencia registrada correctamente.", "success")
        return redirect(url_for(redirect_endpoint, **redirect_kwargs))

    unavailabilities = (
        Unavailability.query.filter_by(user_id=target_user.id)
        .order_by(Unavailability.start_date.desc())
        .all()
    )
    return render_template(
        "doctors/availability.html",
        target_user=target_user,
        unavailabilities=unavailabilities,
    )


@doctors_bp.route("/disponibilidad", methods=["GET", "POST"])
@login_required
def my_availability():
    return _handle_availability(current_user, "doctors.my_availability")


@doctors_bp.route("/medicos/<int:user_id>/disponibilidad", methods=["GET", "POST"])
@admin_required
def doctor_availability(user_id: int):
    doctor = db.get_or_404(User, user_id)
    if doctor.role != "doctor":
        abort(404)
    return _handle_availability(doctor, "doctors.doctor_availability", user_id=doctor.id)


@doctors_bp.route("/disponibilidad/<int:unavail_id>/eliminar", methods=["POST"])
@login_required
def delete_unavailability(unavail_id: int):
    unavail = db.get_or_404(Unavailability, unavail_id)
    if unavail.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    owner_id = unavail.user_id
    db.session.delete(unavail)
    db.session.commit()
    flash("Ausencia eliminada.", "info")

    if current_user.is_admin and owner_id != current_user.id:
        return redirect(url_for("doctors.doctor_availability", user_id=owner_id))
    return redirect(url_for("doctors.my_availability"))


def _safe_next_url(next_url: str | None) -> str | None:
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return None


@doctors_bp.route("/vacaciones", methods=["GET", "POST"])
@admin_required
def vacations():
    if request.method == "POST":
        user_id = request.form.get("user_id", type=int)
        start_date = parse_iso_date(request.form.get("start_date"))
        end_date = parse_iso_date(request.form.get("end_date"))
        reason = (request.form.get("reason") or "Vacaciones").strip() or "Vacaciones"
        part_time_hours = request.form.get("part_time_hours", type=int)
        clear_draft = request.form.get("clear_draft_conflicts") in ("on", "1", "true")
        clear_published = request.form.get("clear_published_conflicts") in ("on", "1", "true")
        next_url = _safe_next_url(request.form.get("next_url"))

        doctor = db.session.get(User, user_id) if user_id else None
        if not doctor or doctor.role != "doctor":
            flash("Debes seleccionar un médico válido.", "danger")
            return redirect(next_url or url_for("doctors.vacations"))

        if not start_date or not end_date:
            flash("Debes indicar fecha de inicio y fin válidas.", "danger")
            return redirect(next_url or url_for("doctors.vacations"))

        if end_date < start_date:
            flash("La fecha de fin no puede ser anterior a la de inicio.", "danger")
            return redirect(next_url or url_for("doctors.vacations"))

        if reason == "Tiempo parcial":
            if not part_time_hours or part_time_hours < 6 or part_time_hours > 150:
                flash(
                    "Para Tiempo parcial debes indicar entre 6 y 150 horas permitidas en el rango.",
                    "danger",
                )
                return redirect(next_url or url_for("doctors.vacations"))
        else:
            part_time_hours = None

        db.session.add(
            Unavailability(
                user_id=doctor.id,
                start_date=start_date,
                end_date=end_date,
                reason=reason,
                part_time_hours=part_time_hours,
            )
        )

        cleared_draft = 0
        if clear_draft:
            from datetime import timedelta

            if reason != "Tiempo parcial":
                month_has_draft = (
                    DraftShiftAssignment.query.filter(
                        DraftShiftAssignment.date >= start_date.replace(day=1),
                        DraftShiftAssignment.date <= end_date,
                    ).first()
                    is not None
                )
                cleared_draft = DraftShiftAssignment.query.filter(
                    DraftShiftAssignment.user_id == doctor.id,
                    DraftShiftAssignment.date >= start_date,
                    DraftShiftAssignment.date <= end_date,
                ).delete(synchronize_session=False)
                if month_has_draft and reason == "Otro":
                    db.session.flush()
                    cur = start_date
                    while cur <= end_date:
                        db.session.add(
                            DraftShiftAssignment(user_id=doctor.id, date=cur, shift_code="DL")
                        )
                        cur += timedelta(days=1)
            else:
                db.session.flush()
                # Block rest days outside Tiempo parcial range(s) as DL (0h) if month has a draft
                months_spanned = []
                cy, cm = start_date.year, start_date.month
                while (cy, cm) <= (end_date.year, end_date.month):
                    months_spanned.append((cy, cm))
                    if cm == 12:
                        cy += 1
                        cm = 1
                    else:
                        cm += 1
                for my, mm in months_spanned:
                    m_first = date(my, mm, 1)
                    m_last = date(my, mm, calendar.monthrange(my, mm)[1])
                    month_has_draft = (
                        DraftShiftAssignment.query.filter(
                            DraftShiftAssignment.date >= m_first,
                            DraftShiftAssignment.date <= m_last,
                        ).first()
                        is not None
                    )
                    if not month_has_draft:
                        continue
                    pt_ranges = Unavailability.query.filter(
                        Unavailability.user_id == doctor.id,
                        Unavailability.reason == "Tiempo parcial",
                        Unavailability.start_date <= m_last,
                        Unavailability.end_date >= m_first,
                    ).all()
                    cur = m_first
                    while cur <= m_last:
                        in_pt = any(u.start_date <= cur <= u.end_date for u in pt_ranges)
                        if not in_pt:
                            existing_row = DraftShiftAssignment.query.filter_by(
                                user_id=doctor.id, date=cur
                            ).first()
                            if existing_row:
                                if existing_row.shift_code != "DL":
                                    cleared_draft += 1
                                existing_row.shift_code = "DL"
                                existing_row.extra_shift_code = None
                            else:
                                db.session.add(
                                    DraftShiftAssignment(
                                        user_id=doctor.id, date=cur, shift_code="DL"
                                    )
                                )
                        cur += timedelta(days=1)

        pub_conflicts = ShiftAssignment.query.filter(
            ShiftAssignment.user_id == doctor.id,
            ShiftAssignment.date >= start_date,
            ShiftAssignment.date <= end_date,
        ).all()

        cleared_pub = 0
        if pub_conflicts:
            if clear_published:
                cancel_swaps_for_assignment_ids([a.id for a in pub_conflicts])
                for a in pub_conflicts:
                    db.session.add(
                        UrgentChangeLog(
                            user_id=doctor.id,
                            changed_by_id=current_user.id,
                            date=a.date,
                            previous_shift=a.shift_code,
                            new_shift=None,
                            reason=f"{reason} asignadas",
                        )
                    )
                    db.session.delete(a)
                cleared_pub = len(pub_conflicts)
            else:
                flash(
                    f"Atención: {doctor.name} tiene {len(pub_conflicts)} turno(s) publicado(s) "
                    f"en esas fechas. Puedes ajustarlos desde Turnos (Ajuste urgente).",
                    "warning",
                )

        db.session.commit()
        extra_parts = []
        if cleared_draft:
            extra_parts.append(f"{cleared_draft} turno(s) de borrador retirados")
        if cleared_pub:
            extra_parts.append(f"{cleared_pub} turno(s) publicados retirados")
        extra_msg = f" ({', '.join(extra_parts)})" if extra_parts else ""
        flash(
            f"{reason} registradas para {doctor.name} del {start_date.strftime('%d/%m/%Y')} "
            f"al {end_date.strftime('%d/%m/%Y')}{extra_msg}.",
            "success",
        )
        return redirect(next_url or url_for("doctors.vacations"))

    today = date.today()
    scope = request.args.get("scope", "upcoming")
    month_ym = (request.args.get("month_ym") or f"{today.year:04d}-{today.month:02d}").strip()
    doctor_id = request.args.get("doctor_id", type=int)

    query = Unavailability.query.join(User).filter(User.role == "doctor")
    if doctor_id:
        query = query.filter(Unavailability.user_id == doctor_id)

    if scope == "month" and "-" in month_ym:
        try:
            y_str, m_str = month_ym.split("-", 1)
            y, m = int(y_str), int(m_str)
            first_day = date(y, m, 1)
            last_day = date(y, m, calendar.monthrange(y, m)[1])
            query = query.filter(
                Unavailability.start_date <= last_day,
                Unavailability.end_date >= first_day,
            )
        except ValueError:
            scope = "upcoming"

    if scope == "upcoming":
        month_start = today.replace(day=1)
        query = query.filter(Unavailability.end_date >= month_start)

    vacations_list = query.order_by(Unavailability.start_date.asc(), User.name.asc()).all()
    active_doctors = (
        User.query.filter_by(role="doctor", is_active_doctor=True).order_by(User.name).all()
    )
    all_doctors = User.query.filter_by(role="doctor").order_by(User.name).all()

    return render_template(
        "doctors/vacations.html",
        vacations=vacations_list,
        active_doctors=active_doctors,
        all_doctors=all_doctors,
        scope=scope,
        month_ym=month_ym,
        selected_doctor_id=doctor_id,
    )


@doctors_bp.route("/vacaciones/<int:unavail_id>/eliminar", methods=["POST"])
@admin_required
def delete_vacation(unavail_id: int):
    unavail = db.get_or_404(Unavailability, unavail_id)
    db.session.delete(unavail)
    db.session.commit()
    flash("Registro de vacaciones / ausencia eliminado.", "info")
    next_url = _safe_next_url(request.form.get("next_url"))
    return redirect(next_url or url_for("doctors.vacations"))
