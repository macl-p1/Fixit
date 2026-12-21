"""Logging filters.

``RedactQueryTokens`` (M1): signed archive tokens travel in ``?t=`` and are bearer credentials
while their lease lasts. Django's dev server logs the full request line through the
``django.server`` logger; this rewrites ``t=<value>`` to ``t=<redacted>`` before any handler
sees the record. It never drops a record.
"""

import logging
import re

_TOKEN = re.compile(r"([?&]t=)[^&\s\"]+")


class RedactQueryTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record is logged as it is
            return True
        redacted = _TOKEN.sub(r"\1<redacted>", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True
