"""HCS-10 (OpenConvAI) style agent conversations on the ledger, for the defense round.

HCS-10 is a draft standard from Hashgraph Online for agents talking over Hedera Consensus Service topics.
Its reference SDKs are TypeScript; this module writes the same message shapes from Python:

  topic memos   registry   hcs-10:0:{ttl}:3
                inbound    hcs-10:0:{ttl}:0:{accountId}
                outbound   hcs-10:0:{ttl}:1
                connection hcs-10:1:{ttl}:2:{inboundTopicId}:{connectionId}
  operations    register            {p, op, account_id, m}                      tx memo hcs-10:op:0:0
                connection_request  {p, op, operator_id, m}                     tx memo hcs-10:op:3:1
                connection_created  {p, op, connection_topic_id, connected_account_id, operator_id,
                                     connection_id, m}                          tx memo hcs-10:op:4:1
                message             {p, op, operator_id, data, m}               tx memo hcs-10:op:6:3
  operator_id = "{inboundTopicId}@{accountId}"

After a run's final anchor, the anchor worker (the only process with write access) publishes one
conversation per defended cell: challenger -> defender connection, then the challenge, the defense and the
judge's verdict as `message` operations. Each message carries the hash of the full task result and the
ledger anchor that commits it, so a reader can check the conversation against the anchored event log.

Deviations from the standard, on purpose:
  * one operator account hosts every agent (custody: agents hold no keys); agents differ by inbound topic;
  * topics are created with the operator's submit key, so outsiders cannot post into them;
  * the judge posts its verdict into the challenger/defender connection topic;
  * content over 1 KB is not stored as an HCS-1 file: `data` holds a digest and an anchor reference instead.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Optional

from . import ledger as L

P = "hcs-10"
TTL = 60
TX_MEMO = {"register": "hcs-10:op:0:0", "connection_request": "hcs-10:op:3:1",
           "connection_created": "hcs-10:op:4:1", "message": "hcs-10:op:6:3"}
REQUIRED = {"register": ("account_id",),
            "connection_request": ("operator_id",),
            "connection_created": ("connection_topic_id", "connected_account_id", "operator_id", "connection_id"),
            "message": ("operator_id", "data")}
ROLES = ("challenger", "defender", "judge")


class HCS10Error(Exception):
    pass


# ---------------------------------------------------------------- formats
def registry_memo(ttl: int = TTL) -> str:
    return f"hcs-10:0:{ttl}:3"


def inbound_memo(account_id: str, ttl: int = TTL) -> str:
    return f"hcs-10:0:{ttl}:0:{account_id}"


def outbound_memo(ttl: int = TTL) -> str:
    return f"hcs-10:0:{ttl}:1"


def connection_memo(inbound_topic: str, connection_id: int, ttl: int = TTL) -> str:
    return f"hcs-10:1:{ttl}:2:{inbound_topic}:{connection_id}"


def operator_id(inbound_topic: str, account_id: str) -> str:
    return f"{inbound_topic}@{account_id}"


def op(name: str, m: str = "", **fields) -> dict:
    msg = {"p": P, "op": name, **fields}
    if m:
        msg["m"] = m
    validate(msg)
    return msg


def validate(msg: dict) -> None:
    if msg.get("p") != P:
        raise HCS10Error("p must be 'hcs-10'")
    name = msg.get("op")
    if name not in REQUIRED:
        raise HCS10Error(f"unknown op {name!r}")
    missing = [f for f in REQUIRED[name] if msg.get(f) in (None, "")]
    if missing:
        raise HCS10Error(f"{name}: missing {missing}")
    if "operator_id" in msg and "@" not in str(msg["operator_id"]):
        raise HCS10Error("operator_id must be inboundTopicId@accountId")
    if name == "connection_created" and not isinstance(msg["connection_id"], int):
        raise HCS10Error("connection_id must be a number")
    if name == "message" and not isinstance(msg["data"], str):
        raise HCS10Error("data must be a string")


def _submit(ledger, topic: str, msg: dict) -> dict:
    body = L.canonical(msg)
    if len(body) > L.MAX_MESSAGE:
        raise HCS10Error(f"{msg['op']} message is {len(body)} bytes > {L.MAX_MESSAGE}")
    ref = ledger.submit(topic, body, memo=TX_MEMO[msg["op"]])
    return {"op": msg["op"], "topic_id": ref["topic_id"], "hcs_seq": ref["sequence_number"]}


def digest(obj) -> str:
    """Same hash the store puts in the task's `completed` event, so a message links to the anchored event."""
    from .store import result_hash
    return result_hash(obj)


# ---------------------------------------------------------------- run conversations
def _completion_seq(store, run_id: str, task_id: int) -> Optional[int]:
    seqs = [e["seq"] for e in store.raw_events(run_id) if e["task_id"] == task_id and e["kind"] == "completed"]
    return seqs[-1] if seqs else None


def _data(store, run_id: str, task: dict, kind: str, cell: str, summary: dict) -> str:
    seq = _completion_seq(store, run_id, task["id"])
    a = L.find_anchor(store, run_id, seq) if seq else None
    d = {"kind": kind, "run": run_id, "cell": cell, "task": task["idem_key"], "digest": digest(task["result"]),
         "event_seq": seq, "anchor": L.anchor_ref(a) if a else None, "summary": summary}
    text = json.dumps(d, sort_keys=True, separators=(",", ":"))
    if len(text) > 600:  # keep the whole operation under 1 KB: the digest + anchor still pin the content
        d["summary"] = {"truncated": True}
        text = json.dumps(d, sort_keys=True, separators=(",", ":"))
    return text


