from alembic import context
from sqlalchemy import create_engine

from infraops import models  # noqa: F401  (registers the tables)
from infraops.db import Base

url = context.config.attributes.get("url")
if not url:
    from infraops.config import get_config

    url = get_config().database_url

engine = create_engine(url)
with engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
