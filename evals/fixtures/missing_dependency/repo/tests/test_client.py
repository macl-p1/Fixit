from weather.client import build_url


def test_build_url():
    assert build_url("Paris").endswith("/Paris")
