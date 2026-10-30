"""Use synthetic data only; no production or local personal ledger access."""
import json
import time
import base64
import hashlib
import secrets
from datetime import date, datetime
from types import SimpleNamespace

import anyio
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from personal_finance.web.db import Base
pytest.importorskip("mcp")
from personal_finance.web.mcp_server import build_mcp
from personal_finance.web.mcp_oauth import GoogleOAuthBridge, MCPSettings, build_http_app, connection_router, digest
from personal_finance.web.models import Account, BudgetSetting, Category, HistoricalReport, MCPOAuthRecord, MCPWriteAudit, Transaction, User, YearClose
from personal_finance.web.services.mcp_ledger import LedgerTools

CONFIG = MCPSettings("https://finance.example.com/mcp", "finance-chatgpt", "x" * 48,
                     "https://chatgpt.com/connector_platform_oauth_redirect", ("owner@example.com",))


@pytest.fixture
def ledger():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(User(id=1, email="owner@example.com", name="Test owner", google_sub="owner-subject"))
        db.add(Account(id=1, name="Test account", slug="test"))
        db.add_all([Category(id=1, name="Groceries"), Category(id=2, name="Transfer"),
                    Category(id=3, name="Business Expense"), Category(id=4, name="Inactive", is_active=False)])
        db.add(BudgetSetting(category_id=1, monthly_budget=100))
        for i, category, amount in [(1, 1, -25), (2, 2, -40), (3, 3, -10)]:
            db.add(Transaction(id=i, fingerprint=f"test-{i}", year=2026, posted_at=datetime(2026, 4, i, 23, 59),
                               amount=amount, payee=f"Test {i}", source_file="test.ofx", source_account_label="Test account",
                               account_id=1, category_id=category))
    yield LedgerTools(sessions)
    engine.dispose()


def test_reports_and_pagination(ledger):
    result = ledger.get_report_summary(2026, 4)
    assert result["report"]["total_expenses"] == "25.00"
    assert result["report"]["business_expense"]["net_receivable"] == "10.00"
    assert "transactions" not in result["report"]
    assert "transactions" not in result["report"]["expense_sections"][0]
    assert ledger.get_report_summary(2026)["report"]["total_expenses"] == "25.00"
    first = ledger.list_transactions(date(2026, 4, 1), date(2026, 4, 3), limit=2)
    second = ledger.list_transactions(date(2026, 4, 1), date(2026, 4, 3), after_id=first["next_after_id"])
    assert [t["id"] for t in first["transactions"] + second["transactions"]] == [1, 2, 3]
    assert second["next_after_id"] is None
    assert ledger.list_accounts()["accounts"][0]["ledger_net"] == "-75.00"
    assert ledger.list_transactions(date(2026, 4, 1), date(2026, 4, 3), search="%")['transactions'] == []


def test_archived_reports_are_not_reported_as_zero(ledger):
    with ledger.sessions.begin() as db:
        closed = YearClose(year=2025)
        db.add(closed)
        db.flush()
        db.add(HistoricalReport(year_close_id=closed.id, year=2025, month=4, report_name="April", html="private"))
    report = ledger.get_report_summary(2025, 4)
    assert report["archived"] is True
    assert "report" not in report
    assert len(report["saved_reports"]) == 1
    assert "html" not in json.dumps(report)


