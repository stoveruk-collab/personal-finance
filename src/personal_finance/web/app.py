from __future__ import annotations

import csv
import io
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import uvicorn
from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload
from starlette.middleware.sessions import SessionMiddleware

from .db import Base, SessionLocal, engine, get_db
from .models import ASSET_TYPES, Asset, Account, BudgetSetting, Category, HistoricalReport, ImportBatch, ImportPreview, MappingRule, Transaction, User
from .parsing import build_fingerprint, dedupe_sort_key, existing_occurrence_counts, parse_uploaded_file, transaction_to_dict
from .reports import annual_report_data, available_years, budget_settings, close_year, format_gbp, month_name, month_options, monthly_report_data
from .seed import seed_defaults
from .services.assets import asset_today, validate_asset, net_worth_data
from .services.categorizer import CategoryGuess, guess_categories
from .settings import load_web_settings


settings = load_web_settings()
logger = logging.getLogger(__name__)
mcp_server = None
mcp_http_app = None
if os.environ.get("MCP_ENABLED", "0") == "1":
    from .mcp_server import build_mcp
    from .mcp_oauth import GoogleOAuthBridge, MCPSettings, build_http_app, connection_router

    mcp_config = MCPSettings.from_env(settings)
    mcp_provider = GoogleOAuthBridge(mcp_config, SessionLocal)
    mcp_server = build_mcp(mcp_config, SessionLocal, mcp_provider)
    mcp_http_app = build_http_app(mcp_server, mcp_config)


@asynccontextmanager
async def lifespan(application):
    on_startup()
    if mcp_server is not None:
        async with mcp_server.session_manager.run():
            yield
    else:
        yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key,
                   https_only=bool(settings.public_base_url.startswith("https://")))

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")

oauth = OAuth()
if settings.google_client_id and settings.google_client_secret:
    oauth.register(
        name="google",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )


def build_google_redirect_uri(request: Request) -> str:
    if settings.public_base_url:
        return f"{settings.public_base_url}/auth/google"
    return str(request.url_for("auth_google"))


def on_startup() -> None:
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_defaults(db)


def get_current_user(request: Request, db: Session) -> Optional[User]:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    return db.get(User, user_id)


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def store_preview(db: Session, payload: dict) -> str:
    preview_id = uuid.uuid4().hex
    db.merge(ImportPreview(id=preview_id, payload=json.dumps(payload)))
    db.commit()
    return preview_id


