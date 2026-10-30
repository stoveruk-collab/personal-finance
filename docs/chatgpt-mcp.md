# ChatGPT & Gemini MCP connection using Google OAuth and Cloud Run

## Current deployment

The asset and net worth extension was deployed on 16 October 2026 using
`wmcilwain@gmail.com` to project `personal-finance-wm-2026`, Cloud Run service
`personal-finance` in `europe-west2`. Revision `personal-finance-00035-q4l`
is ready and serves 100% of traffic. Previous revision: `personal-finance-00034-mzx`.
The existing database, OAuth configuration, service account, and endpoint were preserved.

Validation: 50 tests passed in an isolated environment with MCP installed.
Live checks confirmed `/`, `/assets`, and `/reports/net-worth` redirect to login,
unauthenticated `/mcp` returns 401 with an OAuth challenge, and both OAuth discovery
endpoints return 200 with the existing issuer/resource URLs. Authenticated asset
tool calls were tested locally, not against the production owner's data.

### Earlier deployment history

Consent-flow correction: consent forms now carry a signed token bound to the
pending connection request and the signed-in Google subject, valid for ten
minutes. Refreshing or opening another consent tab no longer overwrites a shared
session token. The browser form policy permits the configured ChatGPT callback.
The regression reproducing `Invalid consent session` now passes, along with
rejection checks for expired, tampered, or mismatched forms. After this update,
close any old error/consent tabs and start linking again from ChatGPT; existing
client credentials do not need to change.

The consent correction was deployed to revision `personal-finance-00034-mzx`. The original MCP deployment was `personal-finance-00032-bm2`;
the last revision before MCP was `personal-finance-00031-5tm`.
Secret `personal-finance-mcp-client-secret` version 1 was created in Secret Manager
and its accessor permission granted to the existing runtime service account.
Use that secret's value in ChatGPT; it has not been copied into source files or logs.

Validation: 36 tests passed with MCP enabled in the test environment; the original
Python 3.9 environment passed 22 tests with the MCP module skipped. Live checks
confirmed unauthenticated MCP requests return 401, OAuth discovery publishes the
correct resource/scopes/issuer/PKCE metadata, and the website still requires login.
The `/healthz` path returned a Google-front-end 404 during live probing; use the
website's protected root response plus Cloud Run readiness for this deployment's
external health check. Google/ChatGPT account linking and an authenticated live
tool call still require the owner's interactive sign-in.

## What is implemented

The existing FastAPI service optionally hosts a Streamable HTTP MCP endpoint at
`/mcp`. No separate app hosting service or third-party identity provider is required.

| Tool | Purpose |
| --- | --- |
| `list_accounts` | Account IDs and imported ledger net totals, explicitly not bank balances |
| `list_categories` | Category IDs, names, and active status |
| `list_budgets` | Current monthly targets |
| `list_assets` | Asset IDs, names, types, GBP spot values, and valuation dates |
| `get_net_worth` | Approximate net worth, type totals, and per-asset valuation dates |
| `create_asset` | Add an asset and date its initial value |
| `update_asset` | Update asset fields using the expected current name, type, value, and date |
| `list_transactions` | Date/account/category/text filters with bounded pagination |
| `get_report_summary` | Monthly P&L or annual actual-vs-budget using existing report functions |
| `update_transaction_category` | Change one transaction's category using its expected current category |
| `set_budget` | Create or change a monthly target using its expected current amount |

The integration does not create/import/delete transactions, change mapping rules,
close years, or initiate bank payments. Existing import review stays in the web app.
Amounts are GBP decimal strings. Report rules remain the same as the website:
transfers excluded; business expenses tracked separately; current budgets apply
retroactively, and annual budgets use months with activity. Empty periods include a
transaction count. Closed years return saved report links and available annual
expense aggregates; their removed transaction data is never reported as zero activity.
Archived monthly reports currently exist as HTML only, so the tool returns their
links rather than claiming to have reconstructed their numerical summaries.

### Asset tools

The asset extension is deployed in revision `personal-finance-00035-q4l`. It uses the existing `finance:read`
and `finance:write` scopes and audit table.

