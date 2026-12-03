"""Repo-wide invariant and secret gate (AC-11, WP9).

Never prints the contents of ``login``/``sites``: needles are loaded programmatically and
assertion messages only ever include file paths.
"""

from __future__ import annotations

import ast
import inspect
import subprocess
from pathlib import Path

import pytest
from custom_components.grocery_hub.core import invariants
from custom_components.grocery_hub.core.adapters.base import MockMerchantAdapter
from custom_components.grocery_hub.core.adapters.d1 import D1Adapter
from custom_components.grocery_hub.core.adapters.euro import EuroAdapter
from custom_components.grocery_hub.core.adapters.exito import ExitoAdapter
from custom_components.grocery_hub.core.adapters.vaquita import VaquitaAdapter
from custom_components.grocery_hub.core.adapters.vtex import VtexAdapter
from custom_components.grocery_hub.core.models import Offer
from custom_components.grocery_hub.core.money import Money
from custom_components.grocery_hub.core.secrets import SecretsLoader
from tools import scrub

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_DIR = REPO_ROOT / "custom_components" / "grocery_hub" / "core"
ADAPTERS_DIR = CORE_DIR / "adapters"
RESEARCH_DIR = REPO_ROOT / "research"
TESTS_DIR = REPO_ROOT / "tests"

SCRUB_SUFFIXES = {".json", ".txt", ".md"}
NEEDLE_SUFFIXES = {".json", ".txt", ".md", ".py", ".yaml", ".yml", ".js", ".toml", ".har"}
# cdp_raw uses aiohttp WebSockets guarded by BrowserRateLimiter (INV-4), not HTTP sessions.
INV4_EXCLUDED_ADAPTER_FILES = {"cdp_raw.py"}

CONCRETE_ADAPTERS: tuple[type, ...] = (
    MockMerchantAdapter,
    VtexAdapter,
    ExitoAdapter,
    D1Adapter,
    EuroAdapter,
    VaquitaAdapter,
)

CHECKOUT_URLS = (
    "https://www.exito.com/checkout",
    "https://www.exito.com/checkout/#/payment",
    "https://www.exito.com/api/checkout/pub/orderForm/abc123/transaction",
    "https://checkout.placetopay.com/session/xyz",
)
READ_ONLY_URLS = (
    "https://www.exito.com/api/checkout/pub/regions?country=COL&postalCode=050021",
    "https://www.exito.com/api/checkout/pub/orderForms/simulation",
    "https://www.exito.com/api/io/_v/api/intelligent-search/product_search/?query=leche",
)


def _research_text_files(suffixes: set[str]) -> list[Path]:
    return [
        p
        for p in sorted(RESEARCH_DIR.rglob("*"))
        if p.is_file() and p.suffix.lower() in suffixes and "__pycache__" not in p.parts
    ]