def test_writes_are_atomic_idempotent_and_check_stale_values(ledger):
    args = ("owner-subject", "request-0001", 1, 2, 1)
    first = ledger.update_transaction_category(*args)
    assert ledger.update_transaction_category(*args) == first
    with pytest.raises(ValueError, match="different operation"):
        ledger.update_transaction_category("owner-subject", "request-0001", 1, 3, 2)
    with pytest.raises(ValueError, match="changed"):
        ledger.update_transaction_category("owner-subject", "request-0002", 1, 3, 1)
    with pytest.raises(ValueError, match="active category"):
        ledger.update_transaction_category("owner-subject", "request-0003", 1, 4, 2)
    with ledger.sessions() as db:
        assert db.get(Transaction, 1).category_id == 2
        assert db.scalar(select(func.count()).select_from(MCPWriteAudit)) == 1
    budget = ledger.set_budget("owner-subject", "request-0004", 1, "400.00", "100.00")
    assert ledger.set_budget("owner-subject", "request-0004", 1, "400.00", "100.00") == budget
    with pytest.raises(ValueError, match="changed"):
        ledger.set_budget("owner-subject", "request-0005", 1, "500.00", "100.00")
    assert ledger.list_budgets()["budgets"][0]["monthly_budget"] == "400.00"
    assert ledger.set_budget("owner-subject", "request-0006", 2, "0.00", None)["previous_monthly_budget"] is None


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1", "1.234", "10000000000", "nonsense"])
def test_invalid_budget_never_writes(ledger, amount):
    with pytest.raises(ValueError):
        ledger.set_budget("owner-subject", "invalid-budget", 1, amount, "100")
    assert ledger.list_budgets()["budgets"][0]["monthly_budget"] == "100.00"


@pytest.fixture
def signing(ledger):
    provider = GoogleOAuthBridge(CONFIG, ledger.sessions)
    def issue(scope="finance:read finance:write", sub="owner-subject"):
        with ledger.sessions.begin() as db:
            return provider._issue(db, sub, scope.split(), secrets.token_hex(32)).access_token
    return provider, issue


def test_tokens_are_hashed_bound_expiring_and_revocable(ledger, signing):
    provider, issue = signing
    raw = issue()
    assert anyio.run(provider.load_access_token, "invalid") is None
    assert anyio.run(provider.load_access_token, issue(sub="other-user")) is None
    assert anyio.run(provider.load_access_token, raw).subject == "owner-subject"
    with ledger.sessions.begin() as db:
        row = db.get(MCPOAuthRecord, digest(raw))
        assert raw not in row.payload
        data = json.loads(row.payload)
        data["resource"] = "https://other.example.com/mcp"
        row.payload = json.dumps(data)
    assert anyio.run(provider.load_access_token, raw) is None
    raw = issue()
    with ledger.sessions.begin() as db:
        db.get(MCPOAuthRecord, digest(raw)).expires_at = 1
    assert anyio.run(provider.load_access_token, raw) is None
    raw = issue()
    access = anyio.run(provider.load_access_token, raw)
    anyio.run(provider.revoke_token, access)
    assert anyio.run(provider.load_access_token, raw) is None
    raw = issue()
    with ledger.sessions.begin() as db:
        db.get(User, 1).email = "removed@example.com"
    assert anyio.run(provider.load_access_token, raw) is None


def test_http_protocol_auth_scopes_and_tool_calls(ledger, signing):
    verifier, issue = signing
    server = build_mcp(CONFIG, ledger.sessions, verifier)
    with TestClient(build_http_app(server, CONFIG), base_url="https://finance.example.com") as client:
        headers = {"Accept": "application/json, text/event-stream"}
        def rpc(method, params=None, token=None):
            auth = {"Authorization": f"Bearer {token}"} if token else {}
            return client.post("/mcp", headers={**headers, **auth}, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        denied = rpc("tools/list")
        assert denied.status_code == 401
        assert "resource_metadata=" in denied.headers["www-authenticate"]
        assert rpc("tools/list", token=issue(scope="finance:write")).status_code == 403
        assert rpc("tools/list", token=issue(sub="other-user")).status_code == 401
        metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert metadata["resource"] == CONFIG.public_url
        init = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}}, token=issue())
        assert init.status_code == 200
        assert init.json()["result"]["serverInfo"]["name"] == "Personal Finance Ledger"
        tools = rpc("tools/list", token=issue()).json()["result"]["tools"]
        assert len(tools) == 11
        assert next(t for t in tools if t["name"] == "set_budget")["annotations"]["readOnlyHint"] is False
        report = rpc("tools/call", {"name": "get_report_summary", "arguments": {"year": 2026, "month": 4}}, issue())
        assert report.json()["result"]["structuredContent"]["report"]["total_expenses"] == "25.00"
        assert json.loads(report.json()["result"]["content"][0]["text"])["report"]["total_expenses"] == "25.00"
        write = {"name": "set_budget", "arguments": {"request_id": "http-request-1", "category_id": 1,
                 "monthly_budget": "450.00", "expected_monthly_budget": "100.00"}}
        blocked = rpc("tools/call", write, issue(scope="finance:read")).json()["result"]
        assert blocked["isError"] is True
        assert "mcp/www_authenticate" in blocked["_meta"]
        assert ledger.list_budgets()["budgets"][0]["monthly_budget"] == "100.00"
        result = rpc("tools/call", write, issue()).json()["result"]
        assert not result["isError"]
        assert result["structuredContent"]["monthly_budget"] == "450.00"
        invalid = rpc("tools/call", {"name": "get_report_summary", "arguments": {"year": 2026, "month": 13}}, issue())
        assert invalid.json()["result"]["isError"] is True


