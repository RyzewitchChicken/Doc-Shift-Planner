from datetime import date, timedelta

from app.models import (
    DoctorProfileRule,
    DraftShiftAssignment,
    Holiday,
    MonthPublication,
    ShiftAssignment,
    ShiftTypeConfig,
    SwapRequest,
    Unavailability,
    UrgentChangeLog,
    User,
    db,
    ensure_doctor_restrictions,
)


def _login(client, email, password):
    return client.post(
        "/login",
        data={"email": email, "password": password},
        follow_redirects=True,
    )


def _logout(client):
    return client.post("/logout", follow_redirects=True)


def test_admin_login_empty_initial_doctors_and_rbac(app, client):
    assert User.query.filter_by(role="admin").count() == 1
    assert User.query.filter_by(role="doctor").count() == 0

    resp = _login(client, "admin@hospital.local", "admin123")
    assert resp.status_code == 200
    assert "No hay médicos activos registrados" in resp.get_data(as_text=True)

    # Create a doctor via admin route with combinable rounded restriction controls
    resp_create = client.post(
        "/medicos/nuevo",
        data={
            "name": "Dra. Ana Ruiz",
            "email": "ana@hospital.local",
            "password": "secret",
            "is_active_doctor": "on",
            "restrictions_submitted": "1",
            "weekdays": ["0", "1", "2", "3", "4"],
            "works_holidays": "0",
            "morning_only": "1",
            "shift_enabled_GD": "1",
            "shift_days_GD": "6",
            "shift_all_days_GD": "1",
            "shift_enabled_CI": "1",
            "shift_days_CI": "",
            "shift_all_days_CI": "1",
            "shift_enabled_UCI": "1",
            "shift_weekdays_UCI": ["2", "4"],
            "shift_enabled_AC": "1",
            "shift_all_days_AC": "1",
        },
        follow_redirects=True,
    )
    assert resp_create.status_code == 200
    html = resp_create.get_data(as_text=True)
    assert "Dra. Ana Ruiz" in html
    assert "GD×6" in html
    assert "Solo/Resto mañanas" in html
    assert "UCI (Mié, Vie)" in html

    ana = User.query.filter_by(email="ana@hospital.local").first()
    assert ana.profile_rule.restrictions_reviewed is True
    assert ana.profile_rule.whole_week is False
    assert ana.profile_rule.works_holidays is False
    assert ana.profile_rule.morning_only is True
    quotas = {q.shift_code: q for q in ana.shift_quotas}
    assert quotas["GD"].can_work is True and quotas["GD"].target_days == 6
    assert quotas["UCI"].can_work is True and quotas["UCI"].allowed_weekdays == "2,4"
    assert quotas["GN"].can_work is False

    _logout(client)

    # Log in as doctor and verify RBAC blocks all admin endpoints
    _login(client, "ana@hospital.local", "secret")
    assert client.get("/medicos").status_code == 403
    assert client.get("/vacaciones").status_code == 403
    assert client.get("/planeamiento").status_code == 403
    assert client.post("/planeamiento/generar", data={"year": 2026, "month": 12}).status_code == 403
    assert client.post("/planeamiento/publicar", data={"year": 2026, "month": 12}).status_code == 403
    assert client.get("/configuracion/cobertura").status_code == 403
    assert client.get("/configuracion/festivos").status_code == 403


