from decimal import Decimal

from invoicing.totals import invoice_total, subtotal

ITEMS = [("widget", Decimal("19.99"), 3), ("gadget", Decimal("5.25"), 2)]


def test_subtotal():
    assert subtotal(ITEMS) == Decimal("70.47")


def test_no_discount_no_tax():
    assert invoice_total(ITEMS, Decimal("0"), Decimal("0")) == Decimal("70.47")


def test_discount_then_tax():
    # 70.47 - 15% = 59.8995 -> +8.25% tax = 64.84120875 -> 64.84 (half-up)
    assert invoice_total(ITEMS, Decimal("15"), Decimal("8.25")) == Decimal("64.84")


def test_rounding_is_half_up():
    items = [("x", Decimal("0.125"), 1)]
    assert invoice_total(items, Decimal("0"), Decimal("0")) == Decimal("0.13")
