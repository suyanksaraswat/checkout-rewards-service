"""All money is an int of minor units (cents). No floats anywhere in a price path."""


def line_total(unit_price_cents: int, quantity: int) -> int:
    return unit_price_cents * quantity


def percent_discount(subtotal_cents: int, percent: int) -> int:
    """Percent of a subtotal, rounded half-up to the cent, never more than the subtotal."""
    if subtotal_cents < 0:
        raise ValueError("subtotal must be non-negative")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    discount = (subtotal_cents * percent + 50) // 100
    return min(discount, subtotal_cents)
