"""Who is asking, and how pages are rendered."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..core import accounts
from ..core.engine import Engine
from ..db import Database, utcnow
from ..models import LoginSession, Role, User

HERE = Path(__file__).parent
templates = Jinja2Templates(HERE / "templates")

STATUS_LABELS = {
    "investigating": ("Investigating", "blue"),
    "awaiting_approval": ("Approval", "purple"),
    "needs_human": ("Needs you", "amber"),
    "fixing": ("Fixing", "blue"),
    "resolved": ("Resolved", "green"),
    "dismissed": ("Dismissed", "grey"),
    "healthy": ("Healthy", "green"),
    "failing": ("Failing", "red"),
    "unknown": ("No data", "grey"),
    "paused": ("Paused", "grey"),
}


def ago(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = max(0, int((utcnow() - value).total_seconds()))
    if seconds < 60:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def duration(start: datetime, end: datetime | None) -> str:
    seconds = int(((end or utcnow()) - start).total_seconds())
    if seconds < 90:
        return f"{seconds} seconds"
    if seconds < 5400:
        return f"{round(seconds / 60)} minutes"
    return f"{seconds / 3600:.1f} hours"


templates.env.filters["ago"] = ago
templates.env.globals.update(status_labels=STATUS_LABELS, duration=duration)


class SignInRequired(Exception):
    pass


@dataclass
class Visitor:
    """A signed-in person and what they need to use the app."""

    user: User
    login: LoginSession
    request: Request

    @property
    def tz(self) -> ZoneInfo:
        return accounts.zone(self.user)

    @property
    def engine(self) -> Engine:
        return self.request.app.state.engine

    @property
    def db(self) -> Database:
        return self.request.app.state.db

    @property
    def config(self) -> Config:
        return self.request.app.state.config

    @property
    def can_operate(self) -> bool:
        return self.user.role in (Role.OWNER, Role.OPERATOR)

    @property
    def is_owner(self) -> bool:
        return self.user.role == Role.OWNER

    def page(self, name: str, status_code: int = 200, **values) -> HTMLResponse:
        flash = ""
        if self.login.flash and self.request.headers.get("x-live") != "1":
            with self.db.session() as session:
                stored = session.get(LoginSession, self.login.id)
                if stored:
                    flash, stored.flash = stored.flash, ""

        def local(value: datetime | None, pattern: str = "%d %b, %H:%M") -> str:
            return value.astimezone(self.tz).strftime(pattern) if value else ""

        return templates.TemplateResponse(
            self.request,
            name,
            {
                "me": self.user,
                "csrf": self.login.csrf_token,
                "can_operate": self.can_operate,
                "is_owner": self.is_owner,
                "flash": flash,
                "local": local,
                "now": utcnow(),
                **values,
            },
            status_code=status_code,
        )

    def go(self, path: str, message: str = "") -> RedirectResponse:
        """Redirect after a form, with a message shown once on the next page."""
        if message:
            with self.db.session() as session:
                stored = session.get(LoginSession, self.login.id)
                if stored:
                    stored.flash = message[:300]
        return RedirectResponse(path, status_code=303)


def cookie_name(config: Config) -> str:
    return "__Host-infraops" if config.secure_cookies else "infraops"


def visitor(request: Request) -> Visitor:
    token = request.cookies.get(cookie_name(request.app.state.config), "")
    if token:
        with request.app.state.db.session() as session:
            login = accounts.find_session(session, token)
            if login:
                return Visitor(login.user, login, request)
    raise SignInRequired


def _checked(who: Visitor, csrf: str) -> Visitor:
    if not accounts.hmac.compare_digest(csrf.encode(), who.login.csrf_token.encode()):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")
    return who


def posting(
    who: Annotated[Visitor, Depends(visitor)], csrf: Annotated[str, Form()] = ""
) -> Visitor:
    return _checked(who, csrf)


def operator(who: Annotated[Visitor, Depends(posting)]) -> Visitor:
    if not who.can_operate:
        raise HTTPException(403, "Your role can look, but not make changes. Ask an owner.")
    return who


def owner_page(who: Annotated[Visitor, Depends(visitor)]) -> Visitor:
    if not who.is_owner:
        raise HTTPException(403, "Only an owner can open this page.")
    return who


def owner(who: Annotated[Visitor, Depends(posting)]) -> Visitor:
    if not who.is_owner:
        raise HTTPException(403, "Only an owner can change this.")
    return who


SignedIn = Annotated[Visitor, Depends(visitor)]
Posting = Annotated[Visitor, Depends(posting)]
Operator = Annotated[Visitor, Depends(operator)]
OwnerPage = Annotated[Visitor, Depends(owner_page)]
Owner = Annotated[Visitor, Depends(owner)]


def safe_next(value: str) -> str:
    """Only paths on this site. Anything else goes to the overview."""
    if value.startswith("/") and not value.startswith(("//", "/\\")) and value.isprintable():
        return value
    return "/"


def sign_in_redirect(request: Request) -> Response:
    if request.method != "GET" or request.url.path == "/":
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)
