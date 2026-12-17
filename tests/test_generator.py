import calendar
from collections import defaultdict
from datetime import date, timedelta

from app.models import (
    DraftShiftAssignment,
    Holiday,
    ShiftAssignment,
    ShiftTypeConfig,
    Unavailability,
    User,
    db,
    ensure_doctor_restrictions,
)
from app.scheduling.constants import (
    ALL_WORK_SHIFTS,
    CREDIT_SHIFTS,
    MANDATORY_MORNING_MON_SAT,
    MIN_DOCTORS_DAILY,
    MIN_GD_DAILY,
    MIN_GN_DAILY,
    MONTHLY_TARGET_HOURS,
    NIGHT_EQUIVALENT_SHIFTS,
    WORK_DAY_SHIFTS,
    WORK_MORNING_SHIFTS,
    WORK_NIGHT_SHIFTS,
    effective_shift_hours,
    has_part_time_in_month,
)
from app.scheduling.generator import batch_assign_group_to_draft, generate_month_schedule
from app.scheduling.rules import (
    can_doctor_work_both_guards,
    can_doctor_work_night_guards,
    is_unrestricted_for_guards,
)


def _create_doctors(count=18):
    docs = []
    for i in range(1, count + 1):
        d = User(
            name=f"Dr. Médico {i:02d}",
            email=f"doc{i}@hospital.local",
            role="doctor",
            is_active_doctor=True,
        )
        d.set_password("pass123")
        db.session.add(d)
        ensure_doctor_restrictions(d)
        d.profile_rule.restrictions_reviewed = True
        docs.append(d)
    db.session.commit()
    return docs


