"""Field-authorized communication thread and message read models."""
from __future__ import annotations

from communications.policy import AccessBasis, CommunicationPolicy, MessageField, Principal
from communications.projections import public_communication_summary
from engine.store import load_json
from .causal import build_causal_projection


def _audience_view(store, message_id: int, basis: AccessBasis) -> list[dict]:
    rows = store.query(
        "SELECT * FROM comm_audiences WHERE message_id=? ORDER BY audience_key",
        (int(message_id),),
    )
    items = []
    for row in rows:
        kind = str(row["audience_kind"])
        if kind == "public":
            items.append({"kind": "public"})
        elif kind == "organization":
            items.append({
                "kind": "organization",
                "organization_kind": str(row["organization_kind"]),
                "organization_id": int(row["organization_id"]),
            })
        elif basis in {
                AccessBasis.SENDER, AccessBasis.DIRECT_DELIVERY,
                AccessBasis.PUBLIC_UNSEALING,
                AccessBasis.LEGAL_DISCLOSURE, AccessBasis.OPERATOR_TRUTH}:
            items.append({"kind": "direct", "agent_id": int(row["audience_agent_id"])})
    return items


def build_message(
    store,
    principal: Principal,
    message_id: int,
    *,
    as_of_tick: int,
    include_body: bool = True,
    truth_audit=None,
) -> dict | None:
    policy = CommunicationPolicy(store, truth_audit=truth_audit)
    message = policy.authorized_message(
        principal, int(message_id), as_of_tick=int(as_of_tick), include_body=include_body)
    if message is None:
        return None
    basis = AccessBasis(message.pop("access_basis"))
    message["access_basis"] = basis.value
    if basis is AccessBasis.PUBLIC_UNSEALING and principal.unseal_lag_ticks is not None:
        message["unsealed_at_tick"] = max(
            int(message["created_tick"]) + int(principal.unseal_lag_ticks),
            int(message["deliver_at_tick"]),
        )
    resolved = store.query_one(
        "SELECT resolution_status,resolved_tick FROM comm_audiences WHERE message_id=? "
        "AND resolved_tick<=? ORDER BY resolved_tick DESC,id DESC LIMIT 1",
        (int(message_id), int(as_of_tick)),
    )
    message["status"] = str(resolved["resolution_status"]) if resolved else "queued"
    message["audience"] = _audience_view(store, int(message_id), basis)
    sender = store.query_one(
        "SELECT id,name,role FROM agents WHERE id=?", (int(message["sender_agent_id"]),))
    if sender is not None:
        message["sender"] = {
            "id": int(sender["id"]), "name": str(sender["name"]),
            "role": str(sender["role"] or "citizen"),
        }
    deliveries = []
    if basis in {AccessBasis.SENDER, AccessBasis.PUBLIC_UNSEALING, AccessBasis.OPERATOR_TRUTH}:
        deliveries = [
            {
                "recipient_agent_id": int(row["recipient_agent_id"]),
                "delivery_tick": int(row["delivery_tick"]),
                "status": str(row["delivery_status"]),
                "grant_basis": str(row["grant_basis"]),
                "read_tick": (
                    int(row["read_tick"])
                    if row["read_tick"] is not None and int(row["read_tick"]) <= int(as_of_tick)
                    else None
                ),
            }
            for row in store.query(
                "SELECT recipient_agent_id,delivery_tick,delivery_status,grant_basis,read_tick "
                "FROM comm_deliveries WHERE message_id=? ORDER BY recipient_agent_id",
                (int(message_id),),
            )
            if int(row["delivery_tick"]) <= int(as_of_tick)
        ]
    elif principal.agent_id is not None:
        deliveries = [
            {
                "recipient_agent_id": int(row["recipient_agent_id"]),
                "delivery_tick": int(row["delivery_tick"]),
                "status": str(row["delivery_status"]),
                "grant_basis": str(row["grant_basis"]),
                "read_tick": (
                    int(row["read_tick"])
                    if row["read_tick"] is not None and int(row["read_tick"]) <= int(as_of_tick)
                    else None
                ),
            }
            for row in store.query(
                "SELECT recipient_agent_id,delivery_tick,delivery_status,grant_basis,read_tick "
                "FROM comm_deliveries WHERE message_id=? AND recipient_agent_id=?",
                (int(message_id), int(principal.agent_id)),
            )
            if int(row["delivery_tick"]) <= int(as_of_tick)
        ]
    message["deliveries"] = deliveries
    message["disclosures"] = [
        {
            "case_id": int(row["case_id"]),
            "granted_tick": int(row["granted_tick"]),
            "authority_kind": str(row["authority_kind"]),
        }
        for row in store.query(
            "SELECT d.case_id,d.granted_tick,a.authority_kind FROM comm_disclosures d "
            "JOIN comm_disclosure_authorities a ON a.id=d.authority_id "
            "WHERE d.message_id=? AND d.granted_tick<=? "
            "AND (d.grantee_agent_id=? OR ?=1) ORDER BY d.id",
            (int(message_id), int(as_of_tick), int(principal.agent_id or 0),
             int(basis is AccessBasis.OPERATOR_TRUTH)),
        )
    ]
    return message


