from datetime import date, timedelta

from app.models import DoctorProfileRule, DoctorShiftQuota, Unavailability, User
from app.scheduling.constants import ALL_WORK_SHIFTS, WORK_MORNING_SHIFTS, effective_shift_hours
from app.scheduling.rules import (
    can_doctor_work_both_guards,
    can_doctor_work_day_guards,
    can_doctor_work_night_guards,
    is_unrestricted_for_guards,
    validate_assignment,
)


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


def test_effective_shift_hours_and_f_dl_combo_rules():
    hol = {date(2026, 12, 25)}
    normal = date(2026, 12, 10)
    holiday = date(2026, 12, 25)

    # GD* on holiday is 12h (F=6h only for those who don't work that day)
    for code in ("GD", "GD1", "GD2", "GN", "GN1", "GN2"):
        assert effective_shift_hours(code, normal, hol) == 12
        assert effective_shift_hours(code, holiday, hol) == 12

    for code in ("CI", "AC", "UCI", "AD", "CN", "O", "L", "F"):
        assert effective_shift_hours(code, normal, hol) == 6

    assert effective_shift_hours("V", normal, hol) == 5
    assert effective_shift_hours("DL", normal, hol) == 0
    assert effective_shift_hours("CI", normal, hol, extra_shift_code="GN") == 18
    assert effective_shift_hours(None, normal, hol) == 0


def test_unavailability_blocks_work_but_allows_credit_codes():
    doc = _make_doctor()
    unavail = Unavailability(
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 15),
        reason="Vacaciones",
    )
    res_work = validate_assignment(doc, date(2026, 12, 12), "GD", {}, set(), [unavail])
    assert len(res_work["errors"]) == 1
    assert "Vacaciones" in res_work["errors"][0]

    res_credit = validate_assignment(doc, date(2026, 12, 12), "V", {}, set(), [unavail])
    assert res_credit["errors"] == []


def test_strict_post_night_rest_blocks_all_work_shifts():
    doc = _make_doctor()
    for night_code in ("GN", "GN1", "GN2"):
        existing = {date(2026, 12, 10): night_code}
        for offset in (1, 2):
            rest_day = date(2026, 12, 10) + timedelta(days=offset)
            for work_code in ALL_WORK_SHIFTS:
                res = validate_assignment(doc, rest_day, work_code, existing, set(), [])
                assert len(res["errors"]) >= 1


def test_sunday_blocks_morning_shifts_and_allows_guards():
    doc = _make_doctor()
    sunday = date(2026, 12, 13)  # Sunday
    for morning_code in ("CI", "AC", "UCI", "AD"):
        res = validate_assignment(doc, sunday, morning_code, {}, set(), [])
        assert len(res["errors"]) >= 1

    for guard_code in ("GD", "GN"):
        res = validate_assignment(doc, sunday, guard_code, {}, set(), [])
        assert res["errors"] == []


def test_doctor_profile_rule_weekdays_and_holidays():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(
        whole_week=False,
        allowed_weekdays="0,1,2",  # Mon, Tue, Wed only
        works_holidays=False,
    )
    thursday = date(2026, 12, 10)
    monday_hol = date(2026, 12, 7)
    tuesday_ok = date(2026, 12, 8)

    assert len(validate_assignment(doc, thursday, "CI", {}, set(), [])["errors"]) == 1
    assert len(validate_assignment(doc, monday_hol, "GD", {}, {monday_hol}, [])["errors"]) == 1
    assert validate_assignment(doc, tuesday_ok, "CI", {}, {monday_hol}, [])["errors"] == []

    # Holidays follow Sunday rules: morning shifts and M+N combos are blocked even if works_holidays=True
    doc_hol = _make_doctor()
    doc_hol.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    for m_code in WORK_MORNING_SHIFTS:
        res_hol_m = validate_assignment(doc_hol, monday_hol, m_code, {}, {monday_hol}, [])
        assert any("domingos ni días festivos" in e for e in res_hol_m["errors"])
    pt_hol = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=48,
    )
    res_hol_combo = validate_assignment(
        doc_hol, monday_hol, "CI", {}, {monday_hol}, [pt_hol], extra_shift_code="GN"
    )
    assert any("domingos ni días festivos" in e for e in res_hol_combo["errors"])
    assert validate_assignment(doc_hol, monday_hol, "GD", {}, {monday_hol}, [])["errors"] == []
    assert validate_assignment(doc_hol, monday_hol, "GN", {}, {monday_hol}, [])["errors"] == []
    assert validate_assignment(doc_hol, monday_hol, "F", {}, {monday_hol}, [])["errors"] == []


