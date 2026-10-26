"""Explicit ledger operations shared by MCP tools and isolated database tests."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from ..models import ASSET_TYPES, Asset, Account, BudgetSetting, Category, HistoricalReport, MCPWriteAudit, Transaction, YearCategoryAggregate, YearClose
from .assets import asset_today, validate_asset, net_worth_data, asset_record
from ..reports import annual_report_data, monthly_report_data


def money(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Amount must be a decimal string.") from exc
    if not amount.is_finite() or amount < 0 or amount >= Decimal("10000000000"):
        raise ValueError("Budget must be nonnegative and less than 10000000000.")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError("Amount must have at most two decimal places.")
    return amount


def clean_report(value):
    """Keep report calculations; omit ORM detail rows and preserve exact money."""
    if isinstance(value, Decimal):
        return format(value, ".2f")
    if isinstance(value, dict):
        omitted = {"transactions", "excluded_transfers", "review_rows"}
        return {str(k): clean_report(v) for k, v in value.items() if k not in omitted}
    if isinstance(value, list):
        return [clean_report(v) for v in value]
    return value


class LedgerTools:
    def __init__(self, session_factory):
        self.sessions = session_factory

    def list_assets(self):
        with self.sessions() as db:
            return {"currency": "GBP", "asset_types": list(ASSET_TYPES),
                    "assets": [asset_record(a) for a in db.scalars(select(Asset).order_by(Asset.id))]}

    def get_net_worth(self):
        with self.sessions() as db:
            report = net_worth_data(db)
            return {"currency": "GBP", "estimated_net_worth": format(report["total"], ".2f"),
                    "asset_count": len(report["assets"]), "report_path": "/reports/net-worth",
                    "note": "Latest manually recorded asset values, assuming no liabilities. Temporary credit card balances are excluded. Each asset has its own valuation date; this is not a historical report or a ledger-derived balance.",
                    "oldest_as_of": report["oldest"].isoformat() if report["oldest"] else None,
                    "latest_as_of": report["latest"].isoformat() if report["latest"] else None,
                    "by_type": [{"asset_type": g["name"], "total": format(g["total"], ".2f")}
                                for g in report["groups"]],
                    "assets": [asset_record(a) for a in report["assets"]]}

    def create_asset(self, actor, request_id, name, asset_type, value):
        name, asset_type, amount = validate_asset(name, asset_type, value)
        def change(db):
            asset = Asset(name=name, asset_type=asset_type, value=amount, as_of=asset_today())
            db.add(asset)
            db.flush()
            return {"currency": "GBP", "asset": asset_record(asset), "request_id": request_id}
        return self._write(actor, request_id, "create_asset",
                           {"name": name, "asset_type": asset_type, "value": format(amount, ".2f")}, change)

    def update_asset(self, actor, request_id, asset_id, name, asset_type, value,
                     expected_name, expected_asset_type, expected_value, expected_as_of):
        name, asset_type, amount = validate_asset(name, asset_type, value)
        _, _, expected_amount = validate_asset(expected_name, expected_asset_type, expected_value)
        def change(db):
            asset = db.get(Asset, asset_id)
            if asset is None:
                raise ValueError("Asset not found. Read assets again.")
            previous = asset_record(asset)
            as_of = asset_today() if amount != expected_amount else expected_as_of
            result = db.execute(update(Asset).where(
                Asset.id == asset_id, Asset.name == expected_name,
                Asset.asset_type == expected_asset_type, Asset.value == expected_amount,
                Asset.as_of == expected_as_of,
            ).values(name=name, asset_type=asset_type, value=amount, as_of=as_of))
            if result.rowcount != 1:
                raise ValueError("Asset changed since it was read. Read assets again.")
            db.refresh(asset)
            return {"currency": "GBP", "previous_asset": previous, "asset": asset_record(asset),
                    "request_id": request_id}
        return self._write(actor, request_id, "update_asset",
                           {"asset_id": asset_id, "name": name, "asset_type": asset_type,
                            "value": format(amount, ".2f"), "expected_name": expected_name,
                            "expected_asset_type": expected_asset_type,
                            "expected_value": format(expected_amount, ".2f"),
                            "expected_as_of": expected_as_of.isoformat()}, change)

    def list_accounts(self):
        with self.sessions() as db:
            rows = db.execute(
                select(Account.id, Account.name, func.count(Transaction.id), func.sum(Transaction.amount))
                .outerjoin(Transaction).group_by(Account.id, Account.name).order_by(Account.id)
            ).all()
            return {"currency": "GBP", "note": "Imported open-ledger net totals, not bank balances. Archived transactions are excluded.",
                    "accounts": [{"id": r[0], "name": r[1], "transaction_count": r[2],
                                  "ledger_net": format(r[3] or Decimal(0), ".2f")} for r in rows]}

    def list_categories(self):
        with self.sessions() as db:
            return {"categories": [{"id": c.id, "name": c.name, "active": c.is_active}
                                   for c in db.scalars(select(Category).order_by(Category.id))]}

    def list_budgets(self):
        with self.sessions() as db:
            return {"currency": "GBP", "note": "One monthly target per category, applied retroactively to open reports.",
                    "budgets": [{"category_id": b.category_id, "category": b.category.name,
                                 "monthly_budget": format(b.monthly_budget, ".2f")}
                                for b in db.scalars(select(BudgetSetting).options(joinedload(BudgetSetting.category))
                                                    .order_by(BudgetSetting.category_id))]}

    def list_transactions(self, start_date: date, end_date: date, account_id=None,
                          category_id=None, search="", after_id=0, limit=50):
        if end_date < start_date or (end_date - start_date).days > 366:
            raise ValueError("Choose an inclusive date range of at most 367 days.")
        if end_date == date.max or not 1 <= limit <= 100 or after_id < 0:
            raise ValueError("Invalid date, cursor, or limit (1–100).")
        with self.sessions() as db:
            query = select(Transaction).options(joinedload(Transaction.category)).where(
                Transaction.posted_at >= datetime.combine(start_date, datetime.min.time()),
                Transaction.posted_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time()),
                Transaction.id > after_id)
            if account_id is not None:
                query = query.where(Transaction.account_id == account_id)
            if category_id is not None:
                query = query.where(Transaction.category_id == category_id)
            if search:
                query = query.where(or_(Transaction.payee.contains(search, autoescape=True),
                                        Transaction.memo.contains(search, autoescape=True)))
            rows = list(db.scalars(query.order_by(Transaction.id).limit(limit + 1)))
            archived = list(db.scalars(select(YearClose.year).where(
                YearClose.year.between(start_date.year, end_date.year)).order_by(YearClose.year)))
            return {"currency": "GBP", "order": "id ascending", "archived_years_excluded": archived,
                    "next_after_id": rows[limit - 1].id if len(rows) > limit else None,
                    "transactions": [{"id": t.id, "posted_at": t.posted_at.isoformat(),
                                      "amount": format(t.amount, ".2f"), "payee": t.payee, "memo": t.memo,
                                      "account_id": t.account_id, "category_id": t.category_id,
                                      "category": t.category.name if t.category else None} for t in rows[:limit]]}

    def get_report_summary(self, year: int, month=None):
        if not 1900 <= year <= 9998 or (month is not None and not 1 <= month <= 12):
            raise ValueError("Invalid reporting year or month.")
        with self.sessions() as db:
            closed = db.scalar(select(YearClose).where(YearClose.year == year))
            if closed:
                reports = db.scalars(select(HistoricalReport).where(HistoricalReport.year == year)
                                     .order_by(HistoricalReport.month)).all()
                result = {"currency": "GBP", "year": year, "month": month, "archived": True,
                          "note": "Detailed transactions were removed at year close. Monthly summaries are not stored as structured data; follow the saved HTML reports. Annual aggregates cover expenses only.",
                          "saved_reports": [{"name": r.report_name, "path": f"/reports/history/{r.id}"}
                                            for r in reports if month is None or r.month == month]}
                if month is None:
                    result["annual_expense_aggregates"] = [
                        {"category": a.category_name, "amount": format(a.amount, ".2f"),
                         "transaction_count": a.transaction_count}
                        for a in db.scalars(select(YearCategoryAggregate).where(
                            YearCategoryAggregate.year_close_id == closed.id).order_by(YearCategoryAggregate.category_name))]
                return result
            report = monthly_report_data(db, year, month) if month else annual_report_data(db, year)
            count = db.scalar(select(func.count()).select_from(Transaction).where(Transaction.year == year))
            if month:
                count = len(report["transactions"])
            return {"currency": "GBP", "archived": False, "transaction_count": count,
                    "note": "Uses the web app's reporting rules: transfers excluded; business expenses tracked separately. Budgets use current targets, with annual budgets based on months present.",
                    "report_path": f"/reports?period={'month' if month else 'year'}&year={year}" + (f"&month={month}" if month else ""),
                    "report": clean_report(report)}

    def _write(self, actor: str, request_id: str, operation: str, payload: dict, change: Callable):
        if not actor or len(actor) > 255 or not 8 <= len(request_id) <= 64:
            raise ValueError("An actor and a unique request_id of 8–64 characters are required.")
        encoded = json.dumps(payload, sort_keys=True)
        with self.sessions() as db:
            audit = MCPWriteAudit(actor=actor, request_id=request_id, operation=operation, payload=encoded)
            db.add(audit)
            try:
                db.flush()  # Unique key serializes simultaneous retries across instances.
            except IntegrityError:
                db.rollback()
                prior = db.scalar(select(MCPWriteAudit).where(MCPWriteAudit.request_id == request_id))
                if prior is None or (prior.actor, prior.operation, prior.payload) != (actor, operation, encoded):
                    raise ValueError("request_id was already used for a different operation.") from None
                return json.loads(prior.result)
            result = change(db)
            audit.result = json.dumps(result)
            db.commit()  # Audit and change succeed or roll back together.
            return result

    def update_transaction_category(self, actor, request_id, transaction_id, category_id, expected_category_id):
        def change(db):
            tx = db.get(Transaction, transaction_id)
            if tx is None:
                raise ValueError("Transaction not found (it may have been archived).")
            if db.scalar(select(YearClose.id).where(YearClose.year == tx.year)):
                raise ValueError("Cannot edit a closed year.")
            self._active_category(db, category_id)
            result = db.execute(update(Transaction).where(Transaction.id == transaction_id,
                               Transaction.category_id == expected_category_id).values(category_id=category_id))
            if result.rowcount != 1:
                raise ValueError("Category changed since it was read. Fetch the transaction again.")
            return {"transaction_id": transaction_id, "previous_category_id": expected_category_id,
                    "category_id": category_id, "request_id": request_id}
        return self._write(actor, request_id, "update_transaction_category",
                           {"transaction_id": transaction_id, "category_id": category_id,
                            "expected_category_id": expected_category_id}, change)

    @staticmethod
    def _active_category(db, category_id):
        category = db.get(Category, category_id)
        if category is None or not category.is_active:
            raise ValueError("Select an existing active category.")

    def set_budget(self, actor, request_id, category_id, monthly_budget, expected_monthly_budget):
        amount = money(monthly_budget)
        expected = money(expected_monthly_budget) if expected_monthly_budget is not None else None
        def change(db):
            self._active_category(db, category_id)
            if expected is None:
                if db.scalar(select(BudgetSetting.id).where(BudgetSetting.category_id == category_id)):
                    raise ValueError("Budget exists. Read its current value before updating.")
                db.add(BudgetSetting(category_id=category_id, monthly_budget=amount))
                try:
                    db.flush()
                except IntegrityError:
                    raise ValueError("Budget was created concurrently. Read it again.") from None
            else:
                result = db.execute(update(BudgetSetting).where(BudgetSetting.category_id == category_id,
                                    BudgetSetting.monthly_budget == expected).values(monthly_budget=amount))
                if result.rowcount != 1:
                    raise ValueError("Budget changed or does not exist. Read budgets again.")
            return {"category_id": category_id, "monthly_budget": format(amount, ".2f"),
                    "previous_monthly_budget": format(expected, ".2f") if expected is not None else None,
                    "currency": "GBP", "request_id": request_id}
        return self._write(actor, request_id, "set_budget",
                           {"category_id": category_id, "monthly_budget": format(amount, ".2f"),
                            "expected_monthly_budget": format(expected, ".2f") if expected is not None else None}, change)
