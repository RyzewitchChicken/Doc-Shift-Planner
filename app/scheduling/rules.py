import calendar
from datetime import date, timedelta
from typing import Iterable

from app.models import Holiday, ShiftAssignment, SwapRequest, Unavailability, User
from app.scheduling.constants import (
    CREDIT_SHIFTS,
    NIGHT_EQUIVALENT_SHIFTS,
    SINGLE_SLOT_GUARD_SHIFTS,
    WEEKDAY_ONLY_SHIFTS,
    WORK_DAY_SHIFTS,
    WORK_MORNING_SHIFTS,
    WORK_NIGHT_SHIFTS,
    effective_shift_hours,
    has_part_time_in_month,
    has_vacation_in_month,
    is_blocked_outside_part_time,
)


def is_unrestricted_for_guards(user: User, is_part_time: bool = False) -> bool:
    """Return True if user has no schedule/guard restrictions and follows balanced GD*->GN* rules."""
    if is_part_time:
        return False
    rule = getattr(user, "profile_rule", None)
    if rule is not None:
        if (
            not rule.whole_week
            or rule.allowed_weekdays_set != {0, 1, 2, 3, 4, 5, 6}
            or not rule.works_holidays
            or rule.morning_only
            or (rule.guard_target_days and rule.guard_target_days > 0)
        ):
            return False
    else:
        if user.weekday_only or user.no_holidays:
            return False

    quotas = getattr(user, "shift_quotas", None)
    quota_map = {q.shift_code: q for q in quotas} if quotas else {}
    for code in SINGLE_SLOT_GUARD_SHIFTS:
        q = quota_map.get(code)
        if q is not None and (
            not q.can_work
            or q.allowed_weekdays_set is not None
            or (q.target_days and q.target_days > 0)
        ):
            return False
    return True


def _can_doctor_work_guard_group(user: User, codes: tuple[str, ...]) -> bool:
    """Return True if the doctor's profile and quotas permit at least one guard in `codes`."""
    rule = getattr(user, "profile_rule", None)
    quotas = getattr(user, "shift_quotas", None)
    quota_map = {q.shift_code: q for q in quotas} if quotas else {}
    morning_only = bool(rule and rule.morning_only)
    has_guard_pool = bool(rule and rule.guard_target_days and rule.guard_target_days > 0)

    for code in codes:
        q = quota_map.get(code)
        if q is not None and not q.can_work:
            continue
        if morning_only and not has_guard_pool:
            has_explicit = bool(
                q is not None
                and q.can_work
                and ((q.target_days and q.target_days > 0) or q.allowed_weekdays_set is not None)
            )
            if not has_explicit:
                continue
        return True
    return False


def can_doctor_work_day_guards(user: User) -> bool:
    """Return True if the doctor's profile and quotas permit at least one Day guard (GD*)."""
    return _can_doctor_work_guard_group(user, WORK_DAY_SHIFTS)


def can_doctor_work_night_guards(user: User) -> bool:
    """Return True if the doctor's profile and quotas permit at least one Night guard (GN*)."""
    return _can_doctor_work_guard_group(user, WORK_NIGHT_SHIFTS)


def can_doctor_work_both_guards(user: User) -> bool:
    """Return True if the doctor's profile and quotas permit both Day (GD*) and Night (GN*) guards."""
    return can_doctor_work_day_guards(user) and can_doctor_work_night_guards(user)


