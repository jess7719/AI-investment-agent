"""Bound PostgreSQL connections for hosted state; SQLite remains an offline import source."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit


class Record:
    """The stores use both column names and positional indexing, as sqlite3.Row allows."""

    def __init__(self, names, values):
        self.names, self.values = names, values

    def keys(self):
        return self.names

    def __getitem__(self, key):
        return self.values[self.names.index(key)] if isinstance(key, str) else self.values[key]

    def __iter__(self):
        return iter(self.values)


def record_factory(cursor):
    names = tuple(column.name for column in cursor.description) if cursor.description else ()
    return lambda values: Record(names, values)


def postgres_sql(statement):
    # Only placeholders outside SQL string/identifier literals are converted. Values
    # always remain bound parameters; user content never becomes SQL source.
    statement = re.sub(r"\bREAL\b", "DOUBLE PRECISION", statement)
    statement = re.sub(r"\binstr\(", "strpos(", statement)
    return re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|\?",
                  lambda match: "%s" if match[0] == "?" else match[0], statement)


class PostgresConnection:
    def __init__(self, connection, lock_id):
        self.raw, self.lock_id = connection, lock_id

    def execute(self, statement, parameters=None):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            # Serialize check-then-write jobs/budgets across every app process.
            return self.raw.execute("SELECT pg_advisory_xact_lock(%s)", (self.lock_id,))
        return self.raw.execute(postgres_sql(statement), parameters)

    def executemany(self, statement, rows):
        with self.raw.cursor() as cursor:
            cursor.executemany(postgres_sql(statement), rows)

    def executescript(self, statements):
        for statement in statements.split(";"):
            if statement.strip():
                self.execute(statement)


class Database:
    def __init__(self, path, namespace, *, database_url=None):
        if namespace not in {"workspace", "company"}:
            raise ValueError("Unknown database namespace")
        self.path = Path(path)
        self.namespace = namespace
        self.url = os.getenv("DATABASE_URL", "") if database_url is None else database_url
        self.is_postgres = bool(self.url)
        self.pool = None
        if not self.url:
            if os.getenv("RENDER") == "true" or os.getenv("FIELDNOTE_REQUIRE_POSTGRES") == "true":
                raise RuntimeError("Set DATABASE_URL before starting hosted Fieldnote.")
            self.integrity_errors = (sqlite3.IntegrityError,)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            return
        try:
            from psycopg import IntegrityError, connect
            from psycopg.conninfo import conninfo_to_dict
            from psycopg_pool import ConnectionPool
            config = conninfo_to_dict(self.url)
            host = config.get("host", "")
            if urlsplit(self.url).scheme not in {"postgres", "postgresql"}:
                raise ValueError()
            local = host in {"localhost", "127.0.0.1", "::1"}
            mode = config.get("sslmode", "require")
            if not local and mode not in {"require", "verify-ca", "verify-full"}:
                raise ValueError()
            kwargs = {"connect_timeout": 10, "application_name": "fieldnote",
                      "row_factory": record_factory, "sslmode": mode}
            if host.endswith(".rds.amazonaws.com"):
                kwargs.update(sslmode="verify-full", sslrootcert=str(
                    Path(__file__).parent / "certs" / "rds-global-bundle.pem"))
            schema = "fieldnote_" + namespace
            with connect(self.url, **kwargs) as connection:
                connection.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            kwargs["options"] = f"-c search_path={schema} -c statement_timeout=30000 -c lock_timeout=15000"
            pool_size = int(os.getenv("FIELDNOTE_DB_POOL_SIZE", "2"))
            if not 1 <= pool_size <= 8:
                raise ValueError()
            self.pool = ConnectionPool(self.url, kwargs=kwargs, min_size=0, max_size=pool_size,
                                       timeout=15, open=True)
            self.integrity_errors = (IntegrityError,)
        except Exception:
            raise RuntimeError("PostgreSQL configuration or connection failed; check server settings.") from None
        self.lock_id = int.from_bytes(hashlib.sha256(schema.encode()).digest()[:8], "big", signed=True)

    @contextmanager
    def connection(self):
        if self.is_postgres:
            with self.pool.connection() as connection:
                yield PostgresConnection(connection, self.lock_id)
            return
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def close(self):
        if self.pool:
            self.pool.close()