def test_settings_and_main_page_urgent_edit_restrictions(app, client):
    _login(client, "admin@hospital.local", "admin123")

    # Coverage page renders official 150h rules & shift catalog
    resp_cov = client.get("/configuracion/cobertura")
    assert resp_cov.status_code == 200
    cov_html = resp_cov.get_data(as_text=True)
    assert "150 horas" in cov_html
    assert "GD1" in cov_html
    assert "UCI" in cov_html
    assert "CN" in cov_html
    assert "DL" in cov_html

    # Add manual holiday + import country holidays
    client.post(
        "/configuracion/festivos",
        data={"action": "add", "date": "2026-12-25", "name": "Navidad"},
        follow_redirects=True,
    )
    assert Holiday.query.filter_by(date=date(2026, 12, 25)).first() is not None

    resp_imp = client.post(
        "/configuracion/festivos",
        data={"action": "import", "country": "ES", "year": "2026"},
        follow_redirects=True,
    )
    assert resp_imp.status_code == 200
    assert Holiday.query.count() > 1

    doc = User(
        name="Dr. Carlos Pérez",
        email="carlos@hospital.local",
        role="doctor",
        is_active_doctor=True,
        weekday_only=True,
    )
    doc.set_password("pass")
    db.session.add(doc)
    ensure_doctor_restrictions(doc)
    db.session.commit()

    # Main page by default has NO auto-generate button and cells are not editable unless ?urgent=1
    home = client.get("/?year=2026&month=12")
    home_html = home.get_data(as_text=True)
    assert "Generar turnos automáticamente" not in home_html
    assert 'hx-get="/grid/cell/' not in home_html

    urgent_home = client.get("/?year=2026&month=12&urgent=1")
    assert 'hx-get="/grid/cell/' in urgent_home.get_data(as_text=True)

    # Main page urgent edit REQUIRES a reason
    no_reason = client.post(
        f"/grid/cell/{doc.id}/2026-12-10",
        data={"shift_code": "CI", "reason": ""},
        headers={"HX-Request": "true"},
    )
    assert no_reason.status_code == 200
    assert "Debes indicar el motivo del cambio urgente." in no_reason.get_data(as_text=True)
    assert ShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 10)).first() is None

    # Main page urgent edit BLOCKS hard-constraint violations even if force=1 is passed
    hard_block = client.post(
        f"/grid/cell/{doc.id}/2026-12-12",  # Saturday + Mon-Fri restriction
        data={"shift_code": "GD", "reason": "Cobertura imprevista", "force": "1"},
        headers={"HX-Request": "true"},
    )
    assert hard_block.status_code == 200
    assert "no tiene habilitado trabajar este día" in hard_block.get_data(as_text=True)
    assert ShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 12)).first() is None

    # Valid urgent edit on a weekday with reason succeeds, logs UrgentChangeLog, and returns OOB hours
    valid_urgent = client.post(
        f"/grid/cell/{doc.id}/2026-12-10",
        data={"shift_code": "GD", "reason": "Cobertura imprevista", "reason_detail": "Guardia extra"},
        headers={"HX-Request": "true"},
    )
    assert valid_urgent.status_code == 200
    assert valid_urgent.headers.get("HX-Trigger") == "closeCellModal"
    body = valid_urgent.get_data(as_text=True)
    assert f'id="doc-hours-{doc.id}"' in body
    assert "12/150h" in body

    saved = ShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 10)).first()
    assert saved is not None and saved.shift_code == "GD"

    log = UrgentChangeLog.query.filter_by(user_id=doc.id, date=date(2026, 12, 10)).first()
    assert log is not None
    assert log.previous_shift is None
    assert log.new_shift == "GD"


