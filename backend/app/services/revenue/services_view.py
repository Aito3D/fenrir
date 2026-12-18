"""The « Services » view: one period's service revenue beside everything the services cost, and each service after
the labour its hours carry. `build_period` is pure; `read_period` gathers its inputs."""

import re
from dataclasses import dataclass

from backend.app.services.revenue.scope import RevenueDecision, ScopeItem, is_service_item, service_nature
from backend.app.services.revenue.series import RevenueLine, in_scope_lines, unit_cost_for

PRINTING = "Impression3D"
TOP_CUSTOMERS = 5
# Sold by the hour: a unit is an hour, more or less (the shop sometimes invoices 2 hours as one unit at twice the base).
_TIMED = re.compile(r'^(Modelisation3D|Scan3D|Usinage) - Prestation "AITO 3D"$')


@dataclass(frozen=True)
class PeriodInputs:
    lines: list[RevenueLine]  # the period's lines, any item
    items: dict[str, ScopeItem]
    decisions: list[RevenueDecision]
    rates: dict[str, float]  # item id -> Zoho rate, the default hourly base
    customer_names: dict[str, str] | None  # None when the caller may not see customers
    labor: list[dict]  # {"name", "hourlyRate", "hours", "cost"} over the period
    fixed: list[dict]  # {"id", "code", "name", "percent", "real", "estimated"}: the services' part, to date
    assets: list[dict]  # {"id", "name", "cost": the period's depreciation, "services": [service keys]}
    runs: dict  # production.run_details()
    time: dict  # production.read_service_time()


def default_timed(item: ScopeItem) -> bool:
    return bool(_TIMED.match(item.name.strip()))


def service_lines(inp: PeriodInputs) -> list[tuple[RevenueLine, ScopeItem]]:
    """The page's own services figure: lines in scope whose item sells on the services account."""
    return [
        (line, item)
        for line, item, _ in in_scope_lines(inp.lines, inp.items, inp.decisions)
        if item is not None and is_service_item(item)
    ]


def _top(by_customer: dict[str, float], names: dict[str, str] | None) -> list[dict] | None:
    if names is None:
        return None
    ranked = sorted(by_customer.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_CUSTOMERS]
    return [{"name": names.get(cid, cid), "revenue": amount} for cid, amount in ranked]


def _line_hours(line: RevenueLine, item: ScopeItem, inp: PeriodInputs) -> float:
    cfg = inp.time["items"].get(item.item_id) or {}
    if not cfg.get("timed", default_timed(item)):
        return 0.0
    base = cfg.get("hourlyBase") or inp.rates.get(item.item_id) or 0
    # The larger of the two: a unit invoiced at twice the base is two hours, a discounted hour is still an hour.
    return max(line.quantity, line.amount / base if base > 0 else 0.0, 0.0)