def load_preview(db: Session, preview_id: str) -> dict:
    record = db.get(ImportPreview, preview_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Preview not found.")
    return json.loads(record.payload)


def delete_preview(db: Session, preview_id: str) -> None:
    record = db.get(ImportPreview, preview_id)
    if record is not None:
        db.delete(record)
        db.commit()


def render_monthly_report_html(request: Request, report: dict) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="monthly_report.html",
        context={"request": request, "report": report, "format_gbp": format_gbp},
    )


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    account_count = db.scalar(select(func.count()).select_from(Account)) or 0
    transaction_count = db.scalar(select(func.count()).select_from(Transaction)) or 0
    open_years = sorted(set(db.scalars(select(Transaction.year)).all()), reverse=True)
    now = datetime.now(ZoneInfo("Europe/London"))
    current_year = now.year
    current_month = now.month
    current_month_label = f"{month_name(current_year, current_month)} {current_year}"
    current_report = monthly_report_data(db, current_year, current_month)
    budget_lookup = {
        budget.category.name: Decimal(str(budget.monthly_budget))
        for budget in budget_settings(db)
        if budget.category is not None
    }
    actual_lookup = {section["category"]: section["amount"] for section in current_report["expense_sections"]}
    transactions_by_category = {
        section["category"]: section["transactions"] for section in current_report["expense_sections"]
    }
    discretionary_exclusions = {"Rent", "Utilities & Taxes", "Business Expense"}
    watched_categories = [
        "Groceries & Supplies",
        "Dining & Food Delivery",
        "Discretionary Retail",
    ]
    watch_rows = []
    for category_name in watched_categories:
        actual = actual_lookup.get(category_name, Decimal("0"))
        budget = budget_lookup.get(category_name, Decimal("0"))
        watch_rows.append(
            {
                "category": category_name,
                "actual": actual,
                "budget": budget,
            }
        )
    watch_rows.append(
        {
            "category": "Business Expense Receivable",
            "actual": current_report["business_expense"]["net_receivable"],
            "budget": Decimal("0"),
        }
    )

    def build_chart_row(category_name: str, actual: Decimal, budget: Decimal, transactions: list[Transaction] | None = None) -> dict:
        scale_value = max(actual, budget, Decimal("1"))
        budget_width = (budget / scale_value) * Decimal("100") if budget > 0 else Decimal("0")
        actual_width = (actual / scale_value) * Decimal("100") if actual > 0 else Decimal("0")
        percent_of_budget = ((actual / budget) * Decimal("100")) if budget > 0 else Decimal("0")
        return {
            "category": category_name,
            "actual": actual,
            "budget": budget,
            "variance": budget - actual,
            "budget_width": float(budget_width),
            "actual_width": float(actual_width),
            "percent_of_budget": float(percent_of_budget),
            "is_over_budget": actual > budget if budget > 0 else actual > 0,
            "transactions": transactions or [],
        }

    overall_chart_row = build_chart_row(
        "Overall",
        current_report["total_expenses"],
        current_report["total_budget"],
    )
    discretionary_categories = [
        category_name
        for category_name in set(actual_lookup) | set(budget_lookup)
        if category_name not in discretionary_exclusions
    ]
    discretionary_chart_row = build_chart_row(
        "Discretionary",
        sum((actual_lookup.get(category_name, Decimal("0")) for category_name in discretionary_categories), Decimal("0")),
        sum((budget_lookup.get(category_name, Decimal("0")) for category_name in discretionary_categories), Decimal("0")),
    )

    chart_rows = []
    for category_name in sorted(set(actual_lookup) | set(budget_lookup)):
        actual = actual_lookup.get(category_name, Decimal("0"))
        budget = budget_lookup.get(category_name, Decimal("0"))
        if actual == 0 and budget == 0:
            continue
        chart_rows.append(build_chart_row(category_name, actual, budget, transactions_by_category.get(category_name, [])))
    auth_warning = None
    if not settings.allow_dev_login and not (settings.google_client_id and settings.google_client_secret):
        auth_warning = (
            "Google OAuth is not configured yet. Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, "
            "and ALLOWED_GOOGLE_EMAILS before using this app without development login."
        )
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "request": request,
            "user": user,
            "account_count": account_count,
            "transaction_count": transaction_count,
            "open_years": open_years,
            "auth_warning": auth_warning,
            "format_gbp": format_gbp,
            "current_month_label": current_month_label,
            "watch_rows": watch_rows,
            "overall_chart_row": overall_chart_row,
            "discretionary_chart_row": discretionary_chart_row,
            "chart_rows": chart_rows,
            "current_report": current_report,
        },
    )


@app.get("/reports", response_class=HTMLResponse)
def reports_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    period: str = Query(default="month"),
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
):
    month_choices = month_options(db)
    year_choices = available_years(db)
    default_month = month_choices[0] if month_choices else None
    selected_year = year or (default_month["year"] if default_month else (year_choices[0] if year_choices else datetime.utcnow().year))
    selected_month = month or (default_month["month"] if default_month else datetime.utcnow().month)
    if period == "year":
        report = annual_report_data(db, selected_year)
    else:
        report = monthly_report_data(db, selected_year, selected_month)
    return templates.TemplateResponse(
        request=request,
        name="reports_dashboard.html",
        context={
            "request": request,
            "user": user,
            "period": period,
            "selected_year": selected_year,
            "selected_month": selected_month,
            "month_choices": month_choices,
            "year_choices": year_choices,
            "report": report,
            "format_gbp": format_gbp,
        },
    )


@app.get("/healthz")
def healthcheck():
    return {"status": "ok", "app": settings.app_name}


@app.get("/login")
async def login(request: Request):
    if settings.allow_dev_login:
        return HTMLResponse("<a href='/login/dev'>Sign in with development login</a>")
    if not (settings.google_client_id and settings.google_client_secret):
        return HTMLResponse("Google OAuth is not configured yet. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.", status_code=500)
    redirect_uri = build_google_redirect_uri(request)
    return await oauth.google.authorize_redirect(request, redirect_uri)