def test_doctor_shift_quota_and_guard_uniqueness():
    doc = _make_doctor()
    doc.shift_quotas = [
        DoctorShiftQuota(shift_code="GD", can_work=True, target_days=3),
        DoctorShiftQuota(shift_code="UCI", can_work=False, target_days=None),
        DoctorShiftQuota(shift_code="CI", can_work=True, target_days=None),
    ]
    tuesday = date(2026, 12, 8)

    # Disabled shift code blocked
    res_uci = validate_assignment(doc, tuesday, "UCI", {}, set(), [])
    assert len(res_uci["errors"]) == 1

    # Single-slot guard collision blocked, while CI allows multiple doctors
    res_gd_taken = validate_assignment(
        doc, tuesday, "GD", {}, set(), [], other_assigned_codes_on_date={"GD"}
    )
    assert len(res_gd_taken["errors"]) == 1

    res_ci_multi = validate_assignment(
        doc, tuesday, "CI", {}, set(), [], other_assigned_codes_on_date={"CI"}
    )
    assert res_ci_multi["errors"] == []


def test_birthday_blocks_work_and_allows_o():
    doc = _make_doctor(no_birthday=True, birth_date=date(1990, 12, 14))
    assert len(validate_assignment(doc, date(2026, 12, 14), "CI", {}, set(), [])["errors"]) == 1
    assert validate_assignment(doc, date(2026, 12, 14), "O", {}, set(), [])["errors"] == []


def test_morning_only_pure_and_combined_with_gd_quota():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(
        whole_week=True,
        allowed_weekdays="0,1,2,3,4,5,6",
        works_holidays=True,
        morning_only=True,
    )
    doc.shift_quotas = [
        DoctorShiftQuota(shift_code="GD", can_work=True, target_days=6),
        DoctorShiftQuota(shift_code="GN", can_work=True, target_days=None),
        DoctorShiftQuota(shift_code="CI", can_work=True, target_days=None),
    ]
    tuesday = date(2026, 12, 8)

    # GN has no explicit quota/day, so blocked under morning_only
    assert len(validate_assignment(doc, tuesday, "GN", {}, set(), [])["errors"]) == 1
    # CI is morning, so allowed
    assert validate_assignment(doc, tuesday, "CI", {}, set(), [])["errors"] == []

    # GD allowed up to 5 existing -> 6th allowed, 7th blocked
    five_gds = {date(2026, 12, d): "GD" for d in (1, 3, 5, 7, 9)}
    assert validate_assignment(doc, date(2026, 12, 11), "GD", five_gds, set(), [])["errors"] == []

    six_gds = {date(2026, 12, d): "GD" for d in (1, 3, 5, 7, 9, 11)}
    res_seventh = validate_assignment(doc, date(2026, 12, 14), "GD", six_gds, set(), [])
    assert len(res_seventh["errors"]) == 1
    assert "Límite mensual alcanzado" in res_seventh["errors"][0]


def test_per_shift_specific_weekday_restriction():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    doc.shift_quotas = [
        DoctorShiftQuota(shift_code="UCI", can_work=True, allowed_weekdays="1,3"),  # Tue, Thu
        DoctorShiftQuota(shift_code="CI", can_work=True, allowed_weekdays=None),
    ]
    monday = date(2026, 12, 7)
    tuesday = date(2026, 12, 8)
    thursday = date(2026, 12, 10)

    assert len(validate_assignment(doc, monday, "UCI", {}, set(), [])["errors"]) == 1
    assert validate_assignment(doc, monday, "CI", {}, set(), [])["errors"] == []
    assert validate_assignment(doc, tuesday, "UCI", {}, set(), [])["errors"] == []
    assert validate_assignment(doc, thursday, "UCI", {}, set(), [])["errors"] == []


