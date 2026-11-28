"""Raising the real invoice from a finished project's quote.

Zoho has no "convert estimate to invoice" endpoint — Books' own KB says so
outright — so this builds the invoice itself and links it back with
``invoiced_estimate_id``. Books then fills the invoice's ``estimate_id``,
which is what ``list_project_invoices`` filters on and therefore the only
thing that makes the new invoice visible to the Invoice card at all.

The line items are COPIED FROM THE ESTIMATE rather than re-derived from the
project's tasks. Those two are normally identical, but not always: a quote
can carry lines this app did not write (retail items, a laser cut, a line
typed by hand in Books — see ``aito_quote_export.is_foreign``), and a
re-derivation would silently drop every one of them from the bill. Copying
also means the client is invoiced for exactly the document they accepted,
down to the rounding, which is the only defensible thing to put on an
invoice.

The deposits come from the CUSTOMER's payments (``GET /customerpayments``),
not from ``estimate["retainerinvoices"]``. A retainer invoice is a customer
document in Books: one raised from the quote appears in the estimate's list,
one raised by hand references no estimate and appears nowhere but on the
customer. Either way its payment is a customer ADVANCE with an
``unused_amount``, and applying it to an invoice means pointing that advance
at the invoice (``POST /invoices/{id}/credits``) — which is why this module
deals in ``payment_id`` rather than sending an amount. The payments list
carries the unused figure itself, so no per-retainer detail read is needed.
Verified against the live org (project 35, RET-00269, FA-26-4100; the
payments shape on HUNA DESIGN, 2026-09-15).

The estimate's own retainer list is still read for one thing: a retainer
with nothing left to spend — unpaid, or already drawn on another invoice —
is REPORTED, struck through, rather than dropped. A deposit missing from the
dialog reads as "there was no deposit", which is what makes someone bill it
twice.
"""

import logging
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.aito_project import AitoProject
from backend.app.services.zoho import (
    ZohoAmbiguous,
    ZohoNotConfiguredError,
    ZohoRateLimited,
    ZohoUnreachable,
    ZohoUpstreamError,
    zoho_service,
)

logger = logging.getLogger(__name__)

# Line-item fields Books will accept back on a create. Everything else it
# returns (line_item_id, item_total, tax_name, stock figures, the fifty
# inventory keys) is derived or belongs to the estimate's own lines, and
# echoing a foreign `line_item_id` into an INVOICE create would either be
# ignored or bind the new line to the estimate's row — neither is wanted.
#
# `name` earns its place for the lines that have no `item_id` (ad-hoc lines
# typed in Books), which would otherwise arrive nameless. A header is its
# own `line_item_category: "header"` row on estimates and invoices alike
# (see aito_quote_export.build_line_items), copied as that row alone so the
# invoice PDF keeps the same per-task grouping the quote had. Books returns
# its title as `name` but only stores one sent as `description`.
_LINE_FIELDS = ("item_id", "name", "description", "rate", "quantity", "unit", "tax_id", "item_order")


@dataclass
class RetainerCredit:
    """One deposit on the customer's account, and what of it can be spent.

    Usually a retainer invoice (named by its RET number), sometimes a plain
    advance payment with no retainer behind it (named by its payment number).
    ``applicable`` is the sum of its payments' UNUSED amounts, not its total:
    a retainer already drawn against an earlier invoice still reads
    ``status: paid`` with a full ``total``, and treating that as money would
    ask Books to spend the same deposit twice. ``total - applicable`` is
    therefore what the operator is shown as "not applied", whether the cause
    is an unpaid retainer or one already consumed.
    """

    id: str
    number: str
    status: str
    total: float
    applicable: float
    # (payment_id, unused amount), in the order Books listed them.
    payments: list[tuple[str, float]] = field(default_factory=list)
    # The retainer's own ``reference_number`` in Books, "" when there is no
    # retainer (a plain advance) or Books left it blank. Heimdall books every
    # paid link as a retainer carrying the QUOTE NUMBER here and never
    # attaches it to the estimate — this is how the sweep still recognises
    # that money as the quote's (see aito_invoice_sweep.linked_credits).
    reference: str = ""


