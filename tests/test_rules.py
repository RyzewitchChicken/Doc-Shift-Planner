from datetime import date

from app.models import Unavailability, User
from app.scheduling.rules import validate_assignment


def _make_doctor(**kwargs):
    defaults = {
        "name": "Dr. Prueba",
        "email": "prueba@hospital.local",
        "password_hash": "hash",
        "role": "doctor",
        "is_active_doctor": True,
        "weekday_only": False,
        "no_holidays": False,
        "no_birthday": True,
        "birth_date": None,
    }
    defaults.update(kwargs)
    return User(**defaults)


def test_unavailability_blocks_assignment():
    doc = _make_doctor()
    unavail = Unavailability(
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 15),
        reason="Vacaciones",
    )
    res = validate_assignment(doc, date(2026, 12, 12), "M", {}, set(), [unavail])
    assert len(res["errors"]) == 1
    assert "Vacaciones" in res["errors"][0]


def test_weekday_only_blocks_weekend_and_holiday():
    doc = _make_doctor(weekday_only=True)
    saturday = date(2026, 12, 12)  # Saturday
    monday_holiday = date(2026, 12, 7)  # Monday
    tuesday_normal = date(2026, 12, 8)  # Tuesday

    res_sat = validate_assignment(doc, saturday, "D", {}, set(), [])
    assert len(res_sat["errors"]) == 1

    res_hol = validate_assignment(doc, monday_holiday, "M", {}, {monday_holiday}, [])
    assert len(res_hol["errors"]) == 1

    res_ok = validate_assignment(doc, tuesday_normal, "M", {}, {monday_holiday}, [])
    assert res_ok["errors"] == []


def test_no_holidays_blocks_holiday_only():
    doc = _make_doctor(no_holidays=True)
    hol = date(2026, 12, 25)
    res_hol = validate_assignment(doc, hol, "D", {}, {hol}, [])
    assert len(res_hol["errors"]) == 1

    sat = date(2026, 12, 26)
    res_sat = validate_assignment(doc, sat, "D", {}, {hol}, [])
    assert res_sat["errors"] == []


def test_no_birthday_blocks_matching_month_and_day():
    doc = _make_doctor(no_birthday=True, birth_date=date(1990, 12, 14))
    res_bday = validate_assignment(doc, date(2026, 12, 14), "M", {}, set(), [])
    assert len(res_bday["errors"]) == 1
    assert "cumpleaños" in res_bday["errors"][0].lower()

    res_other = validate_assignment(doc, date(2026, 12, 15), "M", {}, set(), [])
    assert res_other["errors"] == []


def test_post_night_rest_blocks_m_d_n_and_warns_on_afternoon():
    doc = _make_doctor()
    existing = {date(2026, 12, 10): "N"}
    next_day = date(2026, 12, 11)

    for blocked in ("M", "D", "N"):
        res = validate_assignment(doc, next_day, blocked, existing, set(), [])
        assert len(res["errors"]) == 1

    res_afternoon = validate_assignment(doc, next_day, "T", existing, set(), [])
    assert res_afternoon["errors"] == []
    assert len(res_afternoon["warnings"]) == 1
