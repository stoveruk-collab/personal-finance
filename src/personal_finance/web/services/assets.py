"""Shared asset validation, valuation dates, and current net worth calculations."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..models import ASSET_TYPES, Asset


def asset_today():
    return datetime.now(ZoneInfo("Europe/London")).date()


def validate_asset(name: str, asset_type: str, value: str):
    name = name.strip()
    if not name or len(name) > 120:
        raise ValueError("Enter an asset name between 1 and 120 characters.")
    if asset_type not in ASSET_TYPES:
        raise ValueError("Choose a valid asset type.")
    try:
        amount = Decimal(value.strip())
        if not amount.is_finite() or amount < 0 or amount > Decimal("99999999999999.99"):
            raise ValueError
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a non-negative GBP value with at most two decimal places (maximum 99,999,999,999,999.99).")
    return name, asset_type, amount


def net_worth_data(db):
    assets = db.scalars(select(Asset).order_by(Asset.name, Asset.id)).all()
    groups = [{"name": kind, "assets": [asset for asset in assets if asset.asset_type == kind],
               "total": sum((asset.value for asset in assets if asset.asset_type == kind), Decimal("0"))}
              for kind in ASSET_TYPES]
    return {"assets": assets, "groups": groups,
            "total": sum((asset.value for asset in assets), Decimal("0")),
            "oldest": min((asset.as_of for asset in assets), default=None),
            "latest": max((asset.as_of for asset in assets), default=None)}


def asset_record(asset):
    return {"id": asset.id, "name": asset.name, "asset_type": asset.asset_type,
            "value": format(asset.value, ".2f"), "as_of": asset.as_of.isoformat()}
