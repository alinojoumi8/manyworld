"""LLM configuration validation and secret-safe readiness reporting."""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .cache_config import normalize_prompt_cache_mode
from .decision_config import decision_policy


BUILTIN_PROVIDERS = {"scripted", "mock"}
NETWORK_PROVIDER_KINDS = {"openai_compat", "anthropic", "openrouter_decisions", "typesafe_decisions"}
KNOWN_PROVIDER_KINDS = NETWORK_PROVIDER_KINDS | {"cli"}
PROMPT_CACHE_MODES = {
    "off", "provider_automatic", "openai_key", "anthropic_ephemeral",
}
PROMPT_CACHE_MODES_BY_KIND = {
    "openai_compat": {"off", "provider_automatic", "openai_key"},
    "anthropic": {"off", "anthropic_ephemeral"},
    "cli": {"off"},
    "openrouter_decisions": {"off"},
    "typesafe_decisions": {"off"},
}


class ProviderConfigurationError(RuntimeError):
    """Raised before a run when its provider routing cannot work as configured."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("LLM configuration is not ready: " + "; ".join(errors))


def openrouter_route_error(provider_config: dict, model: str) -> str | None:
    """The owner's OpenRouter connection is reserved for the Jev pilot."""
    kind = provider_config.get("kind")
    urls = (provider_config.get("base_url", ""), provider_config.get("endpoint", ""))
    hosts = {(urlsplit(str(url)).hostname or "").lower() for url in urls}
    is_openrouter = (kind == "openrouter_decisions"
                     or provider_config.get("api_key_env") == "OPENROUTER_API_KEY"
                     or any(host == "openrouter.ai" or host.endswith(".openrouter.ai") for host in hosts))
    if is_openrouter and (kind != "openrouter_decisions" or model != "typesafe/jev-1.13"):
        return "OpenRouter is restricted to Jev 1.13 through the Decisions API; other model routes are disabled"
    return None


