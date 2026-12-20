"""Prompt templates. Placeholders are ``{{name}}``; untrusted text goes through ``untrusted()``."""

from importlib.resources import files

PROMPT_VERSION = "2026-12-20.1"


def load(name: str) -> str:
    return (files(__package__) / f"{name}.md").read_text(encoding="utf-8")


def render(name: str, **values: str) -> str:
    text = load(name)
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def untrusted(label: str, content: str) -> str:
    """Wrap repository or CI text in a delimited block the model is told not to obey."""
    safe = content.replace(f"</{label}>", f"<\\/{label}>")
    return f"<{label}>\n{safe}\n</{label}>"
