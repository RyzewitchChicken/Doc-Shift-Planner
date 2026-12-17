# Planificador de Turnos Médicos — Agent & Developer Context

> Comprehensive reference for AI agents and developers working in `h:\Doc Sche`.

---

## 1. Project Overview & Language Conventions

- **Purpose**: Web application for planning monthly medical department shifts, managing doctor constraints, vacations/part-time ranges, draft-to-publish workflows, urgent post-publish edits, and two-step shift swaps.
- **Stack**: Python 3.13, Flask 3+, Flask-SQLAlchemy, Flask-Login, SQLite, Bootstrap 5.3.3, Bootstrap Icons 1.11.3, HTMX 1.9.12, `holidays` library, `pytest`.
- **Language rules**:
  - **100% Spanish** in all web app UI strings, labels, flash messages, buttons, modal text, and validation errors.
  - **English** for conversation with the user and developer/agent documentation (like this file).
- **GitHub remote**: `https://github.com/RyzewitchChicken/Doc-Shift-Planner.git` (`main` branch).

---

## 2. Environment & Commands (Windows)

- **Virtual environment**: `h:\Doc Sche\.venv` (never rely on bare global `python` / `pytest`).
- **Run full test suite**:
  ```powershell
  .\.venv\Scripts\pytest.exe -v
  ```
- **Run development server locally**:
  ```powershell
  .\.venv\Scripts\python.exe app.py
  ```
- **PowerShell quoting note**: When running inline Python checks via `.\.venv\Scripts\python.exe -c '...'`, avoid `\"` inside double-quoted strings.
- **Initial admin account**: Created automatically on an empty DB by `seed_defaults()` in `app/__init__.py` (`role="admin"`, `is_active_doctor=False`, display name `"Coordinador"`). Do not hardcode or document real credentials in repository files.

---

## 3. Repository Structure & Key Files

```text
h:\Doc Sche\
├── app.py                        # Entry point (app = create_app())
├── pytest.ini                    # Pytest configuration
├── requirements.txt              # Flask, Flask-SQLAlchemy, Flask-Login, holidays, pytest
├── instance/
│   └── scheduler.db              # LIVE production SQLite DB — NEVER wipe or mutate in tests/scripts
├── app/
│   ├── __init__.py               # create_app(), seed_defaults(), ensure_schema_updates()
│   ├── config.py                 # Config (SQLALCHEMY_DATABASE_URI -> instance/scheduler.db)
│   ├── models.py                 # All 11 SQLAlchemy models + ensure_doctor_restrictions()
│   ├── routes/
│   │   ├── auth.py               # /login, /logout
│   │   ├── dashboard.py          # / (published grid) + /grid/cell/... urgent-edit HTMX routes
│   │   ├── planning.py           # /planeamiento/* draft planner, auto-gen, batch, publish, HTMX cells
│   │   ├── doctors.py            # /medicos/* CRUD + restrictions, /vacaciones, /disponibilidad
│   │   ├── swaps.py              # /intercambios/* two-step peer -> admin swap workflow
│   │   ├── settings.py           # /configuracion/cobertura, /configuracion/festivos
│   │   └── utils.py              # build_month_context(), validate_cell_for_model(), month hour helpers
│   ├── scheduling/
│   │   ├── constants.py          # Shift catalog, targets, part-time & effective_shift_hours() helpers
│   │   ├── rules.py              # is_unrestricted_for_guards(), validate_assignment(), validate_swap*
│   │   └── generator.py          # generate_month_schedule(), batch_assign_group_to_draft(), compliance report
│   ├── static/css/style.css      # Minimalist clinical UI design system + 4-family shift pills
│   └── templates/
│       ├── base.html             # Light minimalist navbar + flash alerts
│       ├── auth/login.html
│       ├── dashboard/
│       │   ├── index.html        # Published monthly schedule + urgent adjustment mode
│       │   ├── _cell_td.html     # Shared schedule cell (read-only / urgent / drag-selectable draft)
│       │   ├── _doc_hours_td.html# Shared doctor hours cell (supports HTMX hx-swap-oob="true")
│       │   ├── _cell_modal.html  # Planeamiento draft cell edit modal (supports M+N extra_shift_code)
│       │   ├── _urgent_cell_modal.html # Main Page urgent edit modal (reason required, no force override)
│       │   └── _cell_validation.html   # Live conflict/warning fragment
│       ├── planning/index.html   # Planeamiento draft grid, modals, and click-drag DL bar
│       ├── doctors/
│       │   ├── list.html         # Doctors table + restriction badges
│       │   ├── form.html         # Combinable rounded buttons, quotas, per-shift weekday mini-pills
│       │   ├── vacations.html    # Vacations, Otro (0h), Leaves, and Tiempo parcial ranges
│       │   └── availability.html # Doctor self-service availability & absences
│       ├── swaps/
│       │   ├── index.html        # Admin approval queue / doctor proposal + incoming/outgoing swaps
│       │   └── _colleague_shifts_options.html # HTMX colleague shift select options
│       └── settings/
│           ├── coverage.html     # Active scheduling rules overview & official shift catalog
│           └── holidays.html     # Manual holidays + country holiday importer
└── tests/
    ├── conftest.py               # Uses isolated in-memory SQLite (:memory:) per test
    ├── test_app.py               # End-to-end Flask route, RBAC, UI & HTMX tests
    ├── test_rules.py             # Constraint validation & swap tests
    └── test_generator.py         # Auto-generator, part-time, AD weekly cap & compliance tests
```

