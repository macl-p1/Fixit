"""Secret redaction for logs and command output (SPEC §4.3, §9).

Everything that may reach the LLM, the database or application logs passes through
``redact()`` first. It errs on the side of masking: a false positive costs a little context,
a false negative leaks a credential.
"""

import re

REDACTED = "[REDACTED]"

# File names that hold credentials: never shown to the model (audit_1 M1), never patched.
SECRET_FILE_NAMES = re.compile(
    r"^(?:\.env(?:\..*)?|.*\.(?:pem|key|p12|pfx|jks|kdbx)|id_(?:rsa|dsa|ecdsa|ed25519).*|\.npmrc|\.pypirc|"
    r"credentials(?:\..*)?|\.netrc|"
    # audit_2 M2: more credential files (Python files are never matched, so code stays visible)
    r"(?!.*\.py$)(?:.*[_.-])?(?:creds?|credentials|secrets?)(?:[_.-].*)?|"
    r".*service[_-]?account.*\.json|.*\.tfstate(?:\..*)?|\.htpasswd)$",
    re.IGNORECASE,
)


def is_secret_file(name: str) -> bool:
    """Whether a file's base name looks like a credential file."""
    return bool(SECRET_FILE_NAMES.match(name))


# Whole-token shapes: the entire match is replaced.
_TOKEN_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}"),
    # audit_2 M2: GitLab, Google API, Hugging Face, npm, PyPI and Stripe secret keys
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{50,}"),
    re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}"),
]

# Credentials embedded in URLs: scheme://user:pass@host
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")

# Bearer / Basic auth headers.
_AUTH_HEADER = re.compile(r"(?i)\b(?P<kind>bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")

# KEY=value / key: value assignments whose key names a secret. The key is kept.
_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<key>\b[A-Z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)[A-Z0-9_.-]*)
    (?P<sep>\s*[:=]\s*)
    (?P<quote>['"]?)
    (?P<value>[^\s'"]+)
    """
)


def _mask_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if value in {"***", REDACTED} or len(value) < 4:
        return match.group(0)
    return f"{match.group('key')}{match.group('sep')}{match.group('quote')}{REDACTED}"


def redact(text: str) -> str:
    """Return ``text`` with credentials replaced by ``[REDACTED]``."""
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    text = _AUTH_HEADER.sub(lambda m: f"{m.group('kind')} {REDACTED}", text)
    return _ASSIGNMENT.sub(_mask_assignment, text)


# Source code shown to the model (field test 2026-12-22): the KEY=value rule above masks
# ordinary code like ``tokens = text.split(...)``, and a masked line makes every patch that
# touches it fail to apply. In code, a secret-named assignment is masked only when its value is
# a quoted literal; every whole-token shape (keys, tokens, URL credentials) is still masked.
_CODE_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<key>\b[A-Z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)[A-Z0-9_.-]*)
    (?P<sep>\s*(?::\s*[\w.\[\], |]+\s*)?[:=]\s*)
    (?P<quote>['"])
    (?P<value>[^'"\s]{4,})
    (?P=quote)
    """
)


def redact_code(text: str) -> str:
    """``redact`` for source files: same token shapes, but only quoted secret literals."""
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    text = _AUTH_HEADER.sub(lambda m: f"{m.group('kind')} {REDACTED}", text)
    return _CODE_ASSIGNMENT.sub(
        lambda m: f"{m.group('key')}{m.group('sep')}{m.group('quote')}{REDACTED}{m.group('quote')}",
        text,
    )


# audit_2 M2: only source code gets the code-aware redaction. Configuration and data files
# (YAML, INI, TOML, JSON, .env, shell scripts, files without an extension...) hold secrets as
# plain ``key: value`` / ``KEY=value``, so they get the full ``redact``.
CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".pyx",
        ".pxd",
        ".ipynb",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".rb",
        ".php",
        ".cs",
        ".swift",
    }
)


def redact_file(name: str, text: str) -> str:
    """Redact a file's content (or lines from it) by its type."""
    dot = name.rfind(".")
    suffix = name[dot:].lower() if dot > 0 else ""
    return redact_code(text) if suffix in CODE_SUFFIXES else redact(text)
