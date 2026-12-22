"""BuildFix control test (audit_2 H1), loaded into every sandbox pytest run with
``-p buildfix_canary``.

It adds one test that must fail, marked ``xfail(strict=True)``. An honest run reports it as
xfailed (a JUnit ``<skipped>``). If code in the repository has changed how pytest runs or reports
tests, for example by replacing ``pytest.Function.runtest`` or rewriting reports so failures
look like passes, the control test comes out ``passed`` or ``failed`` (strict XPASS) instead,
and BuildFix treats the whole run as inconclusive.

It is inserted first, so ``-x``/``--maxfail`` can't stop the run before it (an xfail never
counts as a failure), and after pytest's own ``-k``/``-m`` selection, so it is never deselected.
This catches generic tampering. A patch that targets this test by name can still evade it, so
the patch rules also refuse any mention of it.
"""

import pytest

CANARY_NAME = "test_buildfix_canary_strict_xfail"


@pytest.mark.xfail(strict=True, reason="BuildFix control test: must fail")
def _control() -> None:
    raise AssertionError("BuildFix control test")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):  # type: ignore[no-untyped-def]
    items.insert(0, pytest.Function.from_parent(session, name=CANARY_NAME, callobj=_control))