def validate_llm_config(
    config: dict[str, Any], *, environ: Mapping[str, str] | None = None,
    require_secrets: bool = True, raise_on_error: bool = True,
) -> dict[str, Any]:
    """Validate every routed provider without ever returning a credential value.

    Scripted/mock runs stay keyless. Network providers must be declared, carry a
    model on every route, and reference a populated environment variable before
    the world is constructed. This prevents the historical silent fallback from
    a misspelled provider to scripted behavior.
    """
    env = os.environ if environ is None else environ
    llm = config.get("llm", {}) or {}
    providers = llm.get("providers", {}) or {}
    routes = llm.get("routes", {}) or {}
    default_route = llm.get(
        "default_route", {"provider": "scripted", "model": "scripted"}) or {}
    route_contract = llm.get("route_contract")

    route_items = [("default", default_route), *sorted(routes.items())]
    typed_errors = []
    response_contract = llm.get("response_contract")
    if response_contract is not None and (response_contract != "required-json-v2"
            or int(config.get("engine_semantics_version", 1)) < 16):
        typed_errors.append("response_contract requires required-json-v2 and prospective Semantics 16 or later")
    for provider in providers.values():
        if isinstance(provider, dict) and "minimum_output_tokens" in provider:
            floor = provider["minimum_output_tokens"]
            if response_contract != "required-json-v2" or type(floor) is not int or not 128 <= floor <= 32768:
                typed_errors.append("minimum_output_tokens requires required-json-v2 and an integer from 128 to 32768")
    try:
        typed_policy = decision_policy(config)
    except (ValueError, TypeError) as exc:
        typed_policy = None
        typed_errors.append(str(exc))
    if typed_policy is not None:
        for label in ("primary", "escalation"):
            if typed_policy.get(label) is not None:
                route_items.append((f"decision_policy.{label}", typed_policy[label]))
    tier_routes = llm.get("tier_routes", {}) or {}
    premium_routes = llm.get("premium_routes", {}) or {}
    citizen_model_cohorts = llm.get("citizen_model_cohorts", [])
    if citizen_model_cohorts is None:
        citizen_model_cohorts = []
    cohort_errors: list[str] = []

    def add_route_group(prefix: str, name: str, route: Any) -> None:
        if not isinstance(route, dict):
            route_items.append((f"{prefix}.{name}", route))
            return
        if "primary" in route or "fallback" in route:
            if "primary" in route:
                route_items.append((f"{prefix}.{name}.primary", route["primary"]))
            if route.get("fallback") is not None:
                route_items.append((f"{prefix}.{name}.fallback", route["fallback"]))
        else:
            route_items.append((f"{prefix}.{name}", route))

    for tier_name, tier_route in sorted(tier_routes.items()):
        add_route_group("tier_routes", str(tier_name), tier_route)
    for route_name, premium_route in sorted(premium_routes.items()):
        add_route_group("premium_routes", str(route_name), premium_route)
    if not isinstance(citizen_model_cohorts, list):
        cohort_errors.append("citizen_model_cohorts must be a list")
    else:
        seen_cohort_names: set[str] = set()
        for index, cohort in enumerate(citizen_model_cohorts):
            path = f"citizen_model_cohorts[{index}]"
            if not isinstance(cohort, dict):
                cohort_errors.append(f"{path} must be a mapping")
                continue
            name = str(cohort.get("name", "")).strip()
            if not name:
                cohort_errors.append(f"{path} requires a name")
            elif name in seen_cohort_names:
                cohort_errors.append(f"citizen model cohort name '{name}' is duplicated")
            else:
                seen_cohort_names.add(name)
            count = cohort.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                cohort_errors.append(f"{path} count must be a positive integer")
            if "primary" not in cohort:
                cohort_errors.append(f"{path} requires a primary route")
            else:
                add_route_group(
                    "citizen_model_cohorts", name or str(index), cohort)
    referenced: dict[str, set[str]] = {}
    errors: list[str] = [*cohort_errors, *typed_errors]
    warnings: list[str] = []

    for route_name, route in route_items:
        if not isinstance(route, dict):
            errors.append(f"route '{route_name}' must be a mapping")
            continue
        provider = str(route.get("provider", "")).strip()
        model = str(route.get("model", "")).strip()
        if not provider:
            errors.append(f"route '{route_name}' has no provider")
            continue
        if not model:
            errors.append(f"route '{route_name}' has no model")
        referenced.setdefault(provider, set()).add(model)
        if (providers.get(provider, {}).get("kind") in {"openrouter_decisions", "typesafe_decisions"}
                and not route_name.startswith("decision_policy.")):
            errors.append(f"route '{route_name}' cannot send prose purposes to a Decisions provider")

    contract_report: dict[str, Any] = {"enforced": False}
    if route_contract is not None:
        if not isinstance(route_contract, dict):
            errors.append("llm.route_contract must be a mapping")
        else:
            raw_contract_provider = route_contract.get("provider")
            raw_contract_model = route_contract.get("model")
            contract_provider = (
                raw_contract_provider.strip()
                if isinstance(raw_contract_provider, str)
                else ""
            )
            contract_model = (
                raw_contract_model.strip()
                if isinstance(raw_contract_model, str)
                else ""
            )
            complete_contract = bool(contract_provider and contract_model)
            contract_report = {
                "enforced": complete_contract,
                "provider": contract_provider or None,
                "model": contract_model or None,
                "scope": "all_gateway_routes",
            }
            if not contract_provider:
                errors.append("llm.route_contract has no provider")
            if not contract_model:
                errors.append("llm.route_contract has no model")
            if complete_contract:
                for route_name, route in route_items:
                    if not isinstance(route, dict):
                        continue
                    actual = (
                        str(route.get("provider", "")).strip(),
                        str(route.get("model", "")).strip(),
                    )
                    if actual != (contract_provider, contract_model):
                        errors.append(
                            f"route '{route_name}' violates llm.route_contract; "
                            f"expected {contract_provider}/{contract_model}")

    provider_rows: list[dict[str, Any]] = []
    for provider in sorted(referenced):
        models = sorted(m for m in referenced[provider] if m)
        if provider in BUILTIN_PROVIDERS:
            provider_rows.append({
                "name": provider, "kind": provider, "models": models,
                "key_required": False, "key_present": True, "configured": True,
            })
            continue

        pcfg = providers.get(provider)
        if not isinstance(pcfg, dict):
            errors.append(f"routed provider '{provider}' is not declared in llm.providers")
            provider_rows.append({
                "name": provider, "kind": None, "models": models,
                "key_required": True, "key_present": False, "configured": False,
            })
            continue

        kind = str(pcfg.get("kind", "")).strip()
        key_env = str(pcfg.get("api_key_env", "")).strip()
        base_url = str(pcfg.get("base_url", "")).strip()
        prompt_cache_mode = normalize_prompt_cache_mode(
            pcfg.get("prompt_cache_mode"),
            legacy_prompt_cache_key=bool(pcfg.get("prompt_cache_key")))
        auth_none = str(pcfg.get("auth", "bearer")).lower() == "none"
        key_required = kind in NETWORK_PROVIDER_KINDS and not auth_none
        key_value = str(env.get(key_env, "")).strip() if key_env else ""
        key_present = bool(key_value)

        if not config.get("replay"):
            for model in models:
                route_error = openrouter_route_error(pcfg, model)
                if route_error:
                    errors.append(f"provider '{provider}': {route_error}")

        if kind not in KNOWN_PROVIDER_KINDS:
            errors.append(f"provider '{provider}' has unknown kind '{kind or '<empty>'}'")
        if prompt_cache_mode not in PROMPT_CACHE_MODES:
            errors.append(
                f"provider '{provider}' has unknown prompt_cache_mode "
                f"'{prompt_cache_mode or '<empty>'}'")
        elif kind in PROMPT_CACHE_MODES_BY_KIND and prompt_cache_mode not in PROMPT_CACHE_MODES_BY_KIND[kind]:
            allowed = ", ".join(sorted(PROMPT_CACHE_MODES_BY_KIND[kind]))
            errors.append(
                f"provider '{provider}' kind '{kind}' does not support "
                f"prompt_cache_mode '{prompt_cache_mode}' (allowed: {allowed})")
        if kind == "openai_compat" and not base_url:
            errors.append(f"provider '{provider}' requires base_url")
        if kind == "openai_compat" and "api_mode" in pcfg:
            api_mode = str(pcfg.get("api_mode", "")).strip().lower()
            if api_mode not in {"chat_completions", "responses"}:
                errors.append(
                    f"provider '{provider}' has unknown api_mode '{api_mode or '<empty>'}' "
                    "(allowed: chat_completions, responses)")
        if kind == "anthropic" and "auth_mode" in pcfg:
            auth_mode = str(pcfg.get("auth_mode", "")).strip().lower()
            if auth_mode not in {"x-api-key", "bearer"}:
                errors.append(
                    f"provider '{provider}' has unknown auth_mode '{auth_mode or '<empty>'}' "
                    "(allowed: bearer, x-api-key)")
        if kind == "cli":
            if (
                not bool(pcfg.get("inherit_env", False))
                and not pcfg.get("pass_env")
                and not pcfg.get("env")
            ):
                warnings.append(
                    f"CLI provider '{provider}' runs with a scrubbed environment by default; "
                    "set pass_env, env, or inherit_env: true if the CLI requires parent auth/env vars"
                )
        if kind == "openrouter_decisions":
            from .openrouter_decisions import OpenRouterDecisionsAdapter, PINNED_MODEL
            try:
                OpenRouterDecisionsAdapter(pcfg)
            except (ValueError, TypeError) as exc:
                errors.append(f"provider '{provider}': {exc}")
            if auth_none:
                errors.append(f"provider '{provider}' requires bearer authentication")
            if pcfg.get("request_defaults") or base_url:
                errors.append(f"provider '{provider}' requires endpoint configuration without chat defaults")
            if any(m != PINNED_MODEL for m in models):
                errors.append(f"provider '{provider}' requires pinned model {PINNED_MODEL}")
        if kind == "typesafe_decisions":
            from .typesafe_decisions import TypeSafeDecisionsAdapter, PINNED_MODEL
            try:
                TypeSafeDecisionsAdapter(pcfg)
            except (ValueError, TypeError) as exc:
                errors.append(f"provider '{provider}': {exc}")
            if auth_none:
                errors.append(f"provider '{provider}' requires bearer authentication")
            if pcfg.get("request_defaults") or base_url:
                errors.append(f"provider '{provider}' requires endpoint configuration without chat defaults")
            if any(m != PINNED_MODEL for m in models):
                errors.append(f"provider '{provider}' requires pinned model {PINNED_MODEL}")
        if key_required and not key_env:
            errors.append(f"provider '{provider}' requires api_key_env")
        elif key_required and require_secrets and not key_present:
            errors.append(f"provider '{provider}' is missing environment variable {key_env}")

        # Kimi Code membership keys and Moonshot pay-as-you-go keys use
        # different services. Catch the otherwise opaque 401 before startup
        # without returning or logging any part of the credential.
        if key_value.lower().startswith("sk-kimi-"):
            expected_base = "https://api.kimi.com/coding/v1"
            if base_url.rstrip("/") != expected_base:
                errors.append(
                    f"provider '{provider}' uses a Kimi Code key and must use "
                    f"base_url {expected_base}")
            invalid_models = [m for m in models
                              if m not in {"kimi-for-coding", "kimi-for-coding-highspeed"}]
            if invalid_models:
                errors.append(
                    f"provider '{provider}' uses a Kimi Code key and must route "
                    "to model kimi-for-coding (or kimi-for-coding-highspeed)")

        if key_value.lower().startswith("sk-cp-"):
            expected_base = "https://api.minimax.io/v1"
            if base_url.rstrip("/") != expected_base:
                errors.append(
                    f"provider '{provider}' uses a MiniMax Token Plan key and "
                    f"must use base_url {expected_base}")

        provider_rows.append({
            "name": provider, "kind": kind or None, "models": models,
            "base_url": base_url or None, "key_env": key_env or None,
            "key_required": key_required, "key_present": key_present,
            "configured": True, "prompt_cache_mode": prompt_cache_mode,
            "auth": "none" if auth_none else "bearer",
        })

    for provider in sorted(set(providers) - set(referenced)):
        warnings.append(f"provider '{provider}' is configured but not used by any route")

    cli_routes = [
        (name, str(route.get("provider", "")))
        for name, route in route_items
        if isinstance(route, dict)
        and providers.get(route.get("provider"), {}).get("kind") == "cli"
    ]
    cli_opt_in_errors: set[str] = set()
    forbidden_cli = []
    for route_name, provider in cli_routes:
        if route_name in {"oracle_plan", "oracle", "dev"}:
            continue
        pcfg = providers.get(provider, {})
        raw_purposes = pcfg.get("allowed_purposes")
        valid_purposes = (
            isinstance(raw_purposes, list)
            and bool(raw_purposes)
            and all(isinstance(value, str) and value.strip()
                    for value in raw_purposes)
        )
        if not bool(pcfg.get("allow_agent_purposes", False)) or not valid_purposes:
            forbidden_cli.append(route_name)
            cli_opt_in_errors.add(provider)
    if forbidden_cli:
        errors.append(
            "CLI providers may only serve oracle_plan/oracle/dev routes unless "
            "the provider sets allow_agent_purposes: true and a non-empty "
            "allowed_purposes list: "
            + ", ".join(forbidden_cli))
    for provider in sorted(cli_opt_in_errors):
        errors.append(
            f"CLI provider '{provider}' is missing its explicit agent-purpose allowlist")

    if bool(llm.get("live_only", False)):
        forbidden_live = sorted(
            provider for provider in referenced if provider in BUILTIN_PROVIDERS)
        if forbidden_live:
            errors.append(
                "live_only routing cannot reference scripted/mock providers: "
                + ", ".join(forbidden_live))

    mode = "offline" if set(referenced).issubset(BUILTIN_PROVIDERS) else "network"
    report = {
        "ready": not errors,
        "mode": mode,
        "routed_providers": sorted(referenced),
        "providers": provider_rows,
        "route_contract": contract_report,
        "errors": errors,
        "warnings": warnings,
    }
    if errors and raise_on_error:
        raise ProviderConfigurationError(errors)
    return report
