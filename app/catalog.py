"""Product catalogue: products.yaml -> products table, plus the discount rule.

products.yaml is the source of truth for prices; config.yaml for discount limits.
"""
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app import settings
from app.models import Product


def max_discount_pct(plan: str, duration_months: int) -> float:
    rules = settings.config()["discount"]
    by_duration = rules.get("max_pct_by_duration_months", {})
    pct = float(by_duration.get(duration_months, by_duration.get(str(duration_months), 0)))
    cap = rules.get("plan_cap_pct", {}).get(plan)
    if cap is not None:
        pct = min(pct, float(cap))
    return pct


def sync_products(session: Session) -> int:
    """Replace the products table with what products.yaml says. Returns row count."""
    data = settings.products_file()
    session.execute(delete(Product))
    count = 0
    for p in data["plans"]:
        for months, price in p["prices"].items():
            months = int(months)
            session.add(Product(
                name=p["name"],
                plan=p["plan"],
                duration_months=months,
                price=float(price),
                features_json={
                    "description": p.get("description", ""),
                    "features": p.get("features", []),
                    "requires": p.get("requires", []),
                },
                max_discount_pct=max_discount_pct(p["plan"], months),
            ))
            count += 1
    session.flush()
    return count