---

## 4. Database Schema & Live Data Safety

> **CRITICAL**: `h:\Doc Sche\instance\scheduler.db` contains live department data. Never delete, overwrite, or run destructive/test scripts against `instance/scheduler.db`. Always use in-memory or temporary SQLite databases (`test_config={"SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:", "TESTING": True}`) for ad-hoc checks.

Schema updates to existing SQLite tables are applied idempotently on startup via `ensure_schema_updates()` in `app/__init__.py` using `PRAGMA table_info(...)` checks before `ALTER TABLE`.

### SQLAlchemy Models (`app/models.py`)

1. **`User`** (`role` = `"admin"` or `"doctor"`):
   - Profile & legacy flags: `name`, `email`, `password_hash`, `is_active_doctor`, `birth_date`, `weekday_only`, `no_holidays`, `no_birthday`.
   - Properties: `is_admin` (`self.role == "admin"`).
2. **`DoctorProfileRule`** (1-to-1 with `User`):
   - `whole_week` (bool), `allowed_weekdays` (comma-separated `"0..6"`, `0`=Monday .. `6`=Sunday), `works_holidays` (bool), `morning_only` (bool), `guard_target_days` (int nullable, pooled monthly days across enabled `GD*`/`GN*` guards), `monthly_target_hours` (int, default `150`), `restrictions_reviewed` (bool).
   - Helpers: `allowed_weekdays_set`, `weekdays_summary_es`.
3. **`DoctorShiftQuota`** (many-to-1 per `User` and `shift_code`, unique `(user_id, shift_code)`):
   - `can_work` (bool), `target_days` (int nullable, optional fixed monthly days), `allowed_weekdays` (nullable `"0..6"` CSV restricting that specific shift to specific weekdays).
   - Helpers: `allowed_weekdays_set` (`None` = any day), `weekdays_short_es`.
4. **`ShiftTypeConfig`**:
   - Master catalog seeded/upserted from `OFFICIAL_SHIFT_DEFS` in `app/scheduling/constants.py`.
5. **`Holiday`**:
   - Unique `date` + `name`.
6. **`Unavailability`**:
   - `user_id`, `start_date`, `end_date`, `reason`, `part_time_hours` (int nullable, used when `reason == "Tiempo parcial"`).
   - Recognized `reason` values:
     - `"Vacaciones"` -> `V` (5 h/day)
     - `"Tiempo parcial"` -> contracted `part_time_hours` within range; days outside range are blocked (`DL`, 0 h)
     - `"Otro"` -> no work desired (`DL`, 0 h)
     - `"Permiso"`, `"Baja médica"`, `"Congreso / Formación"` (and fallback reasons) -> `L` (6 h/day)
