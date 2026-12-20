from inventory.report import summary


def test_summary():
    assert summary(["a", "b"]) == "2 items"
