import pytest

from shop.money import percent_discount


@pytest.mark.parametrize(
    ("subtotal", "percent", "expected"),
    [
        (999, 10, 100),  # 99.9 -> 100: half-up
        (995, 10, 100),  # 99.5 -> 100: exact half rounds up
        (994, 10, 99),  # 99.4 -> 99
        (1, 10, 0),  # 0.1 -> 0: a 1-cent order gets no discount rather than a negative total
        (5, 10, 1),  # 0.5 -> 1
        (12345, 100, 12345),  # 100% makes the order free, never negative
        (0, 10, 0),
        (10_000_000_000_01, 15, 1_500_000_000_00),  # large values stay exact (no float)
    ],
)
def test_percent_discount_rounds_half_up_and_never_exceeds_subtotal(subtotal, percent, expected):
    discount = percent_discount(subtotal, percent)
    assert discount == expected
    assert 0 <= subtotal - discount <= subtotal


def test_percent_discount_rejects_out_of_range_percent():
    with pytest.raises(ValueError, match="percent"):
        percent_discount(100, 101)