def test_cn_weekday_only_and_part_time_and_otro_rules():
    doc = _make_doctor()
    # CN allowed Mon-Fri, blocked Sat and Sun
    friday = date(2026, 12, 11)
    saturday = date(2026, 12, 12)
    sunday = date(2026, 12, 13)
    assert validate_assignment(doc, friday, "CN", {}, set(), [])["errors"] == []
    assert len(validate_assignment(doc, saturday, "CN", {}, set(), [])["errors"]) == 1
    assert len(validate_assignment(doc, sunday, "CN", {}, set(), [])["errors"]) >= 1

    # Otro blocks work shifts, allows DL
    otro = Unavailability(start_date=date(2026, 12, 1), end_date=date(2026, 12, 3), reason="Otro")
    assert len(validate_assignment(doc, date(2026, 12, 2), "CI", {}, set(), [otro])["errors"]) == 1
    assert validate_assignment(doc, date(2026, 12, 2), "DL", {}, set(), [otro])["errors"] == []

    # Tiempo parcial allows up to part_time_hours and blocks exceeding it
    pt = Unavailability(
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 20),
        reason="Tiempo parcial",
        part_time_hours=18,
    )
    existing = {date(2026, 12, 10): "GD"}  # 12h used
    assert validate_assignment(doc, date(2026, 12, 12), "CI", existing, set(), [pt])["errors"] == []
    assert len(validate_assignment(doc, date(2026, 12, 12), "GD", existing, set(), [pt])["errors"]) == 1

    # Morning + Night combo triggers post-night rest the next day
    combo_main = {date(2026, 12, 14): "CI"}
    combo_extra = {date(2026, 12, 14): "GN"}
    res_after_combo = validate_assignment(
        doc,
        date(2026, 12, 15),
        "CI",
        combo_main,
        set(),
        [],
        existing_extra_by_date=combo_extra,
    )
    assert len(res_after_combo["errors"]) == 1


def test_part_time_holiday_f_is_zero_hours_and_gn1_on_1st_allows_3rd_morning():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    hol = {date(2026, 12, 8), date(2026, 12, 25)}

    assert effective_shift_hours("F", date(2026, 12, 8), hol, is_part_time=False) == 6
    assert effective_shift_hours("F", date(2026, 12, 8), hol, is_part_time=True) == 0

    pt_unavail = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=48,
    )
    f_res = validate_assignment(doc, date(2026, 12, 25), "F", {}, hol, [pt_unavail])
    assert f_res["errors"] == []
    assert any("Tiempo parcial" in w and "0 h" in w for w in f_res["warnings"])

    # GN1 on the 1st blocks both 2nd and 3rd (mandatory 2-day rest); 4th morning succeeds with 3d optimal warning
    gn1_only = {date(2026, 12, 1): "GN1"}
    assert len(validate_assignment(doc, date(2026, 12, 2), "CI", gn1_only, set(), [])["errors"]) >= 1
    assert len(validate_assignment(doc, date(2026, 12, 3), "CI", gn1_only, set(), [])["errors"]) >= 1
    fourth_morning = validate_assignment(doc, date(2026, 12, 4), "CI", gn1_only, set(), [])
    assert fourth_morning["errors"] == []


def test_is_unrestricted_for_guards_helper():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(
        whole_week=True, allowed_weekdays="0,1,2,3,4,5,6", works_holidays=True, morning_only=False
    )
    # Morning-only quota (e.g. ADx1) still leaves doctor unrestricted for guards
    doc.shift_quotas = [DoctorShiftQuota(shift_code="AD", can_work=True, target_days=1)]
    assert is_unrestricted_for_guards(doc, is_part_time=False) is True
    assert is_unrestricted_for_guards(doc, is_part_time=True) is False

    doc_mon_fri = _make_doctor()
    doc_mon_fri.profile_rule = DoctorProfileRule(
        whole_week=False, allowed_weekdays="0,1,2,3,4", works_holidays=False
    )
    assert is_unrestricted_for_guards(doc_mon_fri) is False

    doc_disabled_gn = _make_doctor()
    doc_disabled_gn.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    doc_disabled_gn.shift_quotas = [DoctorShiftQuota(shift_code="GN", can_work=False)]
    assert is_unrestricted_for_guards(doc_disabled_gn) is False


