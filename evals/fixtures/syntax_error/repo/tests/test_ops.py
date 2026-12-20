from mathx.ops import clamp


def test_clamp():
    assert clamp(15, 0, 10) == 10
