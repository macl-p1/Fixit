from greet.core import greeting


def test_greeting():
    assert greeting("  ada ") == "Hello, Ada!"
