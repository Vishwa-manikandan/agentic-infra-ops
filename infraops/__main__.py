"""Command line: `infraops serve` and `infraops reset-password EMAIL`."""

import argparse
import logging
import sys

from .config import get_config
from .db import Database, migrate


def main() -> None:
    parser = argparse.ArgumentParser(prog="infraops")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    reset = commands.add_parser("reset-password", help="print a link that sets a new password")
    reset.add_argument("email")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = get_config()
    migrate(config.database_url)
    db = Database(config.database_url)

    if args.command == "reset-password":
        from .core import accounts
        from .models import User

        try:
            with db.session() as session:
                token = accounts.create_link(
                    session,
                    actor=User(name="Command line"),
                    purpose="reset",
                    email=args.email,
                    role=None,
                )
        except accounts.AccountError as error:
            sys.exit(str(error))
        print(f"{config.public_url}/join/{token}")
        return

    import uvicorn

    from .core.engine import Engine
    from .web.app import create_app

    # One process on purpose: the monitor lives in it. More workers would check twice.
    uvicorn.run(
        create_app(config, db, Engine(config, db)),
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips=config.trusted_proxies,
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