@dataclass
class InvoicePlan:
    """Everything the confirm dialog shows and the create path then uses.

    Built by one pass over Books so the preview and the create agree about
    what is about to happen — the alternative, letting the create recompute
    its own view, is how a dialog ends up promising one thing and doing
    another.
    """

    # The estimate as Books returned it, kept whole so build_invoice_payload
    # can copy the fields that decide the total without a second read.
    estimate: dict
    estimate_id: str
    estimate_number: str
    customer_id: str
    currency_code: str
    total: float
    line_items: list[dict]
    retainers: list[RetainerCredit]


@dataclass
class RetainerApplication:
    """What actually happened to one retainer when the invoice was raised."""

    number: str
    total: float
    applied: float
    # What Books may or may not have taken when its answer was lost (timeout, 5xx): 0.0 = not that case.
    unknown_amount: float = 0.0
    # Set on the application Books answered 429 to; the retainers behind it were not tried.
    rate_limited: ZohoRateLimited | None = None
    # "applied" | "refused" (Books said no) | "unknown" (answer lost) | "not_attempted" (no share, or throttled before it).
    outcome: str = "applied"


def build_line_items(estimate_lines: list[dict]) -> list[dict]:
    """The estimate's lines, reduced to what an invoice create accepts.

    A header row is copied as ``{"line_item_category": "header",
    "description"}`` (its title) plus its ``item_order``: sent with the zero rate and quantity Books echoes on it, it would
    be an item. ``header_name`` is never sent — Books echoes it empty on every
    line and refuses a filled one since it moved headers to their own rows.

    Optional fields are omitted rather than sent empty: Books echoes
    ``discount: 0`` on every ordinary line, and sending it back would put a
    pointless discount column on the invoice PDF. ``discount`` is copied VERBATIM because Books
    echoes the long form it accepts (``"10.00%"`` for a ``"10%"`` push — see
    ``aito_quote_export.build_line_items``); re-deriving it as a bare number
    would be read as an amount, not a percent.
    """
    lines: list[dict] = []
    for source in estimate_lines:
        if source.get("line_item_category") == "header":
            # Books returns the title as `name`; a header sent with only `name` is dropped.
            header = {
                "line_item_category": "header",
                "description": source.get("name") or source.get("description") or "",
            }
            if source.get("item_order") not in (None, ""):
                header["item_order"] = source["item_order"]  # its place among the lines
            lines.append(header)
            continue
        line = {key: source[key] for key in _LINE_FIELDS if source.get(key) not in (None, "")}
        if source.get("discount"):
            line["discount"] = source["discount"]
        lines.append(line)
    return lines


def _unused(payment: dict) -> float:
    try:
        return float(payment.get("unused_amount") or 0)
    except (TypeError, ValueError):
        return 0.0


