import json

import httpx
import pytest
from fastapi.testclient import TestClient

from investment_assistant.web.app import create_app
from investment_assistant.web.login import COOKIE, VERIFY_URL, Login

ORIGIN = "https://equitysift.online"


@pytest.fixture
def sign_in(tmp_path, monkeypatch):
    for name, value in {
        "LOGIN_ENABLED": "true",
        "LOGIN_HOST": "equitysift.online",
        "RECAPTCHA_SITE_KEY": "fake-site-key",
        "RECAPTCHA_SECRET_KEY": "fake-secret-key",
        "SESSION_SECRET": "local-signing-secret-for-tests-only",
    }.items():
        monkeypatch.setenv("EQUITYSIFT_" + name, value)
    monkeypatch.setenv("FIELDNOTE_ALLOWED_HOSTS", "equitysift.online")
    monkeypatch.setenv("EQUITYSIFT_MAGIC_ENABLED", "true")
    monkeypatch.setenv("RESEND_API_KEY", "test-only")
    redeemed = set()
    sent = []
    async_client = httpx.AsyncClient

    def upstream(request):
        if str(request.url) == VERIFY_URL:
            assert b"secret=fake-secret-key" in request.content
            token = request.content.split(b"response=")[1]
            if token == b"outage":
                raise httpx.ConnectTimeout("verification timeout")
            if token in redeemed:
                return httpx.Response(200, json={
                    "success": False, "error-codes": ["timeout-or-duplicate"],
                })
            if token == b"invalid":
                return httpx.Response(200, json={"success": False})
            redeemed.add(token)
            host = "wrong.example" if token == b"wrong-host" else "equitysift.online"
            return httpx.Response(200, json={"success": True, "hostname": host})
        from investment_assistant.web.magic import API
        if str(request.url) == API:
            assert request.headers["Authorization"] == "Bearer test-only"
            message = json.loads(request.content)
            assert message["from"] == "EquitySift <login@equitysift.online>"
            if message["to"] == ["fail@example.com"]:
                return httpx.Response(403)
            sent.append(message["text"].splitlines()[1])
            return httpx.Response(200, json={"id": "test"})

        pytest.fail("Unexpected upstream request")

    def with_transport(**options):
        return async_client(transport=httpx.MockTransport(upstream), **options)

    monkeypatch.setattr(httpx, "AsyncClient", with_transport)
    from test_web_workspace import FakeReasoner, research_factory
    app = create_app(tmp_path, research_factory=research_factory(tmp_path),
                     reasoner_factory=lambda *args: FakeReasoner())
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        client.sent = sent
        yield client, redeemed


def submit(client, token=""):
    return magic_submit(client, action="email", email="user@example.com",
                        **{"g-recaptcha-response": token})


def test_no_password_or_legacy_session(sign_in):
    from itsdangerous import URLSafeTimedSerializer

    client, _ = sign_in
    page = client.get("/login?password=1")
    assert "Send magic link" in page.text and "password" not in page.text.lower()
    assert magic_submit(client, username="legacy", password="test").status_code == 400
    signer = URLSafeTimedSerializer("local-signing-secret-for-tests-only", salt="equitysift-login")
    client.cookies.set(COOKIE, signer.dumps("workspace"))
    assert client.get("/history").status_code == 303


def test_login_flow_and_existing_routes(sign_in):
    client, _ = sign_in
    protected = client.get("/research/NVDA", auth=("fieldnote", "password"))
    assert protected.status_code == 303
    assert protected.headers["location"].startswith("/login?")
    page = client.get(protected.headers["location"])
    assert page.text.index('type="email"') < page.text.index("g-recaptcha")
    assert page.text.index("g-recaptcha") < page.text.index('type="submit"')
    assert "fake-secret-key" not in page.text
    assert "fake-site-key" in page.text
    assert "www.google.com" in page.headers["content-security-policy"]
    assert client.get("/static/login.css").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.post("/api/onboarding", json={}).status_code == 403
    no_origin = client.post("/login", data={"g-recaptcha-response": "good"})
    assert no_origin.status_code == 403
    assert submit(client, "good").status_code == 200
    success = magic_submit(client, action="confirm", ticket=client.sent[0].split("#")[1])
    assert success.status_code == 303
    assert success.headers["location"] == "/"
    session = next(value for value in success.headers.get_list("set-cookie")
                   if value.startswith(COOKIE + "="))
    assert "Secure" in session and "HttpOnly" in session
    assert client.get("/research/NVDA").headers["location"] == "/onboarding"
    assert "www.google.com" not in client.get("/onboarding").headers["content-security-policy"]


