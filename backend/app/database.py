from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .config import settings
from .schemas import SessionResponse


def checkpoint_conninfo() -> str:
    if settings.database_url:
        return make_conninfo(settings.database_url)
    parts = {
        "user": settings.checkpointer_db_username,
        "password": settings.checkpointer_db_password,
        "host": settings.checkpointer_db_host,
        "port": settings.checkpointer_db_port,
        "dbname": settings.checkpointer_db_dbname,
    }
    if not all(parts.values()):
        raise ValueError("Set DATABASE_URL or all CHECKPOINTER_DB_* connection settings.")
    return make_conninfo(**parts, sslmode=settings.checkpointer_db_sslmode)


def create_checkpoint_pool() -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo=checkpoint_conninfo(),
        open=False,
        min_size=2,
        max_size=3,
        kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None},
    )


async def setup_session_table(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS scout_sessions (
                thread_id text PRIMARY KEY,
                uses_custom_credentials boolean NOT NULL,
                payload jsonb NOT NULL
            )
        """)
        for table in (
            "scout_sessions", "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes",
        ):
            await conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))


async def load_session(
    pool: AsyncConnectionPool, thread_id: str
) -> tuple[SessionResponse, bool] | None:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT payload, uses_custom_credentials FROM scout_sessions WHERE thread_id = %s",
            (thread_id,),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    return SessionResponse.model_validate(row["payload"]), row["uses_custom_credentials"]


async def insert_session(
    pool: AsyncConnectionPool, session: SessionResponse, uses_custom_credentials: bool
) -> bool:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """INSERT INTO scout_sessions (thread_id, uses_custom_credentials, payload)
               VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING thread_id""",
            (session.thread_id, uses_custom_credentials, Jsonb(session.model_dump(mode="json"))),
        )
        return await cursor.fetchone() is not None


async def save_session(pool: AsyncConnectionPool, session: SessionResponse) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE scout_sessions SET payload = %s WHERE thread_id = %s",
            (Jsonb(session.model_dump(mode="json")), session.thread_id),
        )