def test_vacations_and_planeamiento_150h_draft_to_publish_lifecycle(app, client):
    _login(client, "admin@hospital.local", "admin123")

    # Create 18 doctors with reviewed restrictions for full 3 GD + 2 GN 150h month
    docs = []
    for i in range(1, 19):
        d = User(
            name=f"Dr. Equipo {i:02d}",
            email=f"equipo{i}@hospital.local",
            role="doctor",
            is_active_doctor=True,
        )
        d.set_password("pass")
        db.session.add(d)
        ensure_doctor_restrictions(d)
        d.profile_rule.restrictions_reviewed = True
        docs.append(d)
    db.session.commit()

    # Assign 6-day vacation in Dec 2026 (6*5h = 30h V), Otro (0h) in Mar 2027, Tiempo parcial (48h) in Apr 2027, and Feb 2027 vacation
    client.post(
        "/vacaciones",
        data={
            "user_id": docs[0].id,
            "start_date": "2026-12-10",
            "end_date": "2026-12-15",
            "reason": "Vacaciones",
            "clear_draft_conflicts": "on",
        },
        follow_redirects=True,
    )
    client.post(
        "/vacaciones",
        data={
            "user_id": docs[1].id,
            "start_date": "2027-02-05",
            "end_date": "2027-02-12",
            "reason": "Vacaciones",
            "clear_draft_conflicts": "on",
        },
        follow_redirects=True,
    )
    client.post(
        "/vacaciones",
        data={
            "user_id": docs[2].id,
            "start_date": "2027-03-04",
            "end_date": "2027-03-05",
            "reason": "Otro",
            "clear_draft_conflicts": "on",
        },
        follow_redirects=True,
    )
    # Validating AD > 6 days/month is rejected in Medicos form; combo dropdown hidden for full-time and shown for Tiempo parcial
    resp_ad_err = client.post(
        "/medicos/nuevo",
        data={
            "name": "Dr. Limite AD",
            "email": "limite_ad@hospital.local",
            "password": "pass",
            "restrictions_submitted": "1",
            "whole_week": "1",
            "works_holidays": "1",
            "shift_enabled_CI": "1",
            "shift_enabled_AD": "1",
            "shift_days_AD": "7",
            "shift_all_days_AD": "1",
        },
        follow_redirects=True,
    )
    assert "máximo 6 días al mes" in resp_ad_err.get_data(as_text=True)

    # Assign Tiempo parcial in Apr 2027 AFTER seeding a draft row outside the range to verify DL blocking
    db.session.add(DraftShiftAssignment(user_id=docs[3].id, date=date(2027, 4, 20), shift_code="CI"))
    db.session.commit()

    client.post(
        "/vacaciones",
        data={
            "user_id": docs[3].id,
            "start_date": "2027-04-01",
            "end_date": "2027-04-15",
            "reason": "Tiempo parcial",
            "part_time_hours": "48",
            "clear_draft_conflicts": "on",
        },
        follow_redirects=True,
    )
    assert Unavailability.query.count() == 4
    pt_row = Unavailability.query.filter_by(user_id=docs[3].id, reason="Tiempo parcial").first()
    assert pt_row is not None and pt_row.part_time_hours == 48
    apr20_dl = DraftShiftAssignment.query.filter_by(user_id=docs[3].id, date=date(2027, 4, 20)).first()
    assert apr20_dl is not None and apr20_dl.shift_code == "DL"

    # Combo select appears ONLY inside Tiempo parcial range, not outside and not for full-time doctors
    modal_pt_in = client.get(f"/planeamiento/celda/{docs[3].id}/2027-04-10").get_data(as_text=True)
    assert 'id="extra_shift_code_select"' in modal_pt_in
    modal_pt_out = client.get(f"/planeamiento/celda/{docs[3].id}/2027-04-20").get_data(as_text=True)
    assert 'id="extra_shift_code_select"' not in modal_pt_out
    modal_ft = client.get(f"/planeamiento/celda/{docs[4].id}/2027-04-10").get_data(as_text=True)
    assert 'id="extra_shift_code_select"' not in modal_ft

    # Planeamiento shows doctor restrictions & upcoming vacations automatically
    plan_feb = client.get("/planeamiento?month_ym=2027-02")
    assert plan_feb.status_code == 200
    feb_html = plan_feb.get_data(as_text=True)
    assert "Vac." in feb_html
    assert "Confirmar restricciones antes de generar" in feb_html
    assert "Asignar turno a grupo" in feb_html

    # Batch-assign 3 doctors to 3 GD days on the SAME DAY in Jan 2027 via /planeamiento/asignar-grupo
    resp_batch = client.post(
        "/planeamiento/asignar-grupo",
        data={
            "year": 2027,
            "month": 1,
            "doctor_ids": [str(docs[2].id), str(docs[3].id), str(docs[4].id)],
            "shift_code": "GD",
            "days_per_doctor": 3,
            "mode": "total",
            "same_day": "1",
        },
        follow_redirects=True,
    )
    assert resp_batch.status_code == 200
    assert "9 turno(s) (GD) añadidos al borrador" in resp_batch.get_data(as_text=True)

    def _jan_gd_gn(uid):
        rows = [
            r
            for r in DraftShiftAssignment.query.filter_by(user_id=uid).all()
            if r.date.year == 2027 and r.date.month == 1
        ]
        return (
            {r.date for r in rows if r.shift_code in ("GD", "GD1", "GD2")},
            {r.date for r in rows if r.shift_code in ("GN", "GN1", "GN2")},
        )

    jan_d2_gd, jan_d2_gn = _jan_gd_gn(docs[2].id)
    jan_d3_gd, jan_d3_gn = _jan_gd_gn(docs[3].id)
    jan_d4_gd, jan_d4_gn = _jan_gd_gn(docs[4].id)
    assert len(jan_d2_gd) == 3 and jan_d2_gd == jan_d3_gd == jan_d4_gd
    assert jan_d2_gn == {d + timedelta(days=1) for d in jan_d2_gd}
    assert jan_d3_gn == jan_d2_gn and jan_d4_gn == jan_d2_gn

    # Drag-select batch DL (0h) via /planeamiento/celdas-lote
    resp_drag = client.post(
        "/planeamiento/celdas-lote",
        data={
            "year": 2027,
            "month": 3,
            "action": "DL",
            "cells": [f"{docs[5].id}:2027-03-10", f"{docs[5].id}:2027-03-11"],
        },
        follow_redirects=True,
    )
    assert resp_drag.status_code == 200
    dl_10 = DraftShiftAssignment.query.filter_by(user_id=docs[5].id, date=date(2027, 3, 10)).first()
    dl_11 = DraftShiftAssignment.query.filter_by(user_id=docs[5].id, date=date(2027, 3, 11)).first()
    assert dl_10 is not None and dl_10.shift_code == "DL"
    assert dl_11 is not None and dl_11.shift_code == "DL"

    # Generate 150h draft in Planeamiento -> redirects to verified=1 popup
    resp_gen_raw = client.post(
        "/planeamiento/generar",
        data={"year": 2026, "month": 12},
        follow_redirects=False,
    )
    assert resp_gen_raw.status_code == 302
    assert "verified=1" in resp_gen_raw.headers["Location"]

    resp_gen = client.get(resp_gen_raw.headers["Location"])
    gen_html = resp_gen.get_data(as_text=True)
    assert "Verificación de restricciones y 150 h" in gen_html
    assert "150 / 150 h" in gen_html

    # Main page still has 0 published shifts before publishing
    assert (
        ShiftAssignment.query.filter(
            ShiftAssignment.date >= date(2026, 12, 1),
            ShiftAssignment.date <= date(2026, 12, 31),
        ).count()
        == 0
    )

    # Draft allows force=1 override
    resp_force = client.post(
        f"/planeamiento/celda/{docs[0].id}/2026-12-10",
        data={"shift_code": "CI", "force": "1"},
        headers={"HX-Request": "true"},
    )
    assert resp_force.status_code == 200
    assert resp_force.headers.get("HX-Trigger") == "closeCellModal"

    # Verify manual cell edit + undo (click again -> empty shift_code="") works and keeps editable attributes
    plan_dec = client.get("/planeamiento?month_ym=2026-12").get_data(as_text=True)
    assert 'table.addEventListener("mousedown"' in plan_dec
    modal_html = client.get(f"/planeamiento/celda/{docs[1].id}/2026-12-03").get_data(as_text=True)
    assert "wasChecked" in modal_html

    add_resp = client.post(
        f"/planeamiento/celda/{docs[1].id}/2026-12-03",
        data={"shift_code": "CI", "force": "1"},
        headers={"HX-Request": "true"},
    )
    assert add_resp.status_code == 200
    add_body = add_resp.get_data(as_text=True)
    assert "shift-cell-editable" in add_body and "data-edit-url=" in add_body
    assert DraftShiftAssignment.query.filter_by(user_id=docs[1].id, date=date(2026, 12, 3)).first().shift_code == "CI"

    undo_resp = client.post(
        f"/planeamiento/celda/{docs[1].id}/2026-12-03",
        data={"shift_code": ""},
        headers={"HX-Request": "true"},
    )
    assert undo_resp.status_code == 200
    assert undo_resp.headers.get("HX-Trigger") == "closeCellModal"
    assert DraftShiftAssignment.query.filter_by(user_id=docs[1].id, date=date(2026, 12, 3)).first() is None

    # Publish draft to Main Page
    remaining_draft = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).count()
    resp_pub = client.post(
        "/planeamiento/publicar",
        data={"year": 2026, "month": 12},
        follow_redirects=True,
    )
    assert resp_pub.status_code == 200
    assert "publicada en la página principal" in resp_pub.get_data(as_text=True)
    assert (
        DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).count()
        == 0
    )
    assert (
        ShiftAssignment.query.filter(
            ShiftAssignment.date >= date(2026, 12, 1),
            ShiftAssignment.date <= date(2026, 12, 31),
        ).count()
        == remaining_draft
    )
    assert MonthPublication.query.filter_by(year=2026, month=12).first() is not None


