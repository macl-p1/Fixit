"""Helpers for building fake repos and GitHub-style tarballs in tests."""

import io
import tarfile
from collections.abc import Mapping


def make_tarball(files: Mapping[str, str], *, top: str = "acme-shop-abc1234") -> bytes:
    """A gzip tarball shaped like GitHub's: everything under one top-level directory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        root = tarfile.TarInfo(top)
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for path, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(f"{top}/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def make_raw_tarball(members: list[tarfile.TarInfo], payloads: Mapping[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info in members:
            data = payloads.get(info.name)
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


SHOP_REPO = {
    "README.md": "# shop\n",
    "requirements.txt": "pytest\n",
    "src/shop/__init__.py": "",
    "src/shop/cart.py": "def cart_total(items):\n    return sum(items) + 1\n",
    "tests/test_cart.py": (
        "from shop.cart import cart_total\n\n\n"
        "def test_total():\n    assert cart_total([1, 2]) == 3\n"
    ),
    ".github/workflows/ci.yml": "on: push\n",
}

GOOD_PATCH = """\
--- a/src/shop/cart.py
+++ b/src/shop/cart.py
@@ -1,2 +1,2 @@
 def cart_total(items):
-    return sum(items) + 1
+    return sum(items)
"""