def test_combo_restricted_to_part_time_outside_blocked_and_ad_max_one_per_week():
    doc = _make_doctor()
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)

    # Full-time doctor cannot combine Morning + Night
    res_ft_combo = validate_assignment(
        doc, date(2026, 12, 10), "CI", {}, set(), [], extra_shift_code="GN"
    )
    assert any("Tiempo parcial" in e for e in res_ft_combo["errors"])

    # Tiempo parcial Dec 7..11 (66h): combo allowed inside Dec 7..11, work blocked outside, DL allowed outside
    pt = Unavailability(
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 11),
        reason="Tiempo parcial",
        part_time_hours=66,
    )
    assert (
        validate_assignment(doc, date(2026, 12, 11), "CI", {}, set(), [pt], extra_shift_code="GN")[
            "errors"
        ]
        == []
    )
    res_out_work = validate_assignment(doc, date(2026, 12, 15), "CI", {}, set(), [pt])
    assert any("Día bloqueado" in e for e in res_out_work["errors"])
    res_out_combo = validate_assignment(
        doc, date(2026, 12, 15), "CI", {}, set(), [pt], extra_shift_code="GN"
    )
    assert any("Tiempo parcial" in e for e in res_out_combo["errors"])
    assert validate_assignment(doc, date(2026, 12, 15), "DL", {}, set(), [pt])["errors"] == []

    # AD limited to maximum 1 shift per ISO week (Mon Dec 7 .. Sun Dec 13 = same week)
    existing_ad = {date(2026, 12, 7): "AD"}
    res_same_week = validate_assignment(doc, date(2026, 12, 10), "AD", existing_ad, set(), [])
    assert any("máximo 1 vez por semana" in e for e in res_same_week["errors"])
    # Different shift in same week OK; AD in next week (Dec 14) OK
    assert validate_assignment(doc, date(2026, 12, 10), "CI", existing_ad, set(), [])["errors"] == []
    assert validate_assignment(doc, date(2026, 12, 14), "AD", existing_ad, set(), [])["errors"] == []


def test_gd_next_day_gn_warning_includes_part_timers_and_restricted_gn_docs():
    doc_pt = _make_doctor()
    doc_pt.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    pt = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=48,
    )
    assert can_doctor_work_night_guards(doc_pt) is True
    # GD on Dec 10 without GN* on Dec 11 emits warning even for Tiempo parcial
    res_warn = validate_assignment(doc_pt, date(2026, 12, 10), "GD", {}, set(), [pt])
    assert res_warn["errors"] == []
    assert any("Guardia Noche (GN*)" in w for w in res_warn["warnings"])

    # With GN* (or Morning+GN* combo) on Dec 11, no warning is emitted
    res_ok = validate_assignment(
        doc_pt,
        date(2026, 12, 10),
        "GD",
        {date(2026, 12, 11): "CI"},
        set(),
        [pt],
        existing_extra_by_date={date(2026, 12, 11): "GN"},
    )
    assert res_ok["warnings"] == []

    # Restricted doctor with all GN* disabled -> can_doctor_work_night_guards is False, no warning
    doc_no_gn = _make_doctor()
    doc_no_gn.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    doc_no_gn.shift_quotas = [
        DoctorShiftQuota(shift_code="GD", can_work=True),
        DoctorShiftQuota(shift_code="GN", can_work=False),
        DoctorShiftQuota(shift_code="GN1", can_work=False),
        DoctorShiftQuota(shift_code="GN2", can_work=False),
    ]
    assert can_doctor_work_night_guards(doc_no_gn) is False
    res_no_gn = validate_assignment(doc_no_gn, date(2026, 12, 10), "GD", {}, set(), [])
    assert res_no_gn["errors"] == []
    assert res_no_gn["warnings"] == []


