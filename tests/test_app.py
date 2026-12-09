from datetime import date

from app.models import Holiday, ShiftAssignment, ShiftTypeConfig, SwapRequest, User, db


def _login(client, email, password):
    return client.post(
        "/login",
        data={"email": email, "password": password},
        follow_redirects=True,
    )


def _logout(client):
    return client.post("/logout", follow_redirects=True)


def test_admin_login_empty_initial_doctors_and_rbac(app, client):
    # Initial DB has only admin and no doctors
    assert User.query.filter_by(role="admin").count() == 1
    assert User.query.filter_by(role="doctor").count() == 0

    resp = _login(client, "admin@hospital.local", "admin123")
    assert resp.status_code == 200
    assert "No hay médicos activos registrados" in resp.get_data(as_text=True)

    # Create a doctor via admin route
    resp_create = client.post(
        "/medicos/nuevo",
        data={
            "name": "Dra. Ana Ruiz",
            "email": "ana@hospital.local",
            "password": "secret",
            "is_active_doctor": "on",
            "no_birthday": "on",
        },
        follow_redirects=True,
    )
    assert resp_create.status_code == 200
    assert "Dra. Ana Ruiz" in resp_create.get_data(as_text=True)

    _logout(client)

    # Log in as doctor and verify RBAC blocks admin endpoints
    _login(client, "ana@hospital.local", "secret")
    assert client.get("/medicos").status_code == 403
    assert client.get("/configuracion/cobertura").status_code == 403
    assert client.get("/configuracion/festivos").status_code == 403
    assert client.post("/grid/generate", data={"year": 2026, "month": 12}).status_code == 403


def test_settings_coverage_holidays_and_grid_htmx_edit(app, client):
    _login(client, "admin@hospital.local", "admin123")

    # Update coverage
    resp_cov = client.post(
        "/configuracion/cobertura",
        data={
            "weekday_M": "2",
            "weekend_M": "0",
            "weekday_T": "1",
            "weekend_T": "0",
            "weekday_D": "0",
            "weekend_D": "1",
            "weekday_N": "1",
            "weekend_N": "1",
        },
        follow_redirects=True,
    )
    assert resp_cov.status_code == 200
    assert db.session.get(ShiftTypeConfig, "M").weekday_required == 2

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

    # Create a doctor and test HTMX cell modal + live check + forced edit
    doc = User(
        name="Dr. Carlos Pérez",
        email="carlos@hospital.local",
        role="doctor",
        is_active_doctor=True,
        weekday_only=True,
    )
    doc.set_password("pass")
    db.session.add(doc)
    db.session.commit()

    # Live check on Saturday (2026-12-12) should show conflict for weekday_only
    check_resp = client.get(f"/grid/cell/{doc.id}/2026-12-12/check?shift_code=D")
    assert check_resp.status_code == 200
    assert "Conflictos detectados" in check_resp.get_data(as_text=True)

    # Attempting HTMX POST without force returns modal with force option and does not save
    post_block = client.post(
        f"/grid/cell/{doc.id}/2026-12-12",
        data={"shift_code": "D"},
        headers={"HX-Request": "true"},
    )
    assert post_block.status_code == 200
    assert "Ignorar restricciones" in post_block.get_data(as_text=True)
    assert ShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 12)).first() is None

    # Posting with force=1 saves and returns updated cell TD
    post_force = client.post(
        f"/grid/cell/{doc.id}/2026-12-12",
        data={"shift_code": "D", "force": "1"},
        headers={"HX-Request": "true"},
    )
    assert post_force.status_code == 200
    assert post_force.headers.get("HX-Trigger") == "closeCellModal"
    saved = ShiftAssignment.query.filter_by(user_id=doc.id, date=date(2026, 12, 12)).first()
    assert saved is not None and saved.shift_code == "D"


def test_two_step_swap_approval_and_rejection_flows(app, client):
    doc_a = User(name="Dra. Elena", email="elena@hospital.local", role="doctor", is_active_doctor=True)
    doc_a.set_password("pass")
    doc_b = User(name="Dr. Mateo", email="mateo@hospital.local", role="doctor", is_active_doctor=True)
    doc_b.set_password("pass")
    db.session.add_all([doc_a, doc_b])
    db.session.commit()

    a1 = ShiftAssignment(user_id=doc_a.id, date=date(2026, 12, 10), shift_code="M")
    b1 = ShiftAssignment(user_id=doc_b.id, date=date(2026, 12, 15), shift_code="T")
    # Same-date shifts for second test
    a_same = ShiftAssignment(user_id=doc_a.id, date=date(2026, 12, 18), shift_code="M")
    b_same = ShiftAssignment(user_id=doc_b.id, date=date(2026, 12, 18), shift_code="N")
    db.session.add_all([a1, b1, a_same, b_same])
    db.session.commit()

    # 1. Doctor A proposes 1-for-1 swap (different dates)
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
    assert swap is not None
    assert swap.status == "PENDING_PEER"

    # Also propose a same-date swap to test peer rejection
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

    # 2. Doctor B accepts swap #1 and rejects swap #2
    _login(client, "mateo@hospital.local", "pass")
    client.post(f"/intercambios/{swap.id}/colega", data={"action": "accept"}, follow_redirects=True)
    db.session.refresh(swap)
    assert swap.status == "PENDING_ADMIN"

    client.post(f"/intercambios/{swap_reject.id}/colega", data={"action": "reject"}, follow_redirects=True)
    db.session.refresh(swap_reject)
    assert swap_reject.status == "REJECTED_PEER"
    _logout(client)

    # 3. Admin approves swap #1 -> assignments are atomically swapped in DB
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
