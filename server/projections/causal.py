"""Policy-filtered deterministic causal neighborhoods and semantic rows."""
from __future__ import annotations

from causal import CausalLinkService
from communications.policy import CommunicationPolicy, MessageField, Principal
from engine.store import load_json
from .decisions import observer_event_payload


def _message_for_memory(store, memory_id: int) -> int | None:
    value = store.scalar(
        "SELECT message_id FROM comm_deliveries WHERE memory_id=?", (int(memory_id),),
        default=None)
    return int(value) if value is not None else None


def _node_allowed(store, policy, principal, node: dict, as_of_tick: int) -> bool:
    kind = str(node["kind"])
    object_id = int(node["id"])
    if kind == "message":
        return policy.can_read_field(
            principal, object_id, MessageField.EXISTENCE, as_of_tick).allowed
    if kind == "memory":
        message_id = _message_for_memory(store, object_id)
        if message_id is not None:
            return policy.can_read_field(
                principal, message_id, MessageField.EXISTENCE, as_of_tick).allowed
    return True


def _semantic_row(store, node: dict) -> dict:
    kind = str(node["kind"])
    object_id = int(node["id"])
    base = {"stable_ref": node, "kind": kind, "id": object_id}
    if kind == "event":
        row = store.query_one(
            "SELECT tick,phase,kind,subject_type,subject_id,importance,payload_json "
            "FROM events WHERE id=?", (object_id,))
        if row:
            base.update({
                "tick": int(row["tick"]), "phase": row["phase"], "label": row["kind"],
                "subject_type": row["subject_type"], "subject_id": row["subject_id"],
                "importance": float(row["importance"]),
                "payload": observer_event_payload(row["kind"], load_json(row["payload_json"], {}) or {}),
            })
    elif kind == "action_proposal":
        row = store.query_one(
            "SELECT tick,actor_id,action_type,validation_status,result_json "
            "FROM action_proposals WHERE id=?", (object_id,))
        if row:
            base.update({
                "tick": int(row["tick"]), "label": row["action_type"],
                "actor_id": int(row["actor_id"]), "status": row["validation_status"],
                "result": load_json(row["result_json"], None),
            })
    elif kind == "ledger_transaction":
        row = store.query_one(
            "SELECT tick,kind,memo,currency_code FROM transactions WHERE id=?", (object_id,))
        if row:
            amount_cents = int(store.scalar(
                "SELECT COALESCE(SUM(CASE WHEN delta_cents > 0 THEN delta_cents ELSE 0 END), 0) "
                "FROM ledger_entries WHERE txn_id=?",
                (object_id,),
                default=0,
            ) or 0)
            base.update({
                "tick": int(row["tick"]),
                "label": row["kind"],
                "memo": row["memo"],
                "amount_cents": amount_cents,
                "currency_code": str(row["currency_code"] or "USD"),
            })
    elif kind == "message":
        row = store.query_one(
            "SELECT m.created_tick,m.sender_agent_id,m.visibility,m.status,t.subject,"
            "a.name AS sender_name "
            "FROM comm_messages m JOIN comm_threads t ON t.id=m.thread_id "
            "LEFT JOIN agents a ON a.id=m.sender_agent_id WHERE m.id=?",
            (object_id,),
        )
        if row:
            base.update({
                "tick": int(row["created_tick"]),
                "label": str(row["subject"] or f"message #{object_id}"),
                "subject": str(row["subject"] or ""),
                "sender_agent_id": int(row["sender_agent_id"]),
                "sender_name": str(row["sender_name"] or f"Agent {row['sender_agent_id']}"),
                "visibility": str(row["visibility"]),
                "status": str(row["status"]),
            })
    elif kind == "memory":
        row = store.query_one(
            "SELECT m.tick,m.agent_id,m.kind,m.importance,m.text,a.name AS agent_name "
            "FROM memories m LEFT JOIN agents a ON a.id=m.agent_id WHERE m.id=?",
            (object_id,),
        )
        if row:
            text = str(row["text"] or "")
            excerpt = text[:160] + ("…" if len(text) > 160 else "")
            base.update({
                "tick": int(row["tick"]),
                "label": f"memory ({row['kind']})",
                "agent_id": int(row["agent_id"]),
                "agent_name": str(row["agent_name"] or f"Agent {row['agent_id']}"),
                "memory_kind": str(row["kind"]),
                "importance": float(row["importance"]),
                "excerpt": excerpt,
            })
    elif kind == "belief":
        row = store.query_one(
            "SELECT b.updated_tick,b.agent_id,b.key,b.value,a.name AS agent_name "
            "FROM beliefs b LEFT JOIN agents a ON a.id=b.agent_id WHERE b.id=?",
            (object_id,),
        )
        if row:
            base.update({
                "tick": int(row["updated_tick"]),
                "label": str(row["key"]),
                "agent_id": int(row["agent_id"]),
                "agent_name": str(row["agent_name"] or f"Agent {row['agent_id']}"),
                "key": str(row["key"]),
                "value": round(float(row["value"]), 4),
            })
    else:
        base.update({"tick": int(node["tick"]), "label": kind.replace("_", " ")})
    return base


def build_causal_projection(
    store,
    principal: Principal,
    kind: str,
    object_id: int,
    *,
    as_of_tick: int,
    depth: int = 3,
    relations: tuple[str, ...] = (),
    authorities: tuple[str, ...] = (),
    truth_audit=None,
) -> dict:
    raw = CausalLinkService(store).neighborhood(kind, object_id, depth=int(depth))
    policy = CommunicationPolicy(store, truth_audit=truth_audit)
    nodes = [
        node for node in raw["nodes"]
        if int(node["tick"]) <= int(as_of_tick)
        and _node_allowed(store, policy, principal, node, int(as_of_tick))
    ]
    allowed = {(str(node["kind"]), str(node["id"])) for node in nodes}
    edges = []
    for row in raw["edges"]:
        if (str(row["source_kind"]), str(row["source_id"])) not in allowed:
            continue
        if (str(row["target_kind"]), str(row["target_id"])) not in allowed:
            continue
        if relations and str(row["relation"]) not in relations:
            continue
        if authorities and str(row["authority"]) not in authorities:
            continue
        edge = {
            "id": int(row["id"]),
            "source": {"kind": str(row["source_kind"]), "id": str(row["source_id"])},
            "target": {"kind": str(row["target_kind"]), "id": str(row["target_id"])},
            "relation": str(row["relation"]),
            "authority": str(row["authority"]),
            "confidence": float(row["confidence"]),
            "method": row["method"],
            "provenance": load_json(row["provenance_json"], {}) or {},
            "evidence": load_json(row["evidence_json"], {}) or {},
        }
        edges.append(edge)
    return {
        "root": raw["root"] if (
            str(raw["root"]["kind"]), str(raw["root"]["id"])) in allowed else None,
        "nodes": nodes,
        "edges": edges,
        "semantic_rows": [_semantic_row(store, node) for node in nodes],
        "cycles": raw["cycles"],
        "truncated": raw["truncated"],
    }