def test_rejections_and_provider_outage(sign_in):
    client, redeemed = sign_in
    assert submit(client).status_code == 400
    assert submit(client, "invalid").status_code == 400
    assert submit(client, "wrong-host").status_code == 400
    assert submit(client, "spent").status_code == 200
    assert b"spent" in redeemed
    assert submit(client, "spent").status_code == 400
    outage = submit(client, "outage")
    assert outage.status_code == 503
    assert "reload and try again" in outage.text
    assert COOKIE not in client.cookies


def test_rate_limit_uses_the_connection_address(sign_in):
    client, redeemed = sign_in
    for index in range(45):
        assert client.post("/login", headers={
            "Origin": ORIGIN, "X-Forwarded-For": f"192.0.2.{index}",
        }, data={"g-recaptcha-response": ""}).status_code == 400
    limited = submit(client, "good")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"
    assert not redeemed


def test_proxy_header_keeps_application_closed_when_login_is_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("EQUITYSIFT_LOGIN_ENABLED", raising=False)
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/history", headers={"X-EquitySift-Require-Login": "1"}).status_code == 503
        assert client.get("/history").status_code == 200


def test_hosted_login_rejects_google_test_keys(monkeypatch):
    monkeypatch.setenv("EQUITYSIFT_LOGIN_ENABLED", "true")
    monkeypatch.setenv("EQUITYSIFT_LOGIN_HOST", "equitysift.online")
    monkeypatch.setenv("EQUITYSIFT_RECAPTCHA_SITE_KEY", "6LeIxAcT-example")
    monkeypatch.setenv("EQUITYSIFT_RECAPTCHA_SECRET_KEY", "fake-secret")
    monkeypatch.setenv("EQUITYSIFT_SESSION_SECRET", "local-signing-secret-for-tests-only")
    with pytest.raises(RuntimeError, match="test keys"):
        Login.from_environment()


@pytest.fixture
def email_login(monkeypatch, request):
    monkeypatch.setenv("EQUITYSIFT_MAGIC_ENABLED", "true")
    monkeypatch.setenv("RESEND_API_KEY", "test-only")
    client, _ = request.getfixturevalue("sign_in")
    yield client, client.sent


def magic_submit(client, **data):
    return client.post("/login", headers={"Origin": ORIGIN}, data=data)


def issue(client, email):
    return magic_submit(client, action="email", email=email, **{"g-recaptcha-response": email})


def test_private_accounts(email_login):
    client, sent = email_login
    client.app.state.store.set("questionnaire", {"completed": True})
    assert "Send magic link" in client.get("/login").text
    assert magic_submit(client, action="email", email="a@example.com").status_code == 400
    assert issue(client, "a@example.com").status_code == 200
    assert issue(client, "A@example.com").status_code == 429
    link, ticket = sent[0].split("#")
    assert link == ORIGIN + "/login?confirm=1"
    assert "Confirm sign-in" in client.get(link).text
    assert COOKIE not in client.cookies
    assert client.post("/login", data={"action": "confirm", "ticket": ticket}).status_code == 403
    assert magic_submit(client, action="confirm", ticket=ticket).status_code == 303
    assert magic_submit(client, action="confirm", ticket=ticket).status_code == 400
    assert client.get("/").headers["location"] == "/onboarding"
    headers = {"Origin": ORIGIN, "x-csrf-token": client.cookies["workspace_csrf"]}
    assert client.post("/api/onboarding", json={"action": "skip"}, headers=headers).status_code == 200
    assert client.post("/api/generate/test", json={}, headers=headers).status_code == 404
    assert client.get("/").status_code == 200
    magic_submit(client, action="logout")
    assert COOKIE not in client.cookies
    issue(client, "b@example.com")
    magic_submit(client, action="confirm", ticket=sent[-1].split("#")[1])
    assert client.get("/").headers["location"] == "/onboarding"
    assert client.post("/api/onboarding", json={"action": "skip"}, headers=headers).status_code == 403


