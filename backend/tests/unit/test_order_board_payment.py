"""Payment, contact and reference facts of the Order Board."""

import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from backend.app.services.order_board_payment import (
    board_payments,
    order_contact,
    order_facts,
    order_payment,
    quote_number_missing,
)

TODAY = date(2026, 1, 20)


def inv(total, balance, *, due="2026-01-31", status="sent", n=1):
    return {
        "invoice_id": f"i{n}",
        "invoice_number": f"FAC-{n}",
        "date": "2026-01-05",
        "due_date": due,
        "total": total,
        "balance": balance,
        "status": status,
    }


def so(n, total, *, customer="c1", invoices=(), credit=0.0, fetched="2026-01-19T00:00:00+00:00"):
    return {
        "salesorder_id": f"so{n}",
        "customer_id": customer,
        "total": total,
        "invoices": list(invoices),
        "contact": {"unused_customer_credits": credit},
        "_fetched_at": fetched,
    }


def test_a_draft_invoice_is_listed_but_changes_no_figure():
    sent, draft = inv(1000, 500, n=1), inv(300, 300, status="draft", n=2)
    without = order_payment(so(1, 2000, invoices=[sent]), TODAY)
    with_draft = order_payment(so(1, 2000, invoices=[draft, sent]), TODAY)
    assert {k: v for k, v in with_draft.items() if k != "invoices"} == {
        k: v for k, v in without.items() if k != "invoices"
    }
    assert [i["id"] for i in with_draft["invoices"]] == ["i1", "i2"]
    assert with_draft["invoices"][-1]["status"] == "draft"


def test_invoices_carry_their_status_and_void_stays_out():
    pay = order_payment(so(1, 1000, invoices=[inv(1000, 0, status="paid"), inv(5, 5, status="void", n=2)]), TODAY)
    assert [(i["id"], i["status"]) for i in pay["invoices"]] == [("i1", "paid")]


@pytest.mark.parametrize(
    "order, expected",
    [
        (so(1, 1000), {"state": "unpaid", "pct": 0, "paid": 0, "rest": 1000, "left": 1000, "next_due": None}),
        (
            so(1, 128400, invoices=[inv(128400, 64200, due="2026-02-02")]),
            {
                "state": "partial",
                "pct": 50,
                "invoice_paid": 64200,
                "due": 64200,
                "overdue": 0,
                "rest": 0,
                "next_due": "2026-02-02",
            },
        ),
        (
            so(1, 714000, invoices=[inv(300000, 300000, due="2026-01-11")]),
            {"state": "unpaid", "overdue": 300000, "due": 0, "rest": 414000},
        ),
        (so(1, 4000, invoices=[inv(4000, 0, status="paid")]), {"state": "paid", "pct": 100, "left": 0}),
        (so(1, 1000, invoices=[inv(999, 0)]), {"state": "partial", "pct": 99}),  # floor, never rounds to 100
        (so(1, 20500, invoices=[inv(44939, 0)]), {"state": "paid", "pct": 100, "invoice_paid": 20500, "rest": 0}),
        (
            so(1, 20500, invoices=[inv(44939, 20000)]),
            {"state": "partial", "invoice_paid": 500, "due": 20000, "left": 20000, "rest": 0, "pct": 2},
        ),
        (so(1, 1000, invoices=[inv(5000, 5000)]), {"state": "unpaid", "invoice_paid": 0, "paid": 0, "left": 1000}),
        (
            so(1, 1000, invoices=[inv(1000, 0, status="void"), inv(1000, 1000, status="draft", n=2)]),
            {"state": "unpaid", "due": 0, "rest": 1000},
        ),
    ],
)
def test_payment_cases(order, expected):
    payment = order_payment(order, TODAY)
    assert {k: payment[k] for k in expected} == expected


@pytest.mark.parametrize("total", [0, None])
def test_no_total_means_no_payment(total):
    assert order_payment(so(1, total), TODAY) is None


def test_missing_fields_do_not_raise():
    assert order_payment({"total": 100, "invoices": [{"status": "sent"}]}, TODAY)["state"] == "unpaid"


