"""The stock adjustment's rules: what a line moves, which products it covers, how a day's document is merged."""

import pytest

from backend.app.services.revenue.scope import RevenueDecision
from backend.app.services.stock_adjustment import (
    LOCATION_ID,
    REASONS,
    Line,
    delta_of,
    in_scope,
    merge_lines,
    pick_todays,
)

PRODUCTION = REASONS[0]


def line(line_id, item_id, quantity, *, account="66407000000072209", location=LOCATION_ID, **extra):
    return {
        "line_item_id": line_id,
        "item_id": item_id,
        "quantity_adjusted": quantity,
        "adjustment_account_id": account,
        "location_id": location,
        **extra,
    }


def _short(lines):
    return [(ln.get("line_item_id"), ln["item_id"], ln["quantity_adjusted"]) for ln in lines]


def test_reasons_are_the_shops_with_production_first():
    assert [(r.label, r.reason_id, r.account_id) for r in REASONS] == [
        ("Mise en Production", "66407000008724542", "66407000000072209"),
        ("Réévaluation du stock", "66407000000030131", "66407000000000509"),
        ("Erreur de comptage STOCK", "66407000001701278", "66407000000043003"),
        ("Immobilisation (Actif fixe)", "66407000008724098", "66407000003055313"),
        ("Utilisation EPV", "66407000008835654", "66407000000072157"),
    ]
    assert LOCATION_ID == "66407000000220117"


def test_a_movement_stays_and_a_count_follows_live_stock():
    assert delta_of(Line("A", "delta", -2, 12), 11) == -2
    assert delta_of(Line("A", "count", 10, 12), 11) == -1
    assert delta_of(Line("A", "count", 8, 8.3), 8.3) == -0.3


def test_merge_sums_keeps_foreign_lines_and_adds_new_ones():
    existing = [line("l1", "A", -1, account="X"), line("l2", "B", -3)]
    out = merge_lines(existing, {"A": -1, "C": -2}, PRODUCTION)
    assert _short(out) == [("l1", "A", -2), ("l2", "B", -3), (None, "C", -2)]
    assert out[0]["adjustment_account_id"] == "X"
    assert out[2]["adjustment_account_id"] == "66407000000072209"
    assert out[2]["location_id"] == LOCATION_ID
    assert existing[0]["quantity_adjusted"] == -1  # the input is left alone


def test_merge_edge_cases():
    assert _short(merge_lines([line("l1", "A", -2), line("l2", "B", -1)], {"A": 2}, PRODUCTION)) == [("l2", "B", -1)]
    twice = [line("l1", "A", -1), line("l2", "A", -4)]
    assert _short(merge_lines(twice, {"A": -1}, PRODUCTION)) == [("l1", "A", -2), ("l2", "A", -4)]
    elsewhere = [line("l1", "A", -1, location="other")]
    assert _short(merge_lines(elsewhere, {"A": -1}, PRODUCTION)) == [("l1", "A", -1), (None, "A", -1)]


def test_merge_keeps_what_a_person_filled_in_on_a_line():
    extra = {
        "description": "pour la commande 12",
        "tags": [{"tag_id": "1"}],
        "project_id": "p",
        "item_custom_fields": [{"customfield_id": "c", "value": 1}],
        "serial_numbers": ["S1"],
    }
    noise = {"name": "Item", "item_total": -5, "asset_account_id": "z"}
    (out,) = merge_lines([line("l1", "A", -1, **extra, **noise)], {}, PRODUCTION)
    assert {k: out[k] for k in extra} == extra
    assert not set(noise) & set(out)


def _row(adjustment_id, **over):
    return {
        "inventory_adjustment_id": adjustment_id,
        "adjustment_type": "quantity",
        "date": "2026-12-15",
        "reason": "Mise en Production",
        "location_id": LOCATION_ID,
        "created_time": "2026-12-15T08:00:00-1000",
        **over,
    }


def test_todays_adjustment_is_the_latest_matching_one():
    rows = [
        _row("value", adjustment_type="value"),
        _row("yesterday", date="2026-12-14"),
        _row("other-reason", reason="Utilisation EPV"),
        _row("elsewhere", location_id="other"),
        _row("early"),
        _row("late", created_time="2026-12-15T16:00:00-1000"),
    ]
    assert pick_todays(rows, PRODUCTION, "2026-12-15") == "late"
    assert pick_todays(rows, PRODUCTION, "2026-12-16") is None


@pytest.mark.parametrize(
    ("item", "decision", "expected"),
    [
        ({"brand": "eSUN", "cf_nature_du_produit": "Filaments"}, None, True),
        ({"brand": "", "cf_nature_du_produit": "3D Printers"}, None, True),
        ({"brand": "Bambu Lab"}, None, True),
        ({"brand": "Hobie", "cf_nature_du_produit": "Cordage"}, None, False),
        ({"brand": "eSUN"}, False, False),
        ({"brand": "Hobie"}, True, True),
        ({"brand": "eSUN", "stock_on_hand": None}, None, False),
        ({"brand": "eSUN", "track_inventory": False}, None, False),
        ({"brand": "eSUN", "product_type": "service"}, None, False),
    ],
)
def test_scope_is_the_revenue_rule_on_stocked_goods(item, decision, expected):
    full = {
        "item_id": "A",
        "name": "Item",
        "stock_on_hand": 3,
        "product_type": "goods",
        "track_inventory": True,
        **item,
    }
    ruling = None if decision is None else RevenueDecision("A", decision, "2026-01-01")
    assert in_scope(full, ruling) is expected