async def customer_credits(db: AsyncSession, estimate: dict) -> list[RetainerCredit]:
    """Every deposit the estimate's customer can spend, plus the estimate's
    own retainers that cannot be, reported.

    Spendable first, oldest first — Books lists payments newest first, and
    spending the oldest deposit first is what an accountant would do
    (``share_out`` spends in list order). Payments of one retainer are one
    row, keyed by the retainer's id and named by its RET number; a plain
    advance with no retainer behind it is its own row, named by its payment
    number since it has no other name. The RET numbers cost one list read of
    the customer's retainers, and only when some payment came from one.

    Then the estimate's retainers with nothing on account — unpaid, or drawn
    on an earlier invoice — with ``applicable`` 0, so the dialog strikes
    them through instead of hiding them.
    """
    customer_id = str(estimate.get("customer_id") or "")
    payments = [p for p in await zoho_service.list_customer_payments(db, customer_id) if _unused(p) > 0]
    # Undated rows (which Books never sends, but a fake might) sort last
    # rather than first, so a missing date never jumps a real deposit.
    payments.sort(key=lambda p: (not p.get("date"), str(p.get("date") or "")))
    numbers: dict[str, str] = {}
    references: dict[str, str] = {}
    if any(p.get("retainerinvoice_id") for p in payments):
        for retainer in await zoho_service.list_customer_retainers(db, customer_id):
            retainer_id = str(retainer.get("retainerinvoice_id") or "")
            numbers[retainer_id] = str(retainer.get("retainerinvoice_number") or "")
            references[retainer_id] = str(retainer.get("reference_number") or "")

    by_id: dict[str, RetainerCredit] = {}
    for payment in payments:
        payment_id = str(payment.get("payment_id") or "")
        retainer_id = str(payment.get("retainerinvoice_id") or "")
        unused = _unused(payment)
        key = retainer_id or payment_id
        credit = by_id.get(key)
        if credit is None:
            number = numbers.get(retainer_id) if retainer_id else None
            if not number:
                number = f"#{payment.get('payment_number')}" if payment.get("payment_number") else key
            credit = by_id[key] = RetainerCredit(
                id=key,
                number=number,
                status="paid",
                total=0.0,
                applicable=0.0,
                reference=references.get(retainer_id, "") if retainer_id else "",
            )
        credit.total += float(payment.get("amount") or 0)
        credit.applicable += unused
        credit.payments.append((payment_id, unused))

    credits = list(by_id.values())
    for entry in estimate.get("retainerinvoices") or []:
        retainer_id = str(entry.get("retainerinvoice_id") or "")
        if retainer_id and retainer_id in by_id:
            continue
        credits.append(
            RetainerCredit(
                id=retainer_id,
                number=str(entry.get("retainerinvoice_number") or retainer_id),
                status=str(entry.get("status") or ""),
                total=float(entry.get("total") or 0),
                applicable=0.0,
            )
        )
    return credits


async def plan_invoice(db: AsyncSession, project: AitoProject) -> InvoicePlan:
    """Read Books and work out what invoicing this project would do.

    Pure reads. Safe to call from the preview route and again from the create
    route — and the create route DOES call it again rather than trusting
    whatever the dialog echoes back, for the same reason ``send_invoice_email``
    re-reads its recipients: a client-supplied plan is not a plan.
    """
    estimate = await zoho_service.get_estimate(db, project.quote_id or "")
    retainers = await customer_credits(db, estimate)
    if str(estimate.get("customer_id") or "") == (await zoho_service.get_default_contact(db))[0]:
        # The walk-in contact is shared by strangers: only this quote's own deposits are spent, never a
        # deposit another walk-in paid on theirs.
        from backend.app.services.aito_invoice_sweep import linked_credits  # imports this module

        retainers = linked_credits(estimate, retainers, project.quote_number)
    return InvoicePlan(
        estimate=estimate,
        estimate_id=str(estimate.get("estimate_id") or project.quote_id or ""),
        estimate_number=str(estimate.get("estimate_number") or project.quote_number or ""),
        # The estimate's customer, not the project's: the estimate is what is
        # being billed, and a project row whose client_id drifted from the
        # quote it was imported from must not bill a different contact.
        customer_id=str(estimate.get("customer_id") or ""),
        currency_code=str(estimate.get("currency_code") or ""),
        total=float(estimate.get("total") or 0),
        line_items=build_line_items(estimate.get("line_items") or []),
        retainers=retainers,
    )


def build_invoice_payload(plan: InvoicePlan) -> dict:
    """The body of ``POST /invoices``.

    Deliberately minimal. Notes, terms and template are NOT copied from the
    estimate: Books fills those from the INVOICE defaults, which is what the
    org's own quote-to-invoice conversion does (verified on FA-26-4100, whose
    terms are the invoice template's reserve-of-property clause, not the
    estimate's deposit clause). Copying them would put quote wording on a
    bill.

    What is copied is everything that decides the TOTAL — currency, inclusive
    tax, and the two discount switches — so the invoice adds up to the figure
    the client accepted rather than to whatever the org default would make of
    the same lines.
    """
    payload: dict = {
        "customer_id": plan.customer_id,
        # The link, and it must be spelled `invoiced_estimate_id`: that is the
        # only estimate field in Books' `create-an-invoice-request` schema
        # ("Use this field when creating an invoice from an existing
        # estimate"). `estimate_id` is a RESPONSE and list-filter field; sent
        # in a create body Books drops it without a word, which is how
        # FA-26-4331 was raised unlinked — invisible to
        # `list_project_invoices`, to the duplicate guard, to the balance
        # sweep, and to `_is_locked`, all of which key off the estimate.
        "invoiced_estimate_id": plan.estimate_id,
        "line_items": plan.line_items,
    }
    for key in ("currency_id", "is_inclusive_tax", "discount_type", "is_discount_before_tax"):
        if plan.estimate.get(key) not in (None, ""):
            payload[key] = plan.estimate[key]
    # The rest of what decides the total, when the quote was given one in Books. Omitted when zero, like a line's
    # discount: Books echoes 0 on every estimate.
    for key in ("discount", "adjustment", "adjustment_description", "shipping_charge"):
        if plan.estimate.get(key) and plan.estimate[key] not in ("0", "0.00", "0.00%"):
            payload[key] = plan.estimate[key]
    return payload


