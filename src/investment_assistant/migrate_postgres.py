"""One-time, transactional import of existing SQLite state into an unused PostgreSQL database."""

import argparse
import hashlib
from pathlib import Path
import re
import sqlite3

from investment_assistant.web.store import WorkspaceStore
from investment_assistant.single_company.storage import CompanyStore


def import_store(store):
    if not store.database.is_postgres:
        raise RuntimeError("DATABASE_URL must select PostgreSQL for migration.")
    if not store.path.exists():
        return {}
    namespace = store.database.namespace
    connect = store.connection if namespace == "workspace" else store.connect
    source_hash = hashlib.sha256(store.path.read_bytes()).hexdigest()
    with sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True) as source, connect() as target:
        target.execute("BEGIN IMMEDIATE")
        target.execute("CREATE TABLE IF NOT EXISTS sqlite_imports(source_hash TEXT PRIMARY KEY)")
        if target.execute("SELECT 1 FROM sqlite_imports WHERE source_hash=?", (source_hash,)).fetchone():
            return {"already_imported": True}
        protected = ("settings", "preparations", "reports", "jobs", "notes") if namespace == "workspace" else (
            "raw_fetches", "datasets", "analysis_snapshots", "job_runs", "analysis_jobs",
            "forecast_evaluations", "forecast_results", "forecast_models")
        if any(target.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in protected):
            raise RuntimeError("PostgreSQL already contains application data; import refused.")
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                              "AND name NOT LIKE 'sqlite_%'") if r[0] != "schema_migrations"]
        if any(not re.fullmatch(r"[a-z_]+", name) for name in tables):
            raise RuntimeError("Unexpected source table name")
        # All affected tables are in this store's schema. No CASCADE outside it.
        target.execute("TRUNCATE " + ",".join(tables) + " RESTART IDENTITY")
        priority = {name: i for i, name in enumerate(("issuers", "securities"))}
        counts = {}
        for name in sorted(tables, key=lambda name: priority.get(name, 100)):
            columns = [r[1] for r in source.execute(f"PRAGMA table_info({name})")]
            if any(not re.fullmatch(r"[a-z_]+", column) for column in columns):
                raise RuntimeError("Unexpected source column name")
            rows = [] if name == "job_leases" else source.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
            if rows:
                target.executemany(f"INSERT INTO {name}({','.join(columns)}) VALUES "
                                   f"({','.join('?' for _ in columns)})", rows)
            count = target.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            if count != len(rows):
                raise RuntimeError("Migration row count verification failed")
            counts[name] = count
        if namespace == "company":
            for name in ("raw_fetches", "datasets", "analysis_snapshots"):
                target.execute("SELECT setval(pg_get_serial_sequence(?, 'id'), "
                               f"COALESCE((SELECT MAX(id) FROM {name}),0)+1, false)",
                               ("fieldnote_company." + name,))
            target.execute("UPDATE analysis_jobs SET state='failed',lease_owner=NULL,lease_expiry=NULL,"
                           "safe_error='Interrupted by migration; review before retry' WHERE state='running'")
        target.execute("INSERT INTO sqlite_imports VALUES(?)", (source_hash,))
    return counts


def migrate(root):
    workspace = WorkspaceStore(root)
    company = CompanyStore(root / "data" / "single-company")
    try:
        return {"workspace": import_store(workspace), "company": import_store(company)}
    finally:
        workspace.database.close()
        company.database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    print(migrate(args.root.resolve()))