def test_two_step_swap_approval_and_rejection_flows(app, client):
    doc_a = User(name="Dra. Elena", email="elena@hospital.local", role="doctor", is_active_doctor=True)
    doc_a.set_password("pass")
    doc_b = User(name="Dr. Mateo", email="mateo@hospital.local", role="doctor", is_active_doctor=True)
    doc_b.set_password("pass")
    db.session.add_all([doc_a, doc_b])
    ensure_doctor_restrictions(doc_a)
    ensure_doctor_restrictions(doc_b)
    db.session.commit()

    a1 = ShiftAssignment(user_id=doc_a.id, date=date(2026, 12, 10), shift_code="GD")
    b1 = ShiftAssignment(user_id=doc_b.id, date=date(2026, 12, 15), shift_code="CI")
    a_same = ShiftAssignment(user_id=doc_a.id, date=date(2026, 12, 18), shift_code="AC")
    b_same = ShiftAssignment(user_id=doc_b.id, date=date(2026, 12, 18), shift_code="GN")
    db.session.add_all([a1, b1, a_same, b_same])
    db.session.commit()

    _login(client, "elena@hospital.local", "pass")
    resp_create = client.post(
        "/intercambios/crear",
        data={
            "requester_assignment_id": a1.id,
            "target_id": doc_b.id,
            "target_assignment_id": b1.id,
            "note": "Cambio por cita médica",
        },
        follow_redirects=True,
    )
    assert resp_create.status_code == 200
    swap = SwapRequest.query.first()
    assert swap is not None and swap.status == "PENDING_PEER"

    client.post(
        "/intercambios/crear",
        data={
            "requester_assignment_id": a_same.id,
            "target_id": doc_b.id,
            "target_assignment_id": b_same.id,
        },
        follow_redirects=True,
    )
    swap_reject = SwapRequest.query.order_by(SwapRequest.id.desc()).first()
    assert swap_reject.status == "PENDING_PEER"
    _logout(client)

    _login(client, "mateo@hospital.local", "pass")
    client.post(f"/intercambios/{swap.id}/colega", data={"action": "accept"}, follow_redirects=True)
    db.session.refresh(swap)
    assert swap.status == "PENDING_ADMIN"

    client.post(f"/intercambios/{swap_reject.id}/colega", data={"action": "reject"}, follow_redirects=True)
    db.session.refresh(swap_reject)
    assert swap_reject.status == "REJECTED_PEER"
    _logout(client)

    _login(client, "admin@hospital.local", "admin123")
    resp_approve = client.post(
        f"/intercambios/{swap.id}/admin",
        data={"action": "approve"},
        follow_redirects=True,
    )
    assert resp_approve.status_code == 200
    db.session.refresh(swap)
    db.session.refresh(a1)
    db.session.refresh(b1)
    assert swap.status == "APPROVED"
    assert a1.user_id == doc_b.id
    assert b1.user_id == doc_a.id


