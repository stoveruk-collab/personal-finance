# Personal Finance Ledger

`personal-finance` is a single-user finance app for importing manually downloaded bank and card exports, reviewing categorisation, and generating drill-down reporting from a clean ledger.

The project is designed for people who want:

- their own ledger and categorisation rules
- explicit import review before data is committed
- monthly and annual reporting without handing everything to a consumer finance product
- a deployable web app that can run locally or in the cloud

## What It Does

- Upload `.qif`, `.ofx`, and `.qfx` transaction files
- Detect account type from file content where possible
- De-duplicate transactions on import
- Apply editable mapping rules stored in the database
- Fall back to the OpenAI API when no mapping rule matches
- Let you override category suggestions before commit
- Show a combined ledger or account-specific ledger
- Generate monthly P&L views with expandable category detail
- Track assets and dated spot values in GBP, with an approximate net worth report
- Generate annual actual-vs-budget summaries
- Archive closed years while preserving aggregates and historical reports

## Architecture

![Personal Finance Ledger — Google Cloud Run Architecture](docs/personal_finance_bento.svg)

Architecture diagrams (`docs/personal_finance_bento.svg`, `docs/personal_finance_bento.dendrite`, and `docs/personal_finance_bento.drawio`) are included in `docs/`.

The application has three main layers:

1. `FastAPI` server-rendered web app
2. `SQLAlchemy` data model that works with local SQLite and hosted PostgreSQL
3. Import/report services for parsing bank exports, categorising transactions, and building reports

Main components:

- Web app: `src/personal_finance/web/app.py`
- Data model: `src/personal_finance/web/models.py`
- Import parsing: `src/personal_finance/web/parsing.py`
- AI categorisation: `src/personal_finance/web/services/categorizer.py`
- Reporting: `src/personal_finance/web/reports.py`

## Key Flows

### Import Review

1. Upload one or more transaction exports.
2. Review the preview table before commit.
3. See which rows matched a saved mapping rule.
4. See which rows were suggested by AI.
5. Override any category.
6. Optionally save a corrected rule for future imports.
7. Commit the cleaned batch into the ledger.

### Reporting

- Monthly reports group by posting month and expand into underlying transactions.
- Annual reports compare actuals against the current monthly budget.
- Budgets are intentionally simple: one retroactive monthly budget per category.

### Assets and Net Worth

- `/assets` adds and edits assets: Cash, Pension Fund, Investments, or Other.
- Values use GBP and support non-negative amounts to two decimal places.
- Creating an asset or changing its value stamps the London calendar date; name/type-only edits preserve it.
- `/reports/net-worth` totals the latest values by type and shows each asset’s “as of” date and the valuation date range.
- This is a current snapshot, assuming no liabilities and excluding temporary credit card balances; it does not retain valuation history or derive balances from the ledger.
- The new `assets` table is created automatically on application startup for existing SQLite and PostgreSQL databases.

### Ledger Browsing

- `/ledger` shows combined chronological detail
- `/accounts/<id>/ledger` filters to one account
- `/mappings` manages reusable categorisation rules
- `/budgets` manages monthly budget targets

## Authentication

The app uses Google OAuth for sign-in and supports a single allowed email address configured through environment variables.

## ChatGPT & Gemini MCP Integration

An optional authenticated `/mcp` endpoint lets ChatGPT and the Google Gemini web app
read the ledger and report summaries, query assets and net worth, change transaction
categories, and create/update monthly budgets and assets.
It runs in the same Cloud Run service and uses the existing Google login, with
finance-specific OAuth tokens stored as hashes in Cloud SQL. It is disabled by default.

See [the MCP setup and deployment guide](docs/chatgpt-mcp.md) for GCP Secret Manager
configuration, ChatGPT account linking, the supported tools, and local tests.
MCP requires Python 3.10+ and `pip install -e '.[mcp]'`; the container already uses Python 3.11.

## Local Development

```bash
cd personal-finance
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Create an environment file from the example:

```bash
cp .env.example .env
```

Then run:

```bash
personal-finance serve-web
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

## Environment

The important variables are:

- `APP_SECRET_KEY`
- `GOOGLE_CLIENT_ID`
- `GOOGLE_CLIENT_SECRET`
- `ALLOWED_GOOGLE_EMAILS`
- `OPENAI_API_KEY`
- `OPENAI_MODEL`
- `DATABASE_URL`

The repository includes safe sample files in `config/` that you can replace with your own mappings and budgets.

## Deployment

The current hosted shape for this app is:

- `Google Cloud Run` for the web application
- `Google Cloud SQL for PostgreSQL` for the live database
- `Google Secret Manager` for app secrets
- `Google OAuth` for authentication
- `Cloud SQL automated backups` for nightly database protection

Primary deployment helper:

- `scripts/gcp-cloudrun-deploy.sh`

Deployment guide:

- `docs/gcp-cloudrun.md`
- `docs/github-account.md`
- `docs/runbook.md`

Container build:

- `Dockerfile`

Legacy AWS notes:

- `docs/aws-lightsail.md`

## Privacy

This public repository intentionally ships with:

- sample mapping rules
- sample budgets
- sample paths
- placeholder environment examples

No live credentials, exported transaction files, or private finance data are required to use the project.
