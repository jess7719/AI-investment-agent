"""Account-scoped state. Legacy tables remain exclusive to password sessions."""
import json
from uuid import uuid4

from .store import WorkspaceStore, digest, now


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
        raise PermissionError("Paid generation is disabled for email accounts.")

    def update_job(self, job, **changes):
        raise PermissionError("Paid generation is disabled for email accounts.")

    def import_reports(self):
        # Never import the operator's CLI reports.
        pass


def account_for(db, address):
    db.execute("INSERT INTO email_accounts(address,id) VALUES (?,?) ON CONFLICT(address) DO NOTHING",
               (address, uuid4().hex))
    return db.execute("SELECT id FROM email_accounts WHERE address=?", (address,)).fetchone()[0]