@app.get("/login/dev")
def login_dev(request: Request, db: Session = Depends(get_db)):
    if not settings.allow_dev_login:
        raise HTTPException(status_code=404)
    user = db.scalar(select(User).where(User.email == "dev@example.com"))
    if user is None:
        user = User(email="dev@example.com", name="Development User", google_sub="dev-user")
        db.add(user)
        db.commit()
        db.refresh(user)
    request.session["user_id"] = user.id
    return RedirectResponse("/", status_code=303)


@app.get("/auth/google")
async def auth_google(request: Request, db: Session = Depends(get_db)):
    if not (settings.google_client_id and settings.google_client_secret):
        raise HTTPException(status_code=500, detail="Google OAuth is not configured.")
    token = await oauth.google.authorize_access_token(request)
    user_info = token["userinfo"]
    email = user_info["email"].strip().lower()
    if not user_info.get("email_verified") or email not in settings.allowed_google_emails:
        request.session.clear()
        return HTMLResponse(
            "Access denied. This app only allows Google sign-in for approved users.",
            status_code=403,
        )
    user = db.scalar(select(User).where(User.google_sub == user_info["sub"]))
    if user is None:
        user = User(email=email, name=user_info.get("name", email), google_sub=user_info["sub"])
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        user.email = email
        user.name = user_info.get("name", email)
        db.commit()
    request.session["user_id"] = user.id
    return_to = request.session.pop("mcp_return_to", "/")
    if not return_to.startswith("/mcp/connect?request_id="):
        return_to = "/"
    return RedirectResponse(return_to, status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/imports/new", response_class=HTMLResponse)
def import_form(request: Request, user: User = Depends(require_user)):
    return templates.TemplateResponse(
        request=request,
        name="import_upload.html",
        context={"request": request, "user": user},
    )


@app.post("/imports/preview", response_class=HTMLResponse)
async def import_preview(request: Request, files: list[UploadFile] = File(...), db: Session = Depends(get_db), user: User = Depends(require_user)):
    preview_started_at = time.perf_counter()
    categories = db.scalars(select(Category).where(Category.is_active.is_(True)).order_by(Category.name)).all()
    rows: list[dict] = []
    duplicate_count = 0
    seen_signature_counts: dict[str, int] = {}
    parsed_items = []

    upload_dir = settings.upload_root / uuid.uuid4().hex
    upload_dir.mkdir(parents=True, exist_ok=True)

    for uploaded in files:
        target = upload_dir / uploaded.filename
        target.write_bytes(await uploaded.read())
        parsed_items.extend(parse_uploaded_file(target, db))

    existing_counts = existing_occurrence_counts(db, parsed_items)
    preview_items = []
    for item in parsed_items:
        occurrence_index = seen_signature_counts.get(item.dedupe_signature, 0) + 1
        seen_signature_counts[item.dedupe_signature] = occurrence_index
        if occurrence_index <= existing_counts.get(item.dedupe_signature, 0):
            duplicate_count += 1
            continue
        preview_items.append((item, occurrence_index))

    unmapped_items = [item for item, _ in preview_items if item.category_name is None]
    ai_started_at = time.perf_counter()
    ai_guesses = await guess_categories(
        [category.name for category in categories],
        [item.raw_text for item in unmapped_items],
    )
    ai_elapsed = time.perf_counter() - ai_started_at
    ai_guess_iterator = iter(ai_guesses)

    for item, occurrence_index in preview_items:
        guess = next(ai_guess_iterator) if item.category_name is None else CategoryGuess(None, "", "")
        chosen_category = item.category_name or guess.category_name
        rows.append(
            {
                **transaction_to_dict(item),
                "selected_category_name": chosen_category or "",
                "ai_guess_reason": guess.reason,
                "ai_guess_model": guess.model,
                "default_rule_pattern": item.payee or item.raw_text,
                "occurrence_index": occurrence_index,
                "fingerprint": build_fingerprint(item.dedupe_signature, occurrence_index),
            }
        )

    rows.sort(
        key=lambda row: dedupe_sort_key(
            posted_at=datetime.fromisoformat(row["posted_at"]),
            account_name=row["account_name"],
            payee=row["payee"],
            amount=Decimal(row["amount"]),
        )
    )

    preview_id = store_preview(db, {"rows": rows, "uploaded_files": [file.filename for file in files], "upload_dir": str(upload_dir)})
    logger.info(
        "Import preview built: files=%s parsed=%s duplicates=%s rows=%s unmapped=%s ai_seconds=%.3f total_seconds=%.3f",
        len(files),
        len(parsed_items),
        duplicate_count,
        len(rows),
        len(unmapped_items),
        ai_elapsed,
        time.perf_counter() - preview_started_at,
    )
    return templates.TemplateResponse(
        request=request,
        name="import_preview.html",
        context={
            "request": request,
            "user": user,
            "preview_id": preview_id,
            "rows": rows,
            "categories": categories,
            "duplicate_count": duplicate_count,
        },
    )


@app.post("/imports/commit")
async def import_commit(request: Request, preview_id: str = Form(...), db: Session = Depends(get_db), user: User = Depends(require_user)):
    payload = load_preview(db, preview_id)
    rows = payload["rows"]

    batch = ImportBatch(uploaded_files=", ".join(payload["uploaded_files"]), imported_by_user_id=user.id, notes="")
    db.add(batch)
    db.flush()

    category_lookup = {category.name: category for category in db.scalars(select(Category)).all()}
    account_lookup = {account.name: account for account in db.scalars(select(Account)).all()}

    form = await request.form()
    imported_count = 0

    for index, row in enumerate(rows):
        category_name = form.get(f"category_{index}", row["selected_category_name"])
        account_name = row["account_name"]
        account = account_lookup.get(account_name)
        if account is None:
            account = Account(name=account_name, slug=account_name.lower().replace(" ", "-"))
            db.add(account)
            db.flush()
            account_lookup[account_name] = account
        category = category_lookup.get(category_name) if category_name else None
        tx = Transaction(
            fingerprint=row["fingerprint"],
            year=datetime.fromisoformat(row["posted_at"]).year,
            posted_at=datetime.fromisoformat(row["posted_at"]),
            amount=Decimal(row["amount"]),
            payee=row["payee"],
            memo=row["memo"],
            raw_text=row["raw_text"],
            source_file=row["source_file"],
            source_account_label=row["account_name"],
            matched_by=row["matched_by"],
            mapping_source=row["mapping_source"],
            review_note=row["review_note"],
            ai_guess_reason=row["ai_guess_reason"],
            ai_guess_model=row["ai_guess_model"],
            account_id=account.id,
            category_id=category.id if category else None,
            import_batch_id=batch.id,
        )
        db.add(tx)
        imported_count += 1

        save_rule = form.get(f"save_rule_{index}") == "on"
        rule_pattern = (form.get(f"rule_pattern_{index}") or "").strip()
        rule_match_type = (form.get(f"rule_match_type_{index}") or "contains").strip().lower()
        if save_rule and category and rule_pattern:
            existing_rule = db.scalar(
                select(MappingRule).where(
                    MappingRule.pattern == rule_pattern,
                    MappingRule.match_type == rule_match_type,
                    MappingRule.category_id == category.id,
                )
            )
            if existing_rule is None:
                db.add(
                    MappingRule(
                        priority=1000,
                        match_type=rule_match_type,
                        pattern=rule_pattern,
                        category_id=category.id,
                    )
                )

    db.commit()
    delete_preview(db, preview_id)
    return RedirectResponse(f"/imports/{batch.id}?imported={imported_count}", status_code=303)


@app.get("/imports/{batch_id}", response_class=HTMLResponse)
def import_result(batch_id: int, request: Request, imported: int = 0, db: Session = Depends(get_db), user: User = Depends(require_user)):
    batch = db.get(ImportBatch, batch_id)
    txs = db.scalars(
        select(Transaction)
        .options(joinedload(Transaction.account), joinedload(Transaction.category))
        .where(Transaction.import_batch_id == batch_id)
        .order_by(Transaction.posted_at, Transaction.id)
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="import_result.html",
        context={"request": request, "user": user, "batch": batch, "transactions": txs, "imported": imported, "format_gbp": format_gbp},
    )


@app.get("/reports/monthly/{year}/{month}", response_class=HTMLResponse)
def monthly_report(year: int, month: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return RedirectResponse(f"/reports?period=month&year={year}&month={month}", status_code=303)


@app.get("/reports/history/{report_id}", response_class=HTMLResponse)
def historical_report(report_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    report = db.get(HistoricalReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Historical report not found.")
    return HTMLResponse(report.html)


def parse_ledger_filters(
    account_id: Optional[str],
    month: Optional[str],
    search: Optional[str],
) -> tuple[Optional[int], Optional[datetime], Optional[datetime], str]:
    parsed_account_id: Optional[int] = None
    if account_id not in (None, ""):
        try:
            parsed_account_id = int(account_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="account_id must be an integer when provided.") from exc
    month_start: Optional[datetime] = None
    next_month_start: Optional[datetime] = None
    if month not in (None, ""):
        try:
            month_start = datetime.strptime(month, "%Y-%m")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="month must be in YYYY-MM format when provided.") from exc
        if month_start.month == 12:
            next_month_start = datetime(month_start.year + 1, 1, 1)
        else:
            next_month_start = datetime(month_start.year, month_start.month + 1, 1)
    search_text = (search or "").strip()
    return parsed_account_id, month_start, next_month_start, search_text


def ledger_transaction_query(
    account_id: Optional[int],
    month_start: Optional[datetime],
    next_month_start: Optional[datetime],
    search_text: str,
):
    query = (
        select(Transaction)
        .options(joinedload(Transaction.account), joinedload(Transaction.category))
        .order_by(Transaction.posted_at.desc(), Transaction.id.desc())
    )
    if account_id is not None:
        query = query.where(Transaction.account_id == account_id)
    if month_start is not None and next_month_start is not None:
        query = query.where(Transaction.posted_at >= month_start, Transaction.posted_at < next_month_start)
    if search_text:
        pattern = f"%{search_text}%"
        query = query.where(
            or_(
                Transaction.payee.ilike(pattern),
                Transaction.memo.ilike(pattern),
                Transaction.raw_text.ilike(pattern),
            )
        )
    return query


@app.get("/ledger", response_class=HTMLResponse)
def ledger(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    account_id: Optional[str] = Query(default=None),
    month: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
):
    parsed_account_id, month_start, next_month_start, search_text = parse_ledger_filters(
        account_id, month, search
    )
    query = ledger_transaction_query(parsed_account_id, month_start, next_month_start, search_text)
    transactions = db.scalars(query.limit(500)).all()
    accounts = db.scalars(select(Account).order_by(Account.name)).all()
    categories = db.scalars(select(Category).where(Category.is_active.is_(True)).order_by(Category.name)).all()
    month_values = []
    seen_months: set[str] = set()
    for posted_at in db.scalars(select(Transaction.posted_at).order_by(Transaction.posted_at.desc())).all():
        month_value = posted_at.strftime("%Y-%m")
        if month_value in seen_months:
            continue
        seen_months.add(month_value)
        month_values.append(
            {
                "value": month_value,
                "label": posted_at.strftime("%B %Y"),
            }
        )
    return templates.TemplateResponse(
        request=request,
        name="ledger.html",
        context={
            "request": request,
            "user": user,
            "transactions": transactions,
            "accounts": accounts,
            "categories": categories,
            "month_values": month_values,
            "selected_account_id": parsed_account_id,
            "selected_month": month or "",
            "search": search_text,
            "format_gbp": format_gbp,
        },
    )


@app.get("/ledger/export")
def export_ledger(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    account_id: Optional[str] = Query(default=None),
    month: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
):
    parsed_account_id, month_start, next_month_start, search_text = parse_ledger_filters(
        account_id, month, search
    )
    transactions = db.scalars(
        ledger_transaction_query(parsed_account_id, month_start, next_month_start, search_text)
    ).all()

    csv_file = io.StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerow(["Date", "Account", "Payee", "Memo", "Category", "Amount"])
    for transaction in transactions:
        writer.writerow(
            [
                transaction.posted_at.strftime("%Y-%m-%d"),
                transaction.account.name,
                transaction.payee,
                transaction.memo,
                transaction.category.name if transaction.category else "Uncategorised",
                f"{transaction.amount:.2f}",
            ]
        )

    filename = f"ledger-transactions-{month}.csv" if month else "ledger-transactions.csv"
    return Response(
        content=csv_file.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/ledger/transactions/{transaction_id}")
async def update_ledger_transaction(
    transaction_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    form = await request.form()
    category_id_raw = (form.get("category_id") or "").strip()
    account_id = (form.get("account_id") or "").strip()
    month = (form.get("month") or "").strip()
    search = (form.get("search") or "").strip()

    transaction = db.get(Transaction, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found.")

    category = None
    if category_id_raw:
        try:
            category_id = int(category_id_raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="category_id must be an integer when provided.") from exc
        category = db.get(Category, category_id)
        if category is None:
            raise HTTPException(status_code=404, detail="Category not found.")

    transaction.category_id = category.id if category else None
    db.commit()

    query_parts = []
    if account_id:
        query_parts.append(f"account_id={account_id}")
    if month:
        query_parts.append(f"month={month}")
    if search:
        query_parts.append(f"search={search}")
    query_string = f"?{'&'.join(query_parts)}" if query_parts else ""
    return RedirectResponse(f"/ledger{query_string}", status_code=303)


@app.get("/accounts/{account_id}/ledger", response_class=HTMLResponse)
def account_ledger(account_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return ledger(request=request, db=db, user=user, account_id=str(account_id), month=None, search=None)


@app.get("/categories", response_class=HTMLResponse)
def categories(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    categories = db.scalars(select(Category).order_by(Category.name)).all()
    return templates.TemplateResponse(
        request=request,
        name="categories.html",
        context={"request": request, "user": user, "categories": categories},
    )


@app.post("/categories")
def create_category(name: str = Form(...), db: Session = Depends(get_db), user: User = Depends(require_user)):
    cleaned = name.strip()
    if cleaned:
        category = Category(name=cleaned, is_active=True)
        db.add(category)
        db.commit()
    return RedirectResponse("/categories", status_code=303)


@app.get("/mappings", response_class=HTMLResponse)
def mappings(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    rules = db.scalars(
        select(MappingRule)
        .options(joinedload(MappingRule.category))
        .order_by(MappingRule.priority.desc(), MappingRule.pattern.asc())
    ).all()
    categories = db.scalars(select(Category).where(Category.is_active.is_(True)).order_by(Category.name)).all()
    return templates.TemplateResponse(
        request=request,
        name="mappings.html",
        context={"request": request, "user": user, "rules": rules, "categories": categories},
    )


@app.post("/mappings")
def create_mapping(
    pattern: str = Form(...),
    match_type: str = Form(...),
    category_id: int = Form(...),
    priority: int = Form(1000),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    db.add(MappingRule(priority=priority, match_type=match_type.strip().lower(), pattern=pattern.strip(), category_id=category_id))
    db.commit()
    return RedirectResponse("/mappings", status_code=303)


@app.post("/mappings/{rule_id}")
def update_mapping(
    rule_id: int,
    pattern: str = Form(...),
    match_type: str = Form(...),
    category_id: int = Form(...),
    priority: int = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    rule = db.get(MappingRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Mapping rule not found.")
    rule.pattern = pattern.strip()
    rule.match_type = match_type.strip().lower()
    rule.category_id = category_id
    rule.priority = priority
    db.commit()
    return RedirectResponse("/mappings", status_code=303)


@app.post("/categories/{category_id}")
def update_category(category_id: int, name: str = Form(...), is_active: Optional[str] = Form(None), db: Session = Depends(get_db), user: User = Depends(require_user)):
    category = db.get(Category, category_id)
    category.name = name.strip()
    category.is_active = is_active == "on"
    db.commit()
    return RedirectResponse("/categories", status_code=303)


@app.post("/budgets")
async def update_budgets(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    form = await request.form()
    records = db.scalars(select(BudgetSetting).options(joinedload(BudgetSetting.category))).all()
    by_id = {record.id: record for record in records}
    for key, value in form.multi_items():
        if not key.startswith("budget_"):
            continue
        budget_id = int(key.split("_", 1)[1])
        record = by_id.get(budget_id)
        if record is None:
            continue
        amount_text = str(value or "0").strip() or "0"
        record.monthly_budget = Decimal(amount_text)
    db.commit()

    redirect_period = str(form.get("period", "month"))
    redirect_year = str(form.get("year", "")).strip()
    redirect_month = str(form.get("month", "")).strip()
    target = f"/reports?period={redirect_period}"
    if redirect_year:
        target += f"&year={redirect_year}"
    if redirect_month:
        target += f"&month={redirect_month}"
    return RedirectResponse(target, status_code=303)


@app.get("/budgets", response_class=HTMLResponse)
def budgets_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    return templates.TemplateResponse(
        request=request,
        name="budgets.html",
        context={
            "request": request,
            "user": user,
            "budgets": budget_settings(db),
            "format_gbp": format_gbp,
        },
    )


@app.get("/years/close", response_class=HTMLResponse)
def year_close_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    years = sorted({year for year in db.scalars(select(Transaction.year)).all()}, reverse=True)
    return templates.TemplateResponse(
        request=request,
        name="year_close.html",
        context={"request": request, "user": user, "years": years},
    )


@app.post("/years/close")
def year_close_submit(request: Request, year: int = Form(...), db: Session = Depends(get_db), user: User = Depends(require_user)):
    def render_html(report: dict) -> str:
        template = templates.get_template("monthly_report.html")
        return template.render({"request": request, "user": user, "report": report, "format_gbp": format_gbp})

    close_year(db, year, render_html)
    return RedirectResponse("/", status_code=303)



def render_assets(request, db, user, *, error=None, form=None, editing_id=None):
    return templates.TemplateResponse(
        request=request, name="assets.html",
        context={"user": user, "assets": db.scalars(select(Asset).order_by(Asset.name, Asset.id)).all(),
                 "asset_types": ASSET_TYPES, "error": error, "form": form, "editing_id": editing_id,
                 "format_gbp": format_gbp},
        status_code=422 if error else 200,
    )


@app.get("/assets", response_class=HTMLResponse)
def assets_page(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return render_assets(request, db, user)


@app.post("/assets", response_class=HTMLResponse)
def create_asset(request: Request, name: str = Form(""), asset_type: str = Form(""), value: str = Form(""),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    try:
        name, asset_type, amount = validate_asset(name, asset_type, value)
    except ValueError as exc:
        return render_assets(request, db, user, error=str(exc), form={"name": name, "asset_type": asset_type, "value": value})
    db.add(Asset(name=name, asset_type=asset_type, value=amount, as_of=asset_today()))
    db.commit()
    return RedirectResponse("/assets", status_code=303)


@app.post("/assets/{asset_id}", response_class=HTMLResponse)
def update_asset(asset_id: int, request: Request, name: str = Form(""), asset_type: str = Form(""), value: str = Form(""),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found.")
    try:
        name, asset_type, amount = validate_asset(name, asset_type, value)
    except ValueError as exc:
        return render_assets(request, db, user, error=str(exc), editing_id=asset_id,
                             form={"name": name, "asset_type": asset_type, "value": value})
    if asset.value != amount:
        asset.as_of = asset_today()
    asset.name, asset.asset_type, asset.value = name, asset_type, amount
    db.commit()
    return RedirectResponse("/assets", status_code=303)


@app.get("/reports/net-worth", response_class=HTMLResponse)
def net_worth_report(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    return templates.TemplateResponse(
        request=request, name="net_worth.html",
        context={"user": user, **net_worth_data(db), "format_gbp": format_gbp},
    )



# Mount last so the existing website routes keep their normal authentication.
if mcp_http_app is not None:
    app.include_router(connection_router(mcp_provider, get_current_user, SessionLocal, templates))

    @app.get("/.well-known/oauth-protected-resource/mcp")
    @app.get("/.well-known/oauth-protected-resource")
    def mcp_resource_metadata():
        return {"resource": mcp_config.public_url, "authorization_servers": [mcp_config.issuer],
                "scopes_supported": ["finance:read", "finance:write"]}

    app.mount("/", mcp_http_app)


def run() -> None:
    uvicorn.run("personal_finance.web.app:app", host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")), reload=True)
