"""Setup, sign-in, sign-out, and the links that invite people or reset passwords."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from ..core import accounts
from ..core.accounts import AccountError
from ..models import User
from .context import Posting, cookie_name, safe_next, templates

router = APIRouter()
Field = Annotated[str, Form()]


def _signed_in(request: Request, user: User, to: str) -> Response:
    state = request.app.state
    with state.db.session() as session:
        token = accounts.start_session(
            session, user, request.headers.get("user-agent", ""), state.config.session_days
        )
    response = RedirectResponse(to, status_code=303)
    response.set_cookie(
        cookie_name(state.config),
        token,
        max_age=state.config.session_days * 86400,
        httponly=True,
        samesite="lax",
        secure=state.config.secure_cookies,
        path="/",
    )
    return response


def _form(request: Request, template: str, error: str = "", **values) -> Response:
    return templates.TemplateResponse(
        request, template, {"error": error, **values}, status_code=400 if error else 200
    )


@router.get("/setup")
def setup_page(request: Request):
    with request.app.state.db.session() as session:
        if accounts.has_users(session):
            return RedirectResponse("/login", status_code=303)
    return _form(request, "setup.html", values={})


@router.post("/setup")
def setup(
    request: Request,
    code: Field = "",
    name: Field = "",
    email: Field = "",
    password: Field = "",
    tz: Field = "UTC",
):
    state = request.app.state
    try:
        with state.db.session() as session:
            user = accounts.create_owner(
                session,
                code=code,
                expected=state.setup_code,
                name=name,
                email=email,
                password=password,
                tz=tz,
            )
    except AccountError as error:
        return _form(
            request, "setup.html", str(error), values={"code": code, "name": name, "email": email}
        )
    return _signed_in(request, user, "/services/new")


@router.get("/login")
def login_page(request: Request, next: str = "/"):
    with request.app.state.db.session() as session:
        if not accounts.has_users(session):
            return RedirectResponse("/setup", status_code=303)
        token = request.cookies.get(cookie_name(request.app.state.config), "")
        if token and accounts.find_session(session, token):
            return RedirectResponse(safe_next(next), status_code=303)
    return _form(request, "login.html", next=safe_next(next), email="")


@router.post("/login")
def login(
    request: Request, email: Field = "", password: Field = "", next: Field = "/", tz: Field = ""
):
    address = request.client.host if request.client else "unknown"
    try:
        with request.app.state.db.session() as session:
            user = accounts.sign_in(session, email=email, password=password, address=address)
            if user and user.timezone == "UTC" and tz:
                user.timezone = accounts.clean_timezone(tz)
    except AccountError as error:
        return _form(request, "login.html", str(error), next=safe_next(next), email=email)
    if not user:
        return _form(
            request,
            "login.html",
            "That email and password don't match.",
            next=safe_next(next),
            email=email,
        )
    return _signed_in(request, user, safe_next(next))


@router.post("/logout")
def logout(who: Posting):
    with who.db.session() as session:
        stored = session.get(type(who.login), who.login.id)
        if stored:
            session.delete(stored)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(cookie_name(who.config), path="/", secure=who.config.secure_cookies)
    return response


@router.get("/join/{token}")
def link_page(request: Request, token: str):
    with request.app.state.db.session() as session:
        link = accounts.find_link(session, token)
    if not link:
        return templates.TemplateResponse(
            request,
            "message.html",
            {
                "title": "This link no longer works",
                "text": "It has expired or was already used. Ask an owner to send you a new one.",
            },
            status_code=410,
        )
    return _form(request, "join.html", link=link, name="")


@router.post("/join/{token}")
def use_link(
    request: Request, token: str, name: Field = "", password: Field = "", tz: Field = "UTC"
):
    db = request.app.state.db
    try:
        with db.session() as session:
            user = accounts.use_link(session, token=token, name=name, password=password, tz=tz)
    except AccountError as error:
        with db.session() as session:
            link = accounts.find_link(session, token)
        if not link:
            return RedirectResponse(f"/join/{token}", status_code=303)
        return _form(request, "join.html", str(error), link=link, name=name)
    return _signed_in(request, user, "/")
