"""The « Services » view: one period's service revenue beside everything the services cost, and each service after
the labour its hours carry. `build_period` is pure; `read_period` gathers its inputs."""

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from backend.app.models.printer import Printer
from backend.app.models.revenue import RevenueItem
from backend.app.services.revenue import fixed_accounts, production, store
from backend.app.services.revenue.customers import customer_display_name
from backend.app.services.revenue.dates import days_in_month
from backend.app.services.revenue.scope import RevenueDecision, ScopeItem, is_service_item, service_nature
from backend.app.services.revenue.series import RevenueLine, in_scope_lines, js_round, unit_cost_for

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
    # An asset is selected, even one that costs nothing this period: the print log's wear is out, as in `/result`.
    depreciated: bool = False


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
    runs = {**inp.runs, "wear": {}} if inp.depreciated or inp.assets else inp.runs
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
            "labor",
            [entry(p["name"], p["cost"], f"{p['hourlyRate']:g} F/h · {round(p['hours'], 1):g} h") for p in inp.labor],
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


def with_comparison(cur: dict, prev: dict | None) -> dict:
    """`cur` with the same figures of the period it is compared with; None when that period has no costs yet."""
    if prev is None:
        return {
            **cur,
            "prevRevenue": None,
            "prevCharges": None,
            "prevResult": None,
            "services": [{**s, "prevRevenue": None} for s in cur["services"]],
            "families": [{**f, "prevAmount": None} for f in cur["families"]],
        }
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


@dataclass(frozen=True)
class Shared:
    """What every period of one answer reads once."""

    lines: list[RevenueLine]
    items: dict[str, ScopeItem]
    decisions: list[RevenueDecision]
    rates: dict[str, float]
    customer_names: dict[str, str] | None
    labor: list[dict]
    fixed_config: dict[str, dict]
    fixed_cache: dict
    depreciation: dict
    runs: tuple[list[production.Run], dict[int, production.MachineRate], float, production.FilamentPrices]
    printer_names: dict[int, str]
    time: dict


async def read_shared(conn: AsyncConnection, from_: str, to: str, with_customers: bool) -> Shared:
    lines = await store.read_lines(conn, from_, to)
    names = None
    if with_customers:
        facts = await store.read_customer_facts(conn)
        names = {c: customer_display_name(c, facts.get(c)) for c in {line.customer_id for line in lines}}
    rates = (await conn.execute(select(RevenueItem.item_id, RevenueItem.rate))).all()
    printers = (await conn.execute(select(Printer.id, Printer.name))).all()
    return Shared(
        lines=lines,
        items=await store.read_scope_items(conn),
        decisions=await store.read_decisions(conn),
        rates={item_id: rate for item_id, rate in rates if rate},
        customer_names=names,
        labor=await production.read_labor(conn),
        fixed_config=await production.read_fixed_accounts(conn),
        fixed_cache=await production.read_fixed_cache(conn),
        depreciation=await production.read_depreciation(conn),
        runs=await production.read_runs(conn),
        printer_names=dict(printers),
        time=await production.read_service_time(conn),
    )


def period_inputs(sh: Shared, from_: str, to: str, shares: tuple[float, float], current: bool) -> PeriodInputs:
    """One period of a single month, `from_` its first day. `shares` weigh its last day: (of the day gone, of the
    working window gone), (1, 1) for a whole day. `current` lets the running month project its usual charges."""
    day_share, work_share = shares
    month = from_[:7]
    labor = []
    for p in sh.labor:
        cost = sum(production.labor_by_day([p], to, from_, work_share).values())
        if cost:
            labor.append(
                {"name": p["name"], "hourlyRate": p["hourlyRate"], "hours": cost / p["hourlyRate"], "cost": cost}
            )
    # A month's fixed charge is spread evenly over its days, as `fixed_by_day` does.
    gone = (int(to[8:10]) - 1 + day_share) / days_in_month(int(month[:4]), int(month[5:7]))
    accounts = {a["id"]: a for a in sh.fixed_cache["accounts"]}
    fixed = []
    for account_id, cfg in sh.fixed_config.items():
        charge = fixed_accounts.account_charge(cfg, sh.fixed_cache["months"], account_id, month, current)
        if charge.services:
            account = accounts.get(account_id, {})
            fixed.append(
                {
                    "id": account_id,
                    "code": account.get("code", ""),
                    "name": account.get("name", account_id),
                    "percent": cfg.get("percent", 0),
                    "real": charge.real_services * gone,
                    "estimated": charge.est_services * gone,
                }
            )
    assets = []
    selected = production.selected_assets(sh.depreciation)
    for a in selected:
        cost = sum(production.depreciation_by_day([a], to, from_, day_share).values())
        if cost:
            services = production.asset_services(a, sh.depreciation["services"])
            assets.append({"id": a["id"], "name": a["name"], "cost": cost, "services": services})
    runs = production.run_details(*sh.runs, from_, to)
    for part in ("energy", "wear"):
        by_name: dict[str, float] = {}
        for printer_id, cost in runs[part].items():
            name = sh.printer_names.get(printer_id, "")
            by_name[name] = by_name.get(name, 0.0) + cost
        runs[part] = by_name
    return PeriodInputs(
        lines=[line for line in sh.lines if from_ <= line.day <= to],
        items=sh.items,
        decisions=sh.decisions,
        rates=sh.rates,
        customer_names=sh.customer_names,
        labor=labor,
        fixed=fixed,
        assets=assets,
        runs=runs,
        time=sh.time,
        depreciated=bool(selected),
    )


def time_settings(sh: Shared) -> dict:
    """The settings as the editor shows them: every item of the services account, defaults applied."""
    rows = []
    for item in sorted(sh.items.values(), key=lambda i: i.name.casefold()):
        if not is_service_item(item):
            continue
        cfg = sh.time["items"].get(item.item_id) or {}
        rows.append(
            {
                "itemId": item.item_id,
                "name": item.name,
                "timed": cfg.get("timed", default_timed(item)),
                "hourlyBase": cfg.get("hourlyBase") or sh.rates.get(item.item_id),
            }
        )
    return {"minutesPerPrint": sh.time["minutesPerPrint"], "items": rows}


_ONE_DECIMAL = frozenset({"hours", "paidHours", "per100", "units"})


def rounded(value: Any, key: str = "") -> Any:
    """Money to the franc (Math.round, as the page), hours, units and the per-100 figure to one decimal."""
    if isinstance(value, dict):
        return {k: rounded(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [rounded(v, key) for v in value]
    if isinstance(value, float):
        r = round(value, 1) if key in _ONE_DECIMAL else js_round(value)
        return int(r) if r == int(r) else r
    return value
