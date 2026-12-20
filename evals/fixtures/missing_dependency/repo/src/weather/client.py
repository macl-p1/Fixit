import requests


def build_url(city: str) -> str:
    return requests.Request("GET", f"https://wttr.in/{city}").url
