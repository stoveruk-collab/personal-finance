"""OAuth bridge: existing Google login + SDK PKCE endpoints + DB-backed grants.

Google credentials stay on the server. Connected MCP clients (ChatGPT and Gemini)
receive opaque finance-only tokens; only SHA-256 digests are stored in the database.
Static client registration avoids accepting arbitrary redirect URIs or client metadata.
"""
import base64
import binascii
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from mcp.server.auth.provider import AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, TokenError, construct_redirect_uri
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from sqlalchemy import delete, select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from .models import MCPOAuthRecord, User

GEMINI_REDIRECT_PATTERNS = (
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    "https://oauth-redirect.googleusercontent.com/r/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
    "https://oauth-redirect-test.googleusercontent.com/r/*",
    "https://oauth-redirect.googleusercontent.com/a/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
    "https://oauth-redirect-test.googleusercontent.com/a/*",
)


def _is_valid_https_redirect(uri: str, allow_wildcard: bool = False) -> bool:
    check = uri[:-1] if (allow_wildcard and uri.endswith("/*")) else uri
    parsed = urlsplit(check)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.fragment or parsed.query):
        return False
    if ".." in parsed.path.split("/"):
        return False
    if allow_wildcard and uri.endswith("/*") and len(parsed.path.strip("/")) == 0:
        return False
    return True


def _matches_redirect_patterns(uri: str, patterns: tuple[str, ...]) -> bool:
    if not _is_valid_https_redirect(uri, allow_wildcard=False):
        return False
    for pattern in patterns:
        if pattern.endswith("/*"):
            prefix = pattern[:-1]
            if uri.startswith(prefix) and len(uri) > len(prefix) and "/" not in uri[len(prefix):]:
                return True
        elif uri == pattern:
            return True
    return False


def is_gemini_redirect(uri: str) -> bool:
    return _matches_redirect_patterns(uri, GEMINI_REDIRECT_PATTERNS)


class MultiRedirectOAuthClient(OAuthClientInformationFull):
    redirect_patterns: tuple[str, ...] = ()

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None:
            if _matches_redirect_patterns(str(redirect_uri), self.redirect_patterns):
                return redirect_uri
            raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")
        return super().validate_redirect_uri(redirect_uri)


