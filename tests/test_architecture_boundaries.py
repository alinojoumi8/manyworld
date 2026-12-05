import ast
from importlib import import_module
from inspect import Parameter, signature
from pathlib import Path
from typing import get_type_hints


RETAINED_SYMBOLS = {
    "hosted.auth": (
        "AuthFailure",
        "LoginThrottlePolicy",
        "SessionCredentials",
        "UserRecord",
    ),
    "engine.types": (
        "ActionEnvelope",
        "Clause",
        "ValidationError",
    ),
    "agents.passports": (
        "LocalCitizenshipService",
        "SqlitePassportRepository",
    ),
}

REMOVED_SYMBOLS = {
    "hosted.auth": (
        "AuthService",
        "AuthStore",
        "InviteRecord",
        "PendingUser",
        "SessionRecord",
        "AuthenticatedSession",
        "login_throttle_key",
    ),
    "engine.types": (
        "Money",
        "Contract",
        "Obligation",
        "LegalMatter",
        "LegalDecision",
        "Claim",
        "InformationExposure",
        "Bill",
        "PolicyRuleChange",
        "Region",
        "FxOrder",
        "DatasetManifest",
        "ScenarioPack",
    ),
    "agents.passports": ("PassportRepository",),
}


def test_retained_architecture_symbols_remain_importable():
    for module_name, symbol_names in RETAINED_SYMBOLS.items():
        module = import_module(module_name)
        missing = [name for name in symbol_names if not hasattr(module, name)]
        assert not missing, f"{module_name} no longer exposes {missing}"


def test_removed_architecture_symbols_do_not_return():
    for module_name, symbol_names in REMOVED_SYMBOLS.items():
        module = import_module(module_name)
        restored = [name for name in symbol_names if hasattr(module, name)]
        assert not restored, f"{module_name} restored retired symbols {restored}"


def test_prepared_attach_uses_an_optional_concrete_passport_repository():
    passports = import_module("agents.passports")
    constructor = passports.LocalCitizenshipService.__init__
    repository = signature(constructor).parameters["repository"]
    # Prepared-run attachment reuses validated storage without initializing it.
    # This concrete seam must not restore the retired PassportRepository protocol.
    assert repository.kind is Parameter.KEYWORD_ONLY
    assert repository.default is None
    assert get_type_hints(constructor)["repository"] == passports.SqlitePassportRepository | None


def test_backend_package_layering_is_strictly_acyclic():
    """Enforce strict downward-only imports: engine <- agents <- world <- server <- hosted."""
    repo_root = Path(__file__).resolve().parents[1]
    layer_rank = {
        "engine": 0,
        "agents": 1,
        "world": 2,
        "server": 3,
        "hosted": 4,
    }
    violations: list[str] = []
    for pkg, src_rank in layer_rank.items():
        for path in sorted((repo_root / pkg).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(repo_root).as_posix()
            for node in ast.walk(tree):
                targets: list[str] = []
                if isinstance(node, ast.Import):
                    targets = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    targets = [node.module]
                for target in targets:
                    dst_pkg = target.split(".", 1)[0]
                    if dst_pkg in layer_rank and layer_rank[dst_pkg] > src_rank:
                        violations.append(f"{rel}:{node.lineno} imports {target}")
    assert not violations, (
        "Upward or cyclic backend package imports detected:\n" + "\n".join(violations)
    )


def test_backend_and_research_never_import_cli_run():
    """CLI ``run.py`` must never be imported by backend or research packages."""
    repo_root = Path(__file__).resolve().parents[1]
    protected_packages = ("engine", "agents", "world", "server", "hosted", "llm", "research")
    violations: list[str] = []
    for pkg in protected_packages:
        pkg_root = repo_root / pkg
        if not pkg_root.exists():
            continue
        for path in sorted(pkg_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(repo_root).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "run" or alias.name.startswith("run."):
                            violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    if node.module == "run" or node.module.startswith("run."):
                        violations.append(f"{rel}:{node.lineno} imports from {node.module}")
    assert not violations, (
        "Non-CLI packages must import world.bootstrap instead of CLI run.py:\n"
        + "\n".join(violations)
    )


def test_zero_dead_semantics_21_runtime_branches():
    """Dead ``>= 21`` runtime checks must never return in backend packages."""
    repo_root = Path(__file__).resolve().parents[1]
    violations: list[str] = []
    for pkg in ("engine", "agents", "world", "server", "hosted", "llm"):
        for path in sorted((repo_root / pkg).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(repo_root).as_posix()
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Compare)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.GtE)
                    and len(node.comparators) == 1
                    and isinstance(node.comparators[0], ast.Constant)
                    and node.comparators[0].value == 21
                ):
                    violations.append(f"{rel}:{node.lineno} contains dead >= 21 guard")
    assert not violations, (
        "Dead >= 21 semantics guards detected:\n" + "\n".join(violations)
    )


def test_kernel_v2_decomposed_modules_are_importable():
    expected = {
        "engine.packs": ("DomainPack", "BaseDomainPack", "PackRegistry", "EstatesPack"),
        "engine.legacy_replay": ("LEGACY_SEMANTICS_BOUNDARY", "resolve_legacy_semantics_version"),
        "engine.semantics": ("is_kernel_v2", "require_semantics_version"),
        "world.bootstrap": ("open_run", "fork_run", "replay_headless"),
        "agents.prompt_slices": ("SYSTEM_PREFIX", "assemble_domain_system_prompt"),
        "llm.budget": ("Governor", "BudgetReservation", "PriorityProviderGate"),
        "llm.router": ("LLMRequest", "LLMResponse", "RoutePlan", "RouteTarget"),
        "llm.transport": ("ProviderUnavailable", "finalize_provider_failure"),
        "llm.replay_store": ("lookup_recorded_call", "compute_replay_execution_stats"),
    }
    for mod_name, symbols in expected.items():
        mod = import_module(mod_name)
        missing = [s for s in symbols if not hasattr(mod, s)]
        assert not missing, f"{mod_name} missing {missing}"