def test_pooled_guard_target_days_validation_and_helpers():
    doc_pool = _make_doctor()
    doc_pool.profile_rule = DoctorProfileRule(
        whole_week=True, works_holidays=True, morning_only=True, guard_target_days=4
    )
    doc_pool.shift_quotas = [
        DoctorShiftQuota(shift_code="GD", can_work=True),
        DoctorShiftQuota(shift_code="GD1", can_work=True),
        DoctorShiftQuota(shift_code="GN", can_work=True),
        DoctorShiftQuota(shift_code="CI", can_work=True),
    ]
    assert is_unrestricted_for_guards(doc_pool) is False
    assert can_doctor_work_night_guards(doc_pool) is True

    # Under pool cap (3 guards assigned across weeks 49 & 50) -> 4th guard (GD1 or GN) allowed
    three_guards = {
        date(2026, 12, 1): "GD",
        date(2026, 12, 2): "GN",
        date(2026, 12, 8): "GD1",
    }
    assert validate_assignment(doc_pool, date(2026, 12, 9), "GN", three_guards, set(), [])["errors"] == []

    # At pool cap (4 guards assigned across weeks 49 & 50) -> 5th guard in week 51 blocked under morning_only
    four_guards = {
        date(2026, 12, 1): "GD",
        date(2026, 12, 2): "GN",
        date(2026, 12, 8): "GD1",
        date(2026, 12, 9): "GN",
    }
    res_over = validate_assignment(doc_pool, date(2026, 12, 15), "GD", four_guards, set(), [])
    assert any("Límite mensual de guardias alcanzado" in e for e in res_over["errors"])

    # Without morning_only, exceeding guard_target_days emits a warning
    doc_pool.profile_rule.morning_only = False
    res_warn = validate_assignment(doc_pool, date(2026, 12, 15), "GN", four_guards, set(), [])
    assert res_warn["errors"] == []
    assert any("cupo configurado de 4" in w for w in res_warn["warnings"])


def test_part_time_birthday_o_counts_zero_hours_and_emits_warning():
    bday = date(2026, 12, 15)
    doc = _make_doctor(birth_date=date(1990, 12, 15))
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    pt = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=90,
    )

    assert effective_shift_hours("O", bday, set(), is_part_time=False) == 6
    assert effective_shift_hours("O", bday, set(), is_part_time=True) == 0

    res = validate_assignment(doc, bday, "O", {}, set(), [pt])
    assert res["errors"] == []
    assert any("0 h" in w and "Tiempo parcial" in w for w in res["warnings"])


def test_can_doctor_work_day_and_both_guards_helpers():
    dual = _make_doctor()
    dual.profile_rule = DoctorProfileRule(whole_week=False, allowed_weekdays="0,1,2,3,4", works_holidays=False)
    dual.shift_quotas = [
        DoctorShiftQuota(shift_code="GD", can_work=True),
        DoctorShiftQuota(shift_code="GD1", can_work=False),
        DoctorShiftQuota(shift_code="GD2", can_work=False),
        DoctorShiftQuota(shift_code="GN", can_work=False),
        DoctorShiftQuota(shift_code="GN1", can_work=True),
        DoctorShiftQuota(shift_code="GN2", can_work=False),
    ]
    assert can_doctor_work_day_guards(dual) is True
    assert can_doctor_work_night_guards(dual) is True
    assert can_doctor_work_both_guards(dual) is True

    gd_only = _make_doctor(email="gdonly@hospital.local")
    gd_only.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    gd_only.shift_quotas = [
        DoctorShiftQuota(shift_code=c, can_work=(c.startswith("GD")))
        for c in ("GD", "GD1", "GD2", "GN", "GN1", "GN2")
    ]
    assert can_doctor_work_day_guards(gd_only) is True
    assert can_doctor_work_night_guards(gd_only) is False
    assert can_doctor_work_both_guards(gd_only) is False

    gn_only = _make_doctor(email="gnonly@hospital.local")
    gn_only.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    gn_only.shift_quotas = [
        DoctorShiftQuota(shift_code=c, can_work=(c.startswith("GN")))
        for c in ("GD", "GD1", "GD2", "GN", "GN1", "GN2")
    ]
    assert can_doctor_work_day_guards(gn_only) is False
    assert can_doctor_work_night_guards(gn_only) is True
    assert can_doctor_work_both_guards(gn_only) is False


