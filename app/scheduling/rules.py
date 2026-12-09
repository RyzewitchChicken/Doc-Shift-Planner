from datetime import date, timedelta
from typing import Iterable

from app.models import Holiday, ShiftAssignment, SwapRequest, Unavailability, User


def validate_assignment(
    user: User,
    target_date: date,
    shift_code: str | None,
    existing_assignments_by_date: dict[date, str],
    holidays_set: set[date],
    unavailabilities: Iterable[Unavailability],
) -> dict[str, list[str]]:
    """Validate assigning `shift_code` to `user` on `target_date`.

    Returns {"errors": [...], "warnings": [...]} with Spanish messages.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not shift_code:
        return {"errors": errors, "warnings": warnings}

    # 1. Vacation / registered unavailability
    for unavail in unavailabilities:
        if unavail.start_date <= target_date <= unavail.end_date:
            errors.append(
                f"Ausencia registrada ({unavail.reason}) del "
                f"{unavail.start_date.strftime('%d/%m/%Y')} al {unavail.end_date.strftime('%d/%m/%Y')}."
            )
            break

    is_weekend = target_date.weekday() >= 5
    is_holiday = target_date in holidays_set

    # 2. Weekday-only constraint
    if user.weekday_only and (is_weekend or is_holiday):
        errors.append("Solo trabaja días laborables (no fines de semana ni festivos).")

    # 3. No holidays constraint
    if user.no_holidays and is_holiday:
        errors.append("No trabaja en días festivos.")

    # 4. Birthday constraint
    if (
        user.no_birthday
        and user.birth_date is not None
        and (target_date.month, target_date.day) == (user.birth_date.month, user.birth_date.day)
    ):
        errors.append("No trabaja el día de su cumpleaños.")

    # 5. Mandatory post-night rest (previous day was Night)
    prev_shift = existing_assignments_by_date.get(target_date - timedelta(days=1))
    if prev_shift == "N":
        if shift_code in ("M", "D", "N"):
            errors.append(
                "Descanso obligatorio tras turno de Noche (no puede hacer Mañana, Día ni Noche)."
            )
        elif shift_code == "T":
            warnings.append("Aviso: turno de Tarde tras turno de Noche el día anterior.")

    # 6. Assigning Night conflicts with next day's existing shift
    if shift_code == "N":
        next_shift = existing_assignments_by_date.get(target_date + timedelta(days=1))
        if next_shift in ("M", "D", "N"):
            errors.append(
                "Conflicto al día siguiente: ya tiene un turno incompatible tras turno de Noche."
            )
        elif next_shift == "T":
            warnings.append("Aviso: al día siguiente tiene turno de Tarde tras turno de Noche.")

    return {"errors": errors, "warnings": warnings}


def _load_user_assignment_map(user_id: int) -> dict[date, str]:
    rows = ShiftAssignment.query.filter_by(user_id=user_id).all()
    return {row.date: row.shift_code for row in rows}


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
    r_map = _load_user_assignment_map(requester.id)
    t_map = _load_user_assignment_map(target.id)

    if target_assignment is not None:
        t_date = target_assignment.date
        t_code = target_assignment.shift_code

        if r_date != t_date:
            if t_date in r_map:
                errors.append(
                    f"{requester.name} ya tiene otro turno asignado el {t_date.strftime('%d/%m/%Y')}."
                )
            if r_date in t_map:
                errors.append(
                    f"{target.name} ya tiene otro turno asignado el {r_date.strftime('%d/%m/%Y')}."
                )

        # Simulate post-swap schedules
        sim_r_map = dict(r_map)
        sim_r_map.pop(r_date, None)
        sim_r_map[t_date] = t_code

        sim_t_map = dict(t_map)
        sim_t_map.pop(t_date, None)
        sim_t_map[r_date] = r_code

        r_res = validate_assignment(
            requester, t_date, t_code, sim_r_map, holidays_set, requester.unavailabilities
        )
        t_res = validate_assignment(
            target, r_date, r_code, sim_t_map, holidays_set, target.unavailabilities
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
        # Handoff: requester transfers r_date/r_code to target
        if r_date in t_map:
            errors.append(
                f"{target.name} ya tiene un turno asignado el {r_date.strftime('%d/%m/%Y')}."
            )

        sim_t_map = dict(t_map)
        sim_t_map[r_date] = r_code
        t_res = validate_assignment(
            target, r_date, r_code, sim_t_map, holidays_set, target.unavailabilities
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