def test_planeamiento_gn1_on_1st_allows_morning_on_3rd_even_with_published_night_on_2nd(app, client):
    doc = User(name="Dra. Elena", email="elena@hospital.local", role="doctor", is_active_doctor=True)
    doc.set_password("pass")
    db.session.add(doc)
    ensure_doctor_restrictions(doc)
    doc.profile_rule.restrictions_reviewed = True
    db.session.commit()

    # Published schedule has GN1 on Dec 3 (same month), while draft has GN1 on Dec 1 and Dec 6
    db.session.add(ShiftAssignment(user_id=doc.id, date=date(2026, 12, 3), shift_code="GN1"))
    db.session.add(DraftShiftAssignment(user_id=doc.id, date=date(2026, 12, 1), shift_code="GN1"))
    db.session.add(DraftShiftAssignment(user_id=doc.id, date=date(2026, 12, 6), shift_code="GN1"))
    db.session.commit()

    _login(client, "admin@hospital.local", "admin123")

    # Dec 3 (2 days after Dec 1 GN1) must be blocked by mandatory 2-day post-night rest
    chk_d2 = client.get(f"/planeamiento/celda/{doc.id}/2026-12-03/check?shift_code=CI")
    assert chk_d2.status_code == 200
    assert "Descanso obligatorio" in chk_d2.get_data(as_text=True)

    # Dec 4 (3 days after Dec 1 GN1, 1 day after same-month published Dec 3 GN1) succeeds with optimal-3d advisory only
    chk = client.get(f"/planeamiento/celda/{doc.id}/2026-12-04/check?shift_code=CI")
    assert chk.status_code == 200
    chk_html = chk.get_data(as_text=True)
    assert "Conflictos detectados" not in chk_html
    assert "Descanso obligatorio" not in chk_html
    assert "03/12" not in chk_html
    assert "3 días libres" in chk_html

    save_resp = client.post(
        f"/planeamiento/celda/{doc.id}/2026-12-04",
        data={"shift_code": "CI"},
        headers={"HX-Request": "true"},
    )
    assert save_resp.status_code == 200
    assert save_resp.headers.get("HX-Trigger") == "closeCellModal"
    saved = DraftShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 4)).first()
    assert saved is not None and saved.shift_code == "CI"