def _tests_data_files(suffixes: set[str]) -> list[Path]:
    return [
        p
        for p in sorted(TESTS_DIR.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in suffixes
        and "__pycache__" not in p.parts
        and p.name != Path(__file__).name
    ]


def _git(*args: str) -> subprocess.CompletedProcess[str] | None:
    if not (REPO_ROOT / ".git").exists():
        return None
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(REPO_ROOT), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------- INV-1


def test_inv1_flag_and_no_place_order_anywhere() -> None:
    assert invariants.ORDER_PLACEMENT_ENABLED is False
    invariants.assert_order_placement_disabled()
    for adapter_cls in CONCRETE_ADAPTERS:
        assert not hasattr(adapter_cls, "place_order"), adapter_cls.__name__
        assert "place_order" not in {name for name, _ in inspect.getmembers(adapter_cls)}


def test_inv1_no_place_order_definition_in_adapter_sources() -> None:
    for py_file in sorted(ADAPTERS_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert node.name != "place_order", f"{py_file.name}:{node.lineno}"


@pytest.mark.parametrize("merchant", ["exito", "d1", "euro", "vaquita"])
def test_inv1_merchant_denylists_block_checkout_and_spare_reads(merchant: str) -> None:
    denylist_path = RESEARCH_DIR / merchant / "denylist.txt"
    packaged_path = CORE_DIR / "denylists" / f"{merchant}.txt"
    assert denylist_path.is_file(), f"missing denylist for {merchant}"
    assert packaged_path.is_file(), f"missing packaged denylist for {merchant}"
    assert packaged_path.read_text(encoding="utf-8") == denylist_path.read_text(encoding="utf-8")
    patterns = invariants.load_denylist_file(packaged_path)
    assert patterns, f"empty denylist for {merchant}"

    # Merchant list plus the baseline must block checkout/payment endpoints.
    combined = (*patterns, *invariants.DEFAULT_DENYLIST_PATTERNS)
    for url in CHECKOUT_URLS:
        assert invariants.matches_denylist(url, combined) is not None, url

    # The merchant-specific list alone must not block stateless read-only endpoints.
    for url in READ_ONLY_URLS:
        assert invariants.matches_denylist(url, patterns) is None, url
        assert invariants.matches_denylist(url) is None, url


def test_isolated_hacs_package_instantiates_all_adapters_without_research(
    tmp_path: Path,
) -> None:
    """Simulated HACS / HA deploy (only custom_components/grocery_hub, no research/)."""
    import shutil
    import sys

    component_src = REPO_ROOT / "custom_components" / "grocery_hub"
    component_dst = tmp_path / "custom_components" / "grocery_hub"
    shutil.copytree(
        component_src,
        component_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    script = (
        "import sys\n"
        "sys.path.insert(0, '.')\n"
        "from custom_components.grocery_hub.core.ratelimit import RateLimiter\n"
        "from custom_components.grocery_hub.core.http_client import ManagedHttpSessionFactory\n"
        "from custom_components.grocery_hub.core.adapters.exito import ExitoAdapter\n"
        "from custom_components.grocery_hub.core.adapters.d1 import D1Adapter\n"
        "from custom_components.grocery_hub.core.adapters.euro import EuroAdapter\n"
        "from custom_components.grocery_hub.core.adapters.vaquita import VaquitaAdapter\n"
        "from custom_components.grocery_hub.core.invariants import matches_denylist\n"
        "sf = ManagedHttpSessionFactory(RateLimiter())\n"
        "for cls in (ExitoAdapter, D1Adapter, EuroAdapter, VaquitaAdapter):\n"
        "    ad = cls(sf)\n"
        "    assert matches_denylist('https://www.exito.com/checkout', ad._denylist_patterns)\n"
        "    print(ad.id)\n"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.splitlines() == ["exito", "d1", "euro", "vaquita"]


# ---------------------------------------------------------------- INV-3


def test_inv3_scrub_check_on_all_research_and_test_fixtures() -> None:
    dirty: list[str] = []
    candidates = _research_text_files(SCRUB_SUFFIXES) + _tests_data_files({".json", ".txt"})
    for path in candidates:
        raw = path.read_text(encoding="utf-8")
        if not scrub.is_clean(raw, is_json=path.suffix.lower() == ".json"):
            dirty.append(str(path.relative_to(REPO_ROOT)))
    assert dirty == [], f"files with unscrubbed content: {dirty}"


def _login_needles() -> list[str]:
    loader = SecretsLoader(REPO_ROOT)
    return [
        s.reveal()
        for s in loader.load_tokens_for_scrubbing(("login",))
        if len(s.reveal()) >= 6
    ]


def test_inv3_no_login_file_needles_in_repo_files() -> None:
    needles = _login_needles()
    if not needles:
        pytest.skip("no login file available to derive needles")
    scan_roots = [RESEARCH_DIR, TESTS_DIR, REPO_ROOT / "custom_components", REPO_ROOT / "docs"]
    leaked: list[str] = []
    for root in scan_roots:
        for path in sorted(root.rglob("*")):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or path.suffix.lower() not in NEEDLE_SUFFIXES
                or path == Path(__file__)
            ):
                continue
            content = path.read_text(encoding="utf-8", errors="ignore")
            if any(needle in content for needle in needles):
                leaked.append(str(path.relative_to(REPO_ROOT)))
    assert leaked == [], f"login needles found in: {leaked}"


@pytest.mark.parametrize(
    "secret_file",
    ["login", "sites", "prompt", ".env", "exito.json", "exito_cookies.txt"],
)
def test_inv3_secret_files_not_tracked_by_git(secret_file: str) -> None:
    result = _git("ls-files", "--", secret_file)
    if result is None:
        pytest.skip("not a git checkout")
    assert result.stdout.strip() == ""


def test_inv3_cookie_files_not_tracked_by_git() -> None:
    result = _git("ls-files", "--", "*cookies*.txt", "*_cookies.*", "*.cookies", "*.env")
    if result is None:
        pytest.skip("not a git checkout")
    assert result.stdout.strip() == ""


def test_inv3_gitignore_covers_secret_patterns() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    entries = {line.strip() for line in gitignore if line.strip() and not line.startswith("#")}
    for required in (
        "login",
        "sites",
        "prompt",
        "exito.json",
        "exito_cookies.txt",
        "*cookies*.txt",
        "*_cookies.*",
        "*.cookies",
        ".env",
        "*.env",
        "*.har",
        "sessions/",
        "*.db",
    ):
        assert required in entries, required


# ---------------------------------------------------------------- INV-4


def _calls_aiohttp_client_session(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "ClientSession") or (
                isinstance(func, ast.Name) and func.id == "ClientSession"
            ):
                lines.append(node.lineno)
    return lines


def test_inv4_adapters_never_instantiate_client_session() -> None:
    offenders: list[str] = []
    for py_file in sorted(ADAPTERS_DIR.glob("*.py")):
        if py_file.name in INV4_EXCLUDED_ADAPTER_FILES:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        offenders.extend(f"{py_file.name}:{ln}" for ln in _calls_aiohttp_client_session(tree))
    assert offenders == []


def test_inv4_client_session_only_created_in_http_client() -> None:
    offenders: list[str] = []
    for py_file in sorted(CORE_DIR.rglob("*.py")):
        if py_file.name == "http_client.py" or "__pycache__" in py_file.parts:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        offenders.extend(
            f"{py_file.relative_to(CORE_DIR)}:{ln}" for ln in _calls_aiohttp_client_session(tree)
        )
    # cdp_raw uses WebSockets via BrowserRateLimiter; grocy_client talks to local Grocy add-on only.
    offenders = [
        o
        for o in offenders
        if not o.startswith("adapters/cdp_raw.py") and o.split(":")[0] != "grocy_client.py"
    ]
    assert offenders == []


# ---------------------------------------------------------------- NFR-3


def test_nfr3_no_homeassistant_imports_in_core() -> None:
    assert invariants.verify_no_homeassistant_imports(CORE_DIR) == []


# ---------------------------------------------------------------- INV-8


def test_inv8_money_is_int_alias_and_offers_reject_floats() -> None:
    assert Money.__value__ is int
    with pytest.raises(TypeError):
        Offer(
            merchant_id="m",
            sku="1",
            name="x",
            price=1.5,  # type: ignore[arg-type]
            observed_at=__import__("datetime").datetime.now(tz=__import__("datetime").UTC),
        )


def _find_float_prices(node: object, path: str = "") -> list[str]:
    hits: list[str] = []
    money_keys = {"price", "list_price", "fee", "subtotal", "total", "unit_price", "line_total"}
    if isinstance(node, dict):
        for key, value in node.items():
            sub = f"{path}.{key}"
            if str(key) in money_keys and isinstance(value, float):
                hits.append(sub)
            hits.extend(_find_float_prices(value, sub))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            hits.extend(_find_float_prices(item, f"{path}[{idx}]"))
    return hits


def test_inv8_expected_outputs_have_no_float_money() -> None:
    """Adapter-level fixtures (tests/**/*.json) must not carry float money fields."""
    import json

    hits: list[str] = []
    for path in _tests_data_files({".json"}):
        data = json.loads(path.read_text(encoding="utf-8"))
        hits.extend(f"{path.name}{h}" for h in _find_float_prices(data))
    assert hits == []
