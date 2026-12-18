from backend.app.services.revenue.config import REVENUE_SERVICE_ACCOUNT_ID
from backend.app.services.revenue.scope import ScopeItem
from backend.app.services.revenue.series import RevenueLine
from backend.app.services.revenue.services_view import PeriodInputs, build_period, default_timed, with_comparison

S = REVENUE_SERVICE_ACCOUNT_ID
ITEMS = {
    "M": ScopeItem("M", 'Modelisation3D - Prestation "AITO 3D"', brand="Aito3D", account_id=S),
    "P": ScopeItem("P", 'Impression3D - Prestation "AITO 3D"', brand="Aito3D", account_id=S),
    "S": ScopeItem("S", "Starlink - Support Mini", brand="Aito3D", account_id=S),
    "G": ScopeItem("G", "PLA Basic", brand="Bambu Lab", account_id="other"),
}


def _line(item, quantity, amount, unit_cost=None, customer="c"):
    return RevenueLine("2026-11-03", item, customer, ITEMS[item].name, "", quantity, amount, unit_cost)


def _inp(**over):
    base = {
        "lines": [],
        "items": ITEMS,
        "decisions": [],
        "rates": {"M": 4500},
        "customer_names": {"c": "Client C", "c1": "Client 1"},
        "labor": [{"name": "A", "hourlyRate": 2000, "hours": 100, "cost": 200000}],
        "fixed": [],
        "assets": [],
        "runs": {"count": 20, "filament": {"PLA": 1000}, "energy": {1: 100}, "wear": {1: 50}},
        "time": {"minutesPerPrint": 15, "items": {}},
    }
    return PeriodInputs(**{**base, **over})


def _svc(view, key):
    return next(s for s in view["services"] if s["key"] == key)


def test_hours_take_the_larger_of_units_and_amount():
    v = build_period(_inp(lines=[_line("M", 1, 9000), _line("M", 2, 8000)]))
    m = _svc(v, "Modelisation3D")
    assert m["hours"] == 4 and m["labor"] == 8000 and m["left"] == 9000


def test_prints_carry_printing_and_the_rest_is_unsold():
    v = build_period(_inp(lines=[_line("P", 10, 50000), _line("M", 1, 4500)]))
    p = _svc(v, "Impression3D")
    assert p["hours"] == 5 and p["labor"] == 10000
    assert p["direct"] == {"filament": 1000, "energy": 100, "wear": 50, "depreciation": 0, "items": 0}
    assert v["unsold"] == {"hours": 94, "cost": 188000}
    assert v["charges"] == 201150 and v["result"] == 54500 - 201150


def test_over_allocation_scales_down():
    v = build_period(
        _inp(lines=[_line("P", 1, 1000), _line("M", 4, 18000)], time={"minutesPerPrint": 600, "items": {}})
    )
    assert v["overAllocated"] and v["unsold"] == {"hours": 0, "cost": 0}
    assert round(sum(s["labor"] for s in v["services"])) == 200000


def test_depreciation_follows_each_asset_and_replaces_wear():
    assets = [
        {"id": "a", "name": "PC", "cost": 30000, "services": ["Impression3D", "Modelisation3D"]},
        {"id": "b", "name": "Scan", "cost": 10000, "services": ["Scan3D"]},
    ]
    v = build_period(_inp(lines=[_line("P", 1, 1000)], assets=assets))
    assert _svc(v, "Impression3D")["direct"]["depreciation"] == 15000
    assert _svc(v, "Impression3D")["direct"]["wear"] == 0
    assert _svc(v, "Scan3D")["revenue"] == 0 and _svc(v, "Scan3D")["direct"]["depreciation"] == 10000
    assert "wear" not in {f["key"] for f in v["families"]}


def test_scope_and_untyped_items():
    v = build_period(_inp(lines=[_line("G", 1, 999), _line("S", 2, 13000)]))
    assert v["revenue"] == 13000 and [s["key"] for s in v["services"] if s["revenue"]] == ["item:S"]


def test_own_cost_credit_note_and_empty_month():
    v = build_period(_inp(lines=[_line("M", 2, 9000, unit_cost=100), _line("M", 0, -12000)]))
    m = _svc(v, "Modelisation3D")
    assert m["revenue"] == -3000 and m["direct"]["items"] == 200 and v["services"][-1]["key"] == "Modelisation3D"
    assert build_period(_inp(lines=[]))["per100"] is None


def test_customers_hidden_without_the_right():
    v = build_period(_inp(lines=[_line("M", 1, 4500, customer="c1")], customer_names=None))
    m = _svc(v, "Modelisation3D")
    assert v["topCustomers"] is None and m["topCustomers"] is None and m["customers"] == 1


def test_customers_named_and_ranked():
    v = build_period(_inp(lines=[_line("M", 1, 4500, customer="c1"), _line("M", 2, 9000, customer="c")]))
    assert v["topCustomers"] == [{"name": "Client C", "revenue": 9000}, {"name": "Client 1", "revenue": 4500}]
    assert _svc(v, "Modelisation3D")["otherCustomers"] == 0


def test_families_detail_and_total():
    fixed = [{"id": "f", "code": "613", "name": "Loyer", "percent": 50, "real": 800, "estimated": 200}]
    v = build_period(_inp(lines=[_line("P", 1, 1000)], fixed=fixed))
    fam = {f["key"]: f for f in v["families"]}
    assert [f["key"] for f in v["families"]][0] == "labor" and fam["labor"]["lines"][0]["label"] == "A"
    assert fam["fixed"]["amount"] == 1000 and [x["estimated"] for x in fam["fixed"]["lines"]] == [False, True]
    assert v["fixed"] == 1000 and v["charges"] == 200000 + 1000 + 1150


def test_default_timed_items():
    assert default_timed(ITEMS["M"]) and not default_timed(ITEMS["P"]) and not default_timed(ITEMS["S"])
    assert not default_timed(ScopeItem("U", 'Usinage - Vente "AITO 3D"', account_id=S))


def test_with_comparison_adds_previous_figures():
    cur = build_period(_inp(lines=[_line("M", 1, 9000)]))
    prev = build_period(_inp(lines=[_line("M", 1, 4500)]))
    out = with_comparison(cur, prev)
    assert out["prevRevenue"] == 4500 and _svc(out, "Modelisation3D")["prevRevenue"] == 4500
    assert next(f for f in out["families"] if f["key"] == "labor")["prevAmount"] == 200000


def test_with_comparison_without_a_previous_period():
    out = with_comparison(build_period(_inp(lines=[_line("M", 1, 9000)])), None)
    assert out["prevRevenue"] is None and out["services"][0]["prevRevenue"] is None
    assert out["families"][0]["prevAmount"] is None


def test_a_selected_asset_that_costs_nothing_this_period_still_replaces_wear():
    v = build_period(_inp(lines=[_line("P", 1, 1000)], depreciated=True))
    assert "wear" not in {f["key"] for f in v["families"]}
    assert _svc(v, "Impression3D")["direct"]["wear"] == 0 and v["charges"] == 200000 + 1100


def test_labour_detail_rounds_the_hours():
    labor = [{"name": "A", "hourlyRate": 2000, "hours": 98.4167, "cost": 196833.4}]
    v = build_period(_inp(lines=[_line("P", 1, 1000)], labor=labor))
    assert v["families"][0]["lines"][0]["detail"] == "2000 F/h · 98.4 h"