Values are nonnegative GBP decimal strings with at most two decimal places. Types
are Cash, Pension Fund, Investments, and Other. Creation and value changes stamp
the London calendar date; name/type-only changes preserve the valuation date.
Read `list_assets` before editing and send the current name, type, value, and
`as_of` as the four `expected_*` inputs. A stale snapshot fails without writing.
Use a fresh request ID for each change and reuse it only for exact retries.

Net worth shares the website calculation: latest manually entered values, no
liabilities, and no temporary credit card balances. The response includes every
asset’s valuation date, the date range, all four type totals, and an asset count.
An empty list means no assets recorded, not verified zero wealth.

## Authentication architecture

1. ChatGPT discovers OAuth metadata from the finance app.
2. It requests `finance:read` and, for edits, `finance:write` using an authorization
   code flow with S256 PKCE and a configured client ID/secret.
3. The app sends the owner through the existing Google login if needed, then shows
   an explicit finance-access consent page protected against CSRF and framing.
4. The MCP Python SDK validates client credentials, exact callback URI, code
   expiration, and PKCE. The app atomically consumes each authorization code.
5. ChatGPT receives short-lived opaque finance access tokens and rotating refresh
   tokens. Google tokens and Google client credentials are never returned to ChatGPT.

Google is the identity provider. The app is the OAuth authorization server for
the ledger; this small bridge runs on Cloud Run, uses Cloud SQL for grants, and
keeps its client secret in Secret Manager. It does not use Google ID tokens as
ledger API access tokens. Google Cloud IAM service-account/client-credentials
tokens are not a substitute for ChatGPT's interactive user authorization flow.

Only `ALLOWED_GOOGLE_EMAILS` can authorize a connection. Token use rechecks that
the issuing Google subject still belongs to an allowed user. The server checks
resource binding and expiry, and tools enforce their scopes. Access tokens expire
after 15 minutes; refresh tokens after 30 days and rotate on use, invalidating the
previous token pair. Revocation removes the entire active token pair. Token/code
values are random; the database stores SHA-256 digests, not usable credentials.

OAuth records persist across Cloud Run restarts. Expired records are cleaned up
when a new authorization starts. New tables `mcp_oauth_records` and
`mcp_write_audit` are created by the existing startup schema initialization.
No existing ledger columns or rows are migrated by this integration.

Every successful write and its before/after values are recorded in the audit
table in the same database transaction. Repeating the same `request_id` and
payload returns the saved result; reusing it for another action fails. Conditional
updates reject stale categories/budgets/assets. ChatGPT write confirmations should stay
enabled; tool annotations describe mutations but do not replace server permissions.

## GCP configuration

The existing service is `personal-finance`, project `personal-finance-wm-2026`,
region `europe-west2`. Its currently observed origin is:

`https://personal-finance-7d6i25rfda-nw.a.run.app`

Use these runtime environment values (the deployment helper sets them):

```dotenv
MCP_ENABLED=1
PUBLIC_BASE_URL=https://personal-finance-7d6i25rfda-nw.a.run.app
MCP_PUBLIC_URL=https://personal-finance-7d6i25rfda-nw.a.run.app/mcp
MCP_CLIENT_ID=personal-finance-chatgpt
MCP_REDIRECT_URI=https://chatgpt.com/connector_platform_oauth_redirect
ALLOW_DEV_LOGIN=0
```

Continue using the existing Google OAuth client, email allowlist, database, and
`APP_SECRET_KEY`. The app secret must be at least 32 characters. Confirm that the
Google client permits this callback (normally already configured for the website):

`https://personal-finance-7d6i25rfda-nw.a.run.app/auth/google`

Create a new Secret Manager secret, `personal-finance-mcp-client-secret`, containing
a randomly generated value of at least 32 characters. Store it in your password
manager as well: the same value goes into ChatGPT's OAuth client-secret field.
Give the existing runtime service account
`personal-finance-run@personal-finance-wm-2026.iam.gserviceaccount.com` Secret Accessor
on that secret. No OpenAI API key is required for MCP itself.