def test_asset_protocol_scopes_and_calls(ledger, signing):
    verifier, issue = signing
    server = build_mcp(CONFIG, ledger.sessions, verifier)
    with TestClient(build_http_app(server, CONFIG), base_url="https://finance.example.com") as client:
        def call(name, arguments, scope="finance:read finance:write"):
            response = client.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {issue(scope=scope)}"}, json={"jsonrpc": "2.0", "id": 1,
                "method": "tools/call", "params": {"name": name, "arguments": arguments}})
            assert response.status_code == 200
            return response.json()["result"]
        args = {"request_id": "asset-http-create", "name": "Savings", "asset_type": "Cash", "value": "12.34"}
        assert call("create_asset", args, "finance:read")["isError"]
        assert ledger.list_assets()["assets"] == []
        result = call("create_asset", args)
        assert not result["isError"]
        asset = result["structuredContent"]["asset"]
        assert call("create_asset", args)["structuredContent"] == result["structuredContent"]
        assert call("list_assets", {}, "finance:read")["structuredContent"]["assets"] == [asset]
        update = {"request_id": "asset-http-update", "asset_id": asset["id"], "name": "Savings",
                  "asset_type": "Cash", "value": "50.00", "expected_name": asset["name"],
                  "expected_asset_type": asset["asset_type"], "expected_value": asset["value"],
                  "expected_as_of": asset["as_of"]}
        assert call("update_asset", update, "finance:read")["isError"]
        assert not call("update_asset", update)["isError"]
        report = call("get_net_worth", {}, "finance:read")["structuredContent"]
        assert report["estimated_net_worth"] == "50.00"
        assert report["asset_count"] == 1
        assert call("create_asset", args | {"asset_type": "Debt"})["isError"]
        assert call("update_asset", update | {"expected_as_of": "invalid"})["isError"]