def test_advance_only_covers_what_is_not_invoiced():
    order = so(1, 612000, invoices=[inv(250000, 0), inv(180000, 180000, n=2)])
    p = order_payment(order, TODAY, credit=500000)
    assert (p["advance"], p["paid"], p["rest"], p["left"], p["pct"], p["state"]) == (
        182000,
        432000,
        0,
        180000,
        70,
        "partial",
    )


def test_credit_is_shared_oldest_order_first():  # the spec's worked case
    pays = board_payments([so(1, 339500, credit=381100), so(2, 59422, credit=381100)], TODAY)
    assert (pays["so1"]["advance"], pays["so1"]["state"]) == (339500, "paid")
    assert (pays["so2"]["advance"], pays["so2"]["pct"], pays["so2"]["state"]) == (41600, 70, "partial")


def test_credit_comes_from_the_most_recently_fetched_detail():
    pays = board_payments(
        [
            so(1, 9000, credit=0, fetched="2026-01-10T00:00:00+00:00"),
            so(2, 9000, credit=5000, fetched="2026-01-19T00:00:00+00:00"),
        ],
        TODAY,
    )
    assert pays["so1"]["advance"] == 5000 and pays["so2"]["advance"] == 0


def test_orders_without_a_customer_id_share_nothing():
    pays = board_payments([so(1, 1000, customer="", credit=1000), so(2, 1000, customer="")], TODAY)
    assert pays["so1"]["advance"] == 0 and pays["so2"]["advance"] == 0


def ret(total, *, unused=None, status="paid"):
    """A quote's retainer as the sync stores it: ``unused`` is what its payments still hold."""
    return {
        "id": "r1",
        "number": "RET-1",
        "total": total,
        "balance": 0,
        "status": status,
        "unused": total if unused is None else unused,
    }


def test_retainer_counts_on_its_order():
    a = {**so(1, 1000, credit=100), "_retainers": [ret(100)]}
    pays = board_payments([so(2, 1000, credit=100), a], TODAY)
    assert (pays["so1"]["retainer"], pays["so1"]["paid"], pays["so1"]["advance"]) == (100, 100, 0)
    assert (pays["so2"]["advance"], pays["so2"]["paid"]) == (0, 0)


def test_leftover_credit_still_shared():
    a = {**so(1, 100, credit=150), "_retainers": [ret(100)]}
    pays = board_payments([a, so(2, 1000, credit=150)], TODAY)
    assert (pays["so1"]["retainer"], pays["so1"]["state"], pays["so1"]["advance"]) == (100, "paid", 0)
    assert pays["so2"]["advance"] == 50


def test_a_deposit_held_off_the_board_is_not_advance_for_another_order():
    # 100 of credit in Books, all of it a deposit on another quote or a finished order: this order has nothing.
    pays = board_payments([{**so(2, 80, credit=100), "_retainer_money": 100}], TODAY)
    assert (pays["so2"]["advance"], pays["so2"]["state"]) == (0, "unpaid")
    # The order's own deposit still counts on it, once: 250 of credit = its 100 deposit + 150 of plain advance.
    own = {**so(1, 100, credit=250), "_retainers": [ret(100)], "_retainer_money": 100}
    pays = board_payments([own, {**so(2, 1000, credit=250), "_retainer_money": 100}], TODAY)
    assert (pays["so1"]["retainer"], pays["so1"]["advance"], pays["so2"]["advance"]) == (100, 0, 150)


def test_a_drawn_retainer_counts_through_its_invoice_only():
    # Order 1000, retainer 500, 300 of other credit; package 1 invoiced at 600 with the 500 applied.
    drawn = {**so(1, 1000, invoices=[inv(600, 100)], credit=300), "_retainers": [ret(500, unused=0)]}
    p = board_payments([drawn], TODAY)["so1"]
    assert (p["retainer"], p["invoice_paid"], p["paid"], p["left"]) == (0, 500, 800, 200)  # the 300 is advance
    alone = order_payment(drawn, TODAY)
    assert (alone["retainer"], alone["paid"], alone["left"]) == (0, 500, 500)