def test_generate_150h_month_with_global_3gd_2gn_and_all_rules(app):
    # With universal GD* -> next-day GN*, strict <= 1 GD*/week, 2 holidays, and vacations/absences,
    # >=25 active doctors keep >=21 GD-capable doctors available every week.
    docs = _create_doctors(25)

    # Doc 0: birthday on Dec 15 -> must get O (6h)
    docs[0].birth_date = date(1988, 12, 15)

    # Doc 1: 6-day vacation Dec 10..15 -> 6 * 5h = 30h V, remaining 120h work = 150h exact
    db.session.add(
        Unavailability(
            user_id=docs[1].id,
            start_date=date(2026, 12, 10),
            end_date=date(2026, 12, 15),
            reason="Vacaciones",
        )
    )

    # Doc 2: 1-day leave Dec 18 -> 6h L
    db.session.add(
        Unavailability(
            user_id=docs[2].id,
            start_date=date(2026, 12, 18),
            end_date=date(2026, 12, 18),
            reason="Permiso",
        )
    )

    # Doc 3: requires at least 3 GD shifts and cannot work CI
    for q in docs[3].shift_quotas:
        if q.shift_code == "GD":
            q.target_days = 3
        elif q.shift_code == "CI":
            q.can_work = False

    # Doc 4: Mon-Fri only and does NOT work holidays (so gets F=6h on Dec 8 and Dec 25)
    docs[4].profile_rule.whole_week = False
    docs[4].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[4].profile_rule.works_holidays = False
    docs[4].weekday_only = True
    docs[4].no_holidays = True

    # Doc 6: "Otro" unavailability Dec 2..3 -> DL (0h)
    db.session.add(
        Unavailability(
            user_id=docs[6].id,
            start_date=date(2026, 12, 2),
            end_date=date(2026, 12, 3),
            reason="Otro",
        )
    )

    # Doc 7: "Tiempo parcial" Dec 1..14 with 42h cap
    db.session.add(
        Unavailability(
            user_id=docs[7].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 14),
            reason="Tiempo parcial",
            part_time_hours=42,
        )
    )

    # Holidays on Dec 8 and Dec 25 (F=6h ONLY for doctors not working that day)
    holidays_set = {date(2026, 12, 8), date(2026, 12, 25)}
    db.session.add(Holiday(date=date(2026, 12, 8), name="Inmaculada"))
    db.session.add(Holiday(date=date(2026, 12, 25), name="Navidad"))

    # Published GN on Nov 30 for Doc 5 -> must rest Dec 1
    db.session.add(
        ShiftAssignment(user_id=docs[5].id, date=date(2026, 11, 30), shift_code="GN")
    )
    db.session.commit()

    result = generate_month_schedule(2026, 12)
    assert result["unfilled_slots"] == []
    assert result["assigned_count"] > 0

    # Published ShiftAssignment for Dec 2026 remains untouched
    assert (
        ShiftAssignment.query.filter(
            ShiftAssignment.date >= date(2026, 12, 1),
            ShiftAssignment.date <= date(2026, 12, 31),
        ).count()
        == 0
    )

    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()

    by_user_rows = defaultdict(list)
    by_user_date = defaultdict(dict)
    by_date_codes = defaultdict(list)
    working_doctors_by_date = defaultdict(int)
    for row in draft_rows:
        by_user_rows[row.user_id].append(row)
        by_user_date[row.user_id][row.date] = (row.shift_code, row.extra_shift_code)
        by_date_codes[row.date].append(row.shift_code)
        if row.extra_shift_code:
            by_date_codes[row.date].append(row.extra_shift_code)
        if row.shift_code not in CREDIT_SHIFTS:
            working_doctors_by_date[row.date] += 1

    # 1. Every full-time doctor hits 150h exact; Doc 7 (Tiempo parcial Dec 1..14 = 42h) hits 42h
    #    with zero Morning+Night combos on non-part-time doctors and <= 1 AD per week per doctor
    for doc in docs:
        is_pt = has_part_time_in_month(doc.unavailabilities, 2026, 12)
        total_h = sum(
            effective_shift_hours(
                r.shift_code,
                r.date,
                holidays_set,
                extra_shift_code=r.extra_shift_code,
                is_part_time=is_pt,
            )
            for r in by_user_rows[doc.id]
        )
        if doc.id == docs[7].id:
            assert total_h == 42, f"{doc.name} got {total_h}h"
        else:
            assert total_h == MONTHLY_TARGET_HOURS, f"{doc.name} got {total_h}h"
            assert all(r.extra_shift_code is None for r in by_user_rows[doc.id])

        # Max 1 AD shift per ISO week
        ad_weeks = [
            r.date.isocalendar()[:2]
            for r in by_user_rows[doc.id]
            if r.shift_code == "AD" or r.extra_shift_code == "AD"
        ]
        assert len(ad_weeks) == len(set(ad_weeks)), f"{doc.name} had >1 AD in a week: {ad_weeks}"

    # 2. Credit codes verified
    assert by_user_date[docs[0].id][date(2026, 12, 15)][0] == "O"
    for day_num in range(10, 16):
        assert by_user_date[docs[1].id][date(2026, 12, day_num)][0] == "V"
    assert by_user_date[docs[2].id][date(2026, 12, 18)][0] == "L"
    assert by_user_date[docs[6].id][date(2026, 12, 2)][0] == "DL"
    assert by_user_date[docs[6].id][date(2026, 12, 3)][0] == "DL"

    # 3. Holiday F applies only to doctors who do not work that day; Doc 4 gets F on Dec 8 & 25
    assert by_user_date[docs[4].id][date(2026, 12, 8)][0] == "F"
    assert by_user_date[docs[4].id][date(2026, 12, 25)][0] == "F"

    # 4. Tiempo parcial range Dec 1..14 for Doc 7 = 42h exact (3 guards + 1 morning), NO F credit, and DL Dec 15..31
    doc7_pt_rows = [
        r for r in by_user_rows[docs[7].id] if date(2026, 12, 1) <= r.date <= date(2026, 12, 14)
    ]
    pt_hours = sum(
        effective_shift_hours(
            r.shift_code,
            r.date,
            holidays_set,
            extra_shift_code=r.extra_shift_code,
            is_part_time=True,
        )
        for r in doc7_pt_rows
    )
    assert pt_hours == 42
    assert sum(1 for r in doc7_pt_rows if r.shift_code in WORK_DAY_SHIFTS or r.shift_code in WORK_NIGHT_SHIFTS) == 3
    assert [r.shift_code for r in by_user_rows[docs[7].id]].count("F") == 0
    for day_num in range(15, 32):
        assert by_user_date[docs[7].id][date(2026, 12, day_num)][0] == "DL"

    # 4b. Every GN-capable doctor (including Tiempo parcial and restricted) follows GD* -> next-day GN*;
    #     Dual-guard doctors remain balanced (equal GD* == GN*, or +/-1 via last_day GD* / first_day GN*)
    unrestricted_gd_counts = []
    for doc in docs:
        is_pt = has_part_time_in_month(doc.unavailabilities, 2026, 12)
        doc_map = {r.date: (r.shift_code, r.extra_shift_code) for r in by_user_rows[doc.id]}
        if can_doctor_work_night_guards(doc):
            for d, (c_main, _) in doc_map.items():
                if c_main in WORK_DAY_SHIFTS and d < date(2026, 12, 31):
                    nxt = d + timedelta(days=1)
                    nxt_main, nxt_extra = doc_map.get(nxt, (None, None))
                    assert nxt_main in WORK_NIGHT_SHIFTS or nxt_extra in WORK_NIGHT_SHIFTS, (
                        f"{doc.name} had {c_main} on {d} without GN* on {nxt}"
                    )
        gd_cnt = sum(1 for c_m, _ in doc_map.values() if c_m in WORK_DAY_SHIFTS)
        gn_cnt = sum(1 for c_m, c_x in doc_map.values() if c_m in WORK_NIGHT_SHIFTS or c_x in WORK_NIGHT_SHIFTS)
        if can_doctor_work_both_guards(doc) and gd_cnt + gn_cnt >= 2:
            assert gd_cnt >= 1 and gn_cnt >= 1, f"{doc.name}: dual doctor got one-sided GD={gd_cnt}, GN={gn_cnt}"
        if not is_unrestricted_for_guards(doc, is_part_time=is_pt):
            continue
        has_last_gd = doc_map.get(date(2026, 12, 31), (None, None))[0] in WORK_DAY_SHIFTS
        first_c, first_x = doc_map.get(date(2026, 12, 1), (None, None))
        has_first_gn = first_c in WORK_NIGHT_SHIFTS or first_x in WORK_NIGHT_SHIFTS
        assert (
            (gd_cnt == gn_cnt)
            or (gd_cnt == gn_cnt + 1 and has_last_gd)
            or (gn_cnt == gd_cnt + 1 and has_first_gn)
        ), f"{doc.name}: unbalanced GD={gd_cnt}, GN={gn_cnt}, lastGD={has_last_gd}, firstGN={has_first_gn}"
        if not doc.unavailabilities and not (doc.birth_date and doc.no_birthday):
            unrestricted_gd_counts.append(gd_cnt)
    assert max(unrestricted_gd_counts) - min(unrestricted_gd_counts) <= 1

    # 5. Doc 3 quotas & disabled CI respected
    doc3_codes = [r.shift_code for r in by_user_rows[docs[3].id]]
    assert doc3_codes.count("GD") >= 3
    assert doc3_codes.count("CI") == 0

    # 6. Doc 4 Mon-Fri & no-holidays respected (only F on Dec 8 & 25, no work shifts on Sat/Sun/holidays)
    for r in by_user_rows[docs[4].id]:
        if r.shift_code not in CREDIT_SHIFTS:
            assert r.date.weekday() < 5
            assert r.date not in holidays_set

    # 7. Strict post-night rest across whole month (including Nov 30 boundary for Doc 5)
    dec1_doc5 = by_user_date[docs[5].id].get(date(2026, 12, 1))
    assert dec1_doc5 is None or dec1_doc5[0] in CREDIT_SHIFTS

    for doc in docs:
        for r in by_user_rows[doc.id]:
            if r.shift_code in NIGHT_EQUIVALENT_SHIFTS or r.extra_shift_code in NIGHT_EQUIVALENT_SHIFTS:
                next_pair = by_user_date[doc.id].get(r.date + timedelta(days=1))
                assert next_pair is None or next_pair[0] in CREDIT_SHIFTS

    # 8. Global daily rules: >=5 medics/day, >=3 GD*, >=2 GN* (no same-day GD/GN matching),
    #    holidays follow Sunday rules (guards only, zero mornings), CN Mon-Fri non-holiday only
    sundays_total = 0
    doctors_on_sundays = defaultdict(int)
    days_in_month = calendar.monthrange(2026, 12)[1]
    for day_num in range(1, days_in_month + 1):
        cur = date(2026, 12, day_num)
        work_codes = [c for c in by_date_codes[cur] if c not in CREDIT_SHIFTS]
        assert working_doctors_by_date[cur] >= MIN_DOCTORS_DAILY
        assert sum(1 for c in work_codes if c in WORK_DAY_SHIFTS) >= MIN_GD_DAILY
        assert sum(1 for c in work_codes if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
        if cur.weekday() >= 5 or cur in holidays_set:
            assert "CN" not in work_codes
        if cur.weekday() == 6 or cur in holidays_set:
            assert not any(c in WORK_MORNING_SHIFTS for c in work_codes), f"Morning shift on holiday/Sunday {cur}: {work_codes}"
            if cur.weekday() == 6:
                sundays_total += 1
                for doc in docs:
                    pair = by_user_date[doc.id].get(cur)
                    if pair and pair[0] not in CREDIT_SHIFTS:
                        doctors_on_sundays[doc.id] += 1
        else:
            for mc in MANDATORY_MORNING_MON_SAT:
                assert mc in work_codes

    assert max(doctors_on_sundays.values()) < sundays_total
    assert result["report"]["all_hours_met"] is True
    assert result["report"]["daily_min_met"] is True
    assert result["report"]["all_quotas_met"] is True


def test_combined_morning_only_specific_day_shifts_and_same_day_batch_group(app):
    docs = _create_doctors(25)

    # Doc 0: Pure morning_only -> 0 guards, 150h strictly in morning shifts
    docs[0].profile_rule.morning_only = True
    for q in docs[0].shift_quotas:
        if q.shift_code not in ("CI", "AC", "UCI", "AD", "CN"):
            q.can_work = False

    # Doc 1: Combined -> 6 GD per month and the rest only mornings (6*12 + 13*6 = 150h)
    docs[1].profile_rule.morning_only = True
    for q in docs[1].shift_quotas:
        if q.shift_code == "GD":
            q.can_work = True
            q.target_days = 6
        elif q.shift_code in ("GD1", "GD2", "GN", "GN1", "GN2"):
            q.can_work = False

    # Doc 2: UCI only on Wednesdays (weekday=2, 4 days) and GD only on Fridays (weekday=4, 2 days)
    for q in docs[2].shift_quotas:
        if q.shift_code == "UCI":
            q.allowed_weekdays = "2"
            q.target_days = 4
        elif q.shift_code == "GD":
            q.allowed_weekdays = "4"
            q.target_days = 2

    db.session.commit()

    res = generate_month_schedule(2026, 12)
    assert res["unfilled_slots"] == []
    assert res["report"]["all_hours_met"] is True

    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    by_user = defaultdict(list)
    for r in draft_rows:
        by_user[r.user_id].append((r.date, r.shift_code))

    doc0_codes = [c for _, c in by_user[docs[0].id]]
    assert all(c in ("CI", "AC", "UCI", "AD", "CN") for c in doc0_codes)
    assert len(doc0_codes) == 25

    doc1_codes = [c for _, c in by_user[docs[1].id]]
    assert doc1_codes.count("GD") == 6
    assert all(c in ("GD", "CI", "AC", "UCI", "AD", "CN") for c in doc1_codes)

    doc2_uci_days = [d for d, c in by_user[docs[2].id] if c == "UCI"]
    doc2_gd_days = [d for d, c in by_user[docs[2].id] if c == "GD"]
    assert len(doc2_uci_days) >= 4
    assert all(d.weekday() == 2 for d in doc2_uci_days)
    assert len(doc2_gd_days) >= 2
    assert all(d.weekday() == 4 for d in doc2_gd_days)

    # Test same_day=True batch_assign_group_to_draft in Jan 2027 (3 doctors on same GD days + paired next-day GN*)
    batch_same = batch_assign_group_to_draft(
        year=2027,
        month=1,
        doctor_ids=[docs[3].id, docs[4].id, docs[5].id],
        shift_code="GD",
        days_per_doctor=3,
        mode="total",
        same_day=True,
    )
    assert batch_same["total_added"] == 9
    assert batch_same["paired_gn_added"] == 9
    assert batch_same["shortfalls"] == []

    def _jan_gd_gn(uid):
        rows = [
            r
            for r in DraftShiftAssignment.query.filter_by(user_id=uid).all()
            if r.date.year == 2027 and r.date.month == 1
        ]
        gd_d = {r.date for r in rows if r.shift_code in WORK_DAY_SHIFTS}
        gn_d = {r.date for r in rows if r.shift_code in WORK_NIGHT_SHIFTS}
        return gd_d, gn_d

    d3_gd, d3_gn = _jan_gd_gn(docs[3].id)
    d4_gd, d4_gn = _jan_gd_gn(docs[4].id)
    d5_gd, d5_gn = _jan_gd_gn(docs[5].id)
    assert len(d3_gd) == 3
    assert d3_gd == d4_gd == d5_gd
    assert d3_gn == {d + timedelta(days=1) for d in d3_gd}
    assert d4_gn == d3_gn and d5_gn == d3_gn

    res_jan = generate_month_schedule(2027, 1, keep_existing=True)
    assert res_jan["report"]["all_hours_met"] is True
    assert res_jan["report"]["daily_min_met"] is True

    # Batch-assign GD to a Tiempo parcial doctor -> also assigns next-day GN* inside their range
    db.session.add(
        Unavailability(
            user_id=docs[6].id,
            start_date=date(2027, 2, 1),
            end_date=date(2027, 2, 10),
            reason="Tiempo parcial",
            part_time_hours=48,
        )
    )
    db.session.commit()
    batch_pt = batch_assign_group_to_draft(
        year=2027,
        month=2,
        doctor_ids=[docs[6].id],
        shift_code="GD",
        days_per_doctor=2,
        mode="total",
    )
    assert batch_pt["total_added"] == 2
    assert batch_pt["paired_gn_added"] == 2
    feb_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.user_id == docs[6].id,
        DraftShiftAssignment.date >= date(2027, 2, 1),
        DraftShiftAssignment.date <= date(2027, 2, 10),
    ).all()
    feb_map = {r.date: r.shift_code for r in feb_rows}
    for d, c in feb_map.items():
        if c in WORK_DAY_SHIFTS:
            assert feb_map.get(d + timedelta(days=1)) in WORK_NIGHT_SHIFTS