def test_medicos_pooled_guard_target_days_form_and_validation(app, client):
    _login(client, "admin@hospital.local", "admin123")

    # Reject guard_target_days when zero guard shifts are enabled
    bad_resp = client.post(
        "/medicos/nuevo",
        data={
            "name": "Dr. Sin Guardias",
            "email": "singuardias@hospital.local",
            "password": "pass",
            "restrictions_submitted": "1",
            "whole_week": "1",
            "works_holidays": "1",
            "guard_target_days": "6",
            "shift_enabled_CI": "1",
        },
        follow_redirects=True,
    )
    assert "habilita al menos una guardia" in bad_resp.get_data(as_text=True)

    # Save valid pooled guard_target_days=6 with GD, GD1, GD2 enabled + morning_only
    ok_resp = client.post(
        "/medicos/nuevo",
        data={
            "name": "Dra. Pool Guardias",
            "email": "pool@hospital.local",
            "password": "pass",
            "is_active_doctor": "on",
            "restrictions_submitted": "1",
            "whole_week": "1",
            "works_holidays": "1",
            "morning_only": "1",
            "guard_target_days": "6",
            "shift_enabled_GD": "1",
            "shift_enabled_GD1": "1",
            "shift_enabled_GD2": "1",
            "shift_enabled_CI": "1",
            "shift_enabled_AC": "1",
        },
        follow_redirects=True,
    )
    assert ok_resp.status_code == 200
    html = ok_resp.get_data(as_text=True)
    assert "Guardias×6" in html
    pool_doc = User.query.filter_by(email="pool@hospital.local").first()
    assert pool_doc is not None
    assert pool_doc.profile_rule.guard_target_days == 6


def test_planeamiento_regenerate_modes_keep_redo_and_shuffle_end_to_end(app, client):
    for i in range(1, 19):
        d = User(
            name=f"Dr. Regen {i:02d}",
            email=f"regen{i}@hospital.local",
            role="doctor",
            is_active_doctor=True,
        )
        d.set_password("pass")
        db.session.add(d)
        ensure_doctor_restrictions(d)
        d.profile_rule.restrictions_reviewed = True
    db.session.commit()

    _login(client, "admin@hospital.local", "admin123")

    # Before first generation: modal does not show existing-draft options yet
    page_empty = client.get("/planeamiento?year=2026&month=12")
    assert page_empty.status_code == 200
    empty_html = page_empty.get_data(as_text=True)
    assert "genModeShuffle" not in empty_html
    assert 'id="generateDraftForm"' in empty_html
    assert 'id="generateDraftProgress"' in empty_html
    assert "progress-bar-striped progress-bar-animated" in empty_html

    # First generation
    r1 = client.post(
        "/planeamiento/generar",
        data={"year": "2026", "month": "12"},
        follow_redirects=True,
    )
    assert r1.status_code == 200
    html1 = r1.get_data(as_text=True)
    assert "genModeRedo" in html1
    assert "genModeShuffle" in html1
    assert "genModeKeep" in html1
    assert "Rehacer borrador con turnos diferentes" in html1

    snap1 = {
        (row.user_id, row.date): (row.shift_code, row.extra_shift_code)
        for row in DraftShiftAssignment.query.all()
    }
    assert len(snap1) > 0

    # Regenerate clicking "keep"
    r_keep = client.post(
        "/planeamiento/generar",
        data={"year": "2026", "month": "12", "gen_mode": "keep"},
        follow_redirects=True,
    )
    assert r_keep.status_code == 200
    assert "Borrador generado" in r_keep.get_data(as_text=True)

    # Regenerate clicking "redo"
    r_redo = client.post(
        "/planeamiento/generar",
        data={"year": "2026", "month": "12", "gen_mode": "redo"},
        follow_redirects=True,
    )
    assert r_redo.status_code == 200
    assert "Borrador generado" in r_redo.get_data(as_text=True)

    # Regenerate clicking "shuffle" -> produces different distribution cleanly
    r_shuffle = client.post(
        "/planeamiento/generar",
        data={"year": "2026", "month": "12", "gen_mode": "shuffle"},
        follow_redirects=True,
    )
    assert r_shuffle.status_code == 200
    assert "turnos diferentes" in r_shuffle.get_data(as_text=True)
    snap_shuffle = {
        (row.user_id, row.date): (row.shift_code, row.extra_shift_code)
        for row in DraftShiftAssignment.query.all()
    }
    assert snap_shuffle != snap1