def test_asset_dates_retries_stale_edits_and_audits(ledger, monkeypatch):
    from personal_finance.web.models import Asset
    monkeypatch.setattr("personal_finance.web.services.mcp_ledger.asset_today", lambda: date(2026, 4, 1))
    args = ("owner-subject", "create-asset-1", "Savings", "Cash", "100.00")
    first = ledger.create_asset(*args)
    asset = first["asset"]
    assert asset["as_of"] == "2026-04-01"
    monkeypatch.setattr("personal_finance.web.services.mcp_ledger.asset_today", lambda: date(2026, 5, 2))
    assert ledger.create_asset(*args) == first
    with pytest.raises(ValueError, match="different operation"):
        ledger.create_asset("owner-subject", "create-asset-1", "Savings", "Cash", "200")
    edit = ("owner-subject", "update-asset-1", asset["id"], "Renamed", "Other", "100",
            "Savings", "Cash", "100", date(2026, 4, 1))
    renamed = ledger.update_asset(*edit)
    assert renamed["asset"]["as_of"] == "2026-04-01"
    assert ledger.update_asset(*edit) == renamed
    with pytest.raises(ValueError, match="changed"):
        ledger.update_asset("owner-subject", "stale-asset-1", *edit[2:])
    changed = ledger.update_asset("owner-subject", "update-asset-2", asset["id"], "Renamed", "Other", "200",
                                  "Renamed", "Other", "100", date(2026, 4, 1))
    assert changed["asset"]["as_of"] == "2026-05-02"
    assert changed["previous_asset"] == renamed["asset"]
    with ledger.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Asset)) == 1
        audits = db.scalars(select(MCPWriteAudit)).all()
        assert len(audits) == 3
        assert json.loads(audits[-1].result) == changed
    for field, value in [("name", "Old"), ("asset_type", "Cash"), ("value", "100"), ("as_of", date(2026, 4, 1))]:
        expected = dict(name="Renamed", asset_type="Other", value="200", as_of=date(2026, 5, 2))
        expected[field] = value
        with pytest.raises(ValueError, match="changed"):
            ledger.update_asset("owner-subject", "stale-field-" + field, asset["id"], "Renamed", "Other", "300",
                                expected["name"], expected["asset_type"], expected["value"], expected["as_of"])
    with pytest.raises(ValueError, match="not found"):
        ledger.update_asset("owner-subject", "missing-asset", 999, "Missing", "Cash", "1",
                            "Missing", "Cash", "0", date(2026, 4, 1))


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "1.234", "100000000000000", "nonsense"])
def test_invalid_assets_never_write(ledger, value):
    with pytest.raises(ValueError):
        ledger.create_asset("owner-subject", "invalid-asset", "Savings", "Cash", value)
    assert ledger.list_assets()["assets"] == []
    with ledger.sessions() as db:
        assert db.scalar(select(func.count()).select_from(MCPWriteAudit)) == 0


def test_net_worth_matches_web_calculation(ledger, monkeypatch):
    from personal_finance.web.services.assets import net_worth_data
    empty = ledger.get_net_worth()
    assert empty["asset_count"] == 0
    assert empty["oldest_as_of"] is None and empty["latest_as_of"] is None
    for index, kind in enumerate(["Cash", "Cash", "Pension Fund", "Investments", "Other"]):
        monkeypatch.setattr("personal_finance.web.services.mcp_ledger.asset_today", lambda i=index: date(2026, 4, i + 1))
        ledger.create_asset("owner-subject", f"report-asset-{index}", kind, kind, "0.10")
    result = ledger.get_net_worth()
    assert result["estimated_net_worth"] == "0.50"
    assert result["by_type"][0]["total"] == "0.20"
    assert result["oldest_as_of"] == "2026-04-01"
    assert result["latest_as_of"] == "2026-04-05"
    with ledger.sessions() as db:
        assert result["estimated_net_worth"] == format(net_worth_data(db)["total"], ".2f")


def test_config_fails_closed(monkeypatch):
    for env in ("MCP_PUBLIC_URL", "MCP_CLIENT_ID", "MCP_CLIENT_SECRET", "MCP_REDIRECT_URI"):
        monkeypatch.delenv(env, raising=False)
    with pytest.raises(ValueError, match="requires"):
        MCPSettings.from_env(SimpleNamespace())