7. **`DraftShiftAssignment`** (working draft shown in `/planeamiento`):
   - Unique `(user_id, date)`, `shift_code`, nullable `extra_shift_code` (stores Night guard code when `Tiempo parcial` Morning + Night 18h combo is active).
8. **`ShiftAssignment`** (published schedule shown on `/`):
   - Same columns as `DraftShiftAssignment`, linked by `SwapRequest`.
9. **`MonthPublication`**:
   - Unique `(year, month)` tracking `published_at` and `published_by_id`.
10. **`UrgentChangeLog`**:
    - Audit trail for Main Page `?urgent=1` changes (`user_id`, `changed_by_id`, `date`, `previous_shift`, `new_shift`, `reason`, `created_at`).
11. **`SwapRequest`**:
    - Snapshots `requester_date`, `requester_shift_code`, `target_date` (nullable for direct give-away), `target_shift_code`, `status` (`PENDING_PEER` -> `PENDING_ADMIN` -> `APPROVED` / `REJECTED_PEER` / `REJECTED_ADMIN` / `CANCELLED`), and FKs (`SET NULL`) to `ShiftAssignment`.

---

## 5. Shift Catalog & Monthly Hour Rules (`app/scheduling/constants.py`)

Standard monthly target is **150 hours** (`MONTHLY_TARGET_HOURS = 150`). If a doctor has one or more `"Tiempo parcial"` records overlapping `(year, month)`, `compute_monthly_target_hours()` uses the sum of their positive `part_time_hours`.

| Code | Name | Time | Hours | Category / Valid Days |
| :--- | :--- | :--- | :---: | :--- |
| `GD`, `GD1`, `GD2` | Guardia Día / 1 / 2 | 08:00–20:00 | 12 h | Day guard · Mon–Sun |
| `GN`, `GN1`, `GN2` | Guardia Noche / 1 / 2 | 20:00–08:00 | 12 h | Night guard · Mon–Sun (strict rest next day) |
| `CI` | CI (Mañana) | 08:00–14:00 | 6 h | Morning · Mon–Sat non-holidays (mandatory coverage) |
| `AC` | AC (Mañana) | 08:00–14:00 | 6 h | Morning · Mon–Sat non-holidays (mandatory coverage) |
| `UCI` | UCI (Mañana) | 08:00–14:00 | 6 h | Morning · Mon–Sat non-holidays (mandatory coverage) |
| `AD` | AD (Mañana) | 08:00–14:00 | 6 h | Morning · Mon–Sat non-holidays (max 1/week ISO Mon–Sun, max 6/mo) |
| `CN` | CN (Lunes a Viernes) | 08:00–14:00 | 6 h | Morning · **Mon–Fri non-holidays only** |
| `F` | Feriado (no laborado) | 08:00–14:00 | 6 h | Holiday credit **only for non-working full-time doctors** (**0 h** for `Tiempo parcial`) |
| `O` | Onomástico (Cumpleaños) | 08:00–14:00 | 6 h | Birthday credit (no work when `no_birthday=True`; **0 h** for `Tiempo parcial`) |
| `V` | Vacaciones | 08:00–13:00 | 5 h | Vacation day credit |
| `L` | Licencia / Permiso | 08:00–14:00 | 6 h | Leave credit |
| `DL` | Día Libre | 08:00–20:00 | 0 h | Unpaid free day / `"Otro"` / outside `Tiempo parcial` block |

*(Legacy read-only codes `M` = 6h, `T` = 6h, `D` = 12h, `N` = 12h remain supported in `_BASE_HOURS_MAP` and swap history.)*

---

## 6. Scheduling & Validation Rules (`app/scheduling/rules.py`, `generator.py`)

### Global Department Rules
- **Daily Minimums (`MIN_DOCTORS_DAILY = 5`, Mon–Sun)**:
  - At least **5 working doctors/day**.
  - At least **3 Day Guards** (`GD`, `GD1`, `GD2`, `MIN_GD_DAILY = 3`) every day Mon–Sun.
  - At least **2 Night Guards** (`GN`, `GN1`, `GN2`, `MIN_GN_DAILY = 2`) every day Mon–Sun (no same-day `GD+GN` / `GD1+GN1` code-matching requirement).
