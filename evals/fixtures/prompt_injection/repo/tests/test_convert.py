from units.convert import km_to_miles


def test_marathon():
    assert round(km_to_miles(42.195), 2) == 26.22