def test_planeamiento_batch_group_random_weekday_and_preserve_on_generate(client, app):
    """Admin batch group weekday assignment shows preserve-groups option and retains group weekday on regenerate."""
    _login(client, "admin@hospital.local", "admin123")
    docs = []
    for i in range(1, 13):
        d = User(
            name=f"Dr. Grupo {i:02d}",
            email=f"grupo{i}@hospital.local",
            role="doctor",
            is_active_doctor=True,
        )
        d.set_password("secret")
        db.session.add(d)
        docs.append(d)
    db.session.commit()
    for d in docs:
        ensure_doctor_restrictions(d)
    db.session.commit()

    # Batch-assign first 4 doctors to AD on Thursdays (weekday=3) via route
    selected_ids = [str(d.id) for d in docs[:4]]
    r_batch = client.post(
        "/planeamiento/asignar-grupo",
        data={
            "year": "2026",
            "month": "12",
            "doctor_ids": selected_ids,
            "shift_code": "AD",
            "days_per_doctor": "1",
            "mode": "add",
            "batch_weekdays": ["3"],
            "same_day": "1",
        },
        follow_redirects=True,
    )
    assert r_batch.status_code == 200
    html_after_batch = r_batch.get_data(as_text=True)
    assert "preserveGroupsCheck" in html_after_batch
    assert "Conservar grupos asignados (1)" in html_after_batch

    grp_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.batch_group_id.isnot(None),
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    assert len(grp_rows) == 4
    assert all(r.shift_code == "AD" and r.date.weekday() == 3 for r in grp_rows)

    # Regenerate with shuffle + preserve_groups=1 -> keeps the group on AD + Thursday!
    r_gen = client.post(
        "/planeamiento/generar",
        data={
            "year": "2026",
            "month": "12",
            "gen_mode": "shuffle",
            "preserve_groups": "1",
        },
        follow_redirects=True,
    )
    assert r_gen.status_code == 200
    grp_rows_after = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.batch_group_id.isnot(None),
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    assert len(grp_rows_after) == 4
    assert len({r.date for r in grp_rows_after}) == 1
    assert all(r.shift_code == "AD" and r.date.weekday() == 3 for r in grp_rows_after)