@dataclass(frozen=True)
class MCPSettings:
    public_url: str
    client_id: str
    client_secret: str
    redirect_uri: str
    allowed_emails: tuple[str, ...]

    @property
    def issuer(self):
        return self.public_url.removesuffix("/mcp") + "/"

    @property
    def redirect_patterns(self) -> tuple[str, ...]:
        configured = tuple(item.strip() for item in self.redirect_uri.split(",") if item.strip())
        combined = list(configured)
        for pattern in GEMINI_REDIRECT_PATTERNS:
            if pattern not in combined:
                combined.append(pattern)
        return tuple(combined)

    @property
    def exact_redirect_uris(self) -> list[AnyUrl]:
        exact = [p for p in self.redirect_patterns if not p.endswith("/*")]
        return [AnyUrl(u) for u in exact]

    def allows_redirect_uri(self, uri: str) -> bool:
        return _matches_redirect_patterns(uri, self.redirect_patterns)

    @classmethod
    def from_env(cls, web_settings):
        import os
        values = {key: os.environ.get(env, "").strip() for key, env in {
            "public_url": "MCP_PUBLIC_URL", "client_id": "MCP_CLIENT_ID",
            "client_secret": "MCP_CLIENT_SECRET", "redirect_uri": "MCP_REDIRECT_URI"}.items()}
        if not all(values.values()):
            raise ValueError("MCP_ENABLED requires MCP_PUBLIC_URL, MCP_CLIENT_ID, MCP_CLIENT_SECRET, and MCP_REDIRECT_URI.")
        if not _is_valid_https_redirect(values["public_url"], allow_wildcard=False):
            raise ValueError("public_url must be an HTTPS URL without credentials, query, or fragment.")
        redirect_items = [item.strip() for item in values["redirect_uri"].split(",") if item.strip()]
        if not redirect_items or not all(_is_valid_https_redirect(item, allow_wildcard=True) for item in redirect_items):
            raise ValueError("redirect_uri must contain HTTPS URLs without credentials, query, or fragment.")
        if urlsplit(values["public_url"]).path != "/mcp":
            raise ValueError("MCP_PUBLIC_URL must end in /mcp, without a trailing slash.")
        if len(values["client_secret"]) < 32:
            raise ValueError("MCP_CLIENT_SECRET must be at least 32 characters.")
        if (web_settings.allow_dev_login or not web_settings.allowed_google_emails
                or not web_settings.google_client_id or not web_settings.google_client_secret
                or len(web_settings.secret_key) < 32):
            raise ValueError("MCP requires Google OAuth, allowed emails, a strong APP_SECRET_KEY, and ALLOW_DEV_LOGIN=0.")
        if web_settings.public_base_url != values["public_url"].removesuffix("/mcp"):
            raise ValueError("PUBLIC_BASE_URL must match the origin of MCP_PUBLIC_URL.")
        return cls(**values, allowed_emails=web_settings.allowed_google_emails)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class GoogleOAuthBridge:
    def __init__(self, config, session_factory):
        self.config = config
        self.sessions = session_factory

    async def get_client(self, client_id):
        if client_id != self.config.client_id:
            return None
        return MultiRedirectOAuthClient(client_id=client_id, client_secret=self.config.client_secret,
            client_secret_expires_at=0, client_name="Personal Finance MCP",
            redirect_uris=self.config.exact_redirect_uris or [AnyUrl("https://chatgpt.com/connector_platform_oauth_redirect")],
            redirect_patterns=self.config.redirect_patterns,
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            scope="finance:read finance:write")

    async def register_client(self, client_info):
        raise NotImplementedError("Only the configured MCP client is permitted.")

    def _store(self, db, kind, raw, payload, expiry, grant_id=""):
        db.add(MCPOAuthRecord(key=digest(raw), kind=kind, payload=json.dumps(payload),
                             expires_at=expiry, grant_id=grant_id))

    def _read(self, db, kind, raw):
        if not raw or len(raw) > 256:
            return None
        row = db.get(MCPOAuthRecord, digest(raw))
        if row is None or row.kind != kind or row.expires_at <= int(time.time()):
            return None
        return row

    def _owner(self, db, subject):
        user = db.scalar(select(User).where(User.google_sub == subject))
        return user is not None and user.email.lower() in self.config.allowed_emails

    async def authorize(self, client, params):
        if params.resource is None:
            params = params.model_copy(update={"resource": self.config.public_url})
        elif params.resource != self.config.public_url:
            raise AuthorizeError("invalid_request", "resource must identify this finance MCP endpoint.")
        scopes = params.scopes if params.scopes is not None else ["finance:read", "finance:write"]
        if "finance:read" not in scopes:
            raise AuthorizeError("invalid_scope", "finance:read is required.")
        params = params.model_copy(update={"scopes": scopes})
        def save():
            pending = secrets.token_urlsafe(32)
            payload = params.model_dump(mode="json") | {"client_id": client.client_id}
            with self.sessions.begin() as db:
                db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.expires_at <= int(time.time())))
                self._store(db, "pending", pending, payload, int(time.time()) + 600)
            return f"{self.config.issuer}mcp/connect?request_id={pending}"
        return await anyio.to_thread.run_sync(save)

    def pending(self, raw):
        with self.sessions() as db:
            row = self._read(db, "pending", raw)
            return json.loads(row.payload) if row else None

    def consent(self, raw, subject, approved):
        with self.sessions.begin() as db:
            if not self._owner(db, subject):
                raise ValueError("This connection request has expired or is not permitted.")
            row = self._read(db, "pending", raw)
            if row is None:
                prior = self._read(db, "consented", f"consented:{raw}")
                if prior is not None:
                    saved = json.loads(prior.payload)
                    if saved.get("subject") == subject and saved.get("approved") == bool(approved):
                        return saved["location"]
                raise ValueError("This connection request has expired or is not permitted.")
            data = json.loads(row.payload)
            consumed = db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.key == row.key))
            if consumed.rowcount != 1:
                raise ValueError("This connection request was already used.")
            args = {"state": data["state"], "iss": self.config.issuer}
            if approved:
                code = secrets.token_urlsafe(32)
                data["subject"] = subject
                self._store(db, "code", code, data, int(time.time()) + 120)
                args["code"] = code
            else:
                args["error"] = "access_denied"
            location = construct_redirect_uri(data["redirect_uri"], **args)
            self._store(db, "consented", f"consented:{raw}",
                        {"subject": subject, "approved": bool(approved), "location": location},
                        int(time.time()) + 60)
            return location

    async def load_authorization_code(self, client, authorization_code):
        def load():
            with self.sessions() as db:
                row = self._read(db, "code", authorization_code)
                if row is None:
                    return None
                payload = json.loads(row.payload)
                if payload["client_id"] != client.client_id:
                    return None
                return AuthorizationCode(code=authorization_code, expires_at=row.expires_at, **payload)
        return await anyio.to_thread.run_sync(load)

    def _issue(self, db, subject, scopes, grant_id):
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        payload = {"client_id": self.config.client_id, "subject": subject,
                   "scopes": scopes, "resource": self.config.public_url}
        self._store(db, "access", access, payload, now + 900, grant_id)
        self._store(db, "refresh", refresh, payload, now + 30 * 86400, grant_id)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=900,
                          refresh_token=refresh, scope=" ".join(scopes))

    async def exchange_authorization_code(self, client, authorization_code):
        def exchange():
            with self.sessions.begin() as db:
                row = self._read(db, "code", authorization_code.code)
                if row is None or not self._owner(db, authorization_code.subject):
                    raise TokenError("invalid_grant", "Code expired, consumed, or owner access removed.")
                deleted = db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.key == row.key))
                if deleted.rowcount != 1:
                    raise TokenError("invalid_grant", "Code already consumed.")
                return self._issue(db, authorization_code.subject, authorization_code.scopes, secrets.token_hex(32))
        return await anyio.to_thread.run_sync(exchange)

    async def load_refresh_token(self, client, refresh_token):
        return await self._load_token("refresh", refresh_token, RefreshToken, client.client_id)

    async def load_access_token(self, token):
        return await self._load_token("access", token, AccessToken, self.config.client_id)

    async def _load_token(self, kind, raw, model, client_id):
        def load():
            with self.sessions() as db:
                row = self._read(db, kind, raw)
                if row is None:
                    return None
                data = json.loads(row.payload)
                if (data["client_id"] != client_id or data["resource"] != self.config.public_url
                        or not self._owner(db, data["subject"])):
                    return None
                return model(token=raw, expires_at=row.expires_at, **data)
        return await anyio.to_thread.run_sync(load)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        def exchange():
            with self.sessions.begin() as db:
                row = self._read(db, "refresh", refresh_token.token)
                if row is None or not self._owner(db, refresh_token.subject):
                    raise TokenError("invalid_grant", "Refresh token expired or consumed.")
                if not set(scopes).issubset(refresh_token.scopes):
                    raise TokenError("invalid_scope", "Cannot expand a grant during refresh.")
                deleted = db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.key == row.key))
                if deleted.rowcount != 1:
                    raise TokenError("invalid_grant", "Refresh token already consumed.")
                db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.grant_id == row.grant_id))
                return self._issue(db, refresh_token.subject, scopes, row.grant_id)
        return await anyio.to_thread.run_sync(exchange)

    async def revoke_token(self, token):
        def revoke():
            with self.sessions.begin() as db:
                row = db.get(MCPOAuthRecord, digest(token.token))
                if row and row.grant_id:
                    db.execute(delete(MCPOAuthRecord).where(MCPOAuthRecord.grant_id == row.grant_id))
        await anyio.to_thread.run_sync(revoke)