def test_ten_doctor_mixed_roster_covers_all_mon_sat_ci_ac_uci_and_balances_guards(app):
    docs = _create_doctors(10)

    # Doc 0: Mon-Fri, no holidays, AD x 5 (Mon-Fri), Otro Dec 14..18
    docs[0].profile_rule.whole_week = False
    docs[0].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[0].profile_rule.works_holidays = False
    docs[0].weekday_only = True
    docs[0].no_holidays = True
    for q in docs[0].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 5
            q.allowed_weekdays = "0,1,2,3,4"
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 18),
            reason="Otro",
        )
    )

    # Doc 1: Mon-Fri, no holidays, Tiempo parcial Dec 1..15 (60h), GD1 Wed x 2, no GN*
    docs[1].profile_rule.whole_week = False
    docs[1].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[1].profile_rule.works_holidays = False
    docs[1].weekday_only = True
    docs[1].no_holidays = True
    for q in docs[1].shift_quotas:
        if q.shift_code == "GD1":
            q.can_work = True
            q.target_days = 2
            q.allowed_weekdays = "2"
        elif q.shift_code in ("GD", "GD2", "GN", "GN1", "GN2"):
            q.can_work = False
    db.session.add(
        Unavailability(
            user_id=docs[1].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 15),
            reason="Tiempo parcial",
            part_time_hours=60,
        )
    )

    # Doc 2: Mon-Sat, no holidays, morning_only + GD1 x 3 + GD2 x 3, no GN*
    docs[2].profile_rule.whole_week = False
    docs[2].profile_rule.allowed_weekdays = "0,1,2,3,4,5"
    docs[2].profile_rule.works_holidays = False
    docs[2].profile_rule.morning_only = True
    docs[2].no_holidays = True
    for q in docs[2].shift_quotas:
        if q.shift_code == "GD1":
            q.can_work = True
            q.target_days = 3
        elif q.shift_code == "GD2":
            q.can_work = True
            q.target_days = 3
        elif q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False

    # Doc 3: Unrestricted for guards + AD x 1 (Mon-Fri)
    for q in docs[3].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 1
            q.allowed_weekdays = "0,1,2,3,4"

    # Doc 4..7: Pure unrestricted (4 doctors)
    # Doc 8: Unrestricted profile, Vacaciones Dec 16..31 (80h V)
    db.session.add(
        Unavailability(
            user_id=docs[8].id,
            start_date=date(2026, 12, 16),
            end_date=date(2026, 12, 31),
            reason="Vacaciones",
        )
    )

    # Doc 9: GD, GN, AD disabled (still pair-capable on GD1/GD2 <-> GN1/GN2)
    for q in docs[9].shift_quotas:
        if q.shift_code in ("GD", "GN", "AD"):
            q.can_work = False

    # 3 Holidays in Dec 2026
    for h_day, h_name in (
        (date(2026, 12, 8), "Inmaculada"),
        (date(2026, 12, 9), "Batalla de Ayacucho"),
        (date(2026, 12, 25), "Navidad"),
    ):
        db.session.add(Holiday(date=h_day, name=h_name))

    db.session.commit()

    res = generate_month_schedule(2026, 12)
    draft_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()

    by_date_codes = defaultdict(set)
    by_user_map = defaultdict(dict)
    for r in draft_rows:
        by_date_codes[r.date].add(r.shift_code)
        if r.extra_shift_code:
            by_date_codes[r.date].add(r.extra_shift_code)
        by_user_map[r.user_id][r.date] = r.shift_code

    # 1. Non-holiday Mon-Sat dates must cover CI, AC, UCI; Holidays & Sundays must have ZERO mornings
    hol_set_10 = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}
    for day_num in range(1, 32):
        cur = date(2026, 12, day_num)
        if cur.weekday() == 6 or cur in hol_set_10:
            assert not any(c in WORK_MORNING_SHIFTS for c in by_date_codes[cur]), f"Morning on holiday/Sunday {cur}"
        else:
            for mc in MANDATORY_MORNING_MON_SAT:
                assert mc in by_date_codes[cur], f"Missing {mc} on {cur}"

    # 2. Tiempo parcial doctor (Doc 1) gets ZERO F holiday credits, 60h exact, and DL on Dec 16..31
    assert list(by_user_map[docs[1].id].values()).count("F") == 0
    for day_num in range(16, 32):
        assert by_user_map[docs[1].id][date(2026, 12, day_num)] == "DL"

    # Doc 0 (Mon-Fri, Otro Dec 14..18, AD x 5) gets max 1 AD per active week (4 total), 150h, zero combos
    doc0_ad_weeks = [
        r.date.isocalendar()[:2]
        for r in draft_rows
        if r.user_id == docs[0].id and r.shift_code == "AD"
    ]
    assert len(doc0_ad_weeks) == 4
    assert len(set(doc0_ad_weeks)) == 4
    assert all(r.extra_shift_code is None for r in draft_rows if r.user_id != docs[1].id)

    # 3. Every GN-capable doctor follows GD* -> next-day GN*; dual-guard doctors stay balanced
    #    (equal GD* == GN*, or +1 GD on last_day / +1 GN on first_day)
    full_unrestricted_gd = []
    for doc in docs:
        is_pt = has_part_time_in_month(doc.unavailabilities, 2026, 12)
        dmap = by_user_map[doc.id]
        if can_doctor_work_night_guards(doc):
            for d, c in dmap.items():
                if c in WORK_DAY_SHIFTS and d < date(2026, 12, 31):
                    assert d + timedelta(days=1) in dmap and dmap[d + timedelta(days=1)] in WORK_NIGHT_SHIFTS
        gd_cnt = sum(1 for c in dmap.values() if c in WORK_DAY_SHIFTS)
        gn_cnt = sum(1 for c in dmap.values() if c in WORK_NIGHT_SHIFTS)
        if can_doctor_work_both_guards(doc) and gd_cnt + gn_cnt >= 2:
            assert gd_cnt >= 1 and gn_cnt >= 1, f"{doc.name}: GD={gd_cnt}, GN={gn_cnt}"
        if not is_unrestricted_for_guards(doc, is_part_time=is_pt):
            continue
        has_last_gd = dmap.get(date(2026, 12, 31)) in WORK_DAY_SHIFTS
        has_first_gn = dmap.get(date(2026, 12, 1)) in WORK_NIGHT_SHIFTS
        assert (
            (gd_cnt == gn_cnt)
            or (gd_cnt == gn_cnt + 1 and has_last_gd)
            or (gn_cnt == gd_cnt + 1 and has_first_gn)
        ), f"{doc.name}: GD={gd_cnt}, GN={gn_cnt}, lastGD={has_last_gd}, firstGN={has_first_gn}"
        if doc.id != docs[8].id:
            full_unrestricted_gd.append(gd_cnt)

    # Full unrestricted doctors differ by at most 1 (due to odd last_day GD* allowance)
    assert max(full_unrestricted_gd) - min(full_unrestricted_gd) <= 1
    assert min(full_unrestricted_gd) > 0

    # Unrestricted doctors without full-month vacation hit 150h exact; Doc 1 hits 60h exact
    for s in res["report"]["doctor_summaries"]:
        if s["id"] == docs[1].id:
            assert s["total_hours"] == 60
        elif s["id"] != docs[8].id:
            assert s["total_hours"] == MONTHLY_TARGET_HOURS


def test_part_time_prioritizes_guards_uses_combo_only_when_needed_and_blocks_rest_days(app):
    docs = _create_doctors(10)

    # Doc 0 has tight 5-day Tiempo parcial (Mon Dec 7 .. Fri Dec 11, 54h):
    # Under GD*->GN* + 1-day post-night rest, schedules GD(12), GN(12), rest, GD(12), M+GN(18) = 54h
    # and blocks all other days as DL
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 11),
            reason="Tiempo parcial",
            part_time_hours=54,
        )
    )
    db.session.commit()

    res = generate_month_schedule(2026, 12)
    rows_doc0 = (
        DraftShiftAssignment.query.filter(
            DraftShiftAssignment.user_id == docs[0].id,
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        )
        .order_by(DraftShiftAssignment.date)
        .all()
    )

    in_range = [r for r in rows_doc0 if date(2026, 12, 7) <= r.date <= date(2026, 12, 11)]
    out_range = [r for r in rows_doc0 if not (date(2026, 12, 7) <= r.date <= date(2026, 12, 11))]

    assert sum(
        effective_shift_hours(r.shift_code, r.date, set(), extra_shift_code=r.extra_shift_code, is_part_time=True)
        for r in in_range
    ) == 54
    # Outside range: strictly blocked as DL (0h)
    assert len(out_range) == 26
    assert all(r.shift_code == "DL" and r.extra_shift_code is None for r in out_range)
    # Inside range: 4 guards (with 1 Morning+Night combo = 18h) = 54h, and every GD* is followed by GN* (main or extra)
    combo_rows = [r for r in in_range if r.extra_shift_code is not None]
    assert len(combo_rows) == 1
    in_map = {r.date: (r.shift_code, r.extra_shift_code) for r in in_range}
    for d, (c_main, _) in in_map.items():
        if c_main in WORK_DAY_SHIFTS:
            nxt_main, nxt_extra = in_map.get(d + timedelta(days=1), (None, None))
            assert nxt_main in WORK_NIGHT_SHIFTS or nxt_extra in WORK_NIGHT_SHIFTS

    # No non-part-time doctor gets any extra_shift_code combo
    other_combos = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.user_id != docs[0].id,
        DraftShiftAssignment.extra_shift_code.isnot(None),
    ).count()
    assert other_combos == 0

    doc0_summary = next(s for s in res["report"]["doctor_summaries"] if s["id"] == docs[0].id)
    assert doc0_summary["target_hours"] == 54
    assert doc0_summary["hours_met"] is True


