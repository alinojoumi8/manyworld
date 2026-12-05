"""Opt-in, deterministic personal identities for formerly role-labelled people.

Version 1 never consumes a simulation random stream. Activation is prospective:
the saved configuration and rename events retain the old labels for replay.
"""
from __future__ import annotations

import hashlib
import re


FIRST_NAMES = (
    "Ada Ben Carmen Devi Ezra Fiona Gus Hana Iris Jamal Kira Leo Mara Nate "
    "Omar Priya Quinn Rosa Sam Tara Uma Vic Wren Xu Yara Zane Amir Bea Cole "
    "Dara Enzo Faye Gita Hugo Ivy Jonas Kai Lena Milo Nadia Otis Pia Rhea "
    "Silas Thea Ugo Vera Wade Ximena Yusuf Zoe"
).split()
LAST_NAMES = (
    "Nguyen Patel Garcia Cohen Okafor Ahmed Rossi Kim Silva Haddad Novak Tan "
    "Diaz Ford Ivanov Mensah Reyes Bauer Costa Adeyemi Larsen Popov Farah "
    "Bianchi Sato Weber Khan Moreau Vargas Holm"
).split()


_ROLE_LABEL_RE = re.compile(
    r"(?:House Member \d+|Senate Member \d+|Registered Lobbyist \d+|"
    r"Officer \d+|(?:Editor|Reporter) (?:The Ledger|Commons Dispatch)|"
    r"Director Northstar .+|Exchange Operator|VC Partner|Agent \d+)"
)


def is_role_label(name: str) -> bool:
    value = str(name or "").strip()
    return not value or bool(_ROLE_LABEL_RE.fullmatch(value))


def assign_personal_names(store, config: dict, tick: int) -> int:
    settings = config.get("personal_names", {})
    if (int(config.get("engine_semantics_version", 1)) < 7
            or settings.get("version") != 1
            or tick < int(settings.get("activation_tick", 0))):
        return 0
    if hasattr(store, "query_tuples"):
        people = store.query_tuples("SELECT id,name FROM agents ORDER BY id")
    else:
        people = [(row["id"], row["name"]) for row in store.query("SELECT id,name FROM agents ORDER BY id")]
    pending = [(int(aid), name) for aid, name in people if is_role_label(name)]
    if not pending:
        return 0
    used = {str(name).casefold() for _, name in people if not is_role_label(name)}
    renamed = 0
    for identity, prev_name in pending:
        digest = hashlib.sha256(f"personal-name-v1:{config.get('seed', 42)}:{identity}".encode()).digest()
        start = int.from_bytes(digest[:8], "big")
        count = len(FIRST_NAMES) * len(LAST_NAMES)
        for offset in range(count):
            index = (start + offset) % count
            name = f"{FIRST_NAMES[index % len(FIRST_NAMES)]} {LAST_NAMES[index // len(FIRST_NAMES)]}"
            if name.casefold() not in used:
                break
        else:
            # Finite name pool: a stable middle initial sequence extends it.
            suffix = identity
            middle = ""
            while suffix:
                suffix, letter = divmod(suffix, 26)
                middle = chr(65 + letter) + middle
            name = f"{FIRST_NAMES[identity % len(FIRST_NAMES)]} {middle}. {LAST_NAMES[identity % len(LAST_NAMES)]}"
        store.update("agents", identity, name=name)
        store.log_event(tick, "agent_personal_name_assigned", {
            "agent_id": identity, "previous_name": prev_name, "name": name,
            "naming_version": 1,
        }, phase="NIGHT_CLOSE", subject_type="agent", subject_id=identity)
        used.add(name.casefold())
        renamed += 1
    return renamed
