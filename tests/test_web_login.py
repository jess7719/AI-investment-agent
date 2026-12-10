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
    redeemed = set()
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
        assert str(request.url) == "http://127.0.0.1:8001/"
        return httpx.Response(200 if request.headers["Authorization"] ==
                              "Basic ZmllbGRub3RlOnBhc3N3b3Jk" else 401)

    def with_transport(**options):
        return async_client(transport=httpx.MockTransport(upstream), **options)

    monkeypatch.setattr(httpx, "AsyncClient", with_transport)
    with TestClient(create_app(tmp_path), base_url=ORIGIN, follow_redirects=False) as client:
        yield client, redeemed


def submit(client, token="", password="password", destination="/research/NVDA"):
    return client.post("/login", headers={"Origin": ORIGIN}, data={
        "g-recaptcha-response": token, "username": "fieldnote",
        "password": password, "next": destination,
    })


def test_login_flow_and_existing_routes(sign_in):
    client, _ = sign_in
    protected = client.get("/research/NVDA", auth=("fieldnote", "password"))
    assert protected.status_code == 303
    assert protected.headers["location"].startswith("/login?")
    page = client.get(protected.headers["location"])
    assert page.text.index('type="password"') < page.text.index("g-recaptcha")
    assert page.text.index("g-recaptcha") < page.text.index('type="submit"')
    assert "fake-secret-key" not in page.text
    assert "fake-site-key" in page.text
    assert "www.google.com" in page.headers["content-security-policy"]
    assert client.get("/static/login.css").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.post("/api/onboarding", json={}).status_code == 403
    no_origin = client.post("/login", data={"g-recaptcha-response": "good"})
    assert no_origin.status_code == 403
    success = submit(client, "good")
    assert success.status_code == 303
    assert success.headers["location"] == "/research/NVDA"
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
    assert submit(client, "spent", password="wrong").status_code == 401
    assert b"spent" in redeemed
    assert submit(client, "spent").status_code == 400
    outage = submit(client, "outage")
    assert outage.status_code == 503
    assert "reload and try again" in outage.text
    assert COOKIE not in client.cookies
    assert submit(client, "new", destination="//example.org").headers["location"] == "/"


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