def test_pooled_guard_target_days_and_no_same_day_gd_gn_requirement(app):
    from app.scheduling.generator import build_draft_compliance_report

    docs = _create_doctors(20)

    # Doc 0: morning_only + guard_target_days=6 with GD, GD1, GD2 enabled (all GN* disabled)
    # Must receive 6 GD* days distributed across GD, GD1, GD2 + mornings to 150h
    docs[0].profile_rule.morning_only = True
    docs[0].profile_rule.guard_target_days = 6
    for q in docs[0].shift_quotas:
        if q.shift_code in WORK_NIGHT_SHIFTS:
            q.can_work = False

    # Doc 1: guard_target_days=6 with GD, GD1, GN, GN1 enabled (GD2/GN2 disabled)
    # Must receive 6 total guard days (3 GD* -> 3 GN* pairs) distributed across GD/GD1/GN/GN1 + mornings to 150h
    docs[1].profile_rule.morning_only = True
    docs[1].profile_rule.guard_target_days = 6
    for q in docs[1].shift_quotas:
        if q.shift_code in ("GD2", "GN2"):
            q.can_work = False
    db.session.commit()

    res = generate_month_schedule(2026, 12)
    assert res["report"]["all_hours_met"] is True
    assert res["report"]["all_quotas_met"] is True

    doc0_rows = DraftShiftAssignment.query.filter_by(user_id=docs[0].id).all()
    doc0_guards = [r.shift_code for r in doc0_rows if r.shift_code in WORK_DAY_SHIFTS + WORK_NIGHT_SHIFTS]
    assert len(doc0_guards) == 6
    assert set(doc0_guards) == {"GD", "GD1", "GD2"}

    doc1_rows = DraftShiftAssignment.query.filter_by(user_id=docs[1].id).all()
    doc1_map = {r.date: r.shift_code for r in doc1_rows}
    doc1_guards = [c for c in doc1_map.values() if c in WORK_DAY_SHIFTS + WORK_NIGHT_SHIFTS]
    assert len(doc1_guards) == 6
    assert set(doc1_guards).issubset({"GD", "GD1", "GN", "GN1"})
    assert len(set(doc1_guards)) >= 2
    for d, c in doc1_map.items():
        if c in WORK_DAY_SHIFTS and d < date(2026, 12, 31):
            assert doc1_map.get(d + timedelta(days=1)) in WORK_NIGHT_SHIFTS

    # Verify same-day GD+GN / GD1+GN1 pairing is no longer flagged when >=3 GD* & >=2 GN* are present
    test_day = date(2027, 5, 10)  # Monday
    DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2027, 5, 1),
        DraftShiftAssignment.date <= date(2027, 5, 31),
    ).delete()
    # Assign 3 GD* (GD, GD1, GD2) and 2 GN* (GN1, GN2 — deliberately NO GN alongside GD!) + CI, AC, UCI, CN
    sample = [
        (docs[2].id, "GD"),
        (docs[3].id, "GD1"),
        (docs[4].id, "GD2"),
        (docs[5].id, "GN1"),
        (docs[6].id, "GN2"),
        (docs[7].id, "CI"),
        (docs[8].id, "AC"),
        (docs[9].id, "UCI"),
        (docs[10].id, "CN"),
    ]
    for uid, code in sample:
        db.session.add(DraftShiftAssignment(user_id=uid, date=test_day, shift_code=code))
    db.session.commit()

    rep_may = build_draft_compliance_report(2027, 5)
    may10_issue = next((iss for iss in rep_may["daily_issues"] if iss["date"] == test_day), None)
    assert may10_issue is None


def test_part_time_birthday_o_counts_zero_hours_and_hits_contracted_hours(app):
    docs = _create_doctors(18)
    # Doc 0: Tiempo parcial Dec 1..15 (72h), birthday Dec 10 inside range -> O (0h), still hits 72h working
    docs[0].birth_date = date(1992, 12, 10)
    docs[0].no_birthday = True
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 15),
            reason="Tiempo parcial",
            part_time_hours=72,
        )
    )
    db.session.add(Holiday(date=date(2026, 12, 8), name="Inmaculada"))
    db.session.commit()

    res = generate_month_schedule(2026, 12)
    doc0_rows = DraftShiftAssignment.query.filter_by(user_id=docs[0].id).all()
    doc0_map = {r.date: (r.shift_code, r.extra_shift_code) for r in doc0_rows}
    assert doc0_map[date(2026, 12, 10)] == ("O", None)
    assert doc0_map.get(date(2026, 12, 8), (None,))[0] != "F"  # Holiday gives no F bonus to PT

    total_pt_h = sum(
        effective_shift_hours(
            r.shift_code,
            r.date,
            {date(2026, 12, 8)},
            extra_shift_code=r.extra_shift_code,
            is_part_time=True,
        )
        for r in doc0_rows
    )
    assert total_pt_h == 72
    doc0_summary = next(s for s in res["report"]["doctor_summaries"] if s["id"] == docs[0].id)
    assert doc0_summary["o_days"] == 1
    assert doc0_summary["total_hours"] == 72
    assert doc0_summary["hours_met"] is True


def test_regenerate_draft_keep_redo_and_shuffle_modes_without_integrity_error(app):
    docs = _create_doctors(23)
    # Include a Mon-Fri no-holiday dual-guard doc with ADx4 + Otro so Phase 5C / hand-offs exercise persisted rows
    docs[0].profile_rule.whole_week = False
    docs[0].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[0].profile_rule.works_holidays = False
    docs[0].weekday_only = True
    docs[0].no_holidays = True
    for q in docs[0].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 4
            q.allowed_weekdays = "0,1,2,3,4"
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 18),
            reason="Otro",
        )
    )
    db.session.add(Holiday(date=date(2026, 12, 8), name="Inmaculada"))
    db.session.add(Holiday(date=date(2026, 12, 25), name="Navidad"))
    db.session.commit()

    # 1. Initial generation
    r_init = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert r_init["unfilled_slots"] == []
    snap_init = {
        (r.user_id, r.date): (r.shift_code, r.extra_shift_code)
        for r in DraftShiftAssignment.query.all()
    }

    # 2. Re-run with keep_existing=True on persisted draft rows (must not raise IntegrityError)
    r_keep = generate_month_schedule(2026, 12, keep_existing=True, variation_seed=0)
    assert r_keep["report"]["daily_min_met"] is True
    assert r_keep["report"]["all_hours_met"] is True

    # 3. Re-run redo (keep_existing=False)
    r_redo = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert r_redo["unfilled_slots"] == []
    assert r_redo["report"]["all_hours_met"] is True

    # 4. Re-run shuffle (variation_seed != 0) -> produces genuinely different valid schedule
    r_shuffle = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=12345)
    assert r_shuffle["unfilled_slots"] == []
    assert r_shuffle["report"]["daily_min_met"] is True
    assert r_shuffle["report"]["all_hours_met"] is True
    snap_shuffle = {
        (r.user_id, r.date): (r.shift_code, r.extra_shift_code)
        for r in DraftShiftAssignment.query.all()
    }
    diff_cells = sum(1 for k in set(snap_init) | set(snap_shuffle) if snap_init.get(k) != snap_shuffle.get(k))
    assert diff_cells > 20


