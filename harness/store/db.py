from pathlib import Path

from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from harness.store import models as _models  # noqa: F401
from harness.benchmark import models as _benchmark_models  # noqa: F401,E402 — registers the benchmark tables


def make_engine(
    sqlite_path: str = "./data/harness.db", echo: bool = False, *, must_exist: bool = False
) -> Engine:
    """Create an engine for a SQLite file (parent dir created if needed).

    `must_exist=True` (read paths) refuses to fabricate a DB.

    File-backed DBs are opened in WAL mode with a busy timeout so several agents
    in a parallel batch (each with its own engine on the same file) can write
    trajectories concurrently.
    """
    if sqlite_path == ":memory:":
        return create_engine("sqlite://", echo=echo)

    p = Path(sqlite_path)
    if must_exist and not p.exists():
        raise FileNotFoundError(f"database not found: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{p}", echo=echo, connect_args={"timeout": 30.0}
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record):  # WAL once per connection
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    return engine


def _add_missing_columns(engine: Engine) -> None:
    """Additive auto-migration for existing tables.
    """
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    for table in SQLModel.metadata.sorted_tables:
        if table.name not in existing:
            continue  # create_all just made it to match the model
        have = {c["name"] for c in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name in have or not col.nullable:
                continue
            coltype = col.type.compile(dialect=engine.dialect)
            with engine.begin() as conn:
                conn.execute(
                    text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {coltype}')
                )


def init_db(engine: Engine) -> None:
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)


def session(engine: Engine) -> Session:
    return Session(engine)
