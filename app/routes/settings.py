from datetime import date

import holidays as holidays_lib
from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.models import Holiday, ShiftTypeConfig, db
from app.routes.utils import admin_required, parse_iso_date
from app.scheduling.constants import ALL_ACTIVE_SHIFT_CODES, MIN_DOCTORS_MON_SAT, MONTHLY_TARGET_HOURS

settings_bp = Blueprint("settings", __name__)

COUNTRY_CHOICES = [
    ("ES", "España"),
    ("CO", "Colombia"),
    ("MX", "México"),
    ("AR", "Argentina"),
    ("CL", "Chile"),
    ("PE", "Perú"),
    ("EC", "Ecuador"),
    ("UY", "Uruguay"),
    ("VE", "Venezuela"),
    ("CR", "Costa Rica"),
    ("PA", "Panamá"),
    ("DO", "República Dominicana"),
]


@settings_bp.route("/configuracion/cobertura", methods=["GET", "POST"])
@admin_required
def coverage():
    shift_configs = {cfg.code: cfg for cfg in ShiftTypeConfig.query.all()}
    ordered_shifts = [shift_configs[c] for c in ALL_ACTIVE_SHIFT_CODES if c in shift_configs]

    if request.method == "POST":
        for cfg in ordered_shifts:
            wd_val = request.form.get(f"weekday_{cfg.code}", type=int)
            we_val = request.form.get(f"weekend_{cfg.code}", type=int)
            if wd_val is not None and wd_val >= 0:
                cfg.weekday_required = wd_val
            if we_val is not None and we_val >= 0:
                cfg.weekend_holiday_required = we_val
        db.session.commit()
        flash("Configuración de turnos actualizada.", "success")
        return redirect(url_for("settings.coverage"))

    return render_template(
        "settings/coverage.html",
        shifts=ordered_shifts,
        monthly_target_hours=MONTHLY_TARGET_HOURS,
        min_doctors_mon_sat=MIN_DOCTORS_MON_SAT,
    )


@settings_bp.route("/configuracion/festivos", methods=["GET", "POST"])
@admin_required
def holidays():
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "add":
            h_date = parse_iso_date(request.form.get("date"))
            h_name = request.form.get("name", "").strip()
            if not h_date or not h_name:
                flash("Debes indicar una fecha y un nombre para el festivo.", "danger")
            elif Holiday.query.filter_by(date=h_date).first():
                flash("Ya existe un día festivo registrado en esa fecha.", "warning")
            else:
                db.session.add(Holiday(date=h_date, name=h_name))
                db.session.commit()
                flash(f"Festivo '{h_name}' añadido.", "success")
        elif action == "import":
            country = request.form.get("country", "ES").strip().upper()
            year = request.form.get("year", type=int) or date.today().year
            try:
                country_holidays = holidays_lib.country_holidays(country, years=year, language="es")
            except Exception:
                try:
                    country_holidays = holidays_lib.country_holidays(country, years=year)
                except Exception as exc:
                    flash(f"No se pudieron importar festivos para {country}: {exc}", "danger")
                    return redirect(url_for("settings.holidays"))

            existing_dates = {h.date for h in Holiday.query.all()}
            added = 0
            for h_date, h_name in sorted(country_holidays.items()):
                if h_date not in existing_dates:
                    db.session.add(Holiday(date=h_date, name=str(h_name)[:120]))
                    existing_dates.add(h_date)
                    added += 1
            db.session.commit()
            flash(f"Se importaron {added} días festivos de {country} ({year}).", "success")

        return redirect(url_for("settings.holidays"))

    holiday_list = Holiday.query.order_by(Holiday.date).all()
    return render_template(
        "settings/holidays.html",
        holidays=holiday_list,
        countries=COUNTRY_CHOICES,
        current_year=date.today().year,
    )


@settings_bp.route("/configuracion/festivos/<int:holiday_id>/eliminar", methods=["POST"])
@admin_required
def delete_holiday(holiday_id: int):
    holiday = db.get_or_404(Holiday, holiday_id)
    db.session.delete(holiday)
    db.session.commit()
    flash("Festivo eliminado.", "info")
    return redirect(url_for("settings.holidays"))
