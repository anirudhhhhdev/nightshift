import pathlib

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = pathlib.Path(__file__).with_name("schema.sql").read_text()


def connect(url, size=5):
    pool = ConnectionPool(
        url,
        min_size=1,
        max_size=size,
        kwargs={"row_factory": dict_row, "autocommit": True},
        check=ConnectionPool.check_connection,
        open=True,
    )
    pool.wait(timeout=60)
    return pool


def migrate(pool):
    with pool.connection() as c, c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(727001)")
        c.execute(SCHEMA)