def test_link_limits_and_expiry(email_login, monkeypatch):
    from investment_assistant.web.magic import Magic
    client, _sent = email_login
    assert issue(client, "fail@example.com").status_code == 503
    links = Magic(client.app.state.store, "equitysift.online")
    clock = [10000]
    monkeypatch.setattr("investment_assistant.web.magic.time", type("Clock", (), {"time": lambda: clock[0]}))
    first = links.issue("a@example.com", "ip")
    clock[0] += 60
    second = links.issue("a@example.com", "ip")
    assert not links.consume(first)
    clock[0] += 600
    assert not links.consume(second)
    for _ in range(3):
        assert links.issue("a@example.com", "ip")
        clock[0] += 60
    assert not links.issue("a@example.com", "ip")
    for i in range(14):
        assert links.issue(f"{i}@example.com", "ip")
    assert not links.issue("last@example.com", "ip")


def test_tenant_data_and_repeat_login(email_login):
    from investment_assistant.web.accounts import PrivateStore
    from investment_assistant.web.magic import Magic

    client, _ = email_login
    legacy = client.app.state.store
    links = Magic(legacy, "equitysift.online")
    first = links.consume(links.issue("one@example.com", "ip"))
    other = links.consume(links.issue("two@example.com", "ip"))
    a, b = PrivateStore(legacy, first), PrivateStore(legacy, other)
    assert a.root != b.root and a.root != legacy.root
    for store, value in [(legacy, "old"), (a, "one"), (b, "two")]:
        store.put("reports", {"id": "same", "title": value})
        store.save_note("same", "risk", value, True)
        store.set("equity-lens-saved", [value])
    with legacy.connection() as db:
        db.execute("DELETE FROM login_requests")
    again = PrivateStore(legacy, links.consume(links.issue("one@example.com", "ip")))
    assert again.read("reports", "same")["title"] == "one"
    assert [n["text"] for n in again.all("notes")] == ["one"]
    assert again.get("equity-lens-saved") == ["one"]
    assert legacy.read("reports", "same")["title"] == "old"


def test_email_generation_is_private_and_idempotent(email_login):
    import time

    client, sent = email_login
    previous = []
    for address in ("one@example.com", "two@example.com"):
        assert issue(client, address).status_code == 200
        ticket = sent[-1].split("#")[1]
        assert magic_submit(client, action="confirm", ticket=ticket).status_code == 303
        client.get("/onboarding")
        headers = {"Origin": ORIGIN, "x-csrf-token": client.cookies["workspace_csrf"]}

        def post(url, headers=headers, **data):
            return client.post(url, headers=headers, json=data)

        assert post("/api/onboarding", action="skip").status_code == 200
        for generate, job_url, report_url in previous:
            assert post(generate, confirm_paid=True).status_code == 404
            assert client.get(job_url).status_code == 404
            assert client.get(report_url).status_code == 404
        prepared = post("/api/prepare/SPCX", preset="beginner").json()
        assert 'id="generate-form"' in client.get(prepared["url"]).text
        generate = "/api/generate/" + prepared["id"]
        assert post(generate).status_code == 422
        submitted = post(generate, confirm_paid=True).json()
        assert submitted["created"]
        job_url = "/api/jobs/" + submitted["job"]["id"]
        assert post(generate, confirm_paid=True).json()["created"] is False
        for _ in range(150):
            job = client.get(job_url).json()
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(.02)
        assert job["status"] == "completed", job
        report_url = "/reports/" + job["report_id"]
        assert client.get(report_url).status_code == 200
        previous.append((generate, job_url, report_url))
        magic_submit(client, action="logout")
    assert not client.app.state.store.all("jobs")
    assert not client.app.state.store.all("reports")


