from datetime import datetime, timezone
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

from app.scheduling.constants import ALL_WORK_SHIFTS, MONTHLY_TARGET_HOURS, WEEKDAY_SHORT_ES

db = SQLAlchemy()


class User(UserMixin, db.Model):
    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="doctor")  # "admin" or "doctor"
    is_active_doctor = db.Column(db.Boolean, nullable=False, default=True)

    # Scheduling constraints
    birth_date = db.Column(db.Date, nullable=True)
    weekday_only = db.Column(db.Boolean, nullable=False, default=False)
    no_holidays = db.Column(db.Boolean, nullable=False, default=False)
    no_birthday = db.Column(db.Boolean, nullable=False, default=True)

    unavailabilities = db.relationship(
        "Unavailability",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="Unavailability.start_date",
    )
    assignments = db.relationship(
        "ShiftAssignment",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    profile_rule = db.relationship(
        "DoctorProfileRule",
        uselist=False,
        back_populates="user",
        cascade="all, delete-orphan",
    )
    shift_quotas = db.relationship(
        "DoctorShiftQuota",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="DoctorShiftQuota.id",
    )

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class ShiftTypeConfig(db.Model):
    __tablename__ = "shift_type_config"

    code = db.Column(db.String(4), primary_key=True)  # M, T, D, N
    name = db.Column(db.String(50), nullable=False)
    start_time = db.Column(db.String(5), nullable=False)
    end_time = db.Column(db.String(5), nullable=False)
    hours = db.Column(db.Integer, nullable=False)
    weekday_required = db.Column(db.Integer, nullable=False, default=1)
    weekend_holiday_required = db.Column(db.Integer, nullable=False, default=1)
    color = db.Column(db.String(20), nullable=False, default="#0d6efd")


class Holiday(db.Model):
    __tablename__ = "holiday"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)


class Unavailability(db.Model):
    __tablename__ = "unavailability"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    reason = db.Column(db.String(120), nullable=False, default="Vacaciones")
    part_time_hours = db.Column(db.Integer, nullable=True, default=None)

    user = db.relationship("User", back_populates="unavailabilities")