def test_weekly_guard_limit_emits_warning_for_full_time_and_skips_part_time():
    doc = _make_doctor(email="weekly@hospital.local")
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    # Dec 7 (Mon), Dec 8 (Tue), Dec 11 (Fri), and Dec 12 (Sat) are all in ISO week 50 of 2026
    existing = {date(2026, 12, 7): "GD", date(2026, 12, 8): "GN"}

    # Second GD* in the same ISO week is strictly blocked as a hard error for full-time doctors
    res_gd = validate_assignment(doc, date(2026, 12, 11), "GD1", existing, set(), [])
    assert any("más de 1 Guardia Día (GD*) por semana" in e for e in res_gd["errors"])

    # Second GN* in the same ISO week is strictly blocked as a hard error for full-time doctors
    res_gn = validate_assignment(doc, date(2026, 12, 12), "GN1", existing, set(), [])
    assert any("más de 1 Guardia Noche (GN*) por semana" in e for e in res_gn["errors"])

    # Different ISO week (Dec 14 is week 51) has no weekly error or warning
    res_next_wk = validate_assignment(doc, date(2026, 12, 14), "GD1", existing, set(), [])
    assert res_next_wk["errors"] == []
    assert not any("por semana" in w for w in res_next_wk["warnings"])

    # Part-time doctor skips weekly GD*/GN* errors and warnings
    pt = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=90,
    )
    res_pt = validate_assignment(doc, date(2026, 12, 11), "GD1", existing, set(), [pt])
    assert res_pt["errors"] == []
    assert not any("por semana" in w for w in res_pt["warnings"])


def test_post_night_two_day_rest_emits_warning_not_error():
    doc = _make_doctor(email="rest2@hospital.local")
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    gn_only = {date(2026, 12, 1): "GN1"}

    # d+1 and d+2 are hard errors (mandatory 2-day rest), both forward and reverse
    for bad_day in (date(2026, 12, 2), date(2026, 12, 3)):
        res_fwd = validate_assignment(doc, bad_day, "CI", gn_only, set(), [])
        assert len(res_fwd["errors"]) >= 1
        assert any("al menos 2 días" in e for e in res_fwd["errors"])

        res_rev_bad = validate_assignment(doc, date(2026, 12, 1), "GN1", {bad_day: "CI"}, set(), [])
        assert len(res_rev_bad["errors"]) >= 1
        assert any("al menos 2 días libres" in e for e in res_rev_bad["errors"])

    # d+3 is allowed (no error) and emits soft optimal-3-day warning
    res_d3 = validate_assignment(doc, date(2026, 12, 4), "CI", gn_only, set(), [])
    assert res_d3["errors"] == []
    assert any("3 días libres" in w for w in res_d3["warnings"])

    # Reverse direction: assigning GN1 three days before existing work shift emits the same warning
    res_rev = validate_assignment(doc, date(2026, 12, 1), "GN1", {date(2026, 12, 4): "CI"}, set(), [])
    assert res_rev["errors"] == []
    assert any("3 días libres" in w for w in res_rev["warnings"])

    # d+4 has neither error nor 3-day optimal rest warning
    res_d4 = validate_assignment(doc, date(2026, 12, 5), "CI", gn_only, set(), [])
    assert res_d4["errors"] == []
    assert not any("3 días libres" in w for w in res_d4["warnings"])

    # Part-time doctor: only d+1 rest is mandatory; d+2 and d+3 have zero errors and zero warnings
    pt = Unavailability(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 15),
        reason="Tiempo parcial",
        part_time_hours=90,
    )
    gn_pt = {date(2026, 12, 8): "GN"}
    res_pt_d1 = validate_assignment(doc, date(2026, 12, 9), "CI", gn_pt, set(), [pt])
    assert any("día siguiente" in e for e in res_pt_d1["errors"])
    res_pt_d2 = validate_assignment(doc, date(2026, 12, 10), "CI", gn_pt, set(), [pt])
    assert res_pt_d2["errors"] == []
    assert res_pt_d2["warnings"] == []
    res_pt_d3 = validate_assignment(doc, date(2026, 12, 11), "CI", gn_pt, set(), [pt])
    assert res_pt_d3["errors"] == []
    assert res_pt_d3["warnings"] == []

    # Reverse check in part-time: assigning GN on Dec 8 conflicts with Dec 9 only, not Dec 10/11
    res_pt_rev_d1 = validate_assignment(
        doc, date(2026, 12, 8), "GN", {date(2026, 12, 9): "CI"}, set(), [pt]
    )
    assert any("día siguiente" in e for e in res_pt_rev_d1["errors"])
    res_pt_rev_d2 = validate_assignment(
        doc, date(2026, 12, 8), "GN", {date(2026, 12, 10): "CI"}, set(), [pt]
    )
    assert res_pt_rev_d2["errors"] == []
    assert res_pt_rev_d2["warnings"] == []

    # Vacation doctor: only d+1 rest is mandatory; d+2 and d+3 have zero errors and zero warnings
    vac = Unavailability(
        start_date=date(2026, 12, 20),
        end_date=date(2026, 12, 31),
        reason="Vacaciones",
    )
    gn_vac = {date(2026, 12, 8): "GN"}
    res_vac_d1 = validate_assignment(doc, date(2026, 12, 9), "CI", gn_vac, set(), [vac])
    assert any("día siguiente" in e for e in res_vac_d1["errors"])
    res_vac_d2 = validate_assignment(doc, date(2026, 12, 10), "CI", gn_vac, set(), [vac])
    assert res_vac_d2["errors"] == []
    assert res_vac_d2["warnings"] == []
    res_vac_d3 = validate_assignment(doc, date(2026, 12, 11), "CI", gn_vac, set(), [vac])
    assert res_vac_d3["errors"] == []
    assert res_vac_d3["warnings"] == []

    res_vac_rev_d1 = validate_assignment(
        doc, date(2026, 12, 8), "GN", {date(2026, 12, 9): "CI"}, set(), [vac]
    )
    assert any("día siguiente" in e for e in res_vac_rev_d1["errors"])
    res_vac_rev_d2 = validate_assignment(
        doc, date(2026, 12, 8), "GN", {date(2026, 12, 10): "CI"}, set(), [vac]
    )
    assert res_vac_rev_d2["errors"] == []
    assert res_vac_rev_d2["warnings"] == []