def test_enabled_main_app_startup_and_google_return(tmp_path):
    """Exercise actual app wiring in a fresh process, with Google exchange mocked."""
    import os
    import subprocess
    import sys
    env = os.environ | {"DATABASE_URL": f"sqlite:///{tmp_path}/app.db", "MCP_ENABLED": "1",
        "MCP_PUBLIC_URL": CONFIG.public_url, "PUBLIC_BASE_URL": CONFIG.issuer.rstrip("/"),
        "MCP_CLIENT_ID": CONFIG.client_id, "MCP_CLIENT_SECRET": CONFIG.client_secret,
        "MCP_REDIRECT_URI": CONFIG.redirect_uri, "ALLOW_DEV_LOGIN": "0",
        "ALLOWED_GOOGLE_EMAILS": "owner@example.com", "APP_SECRET_KEY": "s" * 48,
        "GOOGLE_CLIENT_ID": "test-google-client", "GOOGLE_CLIENT_SECRET": "test-google-secret"}
    code = '''
from fastapi.testclient import TestClient
from personal_finance.web.app import app, oauth, mcp_provider
from mcp.server.auth.provider import AuthorizationParams
from pydantic import AnyUrl
import anyio

async def google_exchange(request):
    return {"userinfo": {"email": "owner@example.com", "email_verified": True, "sub": "test-google-sub"}}
oauth.google.authorize_access_token = google_exchange
with TestClient(app, base_url="https://finance.example.com") as client:
    assert client.get("/healthz").status_code == 200
    assert client.get("/ledger", follow_redirects=False).headers["location"] == "/login"
    assert client.post("/mcp").status_code == 401
    assert client.get("/login/dev").status_code == 404
    metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert metadata["scopes_supported"] == ["finance:read", "finance:write"]
    params = AuthorizationParams(state="test", scopes=["finance:read"], code_challenge="x" * 43,
        redirect_uri=AnyUrl(mcp_provider.config.redirect_uri), redirect_uri_provided_explicitly=True,
        resource=mcp_provider.config.public_url)
    oauth_client = anyio.run(mcp_provider.get_client, mcp_provider.config.client_id)
    consent_url = anyio.run(mcp_provider.authorize, oauth_client, params)
    assert client.get(consent_url, follow_redirects=False).headers["location"] == "/login"
    returned = client.get("/auth/google", follow_redirects=False)
    assert returned.headers["location"].startswith("/mcp/connect?request_id=")
    assert "secure" in returned.headers["set-cookie"].lower()
    assert client.get(returned.headers["location"]).status_code == 200
    assert client.post("/mcp").status_code == 401  # Website session is not an MCP token.
    async def unverified_exchange(request):
        return {"userinfo": {"email": "owner@example.com", "email_verified": False, "sub": "test-google-sub"}}
    oauth.google.authorize_access_token = unverified_exchange
    assert client.get("/auth/google").status_code == 403
'''
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_oauth_pkce_consent_refresh_and_revocation(ledger):
    provider = GoogleOAuthBridge(CONFIG, ledger.sessions)
    server = build_mcp(CONFIG, ledger.sessions, provider)
    child = build_http_app(server, CONFIG)
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield
    app = FastAPI(lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
    # Stand-in only for a successfully verified Google sign-in in this test app.
    @app.get("/test-login")
    def login(request: Request):
        request.session["user_id"] = 1
        return {"ok": True}
    templates = Jinja2Templates(directory=str(Path(__file__).parents[1] / "src/personal_finance/web/templates"))
    app.include_router(connection_router(provider, lambda request, db: db.get(User, request.session.get("user_id", -1)),
                                         ledger.sessions, templates))
    app.mount("/", child)
    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {"client_id": CONFIG.client_id, "redirect_uri": CONFIG.redirect_uri, "response_type": "code",
              "code_challenge": challenge, "code_challenge_method": "S256", "state": "test-state",
              "resource": CONFIG.public_url, "scope": "finance:read finance:write"}
    with TestClient(app, base_url="https://finance.example.com") as client:
        metadata = client.get("/.well-known/oauth-authorization-server").json()
        assert metadata["issuer"] == CONFIG.issuer
        assert metadata["authorization_response_iss_parameter_supported"] is True
        assert metadata["code_challenge_methods_supported"] == ["S256"]
        assert "finance:write" in metadata["scopes_supported"]
        assert "registration_endpoint" not in metadata
        wrong_redirect = client.get("/authorize", params=params | {"redirect_uri": "https://evil.example/callback"}, follow_redirects=False)
        assert wrong_redirect.status_code == 400
        wrong_resource = client.get("/authorize", params=params | {"resource": "https://other.example/mcp"}, follow_redirects=False)
        assert "invalid_request" in wrong_resource.headers.get("location", wrong_resource.text)
        assert parse_qs(urlsplit(wrong_resource.headers["location"]).query)["iss"] == [CONFIG.issuer]
        authorization = client.get("/authorize", params=params, follow_redirects=False)
        assert authorization.status_code in (302, 303, 307)
        consent_url = authorization.headers["location"]
        pending_id = parse_qs(urlsplit(consent_url).query)["request_id"][0]
        assert client.get(consent_url, follow_redirects=False).headers["location"] == "/login"
        client.get("/test-login")
        page = client.get(consent_url)
        assert "Allow connection" in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert CONFIG.redirect_uri in page.headers["content-security-policy"]
        assert page.headers["referrer-policy"] == "same-origin"
        assert client.post("/mcp/connect", data={"request_id": pending_id, "decision": "allow"}).status_code == 403
        page = client.get(consent_url)
        import re
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        # A refresh/second tab must not invalidate the form already displayed.
        client.get(consent_url)
        invalid_form = {"request_id": pending_id, "csrf": csrf + "tampered", "decision": "allow"}
        assert client.post("/mcp/connect", data=invalid_form).status_code == 403
        other = client.get("/authorize", params=params, follow_redirects=False)
        other_pending = parse_qs(urlsplit(other.headers["location"]).query)["request_id"][0]
        assert client.post("/mcp/connect", data={"request_id": other_pending, "csrf": csrf,
                                                "decision": "allow"}).status_code == 403
        from unittest.mock import patch
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=int(time.time()) + 601):
            assert client.post("/mcp/connect", data={"request_id": pending_id, "csrf": csrf,
                                                    "decision": "allow"}).status_code == 403
        assert provider.pending(pending_id) is not None
        approved = client.post("/mcp/connect", data={"request_id": pending_id, "csrf": csrf, "decision": "allow"}, follow_redirects=False)
        assert approved.status_code == 303, approved.text
        callback = parse_qs(urlsplit(approved.headers["location"]).query)
        assert callback["state"] == ["test-state"]
        assert callback["iss"] == [CONFIG.issuer]
        code = callback["code"][0]
        assert provider.pending(pending_id) is None
        token_data = {"grant_type": "authorization_code", "client_id": CONFIG.client_id,
                      "client_secret": CONFIG.client_secret, "code": code,
                      "redirect_uri": CONFIG.redirect_uri, "code_verifier": verifier, "resource": CONFIG.public_url}
        assert client.post("/token", data=token_data | {"code_verifier": "wrong"}).status_code == 400
        assert client.post("/token", data=token_data | {"resource": "https://other.example/mcp"}).status_code == 400
        assert client.post("/token", data=token_data | {"client_secret": "wrong"}).status_code == 401
        tokens = client.post("/token", data=token_data)
        assert tokens.status_code == 200, tokens.text
        assert "no-store" in tokens.headers["cache-control"]
        tokens = tokens.json()
        assert client.post("/token", data=token_data).status_code == 400
        refresh_data = {"grant_type": "refresh_token", "client_id": CONFIG.client_id,
                        "client_secret": CONFIG.client_secret, "refresh_token": tokens["refresh_token"]}
        assert client.post("/token", data=refresh_data | {"scope": "finance:admin"}).status_code == 400
        refreshed = client.post("/token", data=refresh_data).json()
        assert refreshed["access_token"] != tokens["access_token"]
        assert anyio.run(provider.load_access_token, tokens["access_token"]) is None
        assert client.post("/token", data=refresh_data).status_code == 400
        assert anyio.run(provider.load_access_token, refreshed["access_token"]) is not None
        revoke = client.post("/revoke", data={"client_id": CONFIG.client_id, "client_secret": CONFIG.client_secret,
                                             "token": refreshed["refresh_token"]})
        assert revoke.status_code == 200
        assert anyio.run(provider.load_access_token, refreshed["access_token"]) is None


