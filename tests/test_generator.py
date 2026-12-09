from collections import defaultdict
from datetime import date

from app.models import Holiday, ShiftAssignment, ShiftTypeConfig, Unavailability, User, db
from app.scheduling.generator import generate_month_schedule


def _create_doctors(count=6):
    docs = []
    for i in range(1, count + 1):
        d = User(
            name=f"Dr. Médico {i}",
            email=f"doc{i}@hospital.local",
            role="doctor",
            is_active_doctor=True,
        )
        d.set_password("pass123")
        db.session.add(d)
        docs.append(d)
    db.session.commit()
    return docs


def test_generate_month_respects_constraints_and_balances_hours(app):
    docs = _create_doctors(6)
    # Constrain doc 0: weekday_only + birthday on Dec 15
    docs[0].weekday_only = True
    docs[0].no_birthday = True
    docs[0].birth_date = date(1988, 12, 15)

    # Constrain doc 1: no_holidays + vacation Dec 20..24
    docs[1].no_holidays = True
    db.session.add(
        Unavailability(
            user_id=docs[1].id,
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 24),
            reason="Vacaciones",
        )
    )
    # Holiday on Dec 25
    db.session.add(Holiday(date=date(2026, 12, 25), name="Navidad"))

    # Previous month last day Night shift for doc 2
    db.session.add(
        ShiftAssignment(user_id=docs[2].id, date=date(2026, 11, 30), shift_code="N")
    )
    db.session.commit()

    result = generate_month_schedule(2026, 12)
    assert result["unfilled_slots"] == []
    assert result["assigned_count"] > 0

    dec_assignments = ShiftAssignment.query.filter(
        ShiftAssignment.date >= date(2026, 12, 1),
        ShiftAssignment.date <= date(2026, 12, 31),
    ).all()

    # Check doc 0 has no weekend, holiday, or birthday shifts
    for a in dec_assignments:
        if a.user_id == docs[0].id:
            assert a.date.weekday() < 5
            assert a.date != date(2026, 12, 25)
            assert a.date != date(2026, 12, 15)
        if a.user_id == docs[1].id:
            assert a.date != date(2026, 12, 25)
            assert not (date(2026, 12, 20) <= a.date <= date(2026, 12, 24))

    # Check doc 2 respects post-night rest from Nov 30 on Dec 1
    dec1_doc2 = ShiftAssignment.query.filter_by(
        user_id=docs[2].id, date=date(2026, 12, 1)
    ).first()
    if dec1_doc2:
        assert dec1_doc2.shift_code == "T"

    # Verify hours fairness across unconstrained doctors (docs 2..5)
    cfg_hours = {c.code: c.hours for c in ShiftTypeConfig.query.all()}
    hours_by_doc = defaultdict(int)
    for a in dec_assignments:
        hours_by_doc[a.user_id] += cfg_hours[a.shift_code]

    unconstrained_hours = [hours_by_doc[d.id] for d in docs[2:]]
    assert max(unconstrained_hours) - min(unconstrained_hours) <= 24
