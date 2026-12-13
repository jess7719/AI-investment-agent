"""Account-scoped state. Legacy tables remain exclusive to password sessions."""
import json
import os
from uuid import uuid4

from .store import WorkspaceStore, digest, now


class DailyLimitReached(Exception):
    """No new paid job may start until the next UTC day."""


class PrivateStore(WorkspaceStore):
    def __init__(self, parent, owner):
        self.database = parent.database
        self.owner = owner
        self.root = parent.root / "profiles" / "accounts" / owner

    def read(self, table, identity):
        with self.connection() as db:
            row = db.execute("SELECT value FROM private_items WHERE owner=? AND kind=? AND id=?",
                             (self.owner, table, identity)).fetchone()
        return json.loads(row[0]) if row else None

    def all(self, table):
        with self.connection() as db:
            rows = db.execute("SELECT value FROM private_items WHERE owner=? AND kind=? "
                              "ORDER BY created DESC", (self.owner, table)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def _write(self, db, kind, identity, value):
        db.execute("INSERT INTO private_items(owner,kind,id,value,created) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(owner,kind,id) DO UPDATE SET value=excluded.value",
                   (self.owner, kind, identity, json.dumps(value), now()))

    def get(self, key, default=None):
        value = self.read("settings", key)
        return default if value is None else value

    def set(self, key, value):
        with self.connection() as db:
            self._write(db, "settings", key, value)

    def put(self, table, value):
        with self.connection() as db:
            self._write(db, table, value["id"], value)

    def save_note(self, report_id, section, text, included):
        note = {"id": digest([report_id, section]), "report_id": report_id, "section": section,
                    "text": text, "included": included, "updated_at": now()}
        self.put("notes", note)
        return note

    def claim(self, preparation):
        # One durable job per account and evidence fingerprint, even on concurrent clicks.
        identity = digest([self.owner, preparation["fingerprint"]])
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM private_items WHERE owner=? AND kind='jobs' AND id=?",
                             (self.owner, identity)).fetchone()
            if row:
                return json.loads(row[0]), False
            # Count reservations under the same lock, including interrupted attempts.
            created = now()
            total, personal = db.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN owner=? THEN 1 END) FROM private_items "
                "WHERE kind='jobs' AND created>=?", (self.owner, created[:10])
            ).fetchone()
            if (personal >= int(os.getenv("EQUITYSIFT_DAILY_REPORTS_PER_USER", "3"))
                    or total >= int(os.getenv("EQUITYSIFT_DAILY_REPORTS_TOTAL", "30"))):
                raise DailyLimitReached
            job = {"id": identity, "preparation_id": preparation["id"],
                   "fingerprint": preparation["fingerprint"], "ticker": preparation["ticker"],
                   "status": "queued", "created_at": created, "message": "Waiting to generate."}
            self._write(db, "jobs", identity, job)
            return job, True

    def update_job(self, job, **changes):
        updated = {**job, **changes, "updated_at": now()}
        with self.connection() as db:
            result = db.execute("UPDATE private_items SET value=? WHERE owner=? AND kind='jobs' AND id=?",
                                (json.dumps(updated), self.owner, job["id"]))
            if result.rowcount != 1:
                raise LookupError("Job unavailable in this account.")
        return updated

    def import_reports(self):
        # Never import the operator's CLI reports.
        pass


def account_for(db, address):
    db.execute("INSERT INTO email_accounts(address,id) VALUES (?,?) ON CONFLICT(address) DO NOTHING",
               (address, uuid4().hex))
    return db.execute("SELECT id FROM email_accounts WHERE address=?", (address,)).fetchone()[0]


def recover_private_jobs(store):
    """Single worker startup. Never automatically repeat a potentially billed request."""
    with store.connection() as db:
        owners = db.execute("SELECT DISTINCT owner FROM private_items WHERE kind='jobs'").fetchall()
    for owner in owners:
        PrivateStore(store, owner[0]).recover_jobs()


def erase_workspace(store):
    """Serialize with job claims. A signed cookie alone cannot recreate this ID."""
    import shutil

    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT address FROM email_accounts WHERE id=?", (store.owner,)).fetchone()
        if not row:
            raise LookupError("Account unavailable")
        jobs = db.execute("SELECT value FROM private_items WHERE owner=? AND kind='jobs'",
                          (store.owner,)).fetchall()
        if any(json.loads(job[0])["status"] in {"queued", "running"} for job in jobs):
            raise ValueError("Wait for report generation to finish.")
        if store.root.exists():
            shutil.rmtree(store.root)
        db.execute("DELETE FROM private_items WHERE owner=?", (store.owner,))
        db.execute("DELETE FROM login_links WHERE address=?", (row[0],))
        db.execute("DELETE FROM login_requests WHERE address=?", (row[0],))
        db.execute("DELETE FROM email_accounts WHERE id=?", (store.owner,))