def test_gemini_oauth_flow_basic_auth_and_wildcards(ledger):
    provider = GoogleOAuthBridge(CONFIG, ledger.sessions)
    server = build_mcp(CONFIG, ledger.sessions, provider)
    child = build_http_app(server, CONFIG)
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield
    app = FastAPI(lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
    @app.get("/test-login")
    def login(request: Request):
        request.session["user_id"] = 1
        return {"ok": True}
    templates = Jinja2Templates(directory=str(Path(__file__).parents[1] / "src/personal_finance/web/templates"))
    app.include_router(connection_router(provider, lambda request, db: db.get(User, request.session.get("user_id", -1)),
                                         ledger.sessions, templates))
    app.mount("/", child)
    verifier = "b" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    gemini_redirect = "https://oauth-redirect.googleusercontent.com/r/gemini-project-123"
    params = {"client_id": CONFIG.client_id, "redirect_uri": gemini_redirect, "response_type": "code",
              "code_challenge": challenge, "code_challenge_method": "S256", "state": "gemini-state"}
    with TestClient(app, base_url="https://finance.example.com") as client:
        for bad_redirect in [
            "https://oauth-redirect.googleusercontent.com/r/",
            "https://oauth-redirect.googleusercontent.com/r/nested/path",
            "https://oauth-redirect.googleusercontent.com/r/..",
            "https://evil.googleusercontent.com/r/gemini-project-123",
        ]:
            res = client.get("/authorize", params=params | {"redirect_uri": bad_redirect}, follow_redirects=False)
            assert res.status_code == 400
        authorization = client.get("/authorize", params=params, follow_redirects=False)
        assert authorization.status_code in (302, 303, 307)
        consent_url = authorization.headers["location"]
        pending_id = parse_qs(urlsplit(consent_url).query)["request_id"][0]
        client.get("/test-login")
        page = client.get(consent_url)
        assert "Connect Gemini to Personal Finance" in page.text
        assert gemini_redirect in page.headers["content-security-policy"]
        assert "https://gemini.google.com" in page.headers["content-security-policy"]
        import re
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        approved = client.post("/mcp/connect", data={"request_id": pending_id, "csrf": csrf, "decision": "allow"},
                               follow_redirects=False)
        assert approved.status_code == 303
        replay = client.post("/mcp/connect", data={"request_id": pending_id, "csrf": csrf, "decision": "allow"},
                             follow_redirects=False)
        assert replay.status_code == 303
        assert replay.headers["location"] == approved.headers["location"]
        callback = parse_qs(urlsplit(approved.headers["location"]).query)
        assert callback["state"] == ["gemini-state"]
        assert callback["iss"] == [CONFIG.issuer]
        code = callback["code"][0]
        basic_creds = base64.b64encode(f"{CONFIG.client_id}:{CONFIG.client_secret}".encode()).decode()
        bad_basic = base64.b64encode(f"{CONFIG.client_id}:wrong-secret".encode()).decode()
        token_form = {"grant_type": "authorization_code", "code": code,
                      "redirect_uri": gemini_redirect, "code_verifier": verifier}
        assert client.post("/token", data=token_form, headers={"Authorization": f"Basic {bad_basic}"}).status_code == 401
        assert client.post("/token", data=token_form | {"client_id": "other"},
                           headers={"Authorization": f"Basic {basic_creds}"}).status_code == 401
        tokens_resp = client.post("/token", data=token_form, headers={"Authorization": f"Basic {basic_creds}"})
        assert tokens_resp.status_code == 200, tokens_resp.text
        tokens = tokens_resp.json()
        assert "finance:write" in tokens["scope"]
        revoke = client.post("/revoke", data={"token": tokens["refresh_token"]},
                             headers={"Authorization": f"Basic {basic_creds}"})
        assert revoke.status_code == 200
        assert anyio.run(provider.load_access_token, tokens["access_token"]) is None