The app fails startup if MCP is enabled with incomplete configuration, insecure
URLs, development login, or missing Google credentials. It never exposes an
unauthenticated MCP fallback.

## Deploy and connect

After creating the secret and granting its runtime access:

```bash
bash scripts/gcp-mcp-deploy.sh
```

This helper updates the existing service, preserves its existing environment and
secret bindings, and builds from an explicit source allowlist so local finance
reports, `.env` files, and databases are not uploaded. It does not create a new
service or broaden IAM access. A deployment creates the two additive database
tables at startup. Record the previous serving revision for rollback.

### Add the connection in your ChatGPT account

The deployment is already complete. Start here to add the private MCP connection
to your own account; public plugin-directory submission is not required for this
developer-mode workflow.

These navigation labels come from OpenAI's current documentation, rather than an
inspection of your signed-in account. The specific official walkthrough is
[Connect and test your plugin → Add the MCP server](https://developers.openai.com/plugins/deploy/connect-chatgpt#add-the-mcp-server).

1. Open [ChatGPT](https://chatgpt.com) in your browser and sign into the account
   that should access your finance app.
2. Open your profile menu, then **Settings → Security and login**, and enable
   **Developer mode**. OpenAI currently lists Plus, Pro, Business, Enterprise, and
   Education web accounts as eligible; workspace policies can restrict access.
3. Go directly to [ChatGPT Plugins](https://chatgpt.com/plugins).
4. Click the **plus (+) button on the Plugins page**. This is the creation button
   on that page, not the attachment button beside a chat message. Developer mode
   must be enabled for it to create a developer-mode MCP app.
5. Enter the following connection details:

| Field | Value |
| --- | --- |
| Name | `Personal Finance` |
| Description | `Read my finance ledger and reports; update transaction categories and budgets.` |
| Connection | Public/remote HTTPS endpoint, rather than Tunnel |
| MCP server URL | `https://personal-finance-7d6i25rfda-nw.a.run.app/mcp` |
| Authentication | `OAuth` |
| OAuth client ID | `personal-finance-chatgpt` |
| OAuth client secret | Current value of `personal-finance-mcp-client-secret` in GCP Secret Manager |

6. To retrieve the client secret, open Google Cloud Console, choose project
   `personal-finance-wm-2026`, open **Secret Manager**, and open
   `personal-finance-mcp-client-secret`. View the enabled version's value and copy
   it into the OAuth client-secret field. The secret was already created during
   deployment. Do not use `GOOGLE_CLIENT_SECRET` or paste the secret into a chat.
7. Create the connection. Complete Google sign-in when prompted, using the same
   permitted Google account as the finance website. On the finance app's consent
   page, choose **Allow connection**.
8. After deploying the asset extension, review the discovered tools. Expect eleven: `list_accounts`, `list_categories`,
   `list_budgets`, `list_transactions`, `get_report_summary`,
   `update_transaction_category`, `set_budget`, `list_assets`, `get_net_worth`,
   `create_asset`, and `update_asset`. Developer-mode apps appear
   under **Drafts** in app settings.
9. Start a new chat. Open the **+** menu beside the message field, choose
   **Developer mode**, and select **Personal Finance** for the conversation.
10. Send: “Use Personal Finance to list my categories.” Then test a report before
    making a deliberate budget/category change with confirmation.

If **Developer mode**, the Plugins page, or its **+** creation button is missing,
record which step differs and which ChatGPT plan/workspace is selected. Do not
assume the documented interface is available in that account; check account and
workspace availability before changing the server.

If ChatGPT shows a redirect/callback error, compare its displayed callback to
`https://chatgpt.com/connector_platform_oauth_redirect`. The service advertises
RFC 9207 issuer identification for that stable callback. If your account shows a
different URI, configure the exact URI as `MCP_REDIRECT_URI` and redeploy; wildcard
callbacks are not accepted for arbitrary domains.

### Add the connection in the Gemini Web App (`gemini.google.com`)

The MCP server supports both ChatGPT and the Google Gemini web app simultaneously:
- Tool results are returned as JSON in `TextContent` as well as `structuredContent`.
- Official Google Connected Apps OAuth redirect endpoints (`https://oauth-redirect.googleusercontent.com/r/*`, `https://oauth-redirect.googleusercontent.com/a/*`, sandbox/test variants, and `https://vertexaisearch.cloud.google.com/oauth-redirect`) are allowlisted alongside `MCP_REDIRECT_URI`.
- Both `client_secret_post` and HTTP Basic (`client_secret_basic`) authentication are supported on `/token` and `/revoke`.

To connect your deployed Cloud Run MCP server in the Gemini web app:

1. Deploy the updated Cloud Run service (`bash scripts/gcp-mcp-deploy.sh`).
2. Open [Gemini Apps Developer Mode](https://gemini.google.com/devmode) in your browser (or go to [gemini.google.com](https://gemini.google.com) → **Settings** → **Gemini Apps Developer Mode**).
3. In the **Choose an app** dialog, click **+ Create new**.
4. In the **Connect to an MCP server** dialog, enter:
   - **MCP Server URL**: `https://personal-finance-7d6i25rfda-nw.a.run.app/mcp`
5. Click **Additional settings → Show more** (or select **Manual Client Registration** under the **Authentication** tab) and enter:
   - **OAuth Client ID**: `personal-finance-chatgpt`
   - **OAuth Client Secret**: Current value of `personal-finance-mcp-client-secret` in GCP Secret Manager
6. Click **Next**, review the security confirmation dialog, check **I understand and accept the security and privacy risks of connecting this custom app**, and click **Connect**.
7. Complete the Google OAuth login and click **Allow connection** on the `Connect Gemini to Personal Finance` consent screen.
8. In the **Save your custom app** dialog, enter the display name `Personal Finance`, verify that all 11 tools appear in **Available actions**, and click **Connect**.
9. In any Gemini chat on the web or mobile app, invoke your ledger with `@Personal Finance` or natural language prompts.

Example prompts:

- “Use Personal Finance to summarize April 2026 spending and business expenses.”
- “Find my grocery transactions for April 2026.”
- “List my assets and show my approximate net worth with valuation dates.”
- “Add a Cash asset named Savings worth £5,000.”
- “Read my Savings asset, then update its value to £5,250.”
- “Read my current grocery budget, then set it to £400 per month.”

## Verification and operation

Use an isolated Python 3.10+ environment and a disposable database:

```bash
python3.11 -m venv /tmp/finance-mcp-test-venv
/tmp/finance-mcp-test-venv/bin/pip install -e '.[mcp]' pytest
test_db_dir=$(mktemp -d)
DATABASE_URL="sqlite:///$test_db_dir/test.db" /tmp/finance-mcp-test-venv/bin/python -m pytest -q
```

Tests cover protocol initialization/tool calls, scope enforcement, report values,
pagination, archived periods, stale writes, retry idempotency, consent CSRF,
client authentication, exact callbacks, resource binding, PKCE, code replay,
token expiry/refresh/revocation, and removing owner access. Google sign-in is
represented by a test session; final Google/ChatGPT linking must be verified live.

After deployment, unauthenticated `POST /mcp` must return 401 with an OAuth resource
metadata challenge. Both discovery URLs must be public:

- `/.well-known/oauth-protected-resource/mcp`
- `/.well-known/oauth-authorization-server`

To stop all MCP access, update the service with `MCP_ENABLED=0`. This also hides
the OAuth endpoints while leaving the website usable. OAuth `/revoke` accepts
the configured client's credentials plus an access or refresh token and revokes
that grant. Removing an email from the allowlist stops its token access immediately
after the configuration rolls out. Website logout alone does not revoke an MCP grant.

Do not paste access/refresh tokens into conversations or logs. Audit rows contain
finance edits and should be protected with the same database access/backups as
the ledger. Deployments can roll back to an earlier Cloud Run revision; the new
tables can remain in place without affecting that revision.

References: [OpenAI MCP authentication](https://developers.openai.com/plugins/build/auth),
[MCP server guidance](https://developers.openai.com/plugins/build/mcp-server),
[ChatGPT developer mode](https://developers.openai.com/api/docs/guides/developer-mode).
