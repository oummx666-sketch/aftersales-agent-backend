from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

from app.config import settings

SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"


def get_connection(
    db_path: Path | None = None,
    *,
    isolation_level: str | None = "",
) -> sqlite3.Connection:
    target = db_path or settings.resolved_db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(target),
        timeout=5.0,
        isolation_level=isolation_level,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def db_session(
    db_path: Path | None = None,
    *,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """提供自动提交/回滚的数据库连接上下文；immediate=True 时使用 BEGIN IMMEDIATE 抢占原子写锁。"""
    if not immediate:
        conn = get_connection(db_path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    conn = get_connection(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    """初始化四张业务表，并为存量旧库幂等补齐新增字段（零迁移框架依赖）。"""
    schema_sql = SCHEMA_FILE.read_text(encoding="utf-8")
    with db_session(db_path) as conn:
        conn.executescript(schema_sql)
        # 兼容存量老库：若 orders 表缺少 refunded_amount 列则自动补齐
        order_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "refunded_amount" not in order_cols:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN refunded_amount REAL NOT NULL DEFAULT 0 CHECK (refunded_amount >= 0)"
            )