def test_private_generation_limits_and_recovery(email_login, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from investment_assistant.web.accounts import (
        DailyLimitReached,
        PrivateStore,
        recover_private_jobs,
    )
    from investment_assistant.web.magic import Magic

    store = email_login[0].app.state.store
    monkeypatch.setenv("EQUITYSIFT_DAILY_REPORTS_PER_USER", "1")
    monkeypatch.setenv("EQUITYSIFT_DAILY_REPORTS_TOTAL", "2")
    links = Magic(store, "equitysift.online")
    a, b, c = [PrivateStore(store, links.consume(links.issue(f"{i}@example.com", "ip")))
               for i in range(3)]
    prep = {"id": "p", "fingerprint": "same", "ticker": "NVDA"}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: a.claim(prep), range(8)))
    assert sum(created for _, created in results) == 1
    assert b.claim(prep)[1]
    with pytest.raises(DailyLimitReached):
        c.claim(prep)
    monkeypatch.setenv("EQUITYSIFT_DAILY_REPORTS_TOTAL", "3")
    with pytest.raises(DailyLimitReached):
        a.claim({**prep, "fingerprint": "other"})
    recover_private_jobs(store)
    job, created = a.claim(prep)
    assert not created and job["status"] == "interrupted"
    with store.connection() as db:
        db.execute("UPDATE private_items SET created='2000-01-01' WHERE kind='jobs'")
    assert a.claim({**prep, "fingerprint": "other"})[1]


def test_native_forms_preserve_origin_and_reject_foreign_posts(sign_in):
    client, redeemed = sign_in
    for path in ("/login", "/login?confirm=1"):
        assert client.get(path).headers["referrer-policy"] == "same-origin"
    for origin in ("null", "https://other.example"):
        for action in ("email", "confirm", "logout"):
            response = client.post("/login", headers={"Origin": origin},
                                   data={"action": action, "g-recaptcha-response": "valid"})
            assert response.status_code == 403
    assert not redeemed and not client.sent
    assert submit(client, "valid").status_code == 200
    ticket = client.sent[0].split("#")[1]
    assert magic_submit(client, action="confirm", ticket=ticket).status_code == 303
    assert client.get("/onboarding").headers["referrer-policy"] == "same-origin"
    assert magic_submit(client, action="logout").status_code == 303
    assert COOKIE not in client.cookies


def test_privacy_controls(email_login):
    client, sent = email_login
    assert issue(client, "privacy@example.com").status_code == 200
    ticket = sent[-1].split("#")[1]
    assert magic_submit(client, action="confirm", ticket=ticket).status_code == 303
    old = client.cookies[COOKIE]
    client.get("/onboarding")
    headers = {"Origin": ORIGIN, "x-csrf-token": client.cookies["workspace_csrf"]}
    def post(path, **kw):
        return client.post("/api/"+path, headers=headers, json=kw)
    assert post("onboarding", action="complete", answers={"goal":"Learning"}).is_success
    assert post("company-preferences", key="equity-lens-saved", data=["NVDA"]).is_success
    assert '"ai_opt_in":false' in client.get("/api/account/export").text
    def context():
        return client.get("/api/profile/NVDA").json()["effective"]["shared_answers"]
    assert context() == {}
    assert post("onboarding", action="complete", answers={"goal":"Learning"}, personalise=True).is_success
    assert context() == {"goal": "Learning"}
    assert post("onboarding", action="skip").is_success
    assert context() == {}
    directory = post("securities/search")
    sid = directory.json()["items"][0]["security_id"]
    result = post("securities/search", filter="saved", saved=[sid])
    assert [item["security_id"] for item in result.json()["items"]] == [sid]
    assert not result.request.url.query
    assert post("securities/search", filter="saved").json()["items"] == []
    assert post("securities/search", saved=[sid] * 201).status_code == 422
    assert client.post("/api/securities/search", json={}).status_code == 403
    assert post("account/delete", confirm="NO").status_code == 403
    assert post("account/delete", confirm="DELETE").is_success
    client.cookies.set(COOKIE, old)
    assert client.get("/profile").status_code != 200
    with client.app.state.store.connection() as db:
        assert not db.execute("SELECT id FROM email_accounts").fetchall()
        assert not db.execute("SELECT id FROM private_items").fetchall()
