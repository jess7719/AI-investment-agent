"""Run against a disposable localhost PostgreSQL database, never a production database."""

from concurrent.futures import ThreadPoolExecutor
import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from investment_assistant.database import postgres_sql


def test_sql_parameters_do_not_replace_question_marks_inside_literals():
    assert postgres_sql("SELECT '?' AS marker WHERE name=?") == "SELECT '?' AS marker WHERE name=%s"


@pytest.fixture(scope="module")
def postgres_stores(tmp_path_factory):
    url = os.getenv("FIELDNOTE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set FIELDNOTE_TEST_DATABASE_URL to a localhost test administrator connection")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict
    from investment_assistant.single_company.storage import CompanyStore
    from investment_assistant.web.store import WorkspaceStore
    config = conninfo_to_dict(url)
    assert config.get("host") in {"127.0.0.1", "localhost", "::1"}
    name = "fieldnote_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    root = tmp_path_factory.mktemp("postgres")
    target = urlsplit(url)._replace(path="/" + name).geturl()
    workspace = company = None
    try:
        workspace = WorkspaceStore(root, database_url=target)
        company = CompanyStore(root / "company", database_url=target)
        yield workspace, company, target
    finally:
        if workspace:
            workspace.database.close()
        if company:
            company.database.close()
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_postgres_workspace_upserts_notes_rollback_and_single_claim(postgres_stores):
    store, _, _ = postgres_stores
    store.set("example", {"text": "Is this safe? 100% ' yes"})
    store.set("example", {"text": "updated"})
    assert store.get("example") == {"text": "updated"}
    store.put("reports", {"id": "pg-report", "markdown": "first"})
    store.put("reports", {"id": "pg-report", "markdown": "second"})
    assert store.read("reports", "pg-report")["markdown"] == "second"
    store.save_note("pg-report", "overview", "first", True)
    store.save_note("pg-report", "overview", "updated", False)
    assert len(store.all("notes")) == 1
    assert store.all("notes")[0]["text"] == "updated"
    with pytest.raises(RuntimeError), store.connection() as db:
        db.execute("INSERT INTO settings VALUES (?,?)", ("rollback", "{}"))
        raise RuntimeError("roll back")
    assert store.get("rollback") is None
    prep = {"id": "pg-prep", "fingerprint": "pg-fingerprint", "ticker": "NVDA"}
    with ThreadPoolExecutor(max_workers=6) as executor:
        claims = list(executor.map(lambda _: store.claim(prep), range(12)))
    assert sum(created for _, created in claims) == 1
    assert len({job["id"] for job, _ in claims}) == 1


def test_postgres_directory_search_identity_and_dataset_lineage(postgres_stores):
    _, store, _ = postgres_stores
    from investment_assistant.single_company.directory import Directory, PILOT
    directory = Directory(store)
    results = directory.search("nvda")
    assert results["items"][0]["security_id"] == PILOT
    assert results["counts"]["directory"] >= 7000
    assert not directory.search("%' OR 1=1 --")["items"]
    assert directory.search("", filter="saved", saved=())["items"] == []
    fetch = store.record_fetch("test", {"api_key": "never-retain", "symbol": "NVDA"}, {"data": 1})
    version = store.save_dataset("test", "NVDA", {"value": 1}, fetch)
    assert store.save_dataset("test", "NVDA", {"value": 1}, fetch) == version
    assert store.latest_dataset("test", "NVDA")["payload"] == {"value": 1}
    with store.connect() as db:
        assert "never-retain" not in db.execute("SELECT redacted_request FROM raw_fetches WHERE id=?", (fetch,)).fetchone()[0]


def test_postgres_queue_claims_leases_and_credits_are_atomic(postgres_stores, monkeypatch):
    _, store, _ = postgres_stores
    from investment_assistant.single_company.directory import PILOT
    from investment_assistant.single_company.jobs import claim, enqueue, reserve_credit
    from investment_assistant.single_company.providers import ProviderDeferred
    from investment_assistant.single_company.storage import BusyJob
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = list(executor.map(lambda _: enqueue(store, PILOT), range(8)))
    assert len({job["job_id"] for job in jobs}) == 1
    with ThreadPoolExecutor(max_workers=4) as executor:
        claims = list(executor.map(lambda _: claim(store), range(8)))
    assert sum(job is not None for job in claims) == 1
    with store.lease():
        with pytest.raises(BusyJob), store.lease():
            pass
    active = next(job for job in claims if job)
    store.queue_claim = (active["job_id"], active["lease_owner"])
    monkeypatch.setenv("COMPANY_TWELVE_DAILY_CREDITS", "1")
    reserve_credit(store, "twelve")
    with pytest.raises(ProviderDeferred):
        reserve_credit(store, "twelve")
    store.queue_claim = None


def test_postgres_app_health_and_restart_preserve_data(postgres_stores, monkeypatch, tmp_path):
    _, _, target = postgres_stores
    from fastapi.testclient import TestClient
    from investment_assistant.web.app import create_app
    monkeypatch.setenv("DATABASE_URL", target)
    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok", "database": "postgresql"}
        app.state.store.set("restart", "durable")
    restarted = create_app(tmp_path)
    with TestClient(restarted) as client:
        assert client.get("/healthz").status_code == 200
        assert restarted.state.store.get("restart") == "durable"


def test_sqlite_import_preserves_ids_is_repeatable_and_refuses_overwrite(postgres_stores, tmp_path, monkeypatch):
    import psycopg
    from psycopg import sql
    from investment_assistant.migrate_postgres import migrate, import_store
    from investment_assistant.web.store import WorkspaceStore
    from investment_assistant.single_company.storage import CompanyStore
    from investment_assistant.single_company.directory import Directory
    source = tmp_path / "import-source"
    workspace = WorkspaceStore(source, database_url="")
    workspace.set("questionnaire", {"completed": True})
    workspace.put("reports", {"id": "preserved-report", "markdown": "Keep this content"})
    company = CompanyStore(source / "data" / "single-company", database_url="")
    identity = Directory(company).search("aapl")["items"][0]["security_id"]
    fetch = company.record_fetch("test", {}, {"value": 1})
    company.save_dataset("test", "NVDA", {"value": 1}, fetch)
    admin_url = os.environ["FIELDNOTE_TEST_DATABASE_URL"]
    name = "fieldnote_test_" + uuid4().hex
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    target = urlsplit(admin_url)._replace(path="/" + name).geturl()
    monkeypatch.setenv("DATABASE_URL", target)
    pg_workspace = pg_company = None
    try:
        result = migrate(source)
        assert result["workspace"]["reports"] == 1
        assert migrate(source)["company"] == {"already_imported": True}
        pg_workspace = WorkspaceStore(source)
        pg_company = CompanyStore(source / "data" / "single-company")
        assert pg_workspace.read("reports", "preserved-report")["markdown"] == "Keep this content"
        assert pg_workspace.get("questionnaire") == {"completed": True}
        assert Directory(pg_company).search("aapl")["items"][0]["security_id"] == identity
        assert pg_company.latest_dataset("test", "NVDA")["payload"] == {"value": 1}
        assert pg_company.record_fetch("test", {}, {}) > fetch
        workspace.put("reports", {"id": "new-local-report", "markdown": "New source"})
        with pytest.raises(RuntimeError, match="already contains"):
            import_store(pg_workspace)
        assert pg_workspace.read("reports", "preserved-report")
    finally:
        if pg_workspace:
            pg_workspace.database.close()
        if pg_company:
            pg_company.database.close()
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