def publish_defense(store, run_id: str, ledger, account_id: str, registry: Optional[str] = None) -> dict:
    tasks = {t["idem_key"]: t for t in store.tasks(run_id)}
    rep = tasks.get("defense_report")
    if not rep or rep["status"] != "done":
        raise HCS10Error("no defense report to publish")
    cells = sorted(rep["result"]["report"]["cells"])
    registry = registry or ledger.create_topic(registry_memo())
    agents, sent = {}, []
    for role in ROLES:
        inbound = ledger.create_topic(inbound_memo(account_id))
        outbound = ledger.create_topic(outbound_memo())
        agents[role] = {"inbound": inbound, "outbound": outbound, "operator_id": operator_id(inbound, account_id)}
        sent.append(_submit(ledger, registry, op("register", m=f"cipher_swarm {role} for {run_id}",
                                                  account_id=account_id)))
    conversations = {}
    for n, cell in enumerate(cells, start=1):
        ch, df, jd = (tasks.get(f"{k}:{cell}") for k in ("challenge", "defend", "judge"))
        if not (ch and ch["status"] == "done"):
            continue
        msgs = [_submit(ledger, agents["defender"]["inbound"],
                        op("connection_request", m=f"challenge {cell}", operator_id=agents["challenger"]["operator_id"]))]
        conn = ledger.create_topic(connection_memo(agents["defender"]["inbound"], n))
        msgs.append(_submit(ledger, agents["defender"]["inbound"], op(
            "connection_created", connection_topic_id=conn, connected_account_id=account_id,
            operator_id=agents["defender"]["operator_id"], connection_id=n)))
        r = ch["result"]
        msgs.append(_submit(ledger, conn, op("message", operator_id=agents["challenger"]["operator_id"], data=_data(
            store, run_id, ch, "challenge", cell, {"param": r.get("param"), "value": r.get("value")}))))
        if df and df["status"] == "done":
            msgs.append(_submit(ledger, conn, op("message", operator_id=agents["defender"]["operator_id"], data=_data(
                store, run_id, df, "defense", cell, {"citations": len(df["result"].get("citations", []))}))))
        if jd and jd["status"] == "done":
            msgs.append(_submit(ledger, conn, op("message", operator_id=agents["judge"]["operator_id"], data=_data(
                store, run_id, jd, "verdict", cell, {"verdict": jd["result"].get("verdict")}))))
        conversations[cell] = {"connection_topic": conn, "messages": msgs}
    return {"standard": "hcs-10 (draft), adapted", "registry": registry, "account_id": account_id, "agents": agents,
            "registrations": sent, "conversations": conversations}


def verify_conversations(store, run_id: str, ledger, published: dict) -> list[str]:
    """Read every published message back, check its shape and that its digest matches the task result in
    the store. Returns problems (empty if all good)."""
    problems = []
    tasks = {t["idem_key"]: t for t in store.tasks(run_id)}
    for cell, conv in published["conversations"].items():
        for m in conv["messages"]:
            try:
                msg = json.loads(ledger.get(m["topic_id"], m["hcs_seq"])["message"])
                validate(msg)
            except (L.LedgerError, HCS10Error, ValueError) as e:
                problems.append(f"{cell}: {m['op']} #{m['hcs_seq']}: {e}")
                continue
            if msg["op"] != "message":
                continue
            d = json.loads(msg["data"])
            t = tasks.get(d["task"])
            if t is None or digest(t["result"]) != d["digest"]:
                problems.append(f"{cell}: {d['kind']} digest does not match the task result")
            if d["event_seq"] is None:
                problems.append(f"{cell}: {d['kind']} has no event reference")
                continue
            ev = store.raw_events(run_id, d["event_seq"] - 1, d["event_seq"])
            if not ev or json.loads(ev[0]["data"]).get("result_h") != d["digest"]:
                problems.append(f"{cell}: {d['kind']} digest is not the one in the referenced event")
            a = L.find_anchor(store, run_id, d["event_seq"])
            if not a or (d["anchor"] or {}).get("hcs_sequence") != a["hcs_seq"]:
                problems.append(f"{cell}: {d['kind']} anchor reference does not match")
    return problems


# ---------------------------------------------------------------- swarm role (anchor worker only)
def hcs10_task(claim, ctx):
    from . import roles
    if ctx.ledger is None or getattr(ctx.ledger, "read_only", True):
        raise roles.TaskFailure("this worker has no write access to the ledger", retryable=False)
    if claim.deps["anchor:final"]["status"] != "done":
        raise roles.TaskFailure("final anchor missing: nothing committed to refer to", retryable=False)
    account = os.environ.get("HEDERA_OPERATOR_ID", "0.0.0")
    try:
        out = publish_defense(ctx.store, claim.run_id, ctx.ledger, account, os.environ.get("SWARM_HCS10_REGISTRY"))
    except (HCS10Error, L.LedgerError) as e:
        raise roles.TaskFailure(f"hcs-10 publish failed: {e}", retryable=False)
    return roles.Outcome(out)


HANDLERS = {"hcs10": hcs10_task}