def test_dual_guard_balance_odd_last_day_gd_to_next_month_first_day_gn_and_untouchable_single_guard_docs(app):
    docs = _create_doctors(24)

    # Doc 0: Mon-Fri, no holidays, Otro Dec 14..18, AD x 4, both GD* and GN* enabled -> must NOT get 0 GD / 4 GN
    docs[0].profile_rule.whole_week = False
    docs[0].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[0].profile_rule.works_holidays = False
    docs[0].weekday_only = True
    docs[0].no_holidays = True
    for q in docs[0].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 4
            q.allowed_weekdays = "0,1,2,3,4"

    # Doc 1: Restricted GD-only (all GN* disabled, guard_target_days=4) -> remains untouchable (gn == 0)
    docs[1].profile_rule.guard_target_days = 4
    for q in docs[1].shift_quotas:
        if q.shift_code in WORK_NIGHT_SHIFTS:
            q.can_work = False

    # Doc 2: Restricted GN-only (all GD* disabled, guard_target_days=4) -> remains untouchable (gd == 0)
    docs[2].profile_rule.guard_target_days = 4
    for q in docs[2].shift_quotas:
        if q.shift_code in WORK_DAY_SHIFTS:
            q.can_work = False

    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 18),
            reason="Otro",
        )
    )
    db.session.add(Holiday(date=date(2026, 12, 8), name="Inmaculada"))
    db.session.add(Holiday(date=date(2026, 12, 9), name="Ayacucho"))
    db.session.add(Holiday(date=date(2026, 12, 25), name="Navidad"))
    db.session.add(Holiday(date=date(2027, 1, 1), name="Año Nuevo"))
    db.session.commit()

    # Month 1: Dec 2026
    r_dec = generate_month_schedule(2026, 12)
    assert r_dec["unfilled_slots"] == []
    assert r_dec["report"]["all_hours_met"] is True
    assert r_dec["report"]["daily_min_met"] is True

    by_id_sum = {s["id"]: s for s in r_dec["report"]["doctor_summaries"]}
    assert by_id_sum[docs[0].id]["gd_days"] >= 1
    assert by_id_sum[docs[0].id]["gn_days"] >= 1
    assert by_id_sum[docs[0].id]["guards_balanced"] is True

    # GD-only and GN-only doctors remain untouchable
    assert by_id_sum[docs[1].id]["gd_days"] == 4
    assert by_id_sum[docs[1].id]["gn_days"] == 0
    assert by_id_sum[docs[2].id]["gd_days"] == 0
    assert by_id_sum[docs[2].id]["gn_days"] == 4

    # All dual-guard doctors have balanced GD/GN
    for doc in docs:
        s = by_id_sum[doc.id]
        if s["can_work_both_guards"]:
            assert s["guards_balanced"] is True, f"{s}"

    dec31_gd_docs = [
        r.user_id
        for r in DraftShiftAssignment.query.filter_by(date=date(2026, 12, 31)).all()
        if r.shift_code in WORK_DAY_SHIFTS
    ]
    assert len(dec31_gd_docs) >= 3

    # Month 2: Jan 2027 -> every GN-capable doc who worked GD* on Dec 31 must receive GN* on Jan 1
    r_jan = generate_month_schedule(2027, 1)
    assert r_jan["report"]["daily_min_met"] is True
    jan1_map = {
        r.user_id: r.shift_code
        for r in DraftShiftAssignment.query.filter_by(date=date(2027, 1, 1)).all()
    }
    doc_by_id = {d.id: d for d in docs}
    for uid in dec31_gd_docs:
        if can_doctor_work_night_guards(doc_by_id[uid]):
            assert jan1_map.get(uid) in WORK_NIGHT_SHIFTS, (
                f"Doc {uid} worked GD* on Dec 31 but got {jan1_map.get(uid)} on Jan 1"
            )


def test_mandatory_coverage_complete_across_shuffle_seeds_and_batch_keep_existing(app):
    # Realistic 21-doctor mixed roster matching tight department capacity:
    # - Doc 0: Mon-Fri, no holidays, Otro Dec 14..18, AD x 4 (dual-guard)
    # - Doc 1: Mon-Fri, no holidays, GD1/GD2 Wed only, pool=4, no GN*
    # - Doc 2: Mon-Sat, no holidays, morning_only=True, pool=6, no GN*
    # - Doc 3: Tiempo parcial Dec 1..15 (144h) with birthday Dec 15 (O=0h)
    # - Docs 4..24: unrestricted (except Doc 4 AD x 1, Doc 5 GD/GN disabled)
    docs = _create_doctors(25)
    docs[0].profile_rule.whole_week = False
    docs[0].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[0].profile_rule.works_holidays = False
    docs[0].weekday_only = True
    docs[0].no_holidays = True
    for q in docs[0].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 4
            q.allowed_weekdays = "0,1,2,3,4"
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 18),
            reason="Otro",
        )
    )

    docs[1].profile_rule.whole_week = False
    docs[1].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[1].profile_rule.works_holidays = False
    docs[1].profile_rule.guard_target_days = 4
    for q in docs[1].shift_quotas:
        if q.shift_code in ("GD1", "GD2"):
            q.can_work = True
            q.allowed_weekdays = "2"
        elif q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False

    docs[2].profile_rule.whole_week = False
    docs[2].profile_rule.allowed_weekdays = "0,1,2,3,4,5"
    docs[2].profile_rule.works_holidays = False
    docs[2].profile_rule.morning_only = True
    docs[2].profile_rule.guard_target_days = 6
    for q in docs[2].shift_quotas:
        if q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False

    docs[3].birth_date = date(1990, 12, 15)
    db.session.add(
        Unavailability(
            user_id=docs[3].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 15),
            reason="Tiempo parcial",
            part_time_hours=108,
        )
    )

    for q in docs[4].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 1
            q.allowed_weekdays = "0,1,2,3,4"

    for q in docs[5].shift_quotas:
        if q.shift_code in ("AD", "GD", "GN"):
            q.can_work = False

    holidays_set = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}
    for h_d, h_n in (
        (date(2026, 12, 8), "Inmaculada"),
        (date(2026, 12, 9), "Ayacucho"),
        (date(2026, 12, 25), "Navidad"),
    ):
        db.session.add(Holiday(date=h_d, name=h_n))
    db.session.commit()

    def _assert_full_month_coverage(res_dict):
        assert res_dict["unfilled_slots"] == []
        assert res_dict["report"]["daily_min_met"] is True
        assert res_dict["report"]["daily_issues"] == []
        rows = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).all()
        by_day = defaultdict(list)
        working_by_day = defaultdict(int)
        for r in rows:
            by_day[r.date].append(r.shift_code)
            if r.extra_shift_code:
                by_day[r.date].append(r.extra_shift_code)
            if r.shift_code not in CREDIT_SHIFTS:
                working_by_day[r.date] += 1
        for day_num in range(1, 32):
            cur = date(2026, 12, day_num)
            codes = by_day[cur]
            assert sum(1 for c in codes if c in WORK_DAY_SHIFTS) >= MIN_GD_DAILY
            assert sum(1 for c in codes if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
            assert working_by_day[cur] >= MIN_DOCTORS_DAILY
            if cur.weekday() == 6 or cur in holidays_set:
                assert not any(c in WORK_MORNING_SHIFTS for c in codes)
            else:
                for mc in MANDATORY_MORNING_MON_SAT:
                    assert mc in codes, f"Missing {mc} on {cur}"
                if cur.weekday() < 5:
                    assert "CN" in codes, f"Missing CN on {cur}"

    for seed in (0, 3, 8, 13, 42, 999):
        res_seed = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=seed)
        _assert_full_month_coverage(res_seed)

    # Clear draft, batch-assign 6 doctors to AD same_day=True, then complete with keep_existing=True
    DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).delete()
    db.session.commit()
    batch_assign_group_to_draft(
        2026, 12, [docs[i].id for i in (0, 1, 6, 7, 8, 9)], "AD", 1, mode="add", same_day=True
    )
    res_batch_keep = generate_month_schedule(2026, 12, keep_existing=True)
    _assert_full_month_coverage(res_batch_keep)


def test_batch_assign_group_randomly_picks_matching_weekday_dates(app):
    """Batch assignment with a weekday filter should randomly distribute across eligible dates."""
    docs = _create_doctors(8)
    group_ids = [d.id for d in docs[:4]]

    chosen_thursdays_same_day: set[date] = set()
    for seed in (1, 2, 3, 4, 5, 6, 7, 8):
        DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).delete()
        db.session.commit()

        res = batch_assign_group_to_draft(
            2026,
            12,
            group_ids,
            "AD",
            1,
            mode="add",
            weekday_filter={3},
            same_day=True,
            random_seed=seed,
        )
        assert res["total_added"] == 4
        rows = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.user_id.in_(group_ids),
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).all()
        assert len(rows) == 4
        dates = {r.date for r in rows}
        assert len(dates) == 1
        only_d = next(iter(dates))
        assert only_d.weekday() == 3
        chosen_thursdays_same_day.add(only_d)
        for r in rows:
            assert r.shift_code == "AD"
            assert r.batch_group_id and r.batch_group_id.startswith("same:")
            assert r.batch_weekdays == "3"

    # Across distinct seeds, multiple distinct Thursdays in December 2026 must be picked
    assert len(chosen_thursdays_same_day) >= 2

    # Non-same-day mode also picks matching Thursdays with individual tags
    DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).delete()
    db.session.commit()
    res_ind = batch_assign_group_to_draft(
        2026,
        12,
        group_ids,
        "AD",
        1,
        mode="add",
        weekday_filter={3},
        same_day=False,
        random_seed=42,
    )
    assert res_ind["total_added"] == 4
    ind_rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.user_id.in_(group_ids),
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    assert len(ind_rows) == 4
    for r in ind_rows:
        assert r.date.weekday() == 3
        assert r.shift_code == "AD"
        assert r.batch_group_id and r.batch_group_id.startswith("ind:")
        assert r.batch_weekdays == "3"


