from backend.app.services.revenue.config import REVENUE_FILAMENT_ACCOUNT_ID
from backend.app.services.revenue.stock import filament_gap, stock_snapshot


def _item(**over) -> dict:
    return {
        "item_id": "1",
        "name": "PLA Basic",
        "brand": "Bambu Lab",
        "stock_on_hand": 4,
        "rate": 3000,
        "purchase_rate": 1500,
        "cf_prix_dealer_usd_unformatted": 2000,
        **over,
    }


def test_snapshot_values_in_scope_stock_at_dealer_cost_and_sale_price():
    snap = stock_snapshot(
        [
            _item(),
            _item(item_id="2", brand="Hobie"),  # the sailing business: out of scope
            _item(item_id="3", stock_on_hand=0),
            _item(item_id="4", stock_on_hand=-2),  # oversold in Zoho: not a stock
            _item(item_id="5", purchase_rate=None, cf_prix_dealer_usd_unformatted=None),
        ]
    )
    assert snap == {"cost": 8000, "sale": 12000, "noCost": 1}


def test_snapshot_reads_zoho_strings_and_blanks():
    assert stock_snapshot([_item(stock_on_hand="2.0", rate="", brand=" Bambu Lab ")]) == {
        "cost": 4000,
        "sale": 0,
        "noCost": 0,
    }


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