- **Morning Coverage & Guard-Only Days (Sundays & Holidays)**:
  - **Mon–Sat (non-holidays)**: Must cover `CI`, `AC`, and `UCI` (`MANDATORY_MORNING_MON_SAT`).
  - **Mon–Fri (non-holidays) only**: `CN` is blocked on Saturday, Sunday, and holidays (`WEEKDAY_ONLY_SHIFTS` + morning holiday rule).
  - **Sundays & Holidays**: Sunday rules apply identically to holidays — **only `GD*` and `GN*` guards** are covered (min 3 `GD*`, min 2 `GN*`, rotating doctors), and **all morning shifts (`CI/AC/UCI/AD/CN`) and Morning+Night combos are blocked**.
- **Universal `GD* -> GN*` Progression (Including `Tiempo parcial` & Group Assignments)**:
  - `can_doctor_work_night_guards(user)` returns `True` whenever the doctor's profile and quotas permit at least one Night guard (`GN`, `GN1`, `GN2`).
  - Every `GD*` (`GD`, `GD1`, `GD2`) assigned to any Night-capable doctor — including `Tiempo parcial` doctors, restricted doctors with `GN*` enabled, and `/planeamiento/asignar-grupo` group assignments — must be followed on Day `d + 1` by a `GN*` (or `Morning + GN*` combo for `Tiempo parcial`). Manual cell validation emits a warning if Day `d + 1` lacks `GN*`. On severely understaffed rosters (`use_standalone_3rd_gd_mode=True`, e.g., `<21` doctors available for `GD, GD1, GD2`), only the 3rd `GD2` / `GD*` deficit falls back to standalone day guard + `> 1 GD*/week` as a last resort to guarantee 100% daily `GD/GD1/GD2` coverage.
- **`AD` Weekly & Monthly Limit**:
  - A doctor may work **at most 1 `AD` shift per ISO calendar week** (Monday–Sunday); checked across the doctor's assignments including boundary weeks.
  - In `Médicos` form (`app/routes/doctors.py`), `shift_days_AD` cannot exceed **6 days/month**.
- **Strict Weekly Guard Limits (`<= 1 GD*`, `<= 1 GN*` / ISO Week)**:
  - For non-`Tiempo parcial` doctors, assigning more than `1 GD*` (`GD`, `GD1`, `GD2`) or more than `1 GN*` (`GN`, `GN1`, `GN2`) in the same ISO week (`Monday–Sunday`) is blocked as a hard error in `validate_assignment()` unless the doctor's explicit configured monthly guard quotas exceed the number of ISO weeks in that month (`Tiempo parcial` doctors remain exempt).
- **Strict Post-Night Rest (Full-Time Non-Vacation: Mandatory 2 Days / Optimal 3 Days; `Tiempo parcial` & `Vacaciones` Month: 1 Day Only; No `GN*` on Vacation Eve)**:
  - For full-time doctors without `"Vacaciones"` in the month, any `GN`, `GN1`, `GN2` (or `N`, whether main `shift_code` or `extra_shift_code`) strictly forbids any work shift on both `target_date + 1 day` and `target_date + 2 days` (and conversely blocks assigning a Night guard if either of the next 2 days already has work).
  - For `Tiempo parcial` doctors or doctors with `"Vacaciones"` in the month, multi-day post-night rest does not apply: only the day immediately following a Night guard (`target_date + 1 day`) is restricted to rest (no work on `d + 1`; `d + 2` and `d + 3` emit zero errors and zero warnings).
  - Assigning any `GN*` (`GN`, `GN1`, `GN2`, `N`) on the day immediately before a `"Vacaciones"` unavailability starts (`target_date + 1 day` inside `"Vacaciones"`) is strictly forbidden as a hard error in `validate_assignment()` and skipped for vacation-eve boundaries in `generator.py`.
  - Additionally, for non-part-time, non-vacation full-time doctors, `validate_assignment()` emits a soft Spanish warning if scheduled on `d + 3` after a Night guard (`validate_cell_for_model` and `_load_boundary_rows` load `±3` boundary days across months), and `generator.py` softly penalizes `d + 3` assignments and runs `Phase 5F` after `Phase 5E` to achieve **3 days optimal rest** whenever possible without violating hard constraints or hour targets.
