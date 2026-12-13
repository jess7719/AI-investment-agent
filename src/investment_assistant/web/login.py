"""Browser sign-in backed by the existing Nginx password file."""

import base64
import os
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import Request
from fastapi.responses import RedirectResponse, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.concurrency import run_in_threadpool

from .magic import EMAIL, Magic

COOKIE = "__Host-equitysift_session"
SESSION_AGE = 8 * 60 * 60
VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
PASSWORD_URL = "http://127.0.0.1:8001/"
RETRY = "Verification is temporarily unavailable. Please reload and try again."


def return_path(value: str) -> str:
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return "/"
    try:
        parts = urlsplit(value)
    except ValueError:
        return "/"
    return "/" if parts.netloc or parts.path == "/login" else value


class Login:
    def __init__(self, hostname, site_key, secret_key, signing_key):
        self.hostname = hostname
        self.site_key = site_key
        self.secret_key = secret_key
        self.sessions = URLSafeTimedSerializer(signing_key, salt="equitysift-login")
        self.attempts = {}
        self.magic = None

    @classmethod
    def from_environment(cls, store=None):
        enabled = os.getenv("EQUITYSIFT_MAGIC_ENABLED", "").lower() == "true"
        if os.getenv("EQUITYSIFT_LOGIN_ENABLED", "").lower() != "true":
            if enabled:
                raise RuntimeError("Enable hosted login before email authentication.")
            return None
        hostname, site_key, secret_key, signing_key = (
            os.getenv("EQUITYSIFT_" + name, "").strip()
            for name in ("LOGIN_HOST", "RECAPTCHA_SITE_KEY", "RECAPTCHA_SECRET_KEY",
                         "SESSION_SECRET")
        )
        if not (hostname and site_key and secret_key and len(signing_key) >= 32):
            raise RuntimeError("EquitySift login configuration is incomplete.")
        # Google's published v2 test keys always pass verification.
        if site_key.startswith("6LeIxAcT") or secret_key.startswith("6LeIxAcT"):
            raise RuntimeError("reCAPTCHA test keys cannot be used by the hosted login.")
        login = cls(hostname.lower(), site_key, secret_key, signing_key)
        if enabled:
            login.magic = Magic(store, login.hostname)
        return login

    def identity(self, request):
        try:
            value = self.sessions.loads(request.cookies.get(COOKIE, ""), max_age=SESSION_AGE)
            if value == "workspace" or (self.magic and isinstance(value, str)
                                        and re.fullmatch("[0-9a-f]{32}", value)):
                return value
        except BadData:
            return None

    def session_valid(self, request):
        return bool(self.identity(request))

    def permit(self, ip):
        # One Uvicorn worker. Count every submission before contacting either verifier.
        now = int(time.monotonic())
        if len(self.attempts) >= 4096:
            self.attempts = {
                key: entry for key, entry in self.attempts.items() if entry[0] > now
            }
        until, count = self.attempts.get(ip, (0, 0))
        if until <= now:
            if ip not in self.attempts and len(self.attempts) >= 4096:
                return False
            until, count = now + 60, 0
        if count >= 45:
            return False
        self.attempts[ip] = (until, count + 1)
        return True

    async def verify(self, token):
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            response = await client.post(VERIFY_URL, data={
                "secret": self.secret_key, "response": token,
            })
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict) or type(result.get("success")) is not bool:
            raise ValueError("Invalid verification response")
        errors = result.get("error-codes", [])
        if any(error in errors for error in (
            "missing-input-secret", "invalid-input-secret", "bad-request", "internal-error"
        )):
            raise ValueError("Verification service error")
        return result["success"] and result.get("hostname") == self.hostname

    async def password_valid(self, username, password):
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.get(PASSWORD_URL, headers={
                "Authorization": f"Basic {credentials}",
            })
        if response.status_code not in (200, 401):
            raise ValueError("Invalid password verifier response")
        return response.status_code == 200

    def page(self, request, templates, destination, message="", status=200):
        nonce = secrets.token_urlsafe(24)
        response = templates.TemplateResponse(request=request, name="login.html", context={
            "site_key": self.site_key, "destination": destination, "message": message,
            "nonce": nonce, "magic": bool(self.magic),
            "confirm": bool(self.magic and request.method == "GET" and "confirm" in request.query_params),
            "email_mode": bool(self.magic and "password" not in request.query_params),
        }, status_code=status)
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{nonce}' 'strict-dynamic' "
            "https://www.google.com/recaptcha/ https://www.gstatic.com/recaptcha/; "
            "frame-src https://www.google.com/recaptcha/ https://recaptcha.google.com/recaptcha/; "
            "connect-src https://www.google.com/recaptcha/; style-src 'self'; "
            "img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if status == 429:
            response.headers["Retry-After"] = "60"
        return response

    async def handle(self, request: Request, templates):
        origin = f"https://{self.hostname}"
        if request.url.hostname != self.hostname or request.url.scheme != "https":
            if request.method in ("GET", "HEAD"):
                return RedirectResponse(origin + request.url.path + (
                    "?" + request.url.query if request.url.query else ""
                ), status_code=303)
            return Response(status_code=403)
        destination = return_path(request.query_params.get("next", "/"))
        if request.method in ("GET", "HEAD"):
            if self.session_valid(request) and "confirm" not in request.query_params:
                return RedirectResponse(destination, status_code=303)
            return self.page(request, templates, destination)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "GET, HEAD, POST"})
        if request.headers.get("origin") != origin:
            return self.page(request, templates, destination, "Reload and try signing in again.", 403)
        if not self.permit(request.client.host if request.client else ""):
            return self.page(request, templates, destination, "Too many attempts. Try again in a minute.", 429)
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return Response(status_code=415)
        payload = bytearray()
        async for chunk in request.stream():
            payload.extend(chunk)
            if len(payload) > 16384:
                return Response(status_code=413)
        try:
            form = parse_qs(payload.decode(), max_num_fields=8, keep_blank_values=True)
        except (UnicodeError, ValueError):
            return Response(status_code=400)
        destination = return_path(form.get("next", ["/"])[0])
        action = form.get("action", [""])[0]
        if action == "logout":
            response = RedirectResponse("/login", status_code=303)
            response.delete_cookie(COOKIE, secure=True, httponly=True)
            return response
        if self.magic and action == "confirm":
            owner = await run_in_threadpool(self.magic.consume, form.get("ticket", [""])[0])
            if owner:
                return self.signed_in("/", owner)
            return self.page(request, templates, "/", "This link is invalid or expired. Request another.", 400)
        token = form.get("g-recaptcha-response", [""])[0]
        if not token or len(token) > 8192:
            return self.page(request, templates, destination, "Complete the verification and try again.", 400)
        try:
            if not await self.verify(token):
                return self.page(request, templates, destination, "Verification failed or expired. Please try again.", 400)
        except (httpx.HTTPError, ValueError, TypeError):
            return self.page(request, templates, destination, RETRY, 503)
        if self.magic and action == "email":
            email = form.get("email", [""])[0].strip().lower()
            if len(email) > 254 or not EMAIL.fullmatch(email):
                return self.page(request, templates, "/", "Enter a valid email address.", 400)
            ticket = await run_in_threadpool(self.magic.issue, email, request.client.host if request.client else "")
            if not ticket:
                return self.page(request, templates, "/", "Please wait before requesting another link.", 429)
            if not await self.magic.send(email, ticket):
                return self.page(request, templates, "/", "Email is temporarily unavailable. Try again later.", 503)
            return self.page(request, templates, "/", "Check your email. Your link expires in 10 minutes.")
        username = form.get("username", [""])[0]
        password = form.get("password", [""])[0]
        try:
            valid = (
                bool(username and password) and ":" not in username
                and len(username) <= 256 and len(password) <= 1024
                and await self.password_valid(username, password)
            )
        except (httpx.HTTPError, ValueError):
            return self.page(request, templates, destination, "Sign-in is temporarily unavailable. Please try again.", 503)
        if not valid:
            return self.page(request, templates, destination, "Incorrect username or password.", 401)
        return self.signed_in(destination, "workspace")

    def signed_in(self, destination, identity):
        response = RedirectResponse(destination, status_code=303)
        response.set_cookie(COOKIE, self.sessions.dumps(identity), max_age=SESSION_AGE,
                            secure=True, httponly=True, samesite="lax", path="/")
        return response

    async def protect(self, request, call_next, templates):
        path = request.url.path
        if path == "/login":
            return await self.handle(request, templates)
        if path == "/healthz" or path.startswith("/static/") or self.session_valid(request):
            return await call_next(request)
        if request.method not in ("GET", "HEAD"):
            return Response(status_code=401, headers={"Cache-Control": "no-store"})
        destination = path + ("?" + request.url.query if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": destination}), status_code=303,
                                headers={"Cache-Control": "no-store"})
