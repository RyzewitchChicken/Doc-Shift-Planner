from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import ShiftAssignment, ShiftTypeConfig, SwapRequest, User, db
from app.routes.utils import admin_required
from app.scheduling.constants import ALL_WORK_SHIFTS, LEGACY_WORK_SHIFTS
from app.scheduling.rules import validate_swap, validate_swap_proposal

SWAPPABLE_CODES = ALL_WORK_SHIFTS + LEGACY_WORK_SHIFTS

swaps_bp = Blueprint("swaps", __name__)

STATUS_LABELS_ES = {
    "PENDING_PEER": ("Pendiente de colega", "warning"),
    "PENDING_ADMIN": ("Pendiente de coordinador", "info"),
    "APPROVED": ("Aprobado", "success"),
    "REJECTED_PEER": ("Rechazado por colega", "danger"),
    "REJECTED_ADMIN": ("Rechazado por coordinador", "danger"),
    "CANCELLED": ("Cancelado", "secondary"),
}


@swaps_bp.route("/intercambios")
@login_required
def index():
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}

    if current_user.is_admin:
        pending_admin_rows = (
            SwapRequest.query.filter_by(status="PENDING_ADMIN")
            .order_by(SwapRequest.created_at.asc())
            .all()
        )
        pending_admin = [
            {"swap": sw, "validation": validate_swap(sw)} for sw in pending_admin_rows
        ]
        history = (
            SwapRequest.query.filter(SwapRequest.status != "PENDING_ADMIN")
            .order_by(SwapRequest.updated_at.desc())
            .limit(50)
            .all()
        )
        return render_template(
            "swaps/index.html",
            is_admin_view=True,
            pending_admin=pending_admin,
            history=history,
            shift_configs=shift_configs,
            status_labels=STATUS_LABELS_ES,
        )

    month_start = date.today().replace(day=1)
    my_assignments = (
        ShiftAssignment.query.filter(
            ShiftAssignment.user_id == current_user.id,
            ShiftAssignment.date >= month_start,
            ShiftAssignment.shift_code.in_(SWAPPABLE_CODES),
        )
        .order_by(ShiftAssignment.date.asc())
        .all()
    )
    colleagues = (
        User.query.filter(
            User.role == "doctor",
            User.is_active_doctor.is_(True),
            User.id != current_user.id,
        )
        .order_by(User.name)
        .all()
    )

    incoming_rows = (
        SwapRequest.query.filter_by(target_id=current_user.id, status="PENDING_PEER")
        .order_by(SwapRequest.created_at.asc())
        .all()
    )
    incoming = [{"swap": sw, "validation": validate_swap(sw)} for sw in incoming_rows]

    outgoing = (
        SwapRequest.query.filter_by(requester_id=current_user.id)
        .order_by(SwapRequest.created_at.desc())
        .all()
    )
    peer_history = (
        SwapRequest.query.filter(
            SwapRequest.target_id == current_user.id,
            SwapRequest.status != "PENDING_PEER",
        )
        .order_by(SwapRequest.updated_at.desc())
        .limit(20)
        .all()
    )

    return render_template(
        "swaps/index.html",
        is_admin_view=False,
        my_assignments=my_assignments,
        colleagues=colleagues,
        incoming=incoming,
        outgoing=outgoing,
        peer_history=peer_history,
        shift_configs=shift_configs,
        status_labels=STATUS_LABELS_ES,
    )


@swaps_bp.route("/intercambios/colega-turnos")
@login_required
def colleague_shifts():
    target_id = request.args.get("target_id", type=int)
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    assignments = []
    if target_id and target_id != current_user.id:
        month_start = date.today().replace(day=1)
        assignments = (
            ShiftAssignment.query.filter(
                ShiftAssignment.user_id == target_id,
                ShiftAssignment.date >= month_start,
                ShiftAssignment.shift_code.in_(SWAPPABLE_CODES),
            )
            .order_by(ShiftAssignment.date.asc())
            .all()
        )
    return render_template(
        "swaps/_colleague_shifts_options.html",
        assignments=assignments,
        shift_configs=shift_configs,
    )


@swaps_bp.route("/intercambios/validar")
@login_required
def preview_validation():
    req_assignment_id = request.args.get("requester_assignment_id", type=int)
    target_id = request.args.get("target_id", type=int)
    target_assignment_id = request.args.get("target_assignment_id", type=int)

    if not req_assignment_id or not target_id:
        return ""

    ra = db.session.get(ShiftAssignment, req_assignment_id)
    target = db.session.get(User, target_id)
    if not ra or not target or ra.user_id != current_user.id:
        return ""

    ta = db.session.get(ShiftAssignment, target_assignment_id) if target_assignment_id else None
    if ta and ta.user_id != target.id:
        ta = None

    validation = validate_swap_proposal(current_user, ra, target, ta)
    return render_template("dashboard/_cell_validation.html", validation=validation)