def test_retainer_counts_its_unused_money_whatever_its_status():
    p = order_payment({**so(1, 1000), "_retainers": [ret(500, unused=200, status="partially_paid")]}, TODAY)
    assert (p["retainer"], p["paid"]) == (200, 200)
    assert order_payment({**so(1, 300), "_retainers": [ret(500)]}, TODAY)["retainer"] == 300  # capped by the order


def test_an_undrawn_retainer_survives_an_invoice_for_the_whole_order():
    """Total 100, deposit 30 paid on the quote: an invoice raised for 100 without drawing it still leaves 70 to pay."""
    before = order_payment({**so(1, 100), "_retainers": [ret(30)]}, TODAY)
    assert (before["retainer"], before["paid"], before["left"]) == (30, 30, 70)
    raised = {**so(1, 100, invoices=[inv(100, 100)], credit=80), "_retainers": [ret(30)]}
    p = board_payments([raised], TODAY)["so1"]
    assert (p["retainer"], p["invoice_paid"], p["advance"], p["paid"], p["left"], p["rest"]) == (30, 0, 0, 30, 70, 0)
    # Drawn later (in Books, or by Aito's sweep): the 30 moves from the retainer to the invoice; nothing new is paid.
    drawn = order_payment({**so(1, 100, invoices=[inv(100, 70)]), "_retainers": [ret(30, unused=0)]}, TODAY)
    assert (drawn["retainer"], drawn["invoice_paid"], drawn["paid"], drawn["left"]) == (0, 30, 30, 70)


def test_retainer_capped_by_what_invoices_have_not_settled():
    p = order_payment({**so(1, 100, invoices=[inv(100, 20)]), "_retainers": [ret(50)]}, TODAY)
    assert (p["invoice_paid"], p["retainer"], p["paid"], p["left"], p["advance"]) == (80, 20, 100, 0, 0)


def test_retainer_known_only_once_read():
    assert order_payment({**so(1, 1000), "estimate_id": "e1"}, TODAY)["retainer_known"] is False
    assert order_payment({**so(1, 1000), "estimate_id": "e1", "_retainers": []}, TODAY)["retainer_known"] is True
    assert order_payment(so(1, 1000), TODAY)["retainer_known"] is True


def test_contact_and_its_phone_fallback():
    order = {
        "contact_person_details": [
            {"first_name": " Teva ", "last_name": "Marchand", "email": " t@x.example ", "phone": "", "mobile": "  "}
        ],
        "billing_address": {"phone": "40 50 22 10"},
    }
    assert order_contact(order) == {
        "name": "Teva Marchand",
        "email": "t@x.example",
        "phone": "40 50 22 10",
        "mobile": "",
    }
    assert order_contact({"contact_person_details": []}) is None


def test_facts_and_links():
    shop = order_facts(
        {
            "sales_channel_formatted": "Shopify",
            "reference_number": "1042",
            "marketplace_so_id": "5550001112223",
            "account_identifier": "123a4b-56",
            "payment_terms_label": "-",
        }
    )
    assert shop["shopify_url"] == "https://admin.shopify.com/store/123a4b-56/orders/5550001112223"
    assert shop["payment_terms"] == ""
    assert shop["shopify_order"] == "1042" and shop["quote_number"] == ""
    converted = order_facts({"reference_number": "DEV26-2655", "estimate_id": "e1"})
    assert converted["shopify_url"] is None and converted["shopify_order"] == ""
    assert converted["quote_number"] == "DEV26-2655"  # Books writes the quote's number as the reference
    assert not quote_number_missing({"reference_number": "DEV26-2655", "estimate_id": "e1"})
    # A POS order with a quote: the reference is the Shopify number, the quote's number is read separately.
    pos = {"reference_number": "1102", "estimate_id": "e2"}
    assert quote_number_missing(pos) and order_facts(pos)["quote_number"] == ""
    assert order_facts({**pos, "estimate_number": "DEV26-2970"})["quote_number"] == "DEV26-2970"
    assert order_facts({})["reference"] == ""  # missing Zoho fields do not raise


def test_module_imports_without_order_board():  # order_board will import this module; no cycle allowed
    code = "import sys, backend.app.services.order_board_payment; assert 'backend.app.services.order_board' not in sys.modules"
    # From the repo root, wherever pytest was started: CI and test_backend.sh run it inside backend/.
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).resolve().parents[3])