def build_threads(
    store,
    principal: Principal,
    *,
    as_of_tick: int,
    after_thread_id: int = 0,
    limit: int = 50,
    truth_audit=None,
) -> dict:
    limit = max(1, min(200, int(limit)))
    policy = CommunicationPolicy(store, truth_audit=truth_audit)
    rows = store.query(
        "SELECT t.id,t.created_tick,t.status FROM comm_threads t "
        "WHERE t.id>? AND t.created_tick<=? ORDER BY t.id",
        (int(after_thread_id), int(as_of_tick)),
    )
    items = []
    has_more = False
    for thread in rows:
        authorized = []
        for message in store.query(
                "SELECT id FROM comm_messages WHERE thread_id=? AND created_tick<=? ORDER BY id",
                (int(thread["id"]), int(as_of_tick))):
            decision = policy.can_read_field(
                principal, int(message["id"]), MessageField.EXISTENCE, int(as_of_tick))
            if decision.allowed:
                authorized.append(int(message["id"]))
        if not authorized:
            continue
        if len(items) >= limit:
            has_more = True
            break
        messages = [
            build_message(
                store, principal, message_id, as_of_tick=as_of_tick,
                include_body=False, truth_audit=truth_audit)
            for message_id in authorized
        ]
        messages = [message for message in messages if message is not None]
        items.append({
            "thread_id": int(thread["id"]),
            "created_tick": int(thread["created_tick"]),
            "status": str(thread["status"]),
            "subject": messages[0]["subject"],
            "authorized_message_count": len(messages),
            "messages": messages,
        })
    return {
        "items": items,
        "next_after_thread_id": items[-1]["thread_id"] if has_more and items else None,
        "truncated": has_more,
    }


def _step_summary(row: dict) -> str:
    kind = str(row.get("kind") or "")
    if kind == "message":
        sender = row.get("sender_name") or f"Agent {row.get('sender_agent_id', '?')}"
        subject = row.get("subject") or row.get("label") or "Private message"
        return f"{sender}: {subject}"
    if kind == "memory":
        who = row.get("agent_name") or f"Agent {row.get('agent_id', '?')}"
        excerpt = row.get("excerpt") or row.get("label") or "Observed communication"
        return f"{who} recorded: {excerpt}"
    if kind == "belief":
        who = row.get("agent_name") or f"Agent {row.get('agent_id', '?')}"
        if "value" in row:
            return f"{who} belief {row.get('key')} = {row.get('value')}"
        return f"{who} belief {row.get('key')}"
    if kind == "action_proposal":
        status = row.get("status") or "proposed"
        return f"Agent {row.get('actor_id', '?')} {row.get('label', 'action')} ({status})"
    if kind == "ledger_transaction":
        amount_cents = int(row.get("amount_cents") or 0)
        currency = str(row.get("currency_code") or "USD")
        memo = row.get("memo") or row.get("label") or "transfer"
        return f"{memo} ({currency} {amount_cents / 100:,.2f})"
    if kind == "event":
        return str(row.get("label") or "event").replace("_", " ")
    return str(row.get("label") or kind)