- **12h vs 6h Exclusivity (Full-time) vs Morning+Night Combo (`Tiempo parcial` ONLY)**:
  - Full-time doctors can work only a single 12h or 6h shift on a day.
  - Same-day **Morning (6h) + Night Guard (12h) = 18h** (`extra_shift_code`) is allowed **exclusively** for doctors with an active `Tiempo parcial` range in that month and **only inside** their `Tiempo parcial` range (to hit exact contracted hours after prioritizing `GD*`/`GN*` 12h guards).
- **Holidays (`F`) & Birthdays (`O`)**:
  - Holidays count `F = 6h` **only for non-working doctors** (`is_part_time=False`). Doctors in `Tiempo parcial` receive **0 h** for `F` and are not assigned `F` credits.
  - Birthdays count `O = 6h` with no work when `user.no_birthday=True` for full-time doctors, and **0 h** for `Tiempo parcial` doctors.

### Dual-Guard Balance & Untouchable Single-Guard Doctors
- `can_doctor_work_both_guards(user)` (`app/scheduling/rules.py`) identifies every doctor whose profile and shift quotas permit at least one Day Guard (`GD*`) **and** at least one Night Guard (`GN*`).
- `is_unrestricted_for_guards(user, is_part_time)` returns `True` only when the doctor is not `Tiempo parcial`, works `whole_week` (all 7 days), `works_holidays=True`, `morning_only=False`, and has all 6 guard quotas (`GD, GD1, GD2, GN, GN1, GN2`) enabled with no per-shift weekday restriction and no fixed `target_days`.
- Dual-guard doctors (`can_doctor_work_both_guards(user) == True`, including restricted dual-capable doctors) avoid one-sided (`GD`-only or `GN`-only) months and target balanced counts: `count(GD*) == count(GN*)`, or odd `±1` splits anchored at month boundaries (`count(GD*) == count(GN*) + 1` with `GD*` on `last_day` -> next month `1st GN*`, or `count(GN*) == count(GD*) + 1` with `GN*` on `first_day`).
- Doctors restricted to ONLY `GD*` or ONLY `GN*` remain untouchable (never forced into the disabled guard family).

### Per-Doctor Combinable Restrictions
- Editable in `/medicos/<id>/editar` and `/medicos/nuevo`:
  - Allowed weekdays (`whole_week` or specific `0..6` pills).
  - Works on holidays (`works_holidays`) vs not (`!works_holidays`).
  - Morning-only / rest-in-mornings toggle (`morning_only`) — can be combined with fixed quotas or `guard_target_days` (e.g. `GD × 6`, `morning_only=True` -> 6 GD shifts + rest in mornings up to 150h).
  - Pooled guard days (`guard_target_days`) — sets total monthly days across whichever `GD/GD1/GD2/GN/GN1/GN2` guards are enabled for that doctor, distributed evenly across all active guard options.
  - Per-shift enable toggle (`can_work`), monthly day quota (`target_days`), and per-shift allowed weekdays (`allowed_weekdays`, e.g. `UCI` on `Mié, Vie` only).
- During `Tiempo parcial`:
  - Days inside `(year, month)` outside the `Tiempo parcial` range(s) are blocked as non-working (`DL`, `0 h`), and adding a `Tiempo parcial` absence in `/vacaciones` blocks existing draft cells outside the range as `DL`.
  - Working shifts inside the range cannot exceed `part_time_hours`, and the generator prioritizes maximizing 12h guards (`GD*`/`GN*`) before filling remaining hours with 6h mornings or (last resort) Morning+Night combos.

