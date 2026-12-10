"""In-process SDK Strategic Cohort CLI for Manyworld external citizens.

Replaces one-subprocess-per-citizen polling loops with ``StrategicCohortRunner``
over Manyworld's REST or MCP gateway, supporting both direct API model routes
and ephemeral, env-scrubbed local CLI backends without banning communication or
Commons participation.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
_SDK_SRC = ROOT / "clients" / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from agent_economy.cohort import (  # noqa: E402
    CitizenSpec,
    CohortBudget,
    DecisionBackend,
    DirectApiBackend,
    ModelRoute,
    ScrubbedCliBackend,
    StrategicCohortRunner,
)


def _validate_url(raw_url: str, *, require_loopback: bool = False) -> str:
    parsed = urlsplit(raw_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"invalid server URL: {raw_url!r}")
    if parsed.username or parsed.password:
        raise ValueError("server URL must not embed credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("server URL must be an origin without path, query, or fragment")
    if require_loopback:
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError("--step-world requires an explicit http loopback URL unless --allow-remote-step is set")
        if parsed.port is None:
            raise ValueError("loopback server URL must specify an explicit port")
    return raw_url.strip().rstrip("/")


def _load_citizen_token(entry: dict[str, Any], *, base_dir: Path) -> str:
    token_env = str(entry.get("token_env") or "").strip()
    if token_env:
        token = os.environ.get(token_env, "").strip()
        if not token:
            raise RuntimeError(f"missing token environment variable {token_env} for {entry.get('name')}")
        return token
    token_file = str(entry.get("token_file") or "").strip()
    if token_file:
        path = Path(token_file)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        raw = path.read_text(encoding="utf-8").strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("access_token"):
                return str(parsed["access_token"]).strip()
        except ValueError:
            pass
        if raw:
            return raw
        raise RuntimeError(f"token file {path} is empty")
    raw_token = str(entry.get("token") or "").strip()
    if raw_token:
        return raw_token
    raise RuntimeError(f"citizen '{entry.get('name')}' requires token_env or token_file")


def _build_route(cfg: dict[str, Any], *, require_explicit_pricing: bool = False) -> ModelRoute:
    if require_explicit_pricing:
        missing = [
            key
            for key in ("input_cost_per_million", "output_cost_per_million")
            if key not in cfg or cfg[key] is None
        ]
        if missing:
            raise ValueError(
                f"direct route '{cfg.get('model', '')}' must explicitly specify "
                f"{', '.join(missing)} when USD budget caps are enabled "
                "(use 0.0 explicitly for a free route)"
            )
    return ModelRoute(
        provider=str(cfg.get("provider", "openai_compat")),
        model=str(cfg.get("model", "")),
        base_url=str(cfg.get("base_url", "")),
        api_key_env=str(cfg.get("api_key_env", "")),
        api_mode=str(cfg.get("api_mode", "chat_completions")),
        auth_mode=str(cfg.get("auth_mode", "x-api-key")),
        timeout_seconds=float(cfg.get("timeout_seconds", 60.0)),
        max_tokens=int(cfg.get("max_tokens", 800)),
        temperature=float(cfg.get("temperature", 0.4)),
        input_cost_per_million=float(cfg.get("input_cost_per_million", 0.0)),
        output_cost_per_million=float(cfg.get("output_cost_per_million", 0.0)),
        prompt_cache_key=str(cfg.get("prompt_cache_key", "")),
    )


def _strict_bool(entry: dict[str, Any], key: str, *, default: bool) -> bool:
    if key not in entry or entry[key] is None:
        return default
    value = entry[key]
    if not isinstance(value, bool):
        raise ValueError(f"citizen '{entry.get('name')}' field '{key}' must be a boolean")
    return value


def load_cohort_config(config_path: str | Path) -> tuple[list[CitizenSpec], DecisionBackend, CohortBudget]:
    path = Path(config_path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("cohort config must be a YAML/JSON mapping")

    citizen_rows = raw.get("citizens")
    if not isinstance(citizen_rows, list) or not citizen_rows:
        raise ValueError("cohort config must define a non-empty 'citizens' list")
    citizens = [
        CitizenSpec(
            name=str(item["name"]),
            token=_load_citizen_token(item, base_dir=path.parent),
            persona=str(item.get("persona") or item.get("goal") or "Act prudently in character."),
            occupation=str(item.get("occupation", "")),
            commons_enabled=_strict_bool(item, "commons_enabled", default=True),
            inbox_enabled=_strict_bool(item, "inbox_enabled", default=True),
            max_commons_actions_per_turn=int(item.get("max_commons_actions_per_turn", 1)),
            key_prefix=str(item.get("key_prefix", "")),
        )
        for item in citizen_rows
    ]

    bcfg = raw.get("budget") or {}
    budget = CohortBudget(
        max_steps_per_turn=int(bcfg.get("max_steps_per_turn", 3)),
        max_usd_per_turn=float(bcfg.get("max_usd_per_turn", 0.25)),
        max_usd_total=float(bcfg.get("max_usd_total", 10.0)),
        context_char_budget=int(bcfg.get("context_char_budget", 24_000)),
        compaction_ratio=float(bcfg.get("compaction_ratio", 0.75)),
        max_memory_entries=int(bcfg.get("max_memory_entries", 24)),
    )
    usd_caps_enabled = budget.max_usd_per_turn > 0 or budget.max_usd_total > 0

    backend_cfg = raw.get("backend")
    if not isinstance(backend_cfg, dict):
        raise ValueError("cohort config must define a 'backend' mapping")
    kind = str(backend_cfg.get("kind", "direct")).strip().lower()
    backend: DecisionBackend
    if kind == "direct":
        primary_cfg = backend_cfg.get("primary")
        if not isinstance(primary_cfg, dict):
            raise ValueError("direct backend requires a 'primary' model route")
        fallback_cfgs = backend_cfg.get("fallbacks") or []
        backend = DirectApiBackend(
            _build_route(primary_cfg, require_explicit_pricing=usd_caps_enabled),
            fallbacks=[
                _build_route(f, require_explicit_pricing=usd_caps_enabled)
                for f in fallback_cfgs
                if isinstance(f, dict)
            ],
            max_retries=int(backend_cfg.get("max_retries", 3)),
            retry_base_seconds=float(backend_cfg.get("retry_base_seconds", 0.5)),
            retry_max_seconds=float(backend_cfg.get("retry_max_seconds", 8.0)),
        )
    elif kind == "cli":
        backend = ScrubbedCliBackend(
            cli_kind=str(backend_cfg.get("cli_kind", "claude")),
            model=str(backend_cfg.get("model", "")),
            command=backend_cfg.get("command"),
            timeout_seconds=float(backend_cfg.get("timeout_seconds", 90.0)),
            pass_env=list(backend_cfg.get("pass_env") or []),
            extra_env=dict(backend_cfg.get("extra_env") or {}),
        )
    else:
        raise ValueError(f"unsupported backend kind '{kind}'; expected 'direct' or 'cli'")

    return citizens, backend, budget


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run an in-process SDK strategic citizen cohort against Manyworld."
    )
    parser.add_argument("--config", required=True, help="Path to YAML/JSON cohort config.")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Manyworld server origin URL.")
    parser.add_argument("--transport", choices=("rest", "mcp"), default="rest")
    parser.add_argument("--days", type=int, default=1, help="Number of ticks to run (>=1).")
    parser.add_argument("--concurrency", type=int, default=8, help="Max concurrent citizen wakes.")
    parser.add_argument("--wait-seconds", type=float, default=0.0, help="Turn long-poll wait seconds.")
    parser.add_argument("--receipts-dir", default=None, help="Directory for secret-free JSONL receipts.")
    parser.add_argument(
        "--step-world",
        action="store_true",
        help="Call POST /api/run/step after every citizen in a day submits cleanly.",
    )
    parser.add_argument(
        "--allow-remote-step",
        action="store_true",
        help="Allow --step-world against a non-loopback server URL.",
    )
    return parser


_SKIPPED_STEP_STATUSES = frozenset({
    "limit_reached",
    "already_running",
    "skipped",
    "error",
    "halted",
})


def _validate_step_response(payload: Any) -> dict[str, Any]:
    """Ensure POST /api/run/step actually advanced the world instead of skipping."""
    if not isinstance(payload, dict):
        return {"status": "error", "advanced": False}
    status = str(payload.get("status") or "").strip().lower()
    if status in _SKIPPED_STEP_STATUSES:
        return {**payload, "status": status, "advanced": False}
    if payload.get("tick") is None:
        return {**payload, "status": status or "skipped", "advanced": False}
    return payload


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.days < 1:
        raise SystemExit("--days must be >= 1")
    url = _validate_url(
        args.url, require_loopback=bool(args.step_world and not args.allow_remote_step)
    )
    citizens, backend, budget = load_cohort_config(args.config)

    step_fn = None
    control_client: httpx.Client | None = None
    if args.step_world:
        control_client = httpx.Client(base_url=url, timeout=300.0, trust_env=False)

        def _step_world() -> dict[str, Any]:
            assert control_client is not None
            resp = control_client.post("/api/run/step", json={})
            resp.raise_for_status()
            return _validate_step_response(resp.json())

        step_fn = _step_world

    try:
        with StrategicCohortRunner(
            citizens=citizens,
            backend=backend,
            base_url=url,
            transport=args.transport,
            budget=budget,
            concurrency=args.concurrency,
            wait_seconds=args.wait_seconds,
            receipts_dir=args.receipts_dir,
        ) as runner:
            summary = asyncio.run(runner.run_days(args.days, step_world_fn=step_fn))
        print(json.dumps(summary.to_dict(), indent=2), flush=True)
        succeeded = (
            len(summary.days) == args.days
            and all(day.all_accepted for day in summary.days)
            and (not args.step_world or all(day.world_stepped for day in summary.days))
        )
        return 0 if succeeded else 1
    finally:
        if control_client is not None:
            control_client.close()


if __name__ == "__main__":
    raise SystemExit(main())
