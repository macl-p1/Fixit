"""Safe extraction and read-only repo tools (PLAN Phase 2, SPEC §4.3)."""

import tarfile
from pathlib import Path

import pytest

from apps.agent_service.nodes.base import read_excerpt
from apps.agent_service.tools import RepoTools
from apps.agent_service.workspace import Workspace, WorkspaceError
from tests.agent.helpers import SHOP_REPO, make_raw_tarball, make_tarball


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    workspace = Workspace.create(base_dir=tmp_path)
    workspace.extract_tarball(make_tarball(SHOP_REPO))
    return workspace


def test_extracts_without_the_top_level_directory(ws: Workspace) -> None:
    assert (ws.root / "src/shop/cart.py").read_text().startswith("def cart_total")
    assert not (ws.root / "acme-shop-abc1234").exists()


def test_cleanup_removes_everything(tmp_path: Path) -> None:
    with Workspace.create(base_dir=tmp_path) as workspace:
        workspace.extract_tarball(make_tarball({"a.py": "x = 1\n"}))
        root = workspace.root
        assert root.exists()
    assert not root.exists()


def _info(
    name: str, kind: bytes = tarfile.REGTYPE, size: int = 0, link: str = ""
) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = size
    info.linkname = link
    return info


@pytest.mark.parametrize(
    "member",
    [
        _info("top/../../escape.py", size=1),
        _info("/etc/evil.py", size=1),
    ],
)
def test_rejects_path_traversal(tmp_path: Path, member: tarfile.TarInfo) -> None:
    data = make_raw_tarball([_info("top", tarfile.DIRTYPE), member], {member.name: b"x"})
    workspace = Workspace.create(base_dir=tmp_path)
    with pytest.raises(WorkspaceError):
        workspace.extract_tarball(data)
    assert not (tmp_path / "escape.py").exists()


def test_skips_links_and_devices(tmp_path: Path) -> None:
    members = [
        _info("top", tarfile.DIRTYPE),
        _info("top/link_to_passwd", tarfile.SYMTYPE, link="/etc/passwd"),
        _info("top/hard", tarfile.LNKTYPE, link="top/ok.py"),
        _info("top/dev", tarfile.CHRTYPE),
        _info("top/ok.py", size=2),
    ]
    workspace = Workspace.create(base_dir=tmp_path)
    workspace.extract_tarball(make_raw_tarball(members, {"top/ok.py": b"ok"}))
    assert (workspace.root / "ok.py").read_text() == "ok"
    for name in ("link_to_passwd", "hard", "dev"):
        assert not (workspace.root / name).exists()
        assert not (workspace.root / name).is_symlink()


def test_rejects_oversized_archives(tmp_path: Path) -> None:
    workspace = Workspace.create(base_dir=tmp_path)
    data = make_tarball({"big.txt": "x" * 5000})
    with pytest.raises(WorkspaceError, match="too large"):
        workspace.extract_tarball(data, max_bytes=1000)
    with pytest.raises(WorkspaceError, match="too many files"):
        Workspace.create(base_dir=tmp_path).extract_tarball(
            make_tarball({f"f{i}.py": "" for i in range(10)}), max_files=5
        )


def test_resolve_confines_paths(ws: Workspace) -> None:
    assert ws.resolve("src/shop/cart.py") == ws.root / "src/shop/cart.py"
    for bad in ("../x", "/etc/passwd", "src/../../x", "~/x"):
        with pytest.raises(WorkspaceError):
            ws.resolve(bad)


# --- tools ---------------------------------------------------------------------------------


def test_list_files(ws: Workspace) -> None:
    out = RepoTools(ws).list_files(".")
    assert "src/shop/cart.py" in out and "tests/test_cart.py" in out


def test_read_file_numbers_lines_and_supports_ranges(ws: Workspace) -> None:
    tools = RepoTools(ws)
    assert tools.read_file("src/shop/cart.py") == (
        "src/shop/cart.py (lines 1-2 of 2)\n1: def cart_total(items):\n2:     return sum(items) + 1"
    )
    assert "2:     return" in tools.read_file("src/shop/cart.py", start_line=2, end_line=2)


def test_search_code_is_literal(ws: Workspace) -> None:
    out = RepoTools(ws).search_code("cart_total(")
    assert "src/shop/cart.py:1:" in out and "tests/test_cart.py:5:" in out
    assert RepoTools(ws).search_code(".*") == "No matches."


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", "src/../../x"])
def test_tools_refuse_paths_outside_the_workspace(ws: Workspace, path: str) -> None:
    tools = RepoTools(ws)
    assert tools.read_file(path).startswith("ERROR")
    assert tools.list_files(path).startswith("ERROR")


def test_tool_output_is_capped(tmp_path: Path) -> None:
    workspace = Workspace.create(base_dir=tmp_path)
    workspace.extract_tarball(make_tarball({"big.py": "x = 1\n" * 10_000}))
    out = RepoTools(workspace, max_output_chars=500).read_file("big.py")
    assert len(out) <= 600 and "truncated" in out


def test_tool_call_budget(ws: Workspace) -> None:
    tools = RepoTools(ws, max_calls=2)
    tools.call("read_file", {"path": "README.md", "start_line": None, "end_line": None})
    tools.call("list_files", {"path": "."})
    assert tools.call("search_code", {"pattern": "x", "path": None}).startswith(
        "ERROR: tool budget"
    )
    assert tools.calls_made == 2


def test_unknown_tool_and_bad_arguments(ws: Workspace) -> None:
    tools = RepoTools(ws)
    assert tools.call("write_file", {"path": "x"}).startswith("ERROR: unknown tool")
    assert tools.call("read_file", {"nope": 1}).startswith("ERROR: invalid arguments")