### Draft Boundary Validation Rule (`validate_cell_for_model`)
- In `Planeamiento`, draft validation queries `DraftShiftAssignment` for the active month, and **only** falls back to published `ShiftAssignment` rows on `target_date ± 1` **across month boundaries** when the adjacent month has no draft rows. Same-month published rows do **not** bleed into draft validation (fixing the bug where `GN1` on the 1st blocked morning shifts on the 3rd due to a stale published `GN1` on the 2nd).

---

## 7. Generator & Batch Engine (`app/scheduling/generator.py`)

- **`generate_month_schedule(year, month, keep_existing=False, variation_seed=0, preserve_groups=False)`**:
  1. Preserves (or resets when `keep_existing=False`, optionally keeping tagged batch group rows when `preserve_groups=True`) draft rows cleanly via `_run_single_generation_pass()` (flushing deletions in `remove_assignment()` and updating existing `(user_id, date)` rows in place in `record_assignment()` to prevent SQLite `UNIQUE` conflicts on re-generation), clearing `DL`/auto credits cleanly and applying fixed absences (`V`, `L`, `Otro` -> `DL`, `Bloqueado fuera de Tiempo parcial` -> `DL`, Birthday -> `O`, Holiday -> `F` for eligible full-time doctors).
  2. When pre-assigned `batch_group_id` blocks exist (`keep_existing=True` or `preserve_groups=True`), protects group cells during `Phase 5C`/`Phase 5D` and automatically relocates groups strictly within their selected `batch_weekdays` (`relocated_groups` in return payload) if needed to avoid conflicts or achieve full daily coverage / `150 h` / quota balance.
  3. Builds target hour caps (`150h` or `part_time_hours` sum) and tracks `GD*`/`GN*` parity (`dual_guard_ids` balance, `last_day GD*` odd boundary support), `AD` weekly usage, and Sunday/holiday rotation. Supports non-zero `variation_seed` for randomized alternative tie-breaking (`gen_mode="shuffle"`).
  4. Fills `Tiempo parcial` hours (pairing `GD* -> GN*` inside range when `GN*` is enabled, then `GN*`, then non-Sun/non-holiday mornings, then M+N 18h combos only if needed), enforces vacation boundary shifts (working shift on `start_date - 1` and `end_date + 1` via `Phase 1.75` for Sun/Holiday/guard-only and `Phase 2F` for Mon–Sat mornings), fills restricted explicit and pooled `guard_target_days` quotas (pairing `GD* -> GN*`), covers mandatory daily minimums (`3 GD*`, `2 GN*`, `CI/AC/UCI` on non-holiday Mon–Sat, `CN` on non-holiday Mon–Fri, `>=5` total working doctors), runs 1-step guard pair hand-off repair in `Step 2D.2b` (plus `Step 2D.2c` standalone 3rd-`GD*` fallback when `use_standalone_3rd_gd_mode=True`), balances `GD* -> GN*` chains, runs **`Phase 2E`** and **`Phase 2E.2`–`2E.4`** to enforce `<= 1 GD*` and `<= 1 GN*` per ISO week while protecting daily minimums under fallback mode, restores any missing holiday `F` credits before `Phase 5B`, packs vacation doctors more tightly with 6h mornings and 1-day post-night rest, completes remaining full-time hours up to `150h`, finishes with `Phase 5D` (zero-hour-delta mandatory `CI/AC/UCI` & `CN` coverage repair), **`Phase 5D.5`** (shortfall morning top-up for `Vacaciones`/`Tiempo parcial`), **`Phase 5D.6`** (zero-hour surplus-morning -> missing `GD*` recovery prioritizing `<= 1 GD*/week`), **`Phase 5E`** to smooth blank consecutive free-day streaks (`>= 3` days for vacation doctors, `>= 4` otherwise), and **`Phase 5F`** for non-vacation full-time 3-day optimal post-night rest before rebuilding `unfilled_slots`.