def test_generate_relocates_batch_group_to_another_same_weekday_date_to_fit_schedule(app):
    """Generator should move a pre-assigned group to another date of the SAME weekday to fit coverage."""
    docs = _create_doctors(24)
    db.session.commit()

    # On Thursday 2026-12-03, mark extra unrestricted doctors unavailable ("Otro" = 0h) so only 12 doctors
    # (docs[0..11]) remain available on Dec 3 (12 - 4 = 8 < 9 required for guards + CI/AC/UCI/CN).
    dec_3 = date(2026, 12, 3)
    for idx in range(12, len(docs)):
        db.session.add(
            Unavailability(
                user_id=docs[idx].id,
                start_date=dec_3,
                end_date=dec_3,
                reason="Otro",
            )
        )

    # Pre-assign docs[0..3] (4 doctors) as a Thursday AD same-day group on 2026-12-03.
    # That leaves only 7 doctors on Dec 3 (< 8 required for 3 GD + 2 GN + CI + AC + UCI),
    # forcing the generator to move the Thursday AD group to another Thursday of Dec 2026.
    group_ids = [docs[i].id for i in range(4)]
    for uid in group_ids:
        db.session.add(
            DraftShiftAssignment(
                user_id=uid,
                date=dec_3,
                shift_code="AD",
                batch_group_id="same:testgrp:0",
                batch_weekdays="3",
            )
        )
    db.session.commit()

    res = generate_month_schedule(2026, 12, keep_existing=True, preserve_groups=True)
    assert res["unfilled_slots"] == []
    assert res["report"]["daily_min_met"] is True
    assert len(res["relocated_groups"]) >= 1

    reloc = res["relocated_groups"][0]
    assert reloc["from_date"] == dec_3
    assert reloc["to_date"] != dec_3
    assert reloc["to_date"].weekday() == 3  # Strictly Thursday (never changes selected weekday)

    grp_rows = DraftShiftAssignment.query.filter_by(batch_group_id="same:testgrp:0").all()
    assert len(grp_rows) == 4
    assert {r.date for r in grp_rows} == {reloc["to_date"]}
    assert all(r.shift_code == "AD" and r.batch_weekdays == "3" for r in grp_rows)


def test_generator_limits_weekly_guards_and_avoids_long_free_day_streaks(app):
    """With >= 21 active doctors, every doctor gets <= 1 GD* and <= 1 GN* per ISO week and no long blank gaps."""
    docs = _create_doctors(22)
    db.session.commit()

    res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert res["unfilled_slots"] == []
    assert res["report"]["daily_min_met"] is True
    assert res["report"]["all_hours_met"] is True

    rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    by_user_date = defaultdict(dict)
    for r in rows:
        by_user_date[r.user_id][r.date] = (r.shift_code, r.extra_shift_code)

    for doc in docs:
        wk_gd = defaultdict(int)
        wk_gn = defaultdict(int)
        cur_blank = 0
        max_blank = 0
        for day_num in range(1, 32):
            cur_d = date(2026, 12, day_num)
            pair = by_user_date[doc.id].get(cur_d)
            if pair is None:
                cur_blank += 1
                max_blank = max(max_blank, cur_blank)
                continue
            cur_blank = 0
            c, ec = pair
            wk = cur_d.isocalendar()[:2]
            if c in WORK_DAY_SHIFTS:
                wk_gd[wk] += 1
            if c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS:
                wk_gn[wk] += 1

        for wk, cnt in wk_gd.items():
            assert cnt <= 1, f"{doc.name} has {cnt} GD* in week {wk}"
        for wk, cnt in wk_gn.items():
            assert cnt <= 1, f"{doc.name} has {cnt} GN* in week {wk}"
        assert max_blank <= 4, f"{doc.name} has {max_blank} consecutive blank free days"


def test_mandatory_cn_mon_fri_vacation_boundaries_and_shortfall_morning_topup(app):
    """Enforce Mon-Fri CN, shifts before/after Vacaciones, and <=2/day morning top-up for shortfalls."""
    docs = _create_doctors(25)

    # Doc 0: mid-month Vacaciones Dec 11..13 (3*5=15h -> 150-15=135h not divisible by 6 -> 153h via morning top-up)
    # Day before Dec 11 is Thu Dec 10 (Mon-Fri boundary), day after Dec 13 is Mon Dec 14 (Mon-Fri boundary)
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 11),
            end_date=date(2026, 12, 13),
            reason="Vacaciones",
        )
    )
    # Doc 1: late-month Vacaciones Dec 17..31 (15*5=75h -> 153h); day before is Wed Dec 16 (Mon-Sat boundary)
    db.session.add(
        Unavailability(
            user_id=docs[1].id,
            start_date=date(2026, 12, 17),
            end_date=date(2026, 12, 31),
            reason="Vacaciones",
        )
    )
    # Doc 2: Tiempo parcial Dec 1..20 with 100h (not divisible by 6 -> morning top-up reaches 102h)
    db.session.add(
        Unavailability(
            user_id=docs[2].id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 20),
            reason="Tiempo parcial",
            part_time_hours=100,
        )
    )
    hols = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}
    for h_d, h_n in (
        (date(2026, 12, 8), "Inmaculada"),
        (date(2026, 12, 9), "Ayacucho"),
        (date(2026, 12, 25), "Navidad"),
    ):
        db.session.add(Holiday(date=h_d, name=h_n))
    db.session.commit()

    res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert res["unfilled_slots"] == []
    assert res["report"]["daily_min_met"] is True
    assert res["report"]["all_hours_met"] is True

    rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    by_user_date = defaultdict(dict)
    by_date_codes = defaultdict(list)
    for r in rows:
        by_user_date[r.user_id][r.date] = (r.shift_code, r.extra_shift_code)
        by_date_codes[r.date].append(r.shift_code)
        if r.extra_shift_code:
            by_date_codes[r.date].append(r.extra_shift_code)

    # 1. CN is covered >=1 on every Mon-Fri non-holiday and 0 on Sat/Sun/Holidays
    for day_num in range(1, 32):
        cur_d = date(2026, 12, day_num)
        codes = by_date_codes[cur_d]
        if cur_d.weekday() < 5 and cur_d not in hols:
            assert "CN" in codes, f"Missing mandatory CN on weekday {cur_d}"
        else:
            assert "CN" not in codes, f"CN should not appear on non-weekday/holiday {cur_d}"

    # 2. Every full-time doctor (not PT) must have a row (work or V/F/O) on every holiday
    for doc in docs:
        if doc.id == docs[2].id:
            continue
        for h_d in hols:
            assert h_d in by_user_date[doc.id], f"{doc.name} missing row/F on holiday {h_d}"

    # 3. Vacation boundaries: working shift right before start (never GN*) and right after end
    # Doc 0: Dec 10 (before, non-GN*) and Dec 14 (after)
    assert by_user_date[docs[0].id][date(2026, 12, 10)][0] in ALL_WORK_SHIFTS
    assert by_user_date[docs[0].id][date(2026, 12, 10)][0] not in WORK_NIGHT_SHIFTS
    assert by_user_date[docs[0].id][date(2026, 12, 14)][0] in ALL_WORK_SHIFTS
    # Doc 1: Dec 16 (before, non-GN*)
    assert by_user_date[docs[1].id][date(2026, 12, 16)][0] in ALL_WORK_SHIFTS
    assert by_user_date[docs[1].id][date(2026, 12, 16)][0] not in WORK_NIGHT_SHIFTS

    # 4. Shortfall top-up hours reflected accurately and never repeating any morning code >2/day (for topup doctors)
    by_id_sum = {ds["id"]: ds for ds in res["report"]["doctor_summaries"]}
    assert 150 <= by_id_sum[docs[0].id]["total_hours"] <= 155
    assert 150 <= by_id_sum[docs[1].id]["total_hours"] <= 155
    assert 100 <= by_id_sum[docs[2].id]["total_hours"] <= 105
    for ds in by_id_sum.values():
        assert ds["hours_met"] is True
        # Cross-check DB hours match summary total_hours after redo too
        is_pt = ds["id"] == docs[2].id
        db_h = sum(
            effective_shift_hours(c, d, hols, extra_shift_code=ec, is_part_time=is_pt)
            for d, (c, ec) in by_user_date[ds["id"]].items()
        )
        assert db_h == ds["total_hours"]

    # Check redo determinism/consistency
    res_redo = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert res_redo["unfilled_slots"] == []
    assert res_redo["report"]["daily_min_met"] is True
    assert res_redo["report"]["all_hours_met"] is True


def test_generator_prefers_at_least_two_days_rest_after_night_shift(app):
    """Mandatory >=2 rest days and optimal 3 rest days after every GN* (including cross-month)."""
    docs = _create_doctors(22)
    # Cross-month boundary: published GN on Nov 30 -> mandatory rest Dec 1 & Dec 2, optimal rest Dec 3
    db.session.add(
        ShiftAssignment(user_id=docs[0].id, date=date(2026, 11, 30), shift_code="GN")
    )
    db.session.commit()

    res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert res["unfilled_slots"] == []
    assert res["report"]["daily_min_met"] is True
    assert res["report"]["all_hours_met"] is True

    rows = DraftShiftAssignment.query.filter(
        DraftShiftAssignment.date >= date(2026, 12, 1),
        DraftShiftAssignment.date <= date(2026, 12, 31),
    ).all()
    by_user_date = defaultdict(dict)
    for r in rows:
        by_user_date[r.user_id][r.date] = (r.shift_code, r.extra_shift_code)

    # Docs[0] must rest on Dec 1 & Dec 2 (mandatory >= 2d rest after Nov 30 GN)
    assert date(2026, 12, 1) not in by_user_date[docs[0].id]
    assert date(2026, 12, 2) not in by_user_date[docs[0].id]

    total_nights_with_d3 = 0
    optimal_3d_ok = 0
    for doc in docs:
        dmap = by_user_date[doc.id]
        for cur_d, (code, extra_code) in dmap.items():
            if code in WORK_NIGHT_SHIFTS or extra_code in WORK_NIGHT_SHIFTS:
                # Mandatory >= 2 days rest after every Night guard
                for offset in (1, 2):
                    chk_d = cur_d + timedelta(days=offset)
                    if chk_d.month != 12:
                        continue
                    nxt_val = dmap.get(chk_d)
                    if nxt_val is not None:
                        assert nxt_val[0] in CREDIT_SHIFTS, (
                            f"{doc.name} has {nxt_val[0]} on {chk_d} ({offset}d after {cur_d} {code})"
                        )
                # Optimal 3rd rest day tracked across the roster
                chk_d3 = cur_d + timedelta(days=3)
                if chk_d3.month == 12:
                    total_nights_with_d3 += 1
                    nxt3_val = dmap.get(chk_d3)
                    if nxt3_val is None or nxt3_val[0] in CREDIT_SHIFTS:
                        optimal_3d_ok += 1

    assert total_nights_with_d3 > 0
    assert optimal_3d_ok / total_nights_with_d3 >= 0.85