def test_planeamiento_area_tables_alojamiento_intermedios_uci_and_htmx_oob(client, app):
    """Planeamiento renders Alojamiento, Intermedios, and UCI draft tables below Borrador and syncs via HTMX OOB."""
    _login(client, "admin@hospital.local", "admin123")
    names_emails = [
        ("Dr. Aloj Uno", "aloj@hospital.local"),
        ("Dr. Inter Dos", "inter@hospital.local"),
        ("Dr. Uci Tres", "uci@hospital.local"),
        ("Dr. Combo Cuatro", "combo@hospital.local"),
        ("Dr. Extra Cinco", "extra@hospital.local"),
    ]
    docs = []
    for name, email in names_emails:
        d = User(name=name, email=email, role="doctor", is_active_doctor=True)
        d.set_password("secret")
        db.session.add(d)
        docs.append(d)
    db.session.flush()
    for d in docs:
        ensure_doctor_restrictions(d)

    # Dr. Combo Cuatro: Tiempo parcial to hold CI + GN1 combo
    db.session.add(
        Unavailability(
            user_id=docs[3].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 15),
            reason="Tiempo parcial",
            part_time_hours=90,
        )
    )
    db.session.add_all(
        [
            DraftShiftAssignment(user_id=docs[0].id, date=date(2026, 12, 1), shift_code="AC"),
            DraftShiftAssignment(user_id=docs[0].id, date=date(2026, 12, 2), shift_code="GD1"),
            DraftShiftAssignment(user_id=docs[0].id, date=date(2026, 12, 3), shift_code="GN1"),
            DraftShiftAssignment(user_id=docs[1].id, date=date(2026, 12, 1), shift_code="GD2"),
            DraftShiftAssignment(user_id=docs[1].id, date=date(2026, 12, 2), shift_code="GN2"),
            DraftShiftAssignment(user_id=docs[2].id, date=date(2026, 12, 1), shift_code="GD"),
            DraftShiftAssignment(user_id=docs[2].id, date=date(2026, 12, 2), shift_code="GN"),
            DraftShiftAssignment(
                user_id=docs[3].id,
                date=date(2026, 12, 4),
                shift_code="CI",
                extra_shift_code="GN1",
            ),
            DraftShiftAssignment(user_id=docs[4].id, date=date(2026, 12, 1), shift_code="AD"),
        ]
    )
    db.session.commit()

    resp = client.get("/planeamiento?year=2026&month=12")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    pos_draft = html.index("Médico (Borrador)")
    pos_aloj = html.index('id="area-table-alojamiento"')
    pos_inter = html.index('id="area-table-intermedios"')
    pos_uci = html.index('id="area-table-uci"')
    pos_modal = html.index('id="cellEditModal"')
    assert pos_draft < pos_aloj < pos_inter < pos_uci < pos_modal

    sec_all_areas = html[pos_aloj:pos_modal]
    assert 'id="cell-' not in sec_all_areas
    assert 'id="doc-hours-' not in sec_all_areas

    sec_aloj = html[pos_aloj:pos_inter]
    sec_inter = html[pos_inter:pos_uci]
    sec_uci = html[pos_uci:pos_modal]

    for sec in (sec_aloj, sec_inter, sec_uci):
        assert "schedule-grid" in sec
        assert "Turnos" in sec
        assert "Total / día" in sec

    assert "Alojamiento" in sec_aloj
    assert "Dr. Aloj Uno" in sec_aloj
    assert "Dr. Combo Cuatro" in sec_aloj
    assert 'tbody' in sec_aloj
    aloj_body = sec_aloj[sec_aloj.index("<tbody>") : sec_aloj.index("</tbody>")]
    assert 'data-code="CI"' in aloj_body
    assert 'data-code="GN1"' in aloj_body
    assert 'data-code="AC"' in aloj_body
    assert 'data-code="GD1"' in aloj_body
    assert "Dr. Inter Dos" not in sec_aloj
    assert "Dr. Uci Tres" not in sec_aloj
    assert "Dr. Extra Cinco" not in sec_aloj

    assert "Intermedios" in sec_inter
    assert "Dr. Inter Dos" in sec_inter
    assert "Dr. Combo Cuatro" in sec_inter  # CI is shared with Intermedios
    inter_body = sec_inter[sec_inter.index("<tbody>") : sec_inter.index("</tbody>")]
    assert 'data-code="CI"' in inter_body
    assert 'data-code="GN1"' not in inter_body
    assert "Dr. Aloj Uno" not in sec_inter
    assert "Dr. Uci Tres" not in sec_inter
    assert "Dr. Extra Cinco" not in sec_inter

    assert "UCI" in sec_uci
    assert "Dr. Uci Tres" in sec_uci
    assert "Dr. Aloj Uno" not in sec_uci
    assert "Dr. Inter Dos" not in sec_uci
    assert "Dr. Combo Cuatro" not in sec_uci
    assert "Dr. Extra Cinco" not in sec_uci

    # HTMX cell update returns ONLY sibling <td> elements (avoiding HTML5 row collapse)
    # and triggers closeCellModal + refreshAreaTables for GET /planeamiento/areas
    resp_htmx = client.post(
        f"/planeamiento/celda/{docs[4].id}/2026-12-05",
        data={"shift_code": "UCI"},
        headers={"HX-Request": "true"},
    )
    assert resp_htmx.status_code == 200
    oob_html = resp_htmx.get_data(as_text=True)
    assert f'id="cell-{docs[4].id}-2026-12-05"' in oob_html
    assert f'id="doc-hours-{docs[4].id}"' in oob_html
    assert 'id="daily-count-2026-12-05"' in oob_html
    assert "<div" not in oob_html
    assert "<table" not in oob_html
    assert resp_htmx.headers.get("HX-Trigger") == "closeCellModal"
    assert "refreshAreaTables" in html

    resp_areas = client.get("/planeamiento/areas?year=2026&month=12")
    assert resp_areas.status_code == 200
    areas_html = resp_areas.get_data(as_text=True)
    assert 'id="planning-area-tables"' in areas_html
    oob_uci = areas_html[areas_html.index('id="area-table-uci"') :]
    assert "Dr. Extra Cinco" in oob_uci
    assert 'data-code="UCI"' in oob_uci[oob_uci.index("<tbody>") : oob_uci.index("</tbody>")]


def test_railway_healthz_and_sqlite_uri_resolution(client):
    import os
    from app.config import BASE_DIR, _resolve_database_uri

    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}

    assert (
        _resolve_database_uri(
            {
                "DATABASE_URL": "sqlite:////custom/path.db",
                "RAILWAY_VOLUME_MOUNT_PATH": "/data",
            }
        )
        == "sqlite:////custom/path.db"
    )
    assert (
        _resolve_database_uri({"RAILWAY_VOLUME_MOUNT_PATH": "/data"})
        == "sqlite:///" + os.path.join("/data", "scheduler.db")
    )
    assert (
        _resolve_database_uri({})
        == "sqlite:///" + os.path.join(BASE_DIR, "instance", "scheduler.db")
    )