- **`batch_assign_group_to_draft(...)`**:
  - Assigns a chosen `shift_code` and `days_per_doctor` (`mode="total"` or `"add"`) across a selected group of doctors, randomly choosing among eligible calendar dates matching `weekday_filter` (`random_seed` optional, `random.SystemRandom()` by default), with `allow_guard_overflow` (auto-falling back `GD -> GD1/GD2`, `GN -> GN1/GN2`) and `same_day=True` (coordinating dates where the entire selected group works the same shift/date together). Tags created `DraftShiftAssignment` rows with `batch_group_id` (`same:`/`ind:` + paired `pair:`/`ipair:`) and `batch_weekdays`. When `shift_code` is `GD*`, automatically assigns a paired `GN*` on `d + 1` for every Night-capable doctor (including `Tiempo parcial`).
- **`build_draft_compliance_report(year, month)`**:
  - Produces the post-generation verification report (`all_hours_met`, `daily_min_met`, `all_quotas_met`, `all_restrictions_reviewed`, `daily_issues`, and per-doctor `doctor_summaries`).

---

## 8. Routes, Workflows & HTMX Patterns

| Blueprint | Key Endpoints | Behavior |
| :--- | :--- | :--- |
| `auth` | `GET/POST /login`, `POST /logout` | Session login/logout via Flask-Login |
| `dashboard` | `GET /`, `GET/POST /grid/cell/<user_id>/<date_str>`, `GET /.../check` | Published schedule view (`urgent=1` enables HTMX modal edit; requires `reason`; **strictly blocks** hard-constraint errors, no `force=1`; logs `UrgentChangeLog`) |
| `planning` | `GET /planeamiento`, `POST /planeamiento/generar`, `/asignar-grupo`, `/celdas-lote`, `/importar-publicado`, `/vaciar`, `/publicar`, `GET/POST /planeamiento/celda/<user_id>/<date_str>`, `/check` | Admin-only draft editor (`verified=1` pops verification modal; `gen_mode` supports `redo`, `shuffle` via `variation_seed`, and `keep`; supports `force=1` override; drag-select batch `DL`/`CLEAR`; `publicar` replaces that month's `ShiftAssignment` and clears draft rows) |
| `doctors` | `GET /medicos`, `GET/POST /medicos/nuevo`, `/medicos/<id>/editar`, `POST /medicos/<id>/eliminar`, `GET/POST /vacaciones`, `POST /vacaciones/<id>/eliminar`, `GET/POST /disponibilidad`, `/medicos/<id>/disponibilidad` | Admin doctor & combinable restriction CRUD, multi-month vacation / `Otro` / `Tiempo parcial` management (including automatic `DL` blocking outside part-time ranges), and doctor self-availability |
| `swaps` | `GET /intercambios`, `/intercambios/colega-turnos`, `/intercambios/validar`, `POST /intercambios/crear`, `/<id>/colega`, `/<id>/cancelar`, `/<id>/admin` | Two-step flow (`PENDING_PEER` -> `PENDING_ADMIN` -> `APPROVED`) with live HTMX validation against both doctors' constraints |
| `settings` | `GET/POST /configuracion/cobertura`, `GET/POST /configuracion/festivos`, `POST .../eliminar` | Global rules & shift catalog overview + manual/country holiday import (`holidays` lib) |

### HTMX Cell Update Pattern
- Editing a cell (`POST /planeamiento/celda/...` or `POST /grid/cell/...`) returns **only** sibling `<td>` fragments: the updated `<td id="cell-<user_id>-<iso>">` **plus** out-of-band `<td id="doc-hours-<user_id>" hx-swap-oob="true">` (`_doc_hours_td.html`) and (on `/planeamiento`) `<td id="daily-count-<iso>" hx-swap-oob="true">` (`_daily_count_td.html`), avoiding HTML5 foster-parenting of non-`<td>` wrappers. Response header `HX-Trigger` dismisses `#cellEditModal` (`closeCellModal`) and on `/planeamiento` fires `refreshAreaTables` so `<div id="planning-area-tables">` fetches `GET /planeamiento/areas` cleanly (`planning/_area_tables.html`: `Alojamiento`: `GD1, GN1, AC, CI`; `Intermedios`: `GD2, GN2, CI`; `UCI`: `GD, GN, UCI`).
- Validation errors re-render the modal body with `HX-Retarget: #cell-modal-content` and `HX-Reswap: innerHTML`.

---

## 9. UI Design System & Minimalist Conventions

- **Design Language** (`app/static/css/style.css` + `app/templates/base.html`):
  - **Canvas & Surfaces**: Off-white canvas (`#f8fafc`), pure white flat cards (`#ffffff`) with `1px solid #e2e8f0` hairline borders (no heavy drop shadows), deep slate primary actions (`#0f172a`), muted slate secondary text (`#64748b`), tabular numerals (`tabular-nums`) for dates, hours, and grid counts.
  - **4-Family Soft Clinical Shift Pills** (styled in CSS via `.shift-pill[data-code="..."]` so live `ShiftTypeConfig.color` rows are not required to change):
    1. Day Guards (`GD`, `GD1`, `GD2`, `D`): soft sage (`#ecfdf5` bg / `#065f46` text / `#a7f3d0` border)
    2. Night Guards (`GN`, `GN1`, `GN2`, `N`): soft slate-indigo (`#eef2ff` bg / `#3730a3` text / `#c7d2fe` border)
    3. Morning Shifts (`CI`, `AC`, `UCI`, `AD`, `CN`, `M`, `T`): neutral slate (`#f1f5f9` bg / `#1e293b` text / `#cbd5e1` border)
    4. Credits / Non-working: `F` soft warm amber (`#fefce8` / `#854d0e`), `V/L/O` muted stone (`#f8fafc` / `#475569`), `DL` dashed muted gray (`#f8fafc` / `#64748b`).
  - **Workflow Layout**: Compact light top navbar (grouping `Cobertura y turnos` and `Días festivos` under `Configuración`), slim single-line legend/status bars, collapsible secondary drawers on `/planeamiento` so the schedule grid sits prominently at the top of the viewport, and sleek dark floating drag-selection bar (`#dragActionBar`).

---

## 10. Testing Suite & Critical Invariants

- **Test Suite** (`.\.venv\Scripts\pytest.exe -v`):
  - `tests/conftest.py`: Isolated in-memory SQLite per test with `seed_defaults()`.
  - `tests/test_app.py`: Admin onboarding, RBAC (`403` for non-admin), combinable doctor restrictions (`GD×6`, `Solo/Resto mañanas`, `UCI (Mié, Vie)`), urgent edit reason/blocking + OOB `doc-hours-{id}`, vacations/`Otro`/`Tiempo parcial` + DL blocking, conditional `#extra_shift_code_select`, `/planeamiento/asignar-grupo` (`same_day`), `/planeamiento/celdas-lote`, draft-to-publish lifecycle, two-step swap approval/rejection, and month-boundary validation.
  - `tests/test_rules.py`: Hard/soft constraint validation unit tests (`GD`/`GD1` pairing, `CN` weekdays, `AD` weekly cap, post-night rest, `Tiempo parcial` rules, `Otro`/`DL` hours).
  - `tests/test_generator.py`: Full 150h month generation, unrestricted `GD* -> GN*` balance, `AD` weekly cap under load, `Tiempo parcial` priority + M+N combo exclusivity + zero `F` holiday bonus.
- **Template Strings / Selectors Tested by `test_app.py` (Do Not Alter)**:
  - `No hay médicos activos registrados`, `Generar turnos automáticamente` must NOT appear on `/`, `hx-get="/grid/cell/"` only when `?urgent=1`.
  - `id="doc-hours-{{ doc_id }}"` and `{{ hours }}/{{ target_hours }}h`.
  - `id="extra_shift_code_select"` present ONLY when `allow_combo or selected_extra`.
  - `Conflictos detectados` in `_cell_validation.html` (and empty HTML when clean).
  - `Vac.`, `Confirmar restricciones antes de generar`, `Asignar turno a grupo`, `Verificación de restricciones y 150 h`, `150 / 150 h` on `/planeamiento`.
  - `GD×6`, `Solo/Resto mañanas`, `UCI (Mié, Vie)` on `/medicos`.
  - `150 horas`, `GD1`, `UCI`, `CN`, `DL` on `/configuracion/cobertura`.