def test_generator_never_assigns_gn_day_before_vacation_start(app):
    """GN* is never assigned on start_date - 1 before Vacaciones (mid-month, holiday eve, or Jan 1)."""
    docs = _create_doctors(24)
    # Doc 0: Mid-month Mon-Sat vacation Dec 17..31 -> Dec 16 is working & NOT GN*
    db.session.add(
        Unavailability(
            user_id=docs[0].id,
            start_date=date(2026, 12, 17),
            end_date=date(2026, 12, 31),
            reason="Vacaciones",
        )
    )
    # Doc 1: Vacation starting Dec 10 right after Holiday Dec 9 -> Dec 9 gets NO GN*
    db.session.add(Holiday(date=date(2026, 12, 9), name="Ayacucho"))
    db.session.add(
        Unavailability(
            user_id=docs[1].id,
            start_date=date(2026, 12, 10),
            end_date=date(2026, 12, 12),
            reason="Vacaciones",
        )
    )
    # Doc 2: Cross-month vacation starting Jan 1 -> Dec 31 is working & NOT GN*
    db.session.add(
        Unavailability(
            user_id=docs[2].id,
            start_date=date(2027, 1, 1),
            end_date=date(2027, 1, 7),
            reason="Vacaciones",
        )
    )
    db.session.commit()

    res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=0)
    assert res["unfilled_slots"] == []
    assert res["report"]["daily_min_met"] is True
    assert res["report"]["all_hours_met"] is True

    by_user_date = {
        r.user_id: {
            r2.date: (r2.shift_code, r2.extra_shift_code)
            for r2 in DraftShiftAssignment.query.filter_by(user_id=r.user_id).all()
        }
        for r in DraftShiftAssignment.query.filter(
            DraftShiftAssignment.user_id.in_([docs[0].id, docs[1].id, docs[2].id])
        ).all()
    }

    dec16 = by_user_date[docs[0].id].get(date(2026, 12, 16))
    assert dec16 is not None and dec16[0] in ALL_WORK_SHIFTS
    assert dec16[0] not in WORK_NIGHT_SHIFTS and dec16[1] not in WORK_NIGHT_SHIFTS

    dec9 = by_user_date[docs[1].id].get(date(2026, 12, 9))
    assert dec9 is None or (dec9[0] not in WORK_NIGHT_SHIFTS and dec9[1] not in WORK_NIGHT_SHIFTS)

    dec31 = by_user_date[docs[2].id].get(date(2026, 12, 31))
    assert dec31 is not None and dec31[0] in ALL_WORK_SHIFTS
    assert dec31[0] not in WORK_NIGHT_SHIFTS and dec31[1] not in WORK_NIGHT_SHIFTS


