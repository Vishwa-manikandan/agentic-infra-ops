"""People: first-run setup, sign-in, sessions, invitations and password resets."""

import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo, available_timezones

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import AccessLink, AuditEntry, LoginFailure, LoginSession, Preference, Role, User

MIN_PASSWORD = 12
MAX_FAILURES_PER_ACCOUNT = 8
MAX_FAILURES_PER_ADDRESS = 40
FAILURE_WINDOW = timedelta(minutes=15)
LINK_LIFETIME = {"invite": timedelta(days=7), "reset": timedelta(hours=24)}

_hasher = PasswordHasher()
# Checked when the email is unknown, so both cases take the same time.
_DECOY_HASH = _hasher.hash(secrets.token_urlsafe(16))
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ZONES = available_timezones()


class AccountError(Exception):
    """A problem the person can fix. The message is shown to them."""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def audit(session: Session, actor: str, summary: str) -> None:
    session.add(AuditEntry(actor=actor[:80], summary=summary[:300]))


def clean_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise AccountError("Enter a valid email address.")
    return email


def clean_name(value: str) -> str:
    name = " ".join(value.split())
    if not 1 <= len(name) <= 80:
        raise AccountError("Enter your name, up to 80 characters.")
    return name


def clean_timezone(value: str) -> str:
    return value if value in _ZONES else "UTC"


def zone(user: User) -> ZoneInfo:
    return ZoneInfo(clean_timezone(user.timezone))


def hash_password(password: str, email: str = "") -> str:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Use a password with at least {MIN_PASSWORD} characters.")
    if len(password) > 200:
        raise AccountError("Use a password with at most 200 characters.")
    if len(set(password)) < 5 or (email and password.lower() == email):
        raise AccountError("That password is too easy to guess. Choose another one.")
    return _hasher.hash(password)


def verify_password(stored: str, password: str) -> bool:
    try:
        return _hasher.verify(stored, password)
    except (VerificationError, InvalidHashError):
        return False


def has_users(session: Session) -> bool:
    return session.scalar(select(func.count(User.id))) > 0


def create_owner(
    session: Session, *, code: str, expected: str, name: str, email: str, password: str, tz: str
) -> User:
    """Create the first account. The setup code stops a stranger from getting there first."""
    if has_users(session):
        raise AccountError("Setup is already finished. Sign in instead.")
    if not hmac.compare_digest(code.strip().encode(), expected.encode()):
        raise AccountError("That setup code isn't right. It is printed in the app's log.")
    email = clean_email(email)
    user = User(
        email=email,
        name=clean_name(name),
        password_hash=hash_password(password, email),
        role=Role.OWNER,
        timezone=clean_timezone(tz),
    )
    # A second, simultaneous setup collides on this row instead of making two owners.
    session.add_all([user, Preference(key="setup_finished", value="yes")])
    try:
        session.flush()
    except IntegrityError as error:
        raise AccountError("Setup is already finished. Sign in instead.") from error
    audit(session, user.name, "Set up the workspace")
    return user


def _too_many(session: Session, key: str, limit: int) -> bool:
    since = utcnow() - FAILURE_WINDOW
    count = select(func.count(LoginFailure.id)).where(
        LoginFailure.key == key, LoginFailure.at > since
    )
    return session.scalar(count) >= limit


def sign_in(session: Session, *, email: str, password: str, address: str) -> User | None:
    """The user, or None when the details are wrong. Commit either way: failures are counted."""
    email = email.strip().lower()[:254]
    account_key, address_key = f"account:{email}", f"address:{address}"
    if _too_many(session, account_key, MAX_FAILURES_PER_ACCOUNT) or _too_many(
        session, address_key, MAX_FAILURES_PER_ADDRESS
    ):
        raise AccountError("Too many attempts. Wait 15 minutes and try again.")
    user = session.scalar(select(User).where(User.email == email))
    correct = verify_password(user.password_hash if user else _DECOY_HASH, password[:200])
    if not (user and correct and user.active):
        session.add_all([LoginFailure(key=account_key), LoginFailure(key=address_key)])
        return None
    session.execute(delete(LoginFailure).where(LoginFailure.key == account_key))
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return user


def describe_device(user_agent: str) -> str:
    systems = [
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("Mac OS", "Mac"),
        ("Linux", "Linux"),
    ]
    browsers = [
        ("Edg/", "Edge"),
        ("OPR/", "Opera"),
        ("Firefox/", "Firefox"),
        ("Chrome/", "Chrome"),
        ("Safari/", "Safari"),
    ]
    system = next((label for key, label in systems if key in user_agent), "Unknown device")
    browser = next((label for key, label in browsers if key in user_agent), "")
    return f"{browser} on {system}" if browser else system