def connection_router(provider, get_current_user, session_factory, templates):
    router = APIRouter()
    consent_signer = URLSafeTimedSerializer(provider.config.client_secret, salt="finance-mcp-consent-v1")

    @router.get("/mcp/connect", response_class=HTMLResponse)
    async def connect(request: Request, request_id: str):
        pending = await anyio.to_thread.run_sync(provider.pending, request_id)
        if pending is None:
            raise HTTPException(400, "Connection request expired. Start linking from ChatGPT again.")
        with session_factory() as db:
            user = get_current_user(request, db)
            if user is None:
                request.session["mcp_return_to"] = f"/mcp/connect?request_id={request_id}"
                return RedirectResponse("/login", status_code=303)
            if user.email.lower() not in provider.config.allowed_emails:
                raise HTTPException(403, "Account not permitted.")
            subject = user.google_sub
        # Bind the form to this pending request and owner, without a mutable
        # cookie value that another tab or delayed response can overwrite.
        csrf = consent_signer.dumps({"request_id": request_id, "subject": subject})
        pending_redirect = str(pending["redirect_uri"])
        client_label = "Gemini" if is_gemini_redirect(pending_redirect) else "ChatGPT"
        form_targets = [
            "'self'",
            pending_redirect,
            "https://gemini.google.com",
            "https://*.google.com",
            "https://*.googleusercontent.com",
            "https://chatgpt.com",
        ]
        for exact in provider.config.exact_redirect_uris:
            if str(exact) not in form_targets:
                form_targets.append(str(exact))
        response = templates.TemplateResponse(request=request, name="mcp_connect.html",
            context={"request": request, "request_id": request_id, "csrf": csrf,
                     "can_write": "finance:write" in pending["scopes"],
                     "client_label": client_label})
        response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
                                 "Content-Security-Policy": (
                                     f"default-src 'none'; form-action {' '.join(form_targets)}; "
                                     "frame-ancestors 'none'")})
        return response

    @router.post("/mcp/connect")
    async def consent(request: Request):
        form = await request.form()
        with session_factory() as db:
            user = get_current_user(request, db)
            if user is None or user.email.lower() not in provider.config.allowed_emails:
                raise HTTPException(403, "Sign in with the permitted Google account.")
            subject = user.google_sub
        request_id = str(form.get("request_id", ""))
        try:
            signed = consent_signer.loads(str(form.get("csrf", "")), max_age=600)
        except BadData as exc:
            raise HTTPException(403, "Consent form expired or invalid. Start the connection again from ChatGPT.") from exc
        if signed != {"request_id": request_id, "subject": subject}:
            raise HTTPException(403, "Consent form does not match this connection and Google account.")
        try:
            location = await anyio.to_thread.run_sync(provider.consent, request_id,
                                                     subject, form.get("decision") == "allow")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(location, status_code=303,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    return router


class OAuthCompatibilityMiddleware(BaseHTTPMiddleware):
    """Add RFC 9207 issuer identification to SDK metadata and error callbacks."""
    def __init__(self, app, config):
        super().__init__(app)
        self.config = config

    async def dispatch(self, request, call_next):
        if request.url.path in ("/token", "/revoke") and request.method == "POST":
            # Cache the body so the SDK can read it again after resource and Basic-auth handling.
            # The SDK separately enforces its normal request-size limit.
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 65536:
                    return JSONResponse({"error": "invalid_request"}, status_code=413)
            request._body = bytes(body)
            form = await request.form()
            if request.url.path == "/token" and form.get("resource") not in (None, "", self.config.public_url):
                return JSONResponse({"error": "invalid_target"}, status_code=400,
                                    headers={"Cache-Control": "no-store"})
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
                    if ":" not in decoded:
                        raise ValueError("Invalid Basic auth")
                    raw_id, raw_secret = decoded.split(":", 1)
                    basic_id, basic_secret = unquote(raw_id), unquote(raw_secret)
                except (ValueError, UnicodeDecodeError, binascii.Error):
                    return JSONResponse({"error": "unauthorized_client"}, status_code=401,
                                        headers={"Cache-Control": "no-store"})
                if form.get("client_id") not in (None, basic_id) or form.get("client_secret") not in (None, basic_secret):
                    return JSONResponse({"error": "unauthorized_client"}, status_code=401,
                                        headers={"Cache-Control": "no-store"})
                pairs = [(k, v) for k, v in parse_qsl(request._body.decode("utf-8", "ignore"), keep_blank_values=True)
                         if k not in ("client_id", "client_secret")]
                pairs.extend([("client_id", basic_id), ("client_secret", basic_secret)])
                request._body = urlencode(pairs).encode("utf-8")
                request.__dict__.pop("_form", None)
        response = await call_next(request)
        if request.url.path == "/authorize" and "location" in response.headers:
            location = response.headers["location"]
            if self.config.allows_redirect_uri(location.split("?", 1)[0]):
                response.headers["location"] = construct_redirect_uri(location, iss=self.config.issuer)
        return response


def build_http_app(server, config):
    from mcp.server.auth.routes import build_metadata
    from starlette.routing import Route

    http_app = server.streamable_http_app()
    async def metadata(request):
        settings = server.settings.auth
        data = build_metadata(settings.issuer_url, None, settings.client_registration_options,
                              settings.revocation_options).model_dump(mode="json", exclude_none=True)
        data["authorization_response_iss_parameter_supported"] = True
        return JSONResponse(data)
    http_app.router.routes.insert(0, Route("/.well-known/oauth-authorization-server", metadata))
    http_app.add_middleware(OAuthCompatibilityMiddleware, config=config)
    return http_app