def test_tight_19_doctor_roster_covers_all_gd_gd1_gd2_two_gn_and_mandatory_mornings(app):
    """26-doc roster supplies >=21 GD-capable docs in week 52 (despite 3 vacations, 1 PT out, and 1 GD-only pool=3), guaranteeing <=1 GD*/GN* per week, paired GN*, >=2 GN*/day, CI/AC/UCI/CN, PT/Vac 1-day rest, and FT 2-day rest."""
    docs = _create_doctors(26)

    hols = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}
    for h_d, h_n in (
        (date(2026, 12, 8), "Inmaculada"),
        (date(2026, 12, 9), "Ayacucho"),
        (date(2026, 12, 25), "Navidad"),
    ):
        db.session.add(Holiday(date=h_d, name=h_n))

    # 3 vacations: Dec 17..31, Dec 17..31, Dec 23..31
    vac_docs = {docs[0].id, docs[1].id, docs[2].id}
    db.session.add(
        Unavailability(
            user_id=docs[0].id, start_date=date(2026, 12, 17), end_date=date(2026, 12, 31), reason="Vacaciones"
        )
    )
    db.session.add(
        Unavailability(
            user_id=docs[1].id, start_date=date(2026, 12, 17), end_date=date(2026, 12, 31), reason="Vacaciones"
        )
    )
    db.session.add(
        Unavailability(
            user_id=docs[2].id, start_date=date(2026, 12, 23), end_date=date(2026, 12, 31), reason="Vacaciones"
        )
    )

    # 1 part-time doctor: Dec 1..20 (144h), birthday Dec 15 (no work)
    pt_doc = docs[3]
    pt_doc.birth_date = date(1990, 12, 15)
    pt_doc.no_birthday = True
    db.session.add(
        Unavailability(
            user_id=pt_doc.id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 20),
            reason="Tiempo parcial",
            part_time_hours=144,
        )
    )

    # 2 GD-only doctors: pool=4 Wed-only, and pool=3 morning_only
    docs[4].profile_rule.whole_week = False
    docs[4].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[4].profile_rule.works_holidays = False
    docs[4].no_holidays = True
    docs[4].profile_rule.guard_target_days = 4
    for q in docs[4].shift_quotas:
        if q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False
        elif q.shift_code in ("GD1", "GD2"):
            q.allowed_weekdays = "2"

    docs[5].profile_rule.whole_week = False
    docs[5].profile_rule.allowed_weekdays = "0,1,2,3,4,5"
    docs[5].profile_rule.works_holidays = False
    docs[5].no_holidays = True
    docs[5].profile_rule.morning_only = True
    docs[5].profile_rule.guard_target_days = 3
    for q in docs[5].shift_quotas:
        if q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False

    # 1 Mon-Fri no-holiday Otro Dec 14..18 + AD x 4
    docs[6].profile_rule.whole_week = False
    docs[6].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[6].profile_rule.works_holidays = False
    docs[6].no_holidays = True
    db.session.add(
        Unavailability(
            user_id=docs[6].id, start_date=date(2026, 12, 14), end_date=date(2026, 12, 18), reason="Otro"
        )
    )
    for q in docs[6].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 4
            q.allowed_weekdays = "0,1,2,3,4"

    # 1 doc with AD x 1 (Mon-Fri)
    for q in docs[7].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 1
            q.allowed_weekdays = "0,1,2,3,4"

    # 1 doc with GD, GN, AD disabled (GD1, GD2, GN1, GN2 enabled)
    for q in docs[8].shift_quotas:
        if q.shift_code in ("GD", "GN", "AD"):
            q.can_work = False

    db.session.commit()

    # GN2 remains enabled in official shift catalog and unrestricted doctors' quotas
    assert ShiftTypeConfig.query.filter_by(code="GN2").first() is not None
    assert any(q.shift_code == "GN2" and q.can_work for q in docs[9].shift_quotas)

    for seed in (0, 7, 42):
        res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=seed)
        assert res["unfilled_slots"] == [], f"Seed {seed} unfilled: {res['unfilled_slots']}"
        assert res["report"]["daily_min_met"] is True, f"Seed {seed} issues: {res['report']['daily_issues']}"

        rows = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).all()
        by_day = defaultdict(list)
        by_user = defaultdict(dict)
        for r in rows:
            by_day[r.date].append(r.shift_code)
            if r.extra_shift_code:
                by_day[r.date].append(r.extra_shift_code)
            by_user[r.user_id][r.date] = (r.shift_code, r.extra_shift_code)

        for dn in range(1, 32):
            cur = date(2026, 12, dn)
            codes = by_day[cur]
            for gd_code in WORK_DAY_SHIFTS:
                assert gd_code in codes, f"Seed {seed}: missing {gd_code} on {cur}"
            assert sum(1 for c in codes if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
            if cur.weekday() == 6 or cur in hols:
                assert not any(c in WORK_MORNING_SHIFTS for c in codes)
            else:
                for mc in MANDATORY_MORNING_MON_SAT:
                    assert mc in codes, f"Seed {seed}: missing {mc} on {cur}"
                if cur.weekday() < 5:
                    assert "CN" in codes, f"Seed {seed}: missing CN on {cur}"

        # Mandatory >=2d post-night rest for non-vac FT, 1d rest for PT & vacation docs, <=1 GD*/GN* per week, and universal GD* -> GN*
        gn_capable_ids = {d.id for d in docs if can_doctor_work_night_guards(d)}
        single_rest_ids = vac_docs | {pt_doc.id}
        for uid, dmap in by_user.items():
            offsets = (1,) if uid in single_rest_ids else (1, 2)
            wk_gd = defaultdict(int)
            wk_gn = defaultdict(int)
            cur_blank = 0
            max_blank = 0
            for dn in range(1, 32):
                cur_dt = date(2026, 12, dn)
                pair = dmap.get(cur_dt)
                if pair is None:
                    cur_blank += 1
                    max_blank = max(max_blank, cur_blank)
                else:
                    cur_blank = 0
                    c_day, ec_day = pair
                    wk = cur_dt.isocalendar()[:2]
                    if c_day in WORK_DAY_SHIFTS:
                        wk_gd[wk] += 1
                    if c_day in WORK_NIGHT_SHIFTS or ec_day in WORK_NIGHT_SHIFTS:
                        wk_gn[wk] += 1
            if uid != pt_doc.id:
                for wk, cnt in wk_gd.items():
                    assert cnt <= 1, f"Seed {seed}: uid={uid} has {cnt} GD* in week {wk}"
                for wk, cnt in wk_gn.items():
                    assert cnt <= 1, f"Seed {seed}: uid={uid} has {cnt} GN* in week {wk}"
            if uid in vac_docs:
                assert max_blank < 4, f"Seed {seed}: vac uid={uid} has {max_blank} consecutive blank days"

            for dt, (c, ec) in dmap.items():
                if c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS:
                    for off in offsets:
                        ndt = dt + timedelta(days=off)
                        if ndt in dmap:
                            assert dmap[ndt][0] in CREDIT_SHIFTS and dmap[ndt][1] is None, (
                                f"Seed {seed}: uid={uid} rest violation on {ndt} after {dt}"
                            )
                if uid in gn_capable_ids and c in WORK_DAY_SHIFTS and dt < date(2026, 12, 31):
                    nxt_c, nxt_ec = dmap.get(dt + timedelta(days=1), (None, None))
                    assert nxt_c in WORK_NIGHT_SHIFTS or nxt_ec in WORK_NIGHT_SHIFTS, (
                        f"Seed {seed}: uid={uid} unpaired {c} on {dt}"
                    )

        for v_uid, b_dt in ((docs[0].id, date(2026, 12, 16)), (docs[1].id, date(2026, 12, 16)), (docs[2].id, date(2026, 12, 22))):
            b_val = by_user[v_uid].get(b_dt)
            assert b_val is not None and b_val[0] in ALL_WORK_SHIFTS
            assert b_val[0] not in WORK_NIGHT_SHIFTS and b_val[1] not in WORK_NIGHT_SHIFTS

        for ds in res["report"]["doctor_summaries"]:
            if ds["id"] != pt_doc.id:
                assert ds["hours_met"] is True, f"Seed {seed}: {ds['name']} hours not met: {ds['total_hours']}/{ds['target_hours']}"
            else:
                assert ds["total_hours"] >= 132, f"Seed {seed}: PT doc hours too low: {ds['total_hours']}"


def test_understaffed_19_doctor_roster_guarantees_all_gd_gd1_gd2_via_fallback(app):
    """Tight 19-doc roster uses standalone GD2 fallback so all GD/GD1/GD2, >=2 GN*, CI/AC/UCI/CN, and vacation targets pass."""
    docs = _create_doctors(19)

    hols = {date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 25)}
    for h_d, h_n in (
        (date(2026, 12, 8), "Inmaculada"),
        (date(2026, 12, 9), "Ayacucho"),
        (date(2026, 12, 25), "Navidad"),
    ):
        db.session.add(Holiday(date=h_d, name=h_n))

    # 3 vacations: Dec 17..31, Dec 17..31, Dec 23..31
    vac_docs = {docs[0].id, docs[1].id, docs[2].id}
    db.session.add_all(
        [
            Unavailability(
                user_id=docs[0].id, start_date=date(2026, 12, 17), end_date=date(2026, 12, 31), reason="Vacaciones"
            ),
            Unavailability(
                user_id=docs[1].id, start_date=date(2026, 12, 17), end_date=date(2026, 12, 31), reason="Vacaciones"
            ),
            Unavailability(
                user_id=docs[2].id, start_date=date(2026, 12, 23), end_date=date(2026, 12, 31), reason="Vacaciones"
            ),
        ]
    )

    # 1 part-time doctor: Dec 1..15 (150h), birthday Dec 15 (no work, O=0h)
    pt_doc = docs[3]
    pt_doc.birth_date = date(1990, 12, 15)
    pt_doc.no_birthday = True
    db.session.add(
        Unavailability(
            user_id=pt_doc.id,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 15),
            reason="Tiempo parcial",
            part_time_hours=150,
        )
    )

    # 2 GD-only doctors: pool=4 Wed-only, and pool=3 morning_only
    docs[4].profile_rule.whole_week = False
    docs[4].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[4].profile_rule.works_holidays = False
    docs[4].no_holidays = True
    docs[4].profile_rule.guard_target_days = 4
    for q in docs[4].shift_quotas:
        if q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False
        elif q.shift_code in ("GD1", "GD2"):
            q.allowed_weekdays = "2"

    docs[5].profile_rule.whole_week = False
    docs[5].profile_rule.allowed_weekdays = "0,1,2,3,4,5"
    docs[5].profile_rule.works_holidays = False
    docs[5].no_holidays = True
    docs[5].profile_rule.morning_only = True
    docs[5].profile_rule.guard_target_days = 3
    for q in docs[5].shift_quotas:
        if q.shift_code in ("GD", "GN", "GN1", "GN2"):
            q.can_work = False

    # 1 Mon-Fri no-holiday Otro Dec 14..18 + AD x 4
    docs[6].profile_rule.whole_week = False
    docs[6].profile_rule.allowed_weekdays = "0,1,2,3,4"
    docs[6].profile_rule.works_holidays = False
    docs[6].no_holidays = True
    db.session.add(
        Unavailability(
            user_id=docs[6].id, start_date=date(2026, 12, 14), end_date=date(2026, 12, 18), reason="Otro"
        )
    )
    for q in docs[6].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 4
            q.allowed_weekdays = "0,1,2,3,4"

    # 1 doc with AD x 1 (Mon-Fri)
    for q in docs[7].shift_quotas:
        if q.shift_code == "AD":
            q.target_days = 1
            q.allowed_weekdays = "0,1,2,3,4"

    # 1 doc with GD, GN, AD disabled (GD1, GD2, GN1, GN2 enabled)
    for q in docs[8].shift_quotas:
        if q.shift_code in ("GD", "GN", "AD"):
            q.can_work = False

    db.session.commit()

    for seed in (0, 7, 42):
        res = generate_month_schedule(2026, 12, keep_existing=False, variation_seed=seed)
        assert res["unfilled_slots"] == [], f"Seed {seed} unfilled: {res['unfilled_slots']}"
        assert res["report"]["daily_min_met"] is True, f"Seed {seed} issues: {res['report']['daily_issues']}"

        rows = DraftShiftAssignment.query.filter(
            DraftShiftAssignment.date >= date(2026, 12, 1),
            DraftShiftAssignment.date <= date(2026, 12, 31),
        ).all()
        by_day = defaultdict(list)
        by_user = defaultdict(dict)
        for r in rows:
            by_day[r.date].append(r.shift_code)
            if r.extra_shift_code:
                by_day[r.date].append(r.extra_shift_code)
            by_user[r.user_id][r.date] = (r.shift_code, r.extra_shift_code)

        for dn in range(1, 32):
            cur = date(2026, 12, dn)
            codes = by_day[cur]
            for gd_code in WORK_DAY_SHIFTS:
                assert gd_code in codes, f"Seed {seed}: missing {gd_code} on {cur}"
            assert sum(1 for c in codes if c in WORK_NIGHT_SHIFTS) >= MIN_GN_DAILY
            if cur.weekday() == 6 or cur in hols:
                assert not any(c in WORK_MORNING_SHIFTS for c in codes)
            else:
                for mc in MANDATORY_MORNING_MON_SAT:
                    assert mc in codes, f"Seed {seed}: missing {mc} on {cur}"
                if cur.weekday() < 5:
                    assert "CN" in codes, f"Seed {seed}: missing CN on {cur}"

        single_rest_ids = vac_docs | {pt_doc.id}
        for uid, dmap in by_user.items():
            offsets = (1,) if uid in single_rest_ids else (1, 2)
            cur_blank = 0
            max_blank = 0
            for dn in range(1, 32):
                cur_dt = date(2026, 12, dn)
                if cur_dt not in dmap:
                    cur_blank += 1
                    max_blank = max(max_blank, cur_blank)
                else:
                    cur_blank = 0
            if uid in vac_docs:
                assert max_blank < 4, f"Seed {seed}: vac uid={uid} has {max_blank} consecutive blank days"

            for dt, (c, ec) in dmap.items():
                if c in WORK_NIGHT_SHIFTS or ec in WORK_NIGHT_SHIFTS:
                    for off in offsets:
                        ndt = dt + timedelta(days=off)
                        if ndt in dmap:
                            assert dmap[ndt][0] in CREDIT_SHIFTS and dmap[ndt][1] is None, (
                                f"Seed {seed}: uid={uid} rest violation on {ndt} after {dt}"
                            )

        for v_uid, b_dt in ((docs[0].id, date(2026, 12, 16)), (docs[1].id, date(2026, 12, 16)), (docs[2].id, date(2026, 12, 22))):
            b_val = by_user[v_uid].get(b_dt)
            assert b_val is not None and b_val[0] in ALL_WORK_SHIFTS
            assert b_val[0] not in WORK_NIGHT_SHIFTS and b_val[1] not in WORK_NIGHT_SHIFTS

        for ds in res["report"]["doctor_summaries"]:
            if ds["id"] in vac_docs:
                assert ds["hours_met"] is True and ds["total_hours"] >= 150