def validate_assignment(
    user: User,
    target_date: date,
    shift_code: str | None,
    existing_assignments_by_date: dict[date, str],
    holidays_set: set[date],
    unavailabilities: Iterable[Unavailability],
    other_assigned_codes_on_date: set[str] | None = None,
    extra_shift_code: str | None = None,
    existing_extra_by_date: dict[date, str | None] | None = None,
    enforce_weekly_guard_limit: bool = True,
) -> dict[str, list[str]]:
    """Validate assigning `shift_code` (+ optional `extra_shift_code`) to `user` on `target_date`.

    Returns {"errors": [...], "warnings": [...]} with Spanish messages.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not shift_code:
        return {"errors": errors, "warnings": warnings}

    unavail_list = list(unavailabilities or [])
    is_part_time = has_part_time_in_month(unavail_list, target_date.year, target_date.month)
    has_vacation = has_vacation_in_month(unavail_list, target_date.year, target_date.month)
    single_day_post_night_rest = is_part_time or has_vacation
    outside_part_time = is_blocked_outside_part_time(target_date, unavail_list)

    # Non-working credit / free codes (F, O, V, L, DL)
    if shift_code in CREDIT_SHIFTS:
        if extra_shift_code:
            errors.append("No se puede combinar un día libre o crédito con otro turno.")
        if shift_code == "F":
            if target_date not in holidays_set:
                warnings.append("Aviso: código F asignado en un día que no figura como festivo.")
            if is_part_time:
                warnings.append(
                    "Aviso: para médicos con Tiempo parcial los feriados no laborados (F) no suman horas (0 h)."
                )
        if shift_code == "O" and (
            user.birth_date is None
            or (target_date.month, target_date.day)
            != (user.birth_date.month, user.birth_date.day)
        ):
            warnings.append("Aviso: código O asignado en una fecha distinta al cumpleaños.")
        if shift_code == "O" and is_part_time:
            warnings.append(
                "Aviso: para médicos con Tiempo parcial el onomástico / cumpleaños (O) no suma horas (0 h)."
            )
        return {"errors": errors, "warnings": warnings}

    if extra_shift_code:
        if not is_part_time or outside_part_time:
            errors.append(
                "La combinación de turno de mañana + Guardia Noche en el mismo día solo aplica dentro de un rango de Tiempo parcial."
            )
        if shift_code not in WORK_MORNING_SHIFTS or extra_shift_code not in WORK_NIGHT_SHIFTS:
            errors.append(
                "Solo se puede combinar un turno de mañana (6 h) con una Guardia Noche (12 h)."
            )

    if outside_part_time:
        errors.append(
            "Día bloqueado (no laborable): fuera del rango habilitado de Tiempo parcial."
        )

    extra_map = existing_extra_by_date or {}

    # 1. Vacation / Otro / Leave / Part-time unavailability
    for unavail in unavail_list:
        if unavail.start_date <= target_date <= unavail.end_date:
            if unavail.reason == "Tiempo parcial":
                if unavail.part_time_hours is not None:
                    used_hours = 0
                    for d, c in existing_assignments_by_date.items():
                        if d != target_date and unavail.start_date <= d <= unavail.end_date:
                            used_hours += effective_shift_hours(
                                c,
                                d,
                                holidays_set,
                                extra_shift_code=extra_map.get(d),
                                is_part_time=is_part_time,
                            )
                    new_hours = effective_shift_hours(
                        shift_code,
                        target_date,
                        holidays_set,
                        extra_shift_code=extra_shift_code,
                        is_part_time=is_part_time,
                    )
                    if used_hours + new_hours > unavail.part_time_hours:
                        if (
                            used_hours < unavail.part_time_hours
                            and shift_code in WORK_MORNING_SHIFTS
                            and not extra_shift_code
                            and used_hours + new_hours < unavail.part_time_hours + 6
                        ):
                            warnings.append(
                                f"Aviso: este turno de mañana supera ligeramente las {unavail.part_time_hours} h de Tiempo parcial para completar el mínimo requerido."
                            )
                        else:
                            errors.append(
                                f"Supera las {unavail.part_time_hours} h permitidas en el rango de "
                                f"Tiempo parcial ({unavail.start_date.strftime('%d/%m')}–"
                                f"{unavail.end_date.strftime('%d/%m')})."
                            )
            else:
                errors.append(
                    f"Ausencia registrada ({unavail.reason}) del "
                    f"{unavail.start_date.strftime('%d/%m/%Y')} al {unavail.end_date.strftime('%d/%m/%Y')}."
                )
                break

    # 2. Birthday rule: no work and corresponds to O (6h)
    if (
        user.birth_date is not None
        and (target_date.month, target_date.day) == (user.birth_date.month, user.birth_date.day)
        and user.no_birthday
    ):
        errors.append("Cumpleaños del médico: no trabaja y corresponde asignar O (6 h).")

    # 3. Strict post-night rest: 1 day (d+1) for part-time or vacation month, mandatory at least 2 days (d+1, d+2) otherwise
    rest_offsets = (1,) if single_day_post_night_rest else (1, 2)
    for offset in rest_offsets:
        prev_day = target_date - timedelta(days=offset)
        prev_main = existing_assignments_by_date.get(prev_day)
        prev_extra = extra_map.get(prev_day)
        if prev_main in NIGHT_EQUIVALENT_SHIFTS or prev_extra in NIGHT_EQUIVALENT_SHIFTS:
            prev_code = prev_main if prev_main in NIGHT_EQUIVALENT_SHIFTS else prev_extra
            if is_part_time:
                errors.append(
                    f"Descanso obligatorio: en Tiempo parcial no puede trabajar el día siguiente a una Guardia Noche "
                    f"({prev_day.strftime('%d/%m')} tiene {prev_code})."
                )
            elif has_vacation:
                errors.append(
                    f"Descanso obligatorio: en mes con Vacaciones no puede trabajar el día siguiente a una Guardia Noche "
                    f"({prev_day.strftime('%d/%m')} tiene {prev_code})."
                )
            else:
                errors.append(
                    f"Descanso obligatorio: debe descansar al menos 2 días después de una Guardia Noche "
                    f"({prev_day.strftime('%d/%m')} tiene {prev_code})."
                )
            break

    # 4. Assigning Night conflicts with any working shift within the rest window (1 day PT/Vac, 2 days FT)
    if shift_code in NIGHT_EQUIVALENT_SHIFTS or (
        extra_shift_code and extra_shift_code in NIGHT_EQUIVALENT_SHIFTS
    ):
        for offset in rest_offsets:
            next_day = target_date + timedelta(days=offset)
            next_shift = existing_assignments_by_date.get(next_day)
            if next_shift and next_shift not in CREDIT_SHIFTS:
                if is_part_time:
                    errors.append(
                        f"Conflicto de descanso obligatorio: en Tiempo parcial debe tener libre el día siguiente tras Guardia Noche "
                        f"({next_day.strftime('%d/%m')} ya tiene {next_shift})."
                    )
                elif has_vacation:
                    errors.append(
                        f"Conflicto de descanso obligatorio: en mes con Vacaciones debe tener libre el día siguiente tras Guardia Noche "
                        f"({next_day.strftime('%d/%m')} ya tiene {next_shift})."
                    )
                else:
                    errors.append(
                        f"Conflicto de descanso obligatorio: debe haber al menos 2 días libres tras Guardia Noche "
                        f"({next_day.strftime('%d/%m')} ya tiene {next_shift})."
                    )
                break

    # 4b. Soft preference: 3 days rest optimal after a Night shift whenever possible (non-PT, non-vacation FT only)
    if not single_day_post_night_rest and shift_code not in CREDIT_SHIFTS:
        prev3_day = target_date - timedelta(days=3)
        prev3_main = existing_assignments_by_date.get(prev3_day)
        prev3_extra = extra_map.get(prev3_day)
        if prev3_main in NIGHT_EQUIVALENT_SHIFTS or prev3_extra in NIGHT_EQUIVALENT_SHIFTS:
            prev3_code = (
                prev3_main if prev3_main in NIGHT_EQUIVALENT_SHIFTS else prev3_extra
            )
            warnings.append(
                f"Descanso post-guardia nocturna corto: se recomienda idealmente 3 días libres tras una Guardia Noche "
                f"({prev3_day.strftime('%d/%m')} tiene {prev3_code})."
            )
    if not single_day_post_night_rest and (
        shift_code in NIGHT_EQUIVALENT_SHIFTS
        or (extra_shift_code and extra_shift_code in NIGHT_EQUIVALENT_SHIFTS)
    ):
        next3_day = target_date + timedelta(days=3)
        next3_shift = existing_assignments_by_date.get(next3_day)
        if next3_shift and next3_shift not in CREDIT_SHIFTS:
            warnings.append(
                f"Descanso post-guardia nocturna corto: se recomienda idealmente 3 días libres tras una Guardia Noche "
                f"({next3_day.strftime('%d/%m')} ya tiene {next3_shift})."
            )

    # 4c. Night guard cannot be assigned on the day before Vacation starts
    if shift_code in NIGHT_EQUIVALENT_SHIFTS or (
        extra_shift_code and extra_shift_code in NIGHT_EQUIVALENT_SHIFTS
    ):
        next_day = target_date + timedelta(days=1)
        if any(
            u.reason == "Vacaciones" and u.start_date <= next_day <= u.end_date
            for u in unavail_list
        ):
            errors.append(
                "No se puede asignar Guardia Noche (GN*) el día previo al inicio de vacaciones."
            )

    # 5. Sunday & Holiday morning shift restriction (only GD*/GN*), plus CN weekday-only (Mon-Fri)
    if shift_code in WORK_MORNING_SHIFTS and (
        target_date.weekday() == 6 or target_date in holidays_set
    ):
        errors.append(
            "Los turnos de mañana de 6 h (CI, AC, UCI, AD, CN) no se programan en domingos ni días festivos (solo guardias GD*/GN*)."
        )
    elif shift_code in WEEKDAY_ONLY_SHIFTS and target_date.weekday() >= 5:
        errors.append(f"El turno {shift_code} solo se programa de lunes a viernes.")

    # 6. Doctor-specific weekday restriction
    rule = getattr(user, "profile_rule", None)
    if rule is not None:
        allowed_days = rule.allowed_weekdays_set
    elif user.weekday_only:
        allowed_days = {0, 1, 2, 3, 4}
    else:
        allowed_days = {0, 1, 2, 3, 4, 5, 6}

    if target_date.weekday() not in allowed_days:
        errors.append("El médico no tiene habilitado trabajar este día de la semana.")

    # 7. Doctor-specific holiday restriction
    if rule is not None:
        works_holidays = rule.works_holidays
    else:
        works_holidays = not (bool(user.no_holidays) or bool(user.weekday_only))

    if not works_holidays and target_date in holidays_set:
        errors.append("El médico tiene restricción de no trabajar en días festivos.")

    # 8-10. Per-code restrictions (enabled, specific weekdays, morning_only/caps, pooled guards, single-slot guard)
    quotas = getattr(user, "shift_quotas", None)
    quota_map = {q.shift_code: q for q in quotas} if quotas else {}
    guard_pool = (
        rule.guard_target_days
        if (rule is not None and rule.guard_target_days and rule.guard_target_days > 0)
        else None
    )
    month_guard_count = sum(
        (1 if c in SINGLE_SLOT_GUARD_SHIFTS else 0)
        + (1 if extra_map.get(d) in SINGLE_SLOT_GUARD_SHIFTS else 0)
        for d, c in existing_assignments_by_date.items()
        if d != target_date and d.year == target_date.year and d.month == target_date.month
    )
    codes_to_check = [shift_code] + ([extra_shift_code] if extra_shift_code else [])

    for code in codes_to_check:
        q = quota_map.get(code)
        if q is not None:
            if not q.can_work:
                errors.append(
                    f"El médico no tiene habilitado el turno {code} en sus restricciones."
                )
            elif q.allowed_weekdays_set is not None and target_date.weekday() not in q.allowed_weekdays_set:
                errors.append(
                    f"El médico solo realiza el turno {code} los días: {q.weekdays_short_es}."
                )

        month_code_count = sum(
            1
            for d, c in existing_assignments_by_date.items()
            if d != target_date
            and d.year == target_date.year
            and d.month == target_date.month
            and (c == code or extra_map.get(d) == code)
        )

        if code == "AD":
            target_iso_week = target_date.isocalendar()[:2]
            has_week_ad = any(
                d != target_date
                and d.year == target_date.year
                and d.month == target_date.month
                and d.isocalendar()[:2] == target_iso_week
                and (c == "AD" or extra_map.get(d) == "AD")
                for d, c in existing_assignments_by_date.items()
            )
            if has_week_ad:
                errors.append(
                    "El turno AD solo se puede asignar máximo 1 vez por semana para cada médico."
                )

        month_days_count = calendar.monthrange(target_date.year, target_date.month)[1]
        month_iso_weeks = len(
            {
                date(target_date.year, target_date.month, d_num).isocalendar()[:2]
                for d_num in range(1, month_days_count + 1)
            }
        )
        explicit_gd_days = sum(
            quota_map[qc].target_days
            for qc in WORK_DAY_SHIFTS
            if quota_map.get(qc) is not None
            and quota_map[qc].can_work
            and quota_map[qc].target_days
            and quota_map[qc].target_days > 0
        )
        explicit_gn_days = sum(
            quota_map[qc].target_days
            for qc in WORK_NIGHT_SHIFTS
            if quota_map.get(qc) is not None
            and quota_map[qc].can_work
            and quota_map[qc].target_days
            and quota_map[qc].target_days > 0
        )
        any_gd_enabled = any(
            quota_map.get(qc) is None or quota_map[qc].can_work for qc in WORK_DAY_SHIFTS
        )
        any_gn_enabled = any(
            quota_map.get(qc) is None or quota_map[qc].can_work for qc in WORK_NIGHT_SHIFTS
        )
        gd_quota_exceeds_weeks = (explicit_gd_days > month_iso_weeks) or bool(
            guard_pool and not any_gn_enabled and guard_pool > month_iso_weeks
        )
        gn_quota_exceeds_weeks = (explicit_gn_days > month_iso_weeks) or bool(
            guard_pool and not any_gd_enabled and guard_pool > month_iso_weeks
        )

        if not is_part_time and code in WORK_DAY_SHIFTS:
            target_iso_week = target_date.isocalendar()[:2]
            has_week_gd = any(
                d != target_date
                and d.year == target_date.year
                and d.month == target_date.month
                and d.isocalendar()[:2] == target_iso_week
                and c in WORK_DAY_SHIFTS
                for d, c in existing_assignments_by_date.items()
            )
            if has_week_gd:
                if not enforce_weekly_guard_limit or gd_quota_exceeds_weeks:
                    warnings.append(
                        "Aviso: el médico ya tiene una Guardia Día (GD*) en esta semana (se recomienda máximo 1 GD* por semana)."
                    )
                else:
                    errors.append(
                        "Límite semanal: no se puede asignar más de 1 Guardia Día (GD*) por semana al mismo médico."
                    )
        elif not is_part_time and code in WORK_NIGHT_SHIFTS:
            target_iso_week = target_date.isocalendar()[:2]
            has_week_gn = any(
                d != target_date
                and d.year == target_date.year
                and d.month == target_date.month
                and d.isocalendar()[:2] == target_iso_week
                and (c in WORK_NIGHT_SHIFTS or extra_map.get(d) in WORK_NIGHT_SHIFTS)
                for d, c in existing_assignments_by_date.items()
            )
            if has_week_gn:
                if not enforce_weekly_guard_limit or gn_quota_exceeds_weeks:
                    warnings.append(
                        "Aviso: el médico ya tiene una Guardia Noche (GN*) en esta semana (se recomienda máximo 1 GN* por semana)."
                    )
                else:
                    errors.append(
                        "Límite semanal: no se puede asignar más de 1 Guardia Noche (GN*) por semana al mismo médico."
                    )

        if rule is not None and rule.morning_only and code not in WORK_MORNING_SHIFTS:
            if q is None or q.can_work:
                has_quota = bool(q and q.can_work and q.target_days and q.target_days > 0)
                has_specific_days = bool(q and q.can_work and q.allowed_weekdays_set is not None)
                has_guard_pool = bool(guard_pool and code in SINGLE_SLOT_GUARD_SHIFTS)
                if not has_quota and not has_specific_days and not has_guard_pool:
                    errors.append(
                        "Restricción 'Solo mañanas': este médico solo trabaja turnos de mañana "
                        "(o requiere cupo/día específico para este turno)."
                    )
                elif has_quota and month_code_count >= q.target_days:
                    errors.append(
                        f"Límite mensual alcanzado para {code} ({q.target_days} días máx.; "
                        "el resto debe ser solo mañanas)."
                    )
                elif has_guard_pool and month_guard_count >= guard_pool:
                    errors.append(
                        f"Límite mensual de guardias alcanzado ({guard_pool} días máx. en GD*/GN*; "
                        "el resto debe ser solo mañanas)."
                    )
        else:
            if q is not None and q.can_work and q.target_days and q.target_days > 0:
                if month_code_count >= q.target_days:
                    warnings.append(
                        f"Aviso: supera el cupo configurado de {q.target_days} día(s) al mes para {code}."
                    )
            if guard_pool and code in SINGLE_SLOT_GUARD_SHIFTS and month_guard_count >= guard_pool:
                warnings.append(
                    f"Aviso: supera el cupo configurado de {guard_pool} día(s) al mes en guardias (GD*/GN*)."
                )

        if (
            other_assigned_codes_on_date
            and code in SINGLE_SLOT_GUARD_SHIFTS
            and code in other_assigned_codes_on_date
        ):
            errors.append(f"El turno {code} ya está ocupado por otro médico en esta fecha.")

    if (
        not errors
        and shift_code in WORK_DAY_SHIFTS
        and can_doctor_work_night_guards(user)
    ):
        next_day = target_date + timedelta(days=1)
        if next_day.month == target_date.month:
            next_main = existing_assignments_by_date.get(next_day)
            next_extra = extra_map.get(next_day)
            if next_main not in WORK_NIGHT_SHIFTS and next_extra not in WORK_NIGHT_SHIFTS:
                warnings.append(
                    "Aviso: toda Guardia Día (GD*) debe ir seguida de una Guardia Noche (GN*) al día siguiente."
                )

    return {"errors": errors, "warnings": warnings}


def _load_user_assignment_maps(user_id: int) -> tuple[dict[date, str], dict[date, str | None]]:
    rows = ShiftAssignment.query.filter_by(user_id=user_id).all()
    return (
        {row.date: row.shift_code for row in rows},
        {row.date: row.extra_shift_code for row in rows if row.extra_shift_code},
    )


def _other_codes_on_date(target_date: date, exclude_user_ids: set[int]) -> set[str]:
    rows = ShiftAssignment.query.filter(
        ShiftAssignment.date == target_date,
        ShiftAssignment.user_id.notin_(exclude_user_ids),
    ).all()
    codes = {r.shift_code for r in rows}
    for r in rows:
        if r.extra_shift_code:
            codes.add(r.extra_shift_code)
    return codes


def validate_swap_proposal(
    requester: User,
    requester_assignment: ShiftAssignment | None,
    target: User,
    target_assignment: ShiftAssignment | None,
    holidays_set: set[date] | None = None,
) -> dict[str, list[str]]:
    """Simulate a swap (or handoff if target_assignment is None) and return errors/warnings."""
    errors: list[str] = []
    warnings: list[str] = []

    if requester_assignment is None:
        errors.append("El turno del solicitante ya no existe.")
        return {"errors": errors, "warnings": warnings}

    if requester.id == target.id:
        errors.append("No puedes intercambiar un turno contigo mismo.")
        return {"errors": errors, "warnings": warnings}

    if holidays_set is None:
        holidays_set = {h.date for h in Holiday.query.all()}

    r_date = requester_assignment.date
    r_code = requester_assignment.shift_code
    r_extra = requester_assignment.extra_shift_code
    r_map, r_extra_map = _load_user_assignment_maps(requester.id)
    t_map, t_extra_map = _load_user_assignment_maps(target.id)

    if target_assignment is not None:
        t_date = target_assignment.date
        t_code = target_assignment.shift_code
        t_extra = target_assignment.extra_shift_code

        if r_date != t_date:
            if t_date in r_map:
                errors.append(
                    f"{requester.name} ya tiene otro turno asignado el {t_date.strftime('%d/%m/%Y')}."
                )
            if r_date in t_map:
                errors.append(
                    f"{target.name} ya tiene otro turno asignado el {r_date.strftime('%d/%m/%Y')}."
                )

        sim_r_map = dict(r_map)
        sim_r_map.pop(r_date, None)
        sim_r_map[t_date] = t_code
        sim_r_extra = dict(r_extra_map)
        sim_r_extra.pop(r_date, None)
        if t_extra:
            sim_r_extra[t_date] = t_extra

        sim_t_map = dict(t_map)
        sim_t_map.pop(t_date, None)
        sim_t_map[r_date] = r_code
        sim_t_extra = dict(t_extra_map)
        sim_t_extra.pop(t_date, None)
        if r_extra:
            sim_t_extra[r_date] = r_extra

        exclude_ids = {requester.id, target.id}
        other_t_codes = _other_codes_on_date(t_date, exclude_ids)
        other_r_codes = _other_codes_on_date(r_date, exclude_ids)

        r_res = validate_assignment(
            requester,
            t_date,
            t_code,
            sim_r_map,
            holidays_set,
            requester.unavailabilities,
            other_assigned_codes_on_date=other_t_codes,
            extra_shift_code=t_extra,
            existing_extra_by_date=sim_r_extra,
        )
        t_res = validate_assignment(
            target,
            r_date,
            r_code,
            sim_t_map,
            holidays_set,
            target.unavailabilities,
            other_assigned_codes_on_date=other_r_codes,
            extra_shift_code=r_extra,
            existing_extra_by_date=sim_t_extra,
        )

        for msg in r_res["errors"]:
            errors.append(f"{requester.name}: {msg}")
        for msg in r_res["warnings"]:
            warnings.append(f"{requester.name}: {msg}")
        for msg in t_res["errors"]:
            errors.append(f"{target.name}: {msg}")
        for msg in t_res["warnings"]:
            warnings.append(f"{target.name}: {msg}")
    else:
        if r_date in t_map:
            errors.append(
                f"{target.name} ya tiene un turno asignado el {r_date.strftime('%d/%m/%Y')}."
            )

        sim_t_map = dict(t_map)
        sim_t_map[r_date] = r_code
        sim_t_extra = dict(t_extra_map)
        if r_extra:
            sim_t_extra[r_date] = r_extra
        other_r_codes = _other_codes_on_date(r_date, {requester.id, target.id})
        t_res = validate_assignment(
            target,
            r_date,
            r_code,
            sim_t_map,
            holidays_set,
            target.unavailabilities,
            other_assigned_codes_on_date=other_r_codes,
            extra_shift_code=r_extra,
            existing_extra_by_date=sim_t_extra,
        )
        for msg in t_res["errors"]:
            errors.append(f"{target.name}: {msg}")
        for msg in t_res["warnings"]:
            warnings.append(f"{target.name}: {msg}")

    return {"errors": errors, "warnings": warnings}


def validate_swap(
    swap_request: SwapRequest, holidays_set: set[date] | None = None
) -> dict[str, list[str]]:
    """Validate an existing SwapRequest record."""
    if swap_request.requester_assignment is None:
        return {"errors": ["El turno original solicitado ya no existe."], "warnings": []}

    if swap_request.target_assignment_id is not None and swap_request.target_assignment is None:
        return {"errors": ["El turno destino del intercambio ya no existe."], "warnings": []}

    return validate_swap_proposal(
        requester=swap_request.requester,
        requester_assignment=swap_request.requester_assignment,
        target=swap_request.target,
        target_assignment=swap_request.target_assignment,
        holidays_set=holidays_set,
    )
