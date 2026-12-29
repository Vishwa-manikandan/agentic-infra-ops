"""Builds the web application."""

import logging
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException

from .. import __version__
from ..config import Config
from ..core import accounts
from ..core.engine import Engine
from ..db import Database
from . import auth_routes, routes
from .context import HERE, SignInRequired, sign_in_redirect, templates

logger = logging.getLogger("infraops")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; style-src-attr 'unsafe-inline'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def create_app(config: Config, db: Database, engine: Engine, run_engine: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with db.session() as session:
            if not accounts.has_users(session):
                logger.warning(
                    "First run. Open %s/setup and enter this setup code: %s",
                    config.public_url,
                    app.state.setup_code,
                )
        if run_engine:
            engine.start()
        yield
        engine.stop()

    app = FastAPI(
        title="Infra-Ops",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.config, app.state.db, app.state.engine = config, db, engine
    app.state.setup_code = config.setup_code or secrets.token_hex(4)
    allowed_origin = "{0.scheme}://{0.netloc}".format(urlsplit(config.public_url))

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.method not in ("GET", "HEAD"):
            # Covers the forms that have no session yet, such as sign-in.
            origin = request.headers.get("origin")
            if origin and origin != allowed_origin:
                logger.warning("Refused a form from %s; PUBLIC_URL is %s", origin, allowed_origin)
                return PlainTextResponse(
                    "This form was sent from another address. Open the app at its own address: "
                    f"{allowed_origin}",
                    status_code=403,
                )
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if config.secure_cookies:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        # Browsers ask whether a static file changed, so an update never mixes old and new ones.
        static = request.url.path.startswith("/static/")
        response.headers["Cache-Control"] = "no-cache" if static else "no-store"
        return response

    @app.exception_handler(SignInRequired)
    async def ask_to_sign_in(request: Request, _):
        if request.url.path == "/ask" or request.headers.get("x-live"):
            return PlainTextResponse("Your session has ended. Reload to sign in.", status_code=401)
        return sign_in_redirect(request)

    @app.exception_handler(HTTPException)
    async def show_error(request: Request, error: HTTPException):
        if request.url.path == "/ask":
            return PlainTextResponse(str(error.detail), status_code=error.status_code)
        titles = {403: "You can't do that", 404: "Nothing here", 405: "Nothing here"}
        message = "Check the address, or go back to the overview."
        custom = (
            error.detail if error.detail not in ("Not Found", "Method Not Allowed") else message
        )
        return templates.TemplateResponse(
            request,
            "message.html",
            {"title": titles.get(error.status_code, "That didn't work"), "text": custom},
            status_code=error.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def show_invalid(request: Request, error: RequestValidationError):
        fields = {str(e["loc"][-1]).replace("_", " ") for e in error.errors()}
        return templates.TemplateResponse(
            request,
            "message.html",
            {
                "title": "Check the form",
                "text": f"Not saved. Go back and check: {', '.join(sorted(fields))}.",
            },
            status_code=400,
        )

    @app.exception_handler(Exception)
    async def show_crash(request: Request, _):
        return templates.TemplateResponse(
            request,
            "message.html",
            {
                "title": "Something broke on our side",
                "text": "The app's log has the details. Reload the page to try again.",
            },
            status_code=500,
        )

    @app.get("/healthz")
    def healthz():
        """Process and database only: a broken Prometheus must not restart this app."""
        try:
            with db.session() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("The health check could not reach the database")
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(auth_routes.router)
    app.include_router(routes.router)
    return app