def test_tool_specs_are_strict_json_schemas(ws: Workspace) -> None:
    specs = {t.name: t for t in RepoTools(ws).specs()}
    assert set(specs) == {"list_files", "read_file", "search_code"}
    for tool in specs.values():
        assert tool.parameters["additionalProperties"] is False
        assert set(tool.parameters["required"]) == set(tool.parameters["properties"])


# -- audit_1 M1: secrets in repository files never reach the model ------------------------------

SECRET_FILES = {
    ".env": "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456\n",
    # Fake keys, split so secret scanners don't flag the test file itself.
    "deploy/id_rsa": "-----BEGIN OPENSSH "
    + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n",
    "certs/server.pem": "-----BEGIN " + "PRIVATE KEY-----\nBBBB\n-----END PRIVATE KEY-----\n",
    ".pypirc": "[pypi]\npassword = hunter2hunter2\n",
}


@pytest.fixture
def leaky(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path)
    files = {
        **SECRET_FILES,
        "src/app.py": 'GITHUB_TOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"\nx = 1\n',
        "README.md": "needle\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text + "needle\n")
    return ws


def test_secret_files_are_hidden_from_the_model(leaky: Workspace) -> None:
    tools = RepoTools(leaky)
    listing = tools.list_files(".")
    for name in SECRET_FILES:
        assert name not in listing
        assert tools.read_file(name).startswith("ERROR")
    hits = tools.search_code("needle")
    assert "README.md" in hits and "src/app.py" in hits
    for name in SECRET_FILES:
        assert name not in hits
    assert read_excerpt(leaky, ".env") is None


def test_tool_output_and_excerpts_are_redacted(leaky: Workspace) -> None:
    tools = RepoTools(leaky)
    for text in (
        tools.read_file("src/app.py"),
        tools.search_code("GITHUB_TOKEN"),
        read_excerpt(leaky, "src/app.py") or "",
    ):
        assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in text
        assert "[REDACTED]" in text


# -- field test 2026-12-22: code is redacted without mangling ordinary code ----------------------

ORDINARY_CODE = (
    "tokens = text.split(DEFAULT_SEPARATOR)\n"
    "secret_key = settings.SECRET_KEY\n"
    "password: str = field(default='')\n"
    "max_tokens = len(tokens)\n"
)


def test_ordinary_code_reaches_the_model_unchanged(tmp_path: Path) -> None:
    from apps.agent_service.redact import redact_code

    assert redact_code(ORDINARY_CODE) == ORDINARY_CODE
    (tmp_path / "mod.py").write_text(ORDINARY_CODE)
    ws = Workspace(tmp_path)
    assert "tokens = text.split(DEFAULT_SEPARATOR)" in RepoTools(ws).read_file("mod.py")
    assert read_excerpt(ws, "mod.py") == ORDINARY_CODE


@pytest.mark.parametrize(
    "line",
    [
        'API_TOKEN = "abcd1234efgh5678"',
        "password = 'correct-horse-battery'",
        'GITHUB_TOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"',
        "client = OpenAI(api_key='sk-proj-abcdefghijklmnopqrstuvwxyz123456')",
        'DATABASE_URL = "postgres://user:hunter2@db/app"',
    ],
)
def test_secret_literals_in_code_are_still_redacted(line: str) -> None:
    from apps.agent_service.redact import redact_code

    assert "[REDACTED]" in redact_code(line)


# -- audit_2 M2: config files get the full redaction; more secret files and token shapes ------

CONFIG_SECRET = "s3cr3t" + "Passw0rd!"


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("config/settings.yaml", f"database:\n  password: {CONFIG_SECRET}\n"),
        ("deploy/app.ini", f"[db]\npassword = {CONFIG_SECRET}\n"),
        ("pyproject.toml", f"[tool.x]\napi_key = {CONFIG_SECRET}\n"),
        ("scripts/deploy.sh", f"export API_TOKEN={CONFIG_SECRET}\n"),
        ("Procfile", f"web: SECRET_KEY={CONFIG_SECRET} gunicorn app\n"),
    ],
)
def test_unquoted_secrets_in_config_files_are_redacted(
    tmp_path: Path, name: str, text: str
) -> None:
    ws = Workspace(tmp_path)
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text)
    tools = RepoTools(ws)
    assert CONFIG_SECRET not in tools.read_file(name)
    assert CONFIG_SECRET not in tools.search_code("ssw0rd")
    excerpt = read_excerpt(ws, name)
    assert excerpt is not None and CONFIG_SECRET not in excerpt


def test_python_code_keeps_the_code_aware_redaction(tmp_path: Path) -> None:
    ws = Workspace(tmp_path)
    (tmp_path / "slug.py").write_text("tokens = text.split()\npassword = get_password()\n")
    assert "tokens = text.split()" in RepoTools(ws).read_file("slug.py")
    assert "password = get_password()" in (read_excerpt(ws, "slug.py") or "")


@pytest.mark.parametrize(
    "name",
    [
        "creds.json",
        "secrets.yaml",
        "secrets.toml",
        "service-account.json",
        "gcp-service-account-prod.json",
        "terraform.tfstate",
        "terraform.tfstate.backup",
        ".htpasswd",
        "vault.kdbx",
        "aws_credentials",
    ],
)
def test_more_secret_files_are_hidden(name: str) -> None:
    from apps.agent_service.redact import is_secret_file

    assert is_secret_file(name)


@pytest.mark.parametrize(
    "name", ["secrets_test.py", "test_credentials.py", "service.py", "README.md"]
)
def test_ordinary_files_are_not_hidden(name: str) -> None:
    from apps.agent_service.redact import is_secret_file

    assert not is_secret_file(name)
