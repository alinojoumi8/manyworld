"""Economy facade — wires the deterministic engine modules over one Store.

This is the object the world loop and the executor talk to. It owns the engine
PRNG, a separate lifecycle PRNG for historical runs, and a composable
``PackRegistry`` (``self.packs``) that wires built-in domains (including the
opt-in ``estates`` pack) as well as third-party ``DomainPack`` extensions.
"""
from __future__ import annotations

import random
from typing import Optional, Sequence

from .ledger import (SYS_COMMODITY, SYS_COMPUTE, SYS_CONSTRUCTION, SYS_EDUCATION,
                     SYS_EXTERNAL, SYS_GOV, SYS_INFLOW, SYS_HOUSING, SYS_LOSS,
                     SYS_MEDICAL)
from .packs import DomainPack, PackRegistry, default_domain_packs
from .semantics import is_kernel_v2, semantics_version
from .store import Store
from .world_state import WorldState
from .wiring import (
    bind_cross_subsystem_hooks,
    wire_civic_and_estate_services,
    wire_core_institutions,
)


class Economy:
    def __init__(
        self,
        store: Store,
        config: dict,
        engine_prng: random.Random,
        lifecycle_prng: random.Random,
        *,
        extra_packs: Sequence[DomainPack] = (),
    ):
        self.store = store
        self.config = config
        self.prng = engine_prng
        self.kernel_v2 = is_kernel_v2(config)
        self.engine_semantics_version = semantics_version(config, default=2)
        ws_cfg = (config or {}).get("world_state") or {}
        self.world_state: Optional[WorldState] = (
            WorldState(store, config) if bool(ws_cfg.get("enabled", True)) else None
        )
        wire_core_institutions(self, store, config, engine_prng, lifecycle_prng)
        wire_civic_and_estate_services(self, config)
        bind_cross_subsystem_hooks(self)

        self.packs = PackRegistry(config, self.engine_semantics_version)
        self.packs.register_many(default_domain_packs())
        configured_extra = tuple(extra_packs)
        if not configured_extra and isinstance(config, dict):
            raw_extra = config.get("_extra_packs")
            if raw_extra:
                configured_extra = tuple(raw_extra)
        if configured_extra:
            self.packs.register_many(configured_extra)
        self.packs.apply_migrations(store)
        self.packs.wire_all(self)

    # ── system accounts (created once at genesis) ────────────────────────────
    def ensure_system_accounts(self) -> None:
        labels = (
            SYS_EXTERNAL, SYS_COMMODITY, SYS_INFLOW, SYS_LOSS,
            SYS_MEDICAL, SYS_GOV, SYS_HOUSING,
        )
        if self.engine_semantics_version >= 11:
            labels += (SYS_COMPUTE, SYS_EDUCATION)
        if self.engine_semantics_version >= 13:
            labels += (SYS_CONSTRUCTION,)
        for label in labels:
            self.ledger.ensure_system_account(label)

    # ── convenient references ────────────────────────────────────────────────
    def central_bank_reserve_acct(self, currency_code: Optional[str] = None) -> Optional[int]:
        """Return the central-bank reserve account for one settlement currency.

        Omitting ``currency_code`` preserves the legacy primary-account lookup.
        Semantics-6 callers always supply the distressed bank's currency.
        """
        params: tuple = ()
        currency_clause = ""
        if currency_code is not None:
            currency_clause = " AND currency_code=?"
            params = (str(currency_code or "USD").upper(),)
        v = self.store.scalar(
            "SELECT id FROM accounts WHERE owner_type='central_bank' "
            f"AND kind='reserve'{currency_clause} ORDER BY id LIMIT 1", params)
        return int(v) if v is not None else None

    def policy_rate_bps(self) -> int:
        return int(self.store.metric_latest("policy_rate", 500.0))
