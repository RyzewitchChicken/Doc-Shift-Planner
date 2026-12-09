from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.models import Unavailability, User, db
from app.routes.utils import admin_required, parse_iso_date

doctors_bp = Blueprint("doctors", __name__)


@doctors_bp.route("/medicos")
@admin_required
def list_doctors():
    doctors = User.query.filter_by(role="doctor").order_by(User.name).all()
    return render_template("doctors/list.html", doctors=doctors)


@doctors_bp.route("/medicos/nuevo", methods=["GET", "POST"])
@admin_required
def create_doctor():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        birth_date = parse_iso_date(request.form.get("birth_date"))
        weekday_only = request.form.get("weekday_only") == "on"
        no_holidays = request.form.get("no_holidays") == "on"
        no_birthday = request.form.get("no_birthday") == "on"
        is_active_doctor = request.form.get("is_active_doctor") == "on"

        if not name or not email or not password:
            flash("Nombre, correo y contraseña inicial son obligatorios.", "danger")
            return render_template("doctors/form.html", doctor=None)

        if User.query.filter_by(email=email).first():
            flash("Ya existe un usuario registrado con ese correo.", "danger")
            return render_template("doctors/form.html", doctor=None)

        doc = User(
            name=name,
            email=email,
            role="doctor",
            is_active_doctor=is_active_doctor,
            birth_date=birth_date,
            weekday_only=weekday_only,
            no_holidays=no_holidays,
            no_birthday=no_birthday,
        )
        doc.set_password(password)
        db.session.add(doc)
        db.session.commit()
        flash(f"Médico {doc.name} creado correctamente.", "success")
        return redirect(url_for("doctors.list_doctors"))

    return render_template("doctors/form.html", doctor=None)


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
        weekday_only = request.form.get("weekday_only") == "on"
        no_holidays = request.form.get("no_holidays") == "on"
        no_birthday = request.form.get("no_birthday") == "on"
        is_active_doctor = request.form.get("is_active_doctor") == "on"

        if not name or not email:
            flash("Nombre y correo son obligatorios.", "danger")
            return render_template("doctors/form.html", doctor=doctor)

        existing = User.query.filter(User.email == email, User.id != doctor.id).first()
        if existing:
            flash("Ya existe otro usuario con ese correo.", "danger")
            return render_template("doctors/form.html", doctor=doctor)

        doctor.name = name
        doctor.email = email
        doctor.birth_date = birth_date
        doctor.weekday_only = weekday_only
        doctor.no_holidays = no_holidays
        doctor.no_birthday = no_birthday
        doctor.is_active_doctor = is_active_doctor
        if password:
            doctor.set_password(password)

        db.session.commit()
        flash(f"Datos de {doctor.name} actualizados.", "success")
        return redirect(url_for("doctors.list_doctors"))

    return render_template("doctors/form.html", doctor=doctor)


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
