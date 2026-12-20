"""Invoice totals: line items, an optional percentage discount, then sales tax."""

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def subtotal(items: list[tuple[str, Decimal, int]]) -> Decimal:
    """Sum of unit price x quantity for each (name, unit_price, quantity)."""
    return sum((price * qty for _, price, qty in items), Decimal("0"))


def invoice_total(
    items: list[tuple[str, Decimal, int]], discount_pct: Decimal, tax_pct: Decimal
) -> Decimal:
    """Discount the subtotal, then add tax on the discounted amount. Rounded to cents."""
    discounted = subtotal(items) * (1 - discount_pct / 100)
    taxed = discounted * (1 + tax_pct / 100)
    return taxed.quantize(CENT)
