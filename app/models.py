from datetime import datetime, timezone
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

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
