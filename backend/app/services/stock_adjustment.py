"""Stock adjustments written to Zoho Books from a list of 3D products: one quantity adjustment per day and reason.

The first list of the day creates the document, the next ones with the same reason edit it, whoever made it.
"""

from dataclasses import dataclass
from typing import Literal

from backend.app.services.revenue.scope import RevenueDecision, ScopeItem, classify_revenue_item

LOCATION_ID = "66407000000220117"  # SARL O'SEA
MAX_LINES = 100


@dataclass(frozen=True)
class Reason:
    """A Books adjustment reason and the account of its latest use there. Books silently replaces a wrong id."""

    label: str
    reason_id: str
    account_id: str


REASONS = (
    Reason("Mise en Production", "66407000008724542", "66407000000072209"),
    Reason("Réévaluation du stock", "66407000000030131", "66407000000000509"),
    Reason("Erreur de comptage STOCK", "66407000001701278", "66407000000043003"),
    Reason("Immobilisation (Actif fixe)", "66407000008724098", "66407000003055313"),
    Reason("Utilisation EPV", "66407000008835654", "66407000000072157"),
)

# What an existing line is sent back with; the rest of a Books line is computed there.
_LINE_FIELDS = (
    "line_item_id",
    "item_id",
    "quantity_adjusted",
    "adjustment_account_id",
    "location_id",
    "description",
    "tags",
    "project_id",
    "item_custom_fields",
    "serial_numbers",
)


@dataclass(frozen=True)
class Line:
    """``value`` is a movement (``delta``) or a counted quantity (``count``); ``expected_stock`` is the stock the
    operator confirmed against."""

    item_id: str
    mode: Literal["delta", "count"]
    value: int
    expected_stock: float


def in_scope(item: dict, decision: RevenueDecision | None) -> bool:
    """A 3D product by the /revenue rule, whose stock Books tracks. ``item`` is a Books item or its catalogue copy."""
    if (
        item.get("stock_on_hand") is None
        or item.get("track_inventory") is False
        or (item.get("product_type") or "").endswith("service")
    ):
        return False
    scope = ScopeItem(
        item_id=str(item.get("item_id") or ""),
        name=item.get("name") or "",
        brand=item.get("brand"),
        nature=item.get("cf_nature_du_produit"),
    )
    return classify_revenue_item(scope, decision).included


def delta_of(line: Line, live: float) -> float:
    return line.value if line.mode == "delta" else round(line.value - live, 6)


def merge_lines(existing: list[dict], deltas: dict[str, float], reason: Reason) -> list[dict]:
    """The document's lines with ``deltas`` added: an item already there at our location is summed, a line brought to
    0 is left out (which removes it), the others go back as they were."""
    left = dict(deltas)
    lines = []
    for old in existing:
        line = {k: old[k] for k in _LINE_FIELDS if old.get(k) not in (None, "", [])}
        if old.get("location_id") == LOCATION_ID and old["item_id"] in left:
            line["quantity_adjusted"] = round(old["quantity_adjusted"] + left.pop(old["item_id"]), 6)
            if line["quantity_adjusted"] == 0:
                continue
        lines.append(line)
    return lines + [
        {
            "item_id": item_id,
            "quantity_adjusted": delta,
            "adjustment_account_id": reason.account_id,
            "location_id": LOCATION_ID,
        }
        for item_id, delta in left.items()
    ]


def pick_todays(rows: list[dict], reason: Reason, today: str) -> str | None:
    """Id of today's latest adjustment with this reason. List rows name the reason but not its id."""
    matching = [
        r
        for r in rows
        if r.get("date") == today
        and r.get("reason") == reason.label
        and r.get("adjustment_type") == "quantity"
        and r.get("location_id") == LOCATION_ID
    ]
    if not matching:
        return None
    return str(max(matching, key=lambda r: r.get("created_time") or "")["inventory_adjustment_id"])