def build_period(inp: PeriodInputs) -> dict:
    services: dict[str, dict] = {}
    by_customer: dict[str, float] = {}
    own_costs: dict[str, float] = {}

    def service(key: str, name: str) -> dict:
        return services.setdefault(
            key,
            {
                "key": key,
                "name": name,
                "revenue": 0.0,
                "units": 0.0,
                "items": {},
                "byCustomer": {},
                "direct": {"filament": 0.0, "energy": 0.0, "wear": 0.0, "depreciation": 0.0, "items": 0.0},
                "hours": 0.0,
            },
        )

    for line, item in service_lines(inp):
        nature = service_nature(item.name, item.account_id, item.nature)
        s = service(nature or f"item:{item.item_id}", nature or item.name)
        s["revenue"] += line.amount
        s["units"] += line.quantity
        row = s["items"].setdefault(
            item.item_id, {"itemId": item.item_id, "name": item.name, "revenue": 0.0, "units": 0.0}
        )
        row["revenue"] += line.amount
        row["units"] += line.quantity
        s["byCustomer"][line.customer_id] = s["byCustomer"].get(line.customer_id, 0.0) + line.amount
        by_customer[line.customer_id] = by_customer.get(line.customer_id, 0.0) + line.amount
        s["hours"] += _line_hours(line, item, inp)
        unit_cost = unit_cost_for(line, item)
        if unit_cost:
            cost = line.quantity * unit_cost
            s["direct"]["items"] += cost
            own_costs[item.name] = own_costs.get(item.name, 0.0) + cost

    # The books' depreciation replaces the print log's wear, as everywhere on the page.
    runs = inp.runs if not inp.assets else {**inp.runs, "wear": {}}
    printing_costs = {part: sum(runs[part].values()) for part in ("filament", "energy", "wear")}
    if runs["count"] or any(printing_costs.values()):
        p = service(PRINTING, PRINTING)
        p["direct"].update(printing_costs)
        p["hours"] += runs["count"] * inp.time["minutesPerPrint"] / 60
    for asset in inp.assets:
        for key in asset["services"]:
            service(key, key)["direct"]["depreciation"] += asset["cost"] / len(asset["services"])

    paid_hours = sum(p["hours"] for p in inp.labor)
    labor_cost = sum(p["cost"] for p in inp.labor)
    hourly = labor_cost / paid_hours if paid_hours else 0.0
    counted = sum(s["hours"] for s in services.values())
    over = paid_hours > 0 and counted > paid_hours
    scale = paid_hours / counted if over else 1.0
    rows = []
    for s in services.values():
        hours = s["hours"] * scale
        labor = hours * hourly
        customers = s.pop("byCustomer")
        top = _top(customers, inp.customer_names)
        rows.append(
            {
                **s,
                "items": sorted(s["items"].values(), key=lambda r: -r["revenue"]),
                "customers": len(customers),
                "topCustomers": top,
                "otherCustomers": max(0, len(customers) - TOP_CUSTOMERS),
                "hours": hours,
                "labor": labor,
                "left": s["revenue"] - sum(s["direct"].values()) - labor,
            }
        )
    rows.sort(key=lambda r: (-r["revenue"], r["name"]))

    def family(key: str, lines: list[dict]) -> dict:
        lines = sorted((x for x in lines if x["amount"]), key=lambda x: -x["amount"])
        return {"key": key, "amount": sum(x["amount"] for x in lines), "lines": lines}

    def entry(label: str, amount: float, detail: str = "", estimated: bool = False) -> dict:
        return {"label": label, "detail": detail, "amount": amount, "estimated": estimated}

    fixed_lines = [
        entry(f["name"], f[part], f"{f['code']} · {f['percent']:g} %", part == "estimated")
        for f in inp.fixed
        for part in ("real", "estimated")
    ]
    families = [
        family(
            "labor", [entry(p["name"], p["cost"], f"{p['hourlyRate']:g} F/h · {p['hours']:g} h") for p in inp.labor]
        ),
        family("fixed", fixed_lines),
        family("depreciation", [entry(a["name"], a["cost"]) for a in inp.assets]),
        family("wear", [entry(str(k), v) for k, v in runs["wear"].items()]),
        family("filament", [entry(k, v) for k, v in runs["filament"].items()]),
        family("energy", [entry(str(k), v) for k, v in runs["energy"].items()]),
        family("items", [entry(k, v) for k, v in own_costs.items()]),
    ]
    families = sorted((f for f in families if f["amount"]), key=lambda f: -f["amount"])
    revenue = sum(r["revenue"] for r in rows)
    charges = sum(f["amount"] for f in families)
    unsold_hours = max(0.0, paid_hours - counted)
    return {
        "revenue": revenue,
        "charges": charges,
        "result": revenue - charges,
        "per100": charges / revenue * 100 if revenue > 0 else None,
        "paidHours": paid_hours,
        "hourlyCost": hourly,
        "prints": runs["count"],
        "overAllocated": over,
        "unsold": {"hours": unsold_hours, "cost": unsold_hours * hourly},
        "fixed": sum(x["amount"] for x in fixed_lines),
        "services": rows,
        "families": families,
        "topCustomers": _top(by_customer, inp.customer_names),
    }


def with_comparison(cur: dict, prev: dict) -> dict:
    """`cur` with the same figures of the period it is compared with."""
    prev_services = {s["key"]: s["revenue"] for s in prev["services"]}
    prev_families = {f["key"]: f["amount"] for f in prev["families"]}
    return {
        **cur,
        "prevRevenue": prev["revenue"],
        "prevCharges": prev["charges"],
        "prevResult": prev["result"],
        "services": [{**s, "prevRevenue": prev_services.get(s["key"], 0.0)} for s in cur["services"]],
        "families": [{**f, "prevAmount": prev_families.get(f["key"], 0.0)} for f in cur["families"]],
    }