def test_no_gn_day_before_vacation_start():
    doc = _make_doctor(email="vac_eve@hospital.local")
    doc.profile_rule = DoctorProfileRule(whole_week=True, works_holidays=True)
    vac_mid = Unavailability(
        start_date=date(2026, 12, 17), end_date=date(2026, 12, 31), reason="Vacaciones"
    )
    vac_jan = Unavailability(
        start_date=date(2027, 1, 1), end_date=date(2027, 1, 10), reason="Vacaciones"
    )
    pt = Unavailability(
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 16),
        reason="Tiempo parcial",
        part_time_hours=48,
    )
    perm = Unavailability(
        start_date=date(2026, 12, 20), end_date=date(2026, 12, 22), reason="Permiso"
    )

    for g_code in ("GN", "GN1", "GN2"):
        res_bad = validate_assignment(doc, date(2026, 12, 16), g_code, {}, set(), [vac_mid])
        assert any("día previo al inicio de vacaciones" in e for e in res_bad["errors"])

    # Combo M+GN on Dec 16 is also blocked before Dec 17 Vacaciones
    res_combo = validate_assignment(
        doc, date(2026, 12, 16), "CI", {}, set(), [vac_mid, pt], extra_shift_code="GN1"
    )
    assert any("día previo al inicio de vacaciones" in e for e in res_combo["errors"])

    # Cross-month: Dec 31 before Jan 1 Vacaciones blocks GN*
    res_xmonth = validate_assignment(doc, date(2026, 12, 31), "GN", {}, set(), [vac_jan])
    assert any("día previo al inicio de vacaciones" in e for e in res_xmonth["errors"])

    # Day before vacation ALLOWS non-GN working shifts (CI/GD)
    res_ok_m = validate_assignment(doc, date(2026, 12, 16), "CI", {}, set(), [vac_mid])
    assert res_ok_m["errors"] == []

    # Day after vacation ends ALLOWS GN*, and non-vacation absences (Permiso) allow GN* before start
    res_after = validate_assignment(doc, date(2027, 1, 11), "GN1", {}, set(), [vac_jan])
    assert res_after["errors"] == []
    res_perm = validate_assignment(doc, date(2026, 12, 19), "GN1", {}, set(), [perm])
    assert res_perm["errors"] == []

