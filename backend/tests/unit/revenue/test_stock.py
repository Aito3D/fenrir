from datetime import datetime, timezone

from backend.app.services.revenue.config import REVENUE_FILAMENT_ACCOUNT_ID
from backend.app.services.revenue.scope import RevenueDecision, ScopeItem
from backend.app.services.revenue.stock import days_to_read, filament_gap, stock_detail, stock_value


def _item(item_id: str, **over) -> ScopeItem:
    return ScopeItem(**{"item_id": item_id, "name": "PLA Basic", "brand": "Bambu Lab", "unit_cost": 2000, **over})


def test_stock_value_counts_in_scope_items_at_dealer_cost_and_sale_price():
    items = {
        "1": _item("1"),
        "2": _item("2", brand="Hobie"),  # the sailing business: out of scope
        "3": _item("3", unit_cost=None),
        "4": _item("4", brand="Hobie"),  # out by its brand, in by a manual decision
        "5": _item("5"),  # in by its brand, out by a manual decision
    }
    decisions = {"4": RevenueDecision("4", True, ""), "5": RevenueDecision("5", False, "")}
    quantities = {"1": 4, "2": 9, "3": 1, "4": 1, "5": 7, "unknown": 3, "1b": 0}
    rates = {"1": 3000, "4": None}
    assert stock_value(quantities, items, decisions, rates) == {"cost": 10000, "sale": 12000, "noCost": 1}


def test_stock_detail_groups_by_brand_and_nature_largest_first():
    items = {
        "1": _item("1", name="PLA", nature="Filaments"),
        "2": _item("2", name="PETG", brand="SUNLU", nature="Filaments", unit_cost=1000),
        "3": _item("3", name="Nozzle", nature="3D Printer Replacement Parts"),
        "4": _item("4", name="No cost", unit_cost=None),
    }
    detail = stock_detail({"1": 4, "2": 2, "3": 1, "4": 5}, items, {}, {"1": 3000, "2": 1500, "3": 2500})
    assert detail["byBrand"] == [
        {"name": "Bambu Lab", "items": 2, "units": 5, "cost": 10000, "sale": 14500},
        {"name": "SUNLU", "items": 1, "units": 2, "cost": 2000, "sale": 3000},
    ]
    assert [(g["name"], g["cost"]) for g in detail["byNature"]] == [
        ("Filaments", 10000),
        ("3D Printer Replacement Parts", 2000),
    ]
    assert detail["top"][0] == {"name": "PLA", "units": 4, "cost": 8000, "sale": 12000}
    assert detail["noCost"] == [{"name": "No cost", "units": 5}]


def test_days_to_read_asks_for_today_then_the_missing_month_ends_newest_first():
    now = datetime(2026, 12, 9, 6, tzinfo=timezone.utc)
    assert days_to_read({}, "2026-12-08", now) == ["2026-12-08", "2026-11-30", "2026-10-31"]
    fresh = {"2026-12-08": {"readAt": "2026-12-09T03:00:00+00:00"}, "2026-11-30": {}}
    assert days_to_read(fresh, "2026-12-08", now) == ["2026-10-31", "2026-09-30", "2026-08-31"]
    stale = {"2026-12-08": {"readAt": "2026-12-08T20:00:00+00:00"}}
    assert days_to_read(stale, "2026-12-08", now)[0] == "2026-12-08"
    done = {d: {} for d in ["2025-12-31", "2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31"]}
    done |= {d: {} for d in ["2026-06-30", "2026-07-31", "2026-08-31", "2026-09-30", "2026-10-31", "2026-11-30"]}
    assert days_to_read({**fresh, **done}, "2026-12-08", now) == []


def _bucket(month: str, filament: float) -> dict:
    return {"key": month, "costParts": {"filament": filament, "energy": 9}}


def test_filament_gap_keeps_the_last_closed_months_both_sides_know():
    books = {
        m: {REVENUE_FILAMENT_ACCOUNT_ID: v, "other": 1}
        for m, v in [("2026-08", 100), ("2026-09", 200), ("2026-10", 300), ("2026-11", 400), ("2026-12", 50)]
    }
    buckets = [
        _bucket(m, f)
        for m, f in [
            ("2026-06", 1),
            ("2026-08", 80),
            ("2026-09", 150),
            ("2026-10", 250),
            ("2026-11", 390),
            ("2026-12", 40),
        ]
    ]
    gap = filament_gap(buckets, books, "2026-12-08", "2026-07-01")
    assert gap == {
        "months": [
            {"month": "2026-09", "books": 200, "printed": 150},
            {"month": "2026-10", "books": 300, "printed": 250},
            {"month": "2026-11", "books": 400, "printed": 390},
        ],
        "books": 900,
        "printed": 790,
    }


def test_filament_gap_is_none_without_a_comparable_month():
    assert filament_gap([_bucket("2026-11", 5)], {}, "2026-12-08", "2026-07-01") is None
    assert filament_gap([_bucket("2026-11", 5)], {"2026-11": {}}, "2026-12-08", None) is None