class ShiftAssignment(db.Model):
    __tablename__ = "shift_assignment"
    __table_args__ = (
        db.UniqueConstraint("user_id", "date", name="uq_user_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    shift_code = db.Column(db.String(4), db.ForeignKey("shift_type_config.code"), nullable=False)
    extra_shift_code = db.Column(db.String(8), nullable=True, default=None)

    user = db.relationship("User", back_populates="assignments")
    shift_type = db.relationship("ShiftTypeConfig")


class SwapRequest(db.Model):
    __tablename__ = "swap_request"

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    target_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)

    requester_assignment_id = db.Column(
        db.Integer, db.ForeignKey("shift_assignment.id", ondelete="SET NULL"), nullable=True
    )
    target_assignment_id = db.Column(
        db.Integer, db.ForeignKey("shift_assignment.id", ondelete="SET NULL"), nullable=True
    )

    # Snapshots so history stays intact even after swap/edit
    requester_date = db.Column(db.Date, nullable=False)
    requester_shift_code = db.Column(db.String(4), nullable=False)
    target_date = db.Column(db.Date, nullable=True)
    target_shift_code = db.Column(db.String(4), nullable=True)

    status = db.Column(db.String(20), nullable=False, default="PENDING_PEER")
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    requester = db.relationship("User", foreign_keys=[requester_id])
    target = db.relationship("User", foreign_keys=[target_id])
    requester_assignment = db.relationship("ShiftAssignment", foreign_keys=[requester_assignment_id])
    target_assignment = db.relationship("ShiftAssignment", foreign_keys=[target_assignment_id])


class DraftShiftAssignment(db.Model):
    __tablename__ = "draft_shift_assignment"
    __table_args__ = (
        db.UniqueConstraint("user_id", "date", name="uq_draft_user_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    shift_code = db.Column(db.String(4), db.ForeignKey("shift_type_config.code"), nullable=False)
    extra_shift_code = db.Column(db.String(8), nullable=True, default=None)
    batch_group_id = db.Column(db.String(40), nullable=True, default=None)
    batch_weekdays = db.Column(db.String(32), nullable=True, default=None)

    user = db.relationship("User")
    shift_type = db.relationship("ShiftTypeConfig")


class MonthPublication(db.Model):
    __tablename__ = "month_publication"
    __table_args__ = (
        db.UniqueConstraint("year", "month", name="uq_pub_year_month"),
    )

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    published_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    published_by_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)

    published_by = db.relationship("User", foreign_keys=[published_by_id])


class UrgentChangeLog(db.Model):
    __tablename__ = "urgent_change_log"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    changed_by_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    date = db.Column(db.Date, nullable=False, index=True)
    previous_shift = db.Column(db.String(4), nullable=True)
    new_shift = db.Column(db.String(4), nullable=True)
    reason = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    doctor = db.relationship("User", foreign_keys=[user_id])
    changed_by = db.relationship("User", foreign_keys=[changed_by_id])


class DoctorProfileRule(db.Model):
    __tablename__ = "doctor_profile_rule"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    whole_week = db.Column(db.Boolean, nullable=False, default=True)
    allowed_weekdays = db.Column(db.String(32), nullable=False, default="0,1,2,3,4,5,6")
    works_holidays = db.Column(db.Boolean, nullable=False, default=True)
    morning_only = db.Column(db.Boolean, nullable=False, default=False)
    guard_target_days = db.Column(db.Integer, nullable=True, default=None)
    monthly_target_hours = db.Column(db.Integer, nullable=False, default=MONTHLY_TARGET_HOURS)
    restrictions_reviewed = db.Column(db.Boolean, nullable=False, default=False)

    user = db.relationship("User", back_populates="profile_rule")

    @property
    def allowed_weekdays_set(self) -> set[int]:
        if self.whole_week:
            return {0, 1, 2, 3, 4, 5, 6}
        result = set()
        for part in (self.allowed_weekdays or "").split(","):
            part = part.strip()
            if part.isdigit():
                val = int(part)
                if 0 <= val <= 6:
                    result.add(val)
        return result

    @property
    def weekdays_summary_es(self) -> str:
        days = sorted(self.allowed_weekdays_set)
        if self.whole_week or days == [0, 1, 2, 3, 4, 5, 6]:
            return "Toda la semana"
        if not days:
            return "Ningún día"
        return ", ".join(WEEKDAY_SHORT_ES[d] for d in days)


class DoctorShiftQuota(db.Model):
    __tablename__ = "doctor_shift_quota"
    __table_args__ = (
        db.UniqueConstraint("user_id", "shift_code", name="uq_doc_shift_quota"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    shift_code = db.Column(db.String(4), nullable=False)
    can_work = db.Column(db.Boolean, nullable=False, default=True)
    target_days = db.Column(db.Integer, nullable=True)
    allowed_weekdays = db.Column(db.String(32), nullable=True, default=None)

    user = db.relationship("User", back_populates="shift_quotas")

    @property
    def allowed_weekdays_set(self) -> set[int] | None:
        if not self.allowed_weekdays:
            return None
        result = set()
        for part in self.allowed_weekdays.split(","):
            part = part.strip()
            if part.isdigit():
                val = int(part)
                if 0 <= val <= 6:
                    result.add(val)
        if not result or result == {0, 1, 2, 3, 4, 5, 6}:
            return None
        return result

    @property
    def weekdays_short_es(self) -> str | None:
        days = self.allowed_weekdays_set
        if days is None:
            return None
        return ", ".join(WEEKDAY_SHORT_ES[d] for d in sorted(days))


def ensure_doctor_restrictions(user: User) -> DoctorProfileRule:
    """Ensure a doctor has a DoctorProfileRule and DoctorShiftQuota entries for all work shifts."""
    if user.profile_rule is None:
        whole_week = not bool(user.weekday_only)
        allowed = "0,1,2,3,4" if user.weekday_only else "0,1,2,3,4,5,6"
        works_holidays = not (bool(user.no_holidays) or bool(user.weekday_only))
        rule = DoctorProfileRule(
            user=user,
            whole_week=whole_week,
            allowed_weekdays=allowed,
            works_holidays=works_holidays,
            monthly_target_hours=MONTHLY_TARGET_HOURS,
            restrictions_reviewed=False,
        )
        db.session.add(rule)
        user.profile_rule = rule

    existing_codes = {q.shift_code for q in user.shift_quotas}
    for code in ALL_WORK_SHIFTS:
        if code not in existing_codes:
            q = DoctorShiftQuota(user=user, shift_code=code, can_work=True, target_days=None)
            db.session.add(q)
            user.shift_quotas.append(q)

    return user.profile_rule