def start_session(session: Session, user: User, user_agent: str, days: int) -> str:
    token = secrets.token_urlsafe(32)
    session.add(
        LoginSession(
            token_hash=digest(token),
            csrf_token=secrets.token_urlsafe(32),
            user_id=user.id,
            device=describe_device(user_agent),
            expires_at=utcnow() + timedelta(days=days),
        )
    )
    return token


def find_session(session: Session, token: str) -> LoginSession | None:
    found = session.scalar(select(LoginSession).where(LoginSession.token_hash == digest(token)))
    if not found or found.expires_at < utcnow() or not found.user.active:
        return None
    if utcnow() - found.last_seen_at > timedelta(minutes=5):
        found.last_seen_at = utcnow()
    return found


def end_sessions(session: Session, user_id: int, keep: int | None = None) -> None:
    query = delete(LoginSession).where(LoginSession.user_id == user_id)
    session.execute(query.where(LoginSession.id != keep) if keep else query)


def create_link(
    session: Session, *, actor: User, purpose: str, email: str, role: str | None
) -> str:
    """Create an invite or reset link and return its secret. Only the hash is stored."""
    email = clean_email(email)
    exists = session.scalar(select(User.id).where(User.email == email)) is not None
    if purpose == "invite":
        if exists:
            raise AccountError("That person already has an account.")
        if role not in (Role.OWNER, Role.OPERATOR, Role.VIEWER):
            raise AccountError("Choose a role.")
    elif not exists:
        raise AccountError("No account uses that email address.")
    session.execute(
        delete(AccessLink).where(AccessLink.email == email, AccessLink.used_at.is_(None))
    )
    token = secrets.token_urlsafe(32)
    session.add(
        AccessLink(
            token_hash=digest(token),
            purpose=purpose,
            email=email,
            role=role,
            expires_at=utcnow() + LINK_LIFETIME[purpose],
        )
    )
    verb = f"Invited {email} as {role}" if purpose == "invite" else f"Made a reset link for {email}"
    audit(session, actor.name, verb)
    return token


def find_link(session: Session, token: str) -> AccessLink | None:
    return session.scalar(
        select(AccessLink).where(
            AccessLink.token_hash == digest(token),
            AccessLink.used_at.is_(None),
            AccessLink.expires_at > utcnow(),
        )
    )


def use_link(session: Session, *, token: str, name: str, password: str, tz: str) -> User:
    link = find_link(session, token)
    if not link:
        raise AccountError("This link has expired or was already used. Ask an owner for a new one.")
    password_hash = hash_password(password, link.email)
    name = clean_name(name) if link.purpose == "invite" else ""
    claimed = session.execute(
        update(AccessLink)
        .where(AccessLink.id == link.id, AccessLink.used_at.is_(None))
        .values(used_at=utcnow())
    )
    if claimed.rowcount != 1:
        raise AccountError("This link was already used.")
    if link.purpose == "invite":
        user = User(
            email=link.email,
            name=name,
            password_hash=password_hash,
            role=link.role,
            timezone=clean_timezone(tz),
        )
        session.add(user)
        session.flush()
        audit(session, user.name, "Joined the workspace")
        return user
    user = session.scalar(select(User).where(User.email == link.email))
    if not user or not user.active:
        raise AccountError("This account is no longer active.")
    user.password_hash = password_hash
    end_sessions(session, user.id)
    session.execute(delete(LoginFailure).where(LoginFailure.key == f"account:{user.email}"))
    audit(session, user.name, "Reset their password")
    return user


def change_member(
    session: Session, *, actor: User, member_id: int, role: str, active: bool
) -> User:
    # Locks every owner row, so two owners can't demote each other at the same moment.
    owners = session.scalars(
        select(User).where(User.role == Role.OWNER, User.active).with_for_update()
    ).all()
    member = session.get(User, member_id)
    if not member:
        raise AccountError("That person no longer exists.")
    if role not in (Role.OWNER, Role.OPERATOR, Role.VIEWER):
        raise AccountError("Choose a role.")
    if [o.id for o in owners] == [member.id] and (role != Role.OWNER or not active):
        raise AccountError("The workspace needs at least one owner.")
    if (member.role, member.active) != (role, active):
        what = f"{member.name}: {role}" if active else f"{member.name}: access turned off"
        member.role, member.active = role, active
        if not active:
            end_sessions(session, member.id)
        audit(session, actor.name, f"Changed access for {what}")
    return member


def tidy(session: Session) -> None:
    now = utcnow()
    session.execute(delete(LoginSession).where(LoginSession.expires_at < now))
    session.execute(delete(LoginFailure).where(LoginFailure.at < now - FAILURE_WINDOW))
