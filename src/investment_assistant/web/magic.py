"""One-time login tickets. Only the recipient's URL fragment carries the secret."""
import hashlib
import logging
import os
import re
import secrets
import time

import httpx

from .accounts import account_for

API = "https://api.resend.com/emails"
EMAIL = re.compile(r"[a-z0-9_+'%-]+(?:[.][a-z0-9_+'%-]+)*@[a-z0-9-]+(?:[.][a-z0-9-]+)+")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Magic:
    def __init__(self, store, hostname):
        self.store = store
        self.key = os.environ.get("RESEND_API_KEY", "").strip()
        self.origin = "https://" + hostname
        if not self.key or hostname != "equitysift.online":
            raise RuntimeError("Check the Resend key and canonical EquitySift login host.")
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS email_accounts(address TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL);
                CREATE TABLE IF NOT EXISTS login_requests(address TEXT, client TEXT, issued BIGINT);
                CREATE INDEX IF NOT EXISTS login_issued ON login_requests(issued);
                CREATE TABLE IF NOT EXISTS login_links(address TEXT PRIMARY KEY, token TEXT UNIQUE, expires BIGINT);
                CREATE TABLE IF NOT EXISTS private_items(owner TEXT REFERENCES email_accounts(id),
                    kind TEXT, id TEXT, value TEXT, created TEXT, PRIMARY KEY(owner,kind,id));
            """)

    def issue(self, email, ip):
        address, client = digest(email), digest(ip)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            db.execute("DELETE FROM login_requests WHERE issued<=?", (now - 3600,))
            db.execute("DELETE FROM login_links WHERE expires<=?", (now,))
            count, latest = db.execute("SELECT count(*),max(issued) FROM login_requests WHERE address=?",
                                       (address,)).fetchone()
            attempts = db.execute("SELECT count(*) FROM login_requests WHERE client=?", (client,)).fetchone()[0]
            if attempts >= 20:
                return None
            db.execute("INSERT INTO login_requests VALUES (?,?,?)", (address, client, now))
            if count >= 5 or (latest and latest > now - 60):
                return None
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO login_links VALUES (?,?,?) ON CONFLICT(address) DO UPDATE SET "
                       "token=excluded.token,expires=excluded.expires", (address, digest(token), now + 600))
        return token

    def consume(self, token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return None
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("DELETE FROM login_links WHERE token=? AND expires>? RETURNING address",
                             (digest(token), int(time.time()))).fetchone()
            return account_for(db, row[0]) if row else None

    async def send(self, email, token):
        url = self.origin + "/login?confirm=1#" + token
        note = ("This link expires in 10 minutes and works once. If you didn't request it, "
                "ignore this email. Never share this link.")
        message = {
            "from": "EquitySift <login@equitysift.online>", "to": [email],
            "subject": "Your EquitySift sign-in link",
            "text": f"Sign in to EquitySift\n{url}\n\n{note}",
            "html": ('<main style="font:16px Arial;color:#14294a;background:white;padding:24px">'
                     '<strong style="color:#175bcc">EquitySift</strong><h2>Sign in to your account</h2>'
                     '<p>You requested a secure link to your EquitySift workspace.</p>'
                     f'<a href="{url}" style="display:inline-block;background:#175bcc;color:white;'
                     'padding:14px 20px;border-radius:6px">Sign in to EquitySift</a>'
                     f'<p>{note}</p><small>EquitySift | equitysift.online</small></main>'),
        }
        try:
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.post(API, json=message, headers={
                    "Authorization": "Bearer " + self.key, "User-Agent": "EquitySift/1.0"})
                response.raise_for_status()
                if response.json().get("id"):
                    return True
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        logging.getLogger(__name__).warning("Resend did not confirm login email delivery")
        with self.store.connection() as db:
            db.execute("DELETE FROM login_links WHERE token=?", (digest(token),))
        return False