def share_out(retainers: list[RetainerCredit], balance: float) -> list[tuple[RetainerCredit, list[dict]]]:
    """How much of each retainer goes on an invoice with this balance.

    Every application is capped at what is STILL owed after the retainers
    ahead of it — Books rejects an over-application outright, and two
    deposits that together exceed a job that shrank is a real case. First
    listed, first spent: Books orders an estimate's retainers by date, and
    spending the oldest deposit first is what an accountant would do.

    Shared by the preview and the create so the confirm dialog cannot
    promise a split the create then does differently. Returns each retainer
    with the ``invoice_payments`` entries it contributes — empty for one with
    nothing left to spend, which the callers still report rather than drop.
    """
    shares: list[tuple[RetainerCredit, list[dict]]] = []
    remaining = balance
    for retainer in retainers:
        payments: list[dict] = []
        for payment_id, unused in retainer.payments:
            if remaining <= 0:
                break
            amount = min(unused, remaining)
            payments.append({"payment_id": payment_id, "amount_applied": amount})
            remaining -= amount
        shares.append((retainer, payments))
    return shares


async def apply_retainers(
    db: AsyncSession, invoice_id: str, balance: float, retainers: list[RetainerCredit]
) -> list[RetainerApplication]:
    """Point each retainer's unused advance payments at the new invoice.

    One Books call per retainer, each carrying all of that retainer's
    payments, so a failure costs one deposit rather than all of them.

    Never raises. The invoice already exists at this point; a failure here
    leaves an unpaid invoice and a report saying so, which the operator can
    settle in Books in one click. Blowing up instead would tell them the
    whole thing failed while a real invoice sat in their books.
    """
    applications: list[RetainerApplication] = []
    # Computed up front, in one pass, rather than re-derived as we go: a
    # retainer whose application FAILS must not hand its share to the ones
    # behind it. Books would accept that (the balance really is still owed),
    # but it would silently spend a different deposit than the dialog named.
    throttle: ZohoRateLimited | None = None
    for retainer, payments in share_out(retainers, balance):
        applied = sum(p["amount_applied"] for p in payments)
        unknown_amount = 0.0
        hit = None
        outcome = "applied" if payments else "not_attempted"
        if throttle is not None:
            # Books is throttling: do not spend more calls, report the rest as not applied.
            applied = 0.0
            outcome = "not_attempted"
        elif payments:
            try:
                await zoho_service.apply_invoice_credits(db, invoice_id, payments)
            except (ZohoNotConfiguredError, ZohoUpstreamError) as e:
                if isinstance(e, ZohoRateLimited):
                    throttle = hit = e
                elif isinstance(e, ZohoUnreachable | ZohoAmbiguous):
                    unknown_amount = round(applied, 2)
                # A 429 is a retryable "not tried", not Books refusing the deposit.
                outcome = "unknown" if unknown_amount else ("not_attempted" if hit else "refused")
                # Nothing was applied. The share is NOT handed to the
                # retainers behind it — see the comment above the loop.
                applied = 0.0
                logger.warning(
                    "Aito invoice %s: applying retainer %s failed, invoice left unpaid by it: %s",
                    invoice_id,
                    retainer.number,
                    e,
                )
        applications.append(
            RetainerApplication(
                number=retainer.number,
                total=retainer.total,
                applied=applied,
                unknown_amount=unknown_amount,
                rate_limited=hit,
                outcome=outcome,
            )
        )
    return applications