@swaps_bp.route("/intercambios/crear", methods=["POST"])
@login_required
def create():
    req_assignment_id = request.form.get("requester_assignment_id", type=int)
    target_id = request.form.get("target_id", type=int)
    target_assignment_id = request.form.get("target_assignment_id", type=int)
    note = request.form.get("note", "").strip()[:255] or None

    if not req_assignment_id or not target_id:
        flash("Debes seleccionar tu turno y al colega para el intercambio.", "danger")
        return redirect(url_for("swaps.index"))

    ra = db.session.get(ShiftAssignment, req_assignment_id)
    target = db.session.get(User, target_id)
    if not ra or ra.user_id != current_user.id:
        flash("El turno seleccionado no te pertenece o ya no existe.", "danger")
        return redirect(url_for("swaps.index"))

    if not target or target.role != "doctor" or target.id == current_user.id:
        flash("Colega seleccionado inválido.", "danger")
        return redirect(url_for("swaps.index"))

    ta = None
    if target_assignment_id:
        ta = db.session.get(ShiftAssignment, target_assignment_id)
        if not ta or ta.user_id != target.id:
            flash("El turno del colega seleccionado es inválido.", "danger")
            return redirect(url_for("swaps.index"))

    validation = validate_swap_proposal(current_user, ra, target, ta)
    if validation["errors"]:
        flash("No se puede proponer el intercambio: " + " ".join(validation["errors"]), "danger")
        return redirect(url_for("swaps.index"))

    swap = SwapRequest(
        requester_id=current_user.id,
        target_id=target.id,
        requester_assignment_id=ra.id,
        target_assignment_id=ta.id if ta else None,
        requester_date=ra.date,
        requester_shift_code=ra.shift_code,
        target_date=ta.date if ta else None,
        target_shift_code=ta.shift_code if ta else None,
        status="PENDING_PEER",
        note=note,
    )
    db.session.add(swap)
    db.session.commit()

    if validation["warnings"]:
        flash(
            "Solicitud enviada con avisos: " + " ".join(validation["warnings"]),
            "warning",
        )
    else:
        flash(f"Solicitud de intercambio enviada a {target.name}.", "success")

    return redirect(url_for("swaps.index"))


@swaps_bp.route("/intercambios/<int:swap_id>/colega", methods=["POST"])
@login_required
def peer_response(swap_id: int):
    swap = db.get_or_404(SwapRequest, swap_id)
    if swap.target_id != current_user.id:
        abort(403)
    if swap.status != "PENDING_PEER":
        flash("Esta solicitud ya fue procesada.", "warning")
        return redirect(url_for("swaps.index"))

    action = request.form.get("action")
    if action == "accept":
        validation = validate_swap(swap)
        if validation["errors"]:
            flash(
                "No se puede aceptar por conflicto de restricciones: "
                + " ".join(validation["errors"]),
                "danger",
            )
            return redirect(url_for("swaps.index"))
        swap.status = "PENDING_ADMIN"
        db.session.commit()
        flash("Has aceptado el intercambio. Ahora está pendiente del coordinador.", "success")
    elif action == "reject":
        swap.status = "REJECTED_PEER"
        db.session.commit()
        flash("Has rechazado la solicitud de intercambio.", "info")
    else:
        flash("Acción inválida.", "danger")

    return redirect(url_for("swaps.index"))


@swaps_bp.route("/intercambios/<int:swap_id>/cancelar", methods=["POST"])
@login_required
def cancel(swap_id: int):
    swap = db.get_or_404(SwapRequest, swap_id)
    if swap.requester_id != current_user.id:
        abort(403)
    if swap.status not in ("PENDING_PEER", "PENDING_ADMIN"):
        flash("No se puede cancelar una solicitud ya cerrada.", "warning")
        return redirect(url_for("swaps.index"))

    swap.status = "CANCELLED"
    db.session.commit()
    flash("Solicitud cancelada.", "info")
    return redirect(url_for("swaps.index"))


@swaps_bp.route("/intercambios/<int:swap_id>/admin", methods=["POST"])
@admin_required
def admin_decision(swap_id: int):
    swap = db.get_or_404(SwapRequest, swap_id)
    if swap.status != "PENDING_ADMIN":
        flash("Esta solicitud no está pendiente de aprobación.", "warning")
        return redirect(url_for("swaps.index"))

    action = request.form.get("action")
    if action == "reject":
        swap.status = "REJECTED_ADMIN"
        db.session.commit()
        flash("Intercambio rechazado por coordinación.", "info")
        return redirect(url_for("swaps.index"))

    if action != "approve":
        flash("Acción inválida.", "danger")
        return redirect(url_for("swaps.index"))

    validation = validate_swap(swap)
    if validation["errors"]:
        flash(
            "No se puede aprobar el intercambio: " + " ".join(validation["errors"]),
            "danger",
        )
        return redirect(url_for("swaps.index"))

    ra = swap.requester_assignment
    ta = swap.target_assignment

    if ta is not None:
        if ra.date == ta.date:
            ra.shift_code, ta.shift_code = ta.shift_code, ra.shift_code
        else:
            ra.user_id, ta.user_id = ta.user_id, ra.user_id
    else:
        ra.user_id = swap.target_id

    swap.status = "APPROVED"
    db.session.commit()
    flash("Intercambio aprobado y aplicado al calendario.", "success")
    return redirect(url_for("swaps.index"))