def build_unsealing_feed(
    store,
    principal: Principal,
    *,
    as_of_tick: int,
    limit: int = 50,
    before_id: int | None = None,
    truth_audit=None,
) -> dict:
    """Return unsealed private messages paired with policy-filtered causal receipts."""
    tick = int(as_of_tick)
    limit = max(1, min(100, int(limit)))
    lag = principal.unseal_lag_ticks if principal.unseal_lag_ticks and int(principal.unseal_lag_ticks) >= 1 else None
    raw_summary = public_communication_summary(store, as_of_tick=tick, unseal_lag_ticks=lag)
    summary = {
        "total": int(raw_summary["total"]),
        "published": int(raw_summary["published"]),
        "private_total": int(raw_summary["private_total"]),
        "unsealing_enabled": bool(lag is not None),
        "unseal_lag_ticks": int(lag) if lag is not None else None,
        "unsealed_total": int(raw_summary.get("unsealed_total", 0)),
        "sealed_private_total": int(raw_summary.get("sealed_private_total", raw_summary["private_total"])),
        "next_unseal_tick": raw_summary.get("next_unseal_tick"),
    }
    if lag is None:
        return {
            **summary,
            "items": [],
            "next_before_id": None,
            "truncated": False,
        }

    cutoff = tick - int(lag)
    lag_int = int(lag)
    policy = CommunicationPolicy(store, truth_audit=truth_audit)
    unseal_expr = (
        "CASE WHEN m.created_tick + ? >= m.deliver_at_tick "
        "THEN m.created_tick + ? ELSE m.deliver_at_tick END"
    )
    cursor_unseal: int | None = None
    cursor_id: int | None = None
    if before_id is not None:
        anchor = store.query_one(
            "SELECT id, created_tick, deliver_at_tick FROM comm_messages WHERE id=?",
            (int(before_id),),
        )
        if anchor is not None:
            cursor_unseal = max(int(anchor["created_tick"]) + lag_int, int(anchor["deliver_at_tick"]))
            cursor_id = int(anchor["id"])
        else:
            cursor_id = int(before_id)

    items: list[dict] = []
    truncated = False
    recipient_name_cache: dict[int, str] = {}

    def _agent_name(agent_id: int) -> str:
        if agent_id not in recipient_name_cache:
            row = store.query_one("SELECT name FROM agents WHERE id=?", (int(agent_id),))
            recipient_name_cache[agent_id] = str(row["name"]) if row else f"Agent {agent_id}"
        return recipient_name_cache[agent_id]

    chunk_size = max(limit * 4, 64)
    exhausted = False
    while not exhausted and not truncated:
        params: list = [lag_int, lag_int, tick, tick, cutoff, tick]
        cursor_clause = ""
        if cursor_id is not None:
            if cursor_unseal is not None:
                cursor_clause = (
                    f"AND ({unseal_expr} < ? OR ({unseal_expr} = ? AND m.id < ?)) "
                )
                params.extend([lag_int, lag_int, cursor_unseal, lag_int, lag_int, cursor_unseal, cursor_id])
            else:
                cursor_clause = "AND m.id < ? "
                params.append(cursor_id)
        params.extend([lag_int, lag_int, chunk_size])
        rows = store.query(
            f"SELECT m.id, m.created_tick, m.deliver_at_tick, {unseal_expr} AS effective_unseal_tick "
            "FROM comm_messages m "
            "WHERE m.visibility<>'public' AND m.created_tick<=? "
            "AND m.deliver_at_tick<=? AND m.created_tick<=? "
            "AND EXISTS(SELECT 1 FROM comm_audiences a "
            "WHERE a.message_id=m.id AND a.resolution_status<>'queued' AND a.resolved_tick<=?) "
            + cursor_clause +
            f"ORDER BY {unseal_expr} DESC, m.id DESC "
            "LIMIT ?",
            tuple(params),
        )
        if not rows:
            break
        if len(rows) < chunk_size:
            exhausted = True
        last_row = rows[-1]
        cursor_unseal = int(last_row["effective_unseal_tick"])
        cursor_id = int(last_row["id"])
        for row in rows:
            message_id = int(row["id"])
            decision = policy.can_read_field(principal, message_id, MessageField.BODY, tick)
            if not decision.allowed or decision.basis is not AccessBasis.PUBLIC_UNSEALING:
                continue
            if len(items) >= limit:
                truncated = True
                break
            msg = build_message(
                store, principal, message_id, as_of_tick=tick,
                include_body=True, truth_audit=truth_audit,
            )
            if msg is None:
                continue
            recipients = [
                {
                    "agent_id": int(delivery["recipient_agent_id"]),
                    "name": _agent_name(int(delivery["recipient_agent_id"])),
                    "delivery_tick": int(delivery["delivery_tick"]),
                    "read_tick": delivery["read_tick"],
                    "status": str(delivery["status"]),
                }
                for delivery in msg.get("deliveries", [])
            ]
            causal = build_causal_projection(
                store, principal, "message", message_id, as_of_tick=tick, depth=4,
                truth_audit=truth_audit,
            )
            incoming_edge_by_node: dict[tuple[str, str], dict] = {}
            outgoing_edge_by_node: dict[tuple[str, str], dict] = {}
            outgoing: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for edge in causal["edges"]:
                src = (str(edge["source"]["kind"]), str(edge["source"]["id"]))
                target = (str(edge["target"]["kind"]), str(edge["target"]["id"]))
                outgoing.setdefault(src, []).append(target)
                if target not in incoming_edge_by_node:
                    incoming_edge_by_node[target] = edge
                if src not in outgoing_edge_by_node:
                    outgoing_edge_by_node[src] = edge
            root_key = ("message", str(message_id))
            depth_by_node: dict[tuple[str, str], int] = {root_key: 0}
            queue = [root_key]
            while queue:
                current = queue.pop(0)
                cur_depth = depth_by_node[current]
                for nxt in outgoing.get(current, ()):
                    if nxt not in depth_by_node:
                        depth_by_node[nxt] = cur_depth + 1
                        queue.append(nxt)
            chain_steps: list[dict] = []
            ledger_total_cents = 0
            ledger_totals_by_currency: dict[str, int] = {}
            ordered_rows = sorted(
                causal["semantic_rows"],
                key=lambda item: (
                    depth_by_node.get((str(item.get("kind")), str(item.get("id"))), 999),
                    int(item.get("tick") or 0),
                    str((item.get("stable_ref") or {}).get("order_key") or ""),
                    int(item.get("id") or 0),
                ),
            )
            for sem in ordered_rows:
                node_key = (str(sem["kind"]), str(sem["id"]))
                if node_key == root_key:
                    rel, auth, conf = "root", "engine", 1.0
                elif node_key in incoming_edge_by_node:
                    edge = incoming_edge_by_node[node_key]
                    rel = str(edge["relation"])
                    auth = str(edge["authority"])
                    conf = float(edge["confidence"])
                elif node_key in outgoing_edge_by_node:
                    edge = outgoing_edge_by_node[node_key]
                    rel = str(edge["relation"])
                    auth = str(edge["authority"])
                    conf = float(edge["confidence"])
                else:
                    rel, auth, conf = "linked", "unverified", 0.0
                step = {
                    "kind": str(sem["kind"]),
                    "id": int(sem["id"]),
                    "tick": int(sem.get("tick") or 0),
                    "label": str(sem.get("label") or sem["kind"]),
                    "summary": _step_summary(sem),
                    "relation": rel,
                    "authority": auth,
                    "confidence": conf,
                }
                if sem["kind"] == "ledger_transaction":
                    amt = int(sem.get("amount_cents") or 0)
                    cur = str(sem.get("currency_code") or "USD").upper()
                    ledger_total_cents += amt
                    ledger_totals_by_currency[cur] = ledger_totals_by_currency.get(cur, 0) + amt
                    step["amount_cents"] = amt
                    step["currency_code"] = cur
                chain_steps.append(step)

            items.append({
                **msg,
                "untrusted_world_data": True,
                "recipients": recipients,
                "receipt": {
                    "root": {"kind": "message", "id": message_id},
                    "chain_steps": chain_steps,
                    "ledger_total_cents": ledger_total_cents,
                    "ledger_totals_by_currency": ledger_totals_by_currency,
                    "has_causal_chain": len(causal["edges"]) > 0,
                    "node_count": len(causal["nodes"]),
                    "edge_count": len(causal["edges"]),
                    "truncated": bool(causal["truncated"]),
                },
            })

    return {
        **summary,
        "items": items,
        "next_before_id": items[-1]["id"] if truncated and items else None,
        "truncated": truncated,
    }
