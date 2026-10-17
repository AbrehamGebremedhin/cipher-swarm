"""Ledger layer: anchor the swarm's hash-chained event log on Hedera Consensus Service (HCS).

What goes on chain is small and fixed-size: per anchor, a Merkle root over that run's new
events, the chain head, and (in the final anchor) the digests of the brief, allocation report
and defense report. The full data stays in the local files; anyone holding them can prove any
single step against the on-chain root (`prove`, `verify_proof`) or audit a whole run
(`verify_run`). HCS messages are capped at 1 KB, which is why the data itself is not posted.

What this proves: a step existed no later than the anchor's consensus timestamp, and nothing
recorded before that anchor has been altered since. What it does NOT prove: that a step is
correct. Correctness is the verifier's and judge's job.

Backends:
  LocalLedger  - SQLite file that mimics HCS (topics, sequence numbers, consensus timestamps,
                 running hash). Used in tests and as the default. Not a blockchain.
  HederaLedger - hiero_sdk_python for submits, the mirror node REST API for reads.
                 NOT RUN in the build sandbox (no network). Expect small fixes on first testnet run.

Key custody: only the anchor worker gets write access (SWARM_LEDGER_WRITE=1 and, for Hedera,
the operator key). Every other worker can only read, which is all verification needs.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time
import urllib.request
from typing import Callable, Optional

from .store import GENESIS, Store, event_hash

MAX_MESSAGE = 1024
MIRROR = {"testnet": "https://testnet.mirrornode.hedera.com", "mainnet": "https://mainnet-public.mirrornode.hedera.com",
          "previewnet": "https://previewnet.mirrornode.hedera.com"}


class LedgerError(Exception):
    pass


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


# ---------------------------------------------------------------- Merkle
def _leaf(h: str) -> bytes:
    return hashlib.sha256(b"\x00" + bytes.fromhex(h)).digest()


def _node(a: bytes, b: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + a + b).digest()


def merkle_root(leaves: list[str]) -> str:
    """Domain-separated (leaf 0x00, node 0x01); an odd node is promoted, never duplicated."""
    if not leaves:
        raise LedgerError("no leaves")
    level = [_leaf(h) for h in leaves]
    while len(level) > 1:
        nxt = [_node(level[i], level[i + 1]) for i in range(0, len(level) - 1, 2)]
        if len(level) % 2:
            nxt.append(level[-1])
        level = nxt
    return level[0].hex()


def merkle_proof(leaves: list[str], index: int) -> list[list[str]]:
    """Path of [side, sibling_hex]; side 'L' means the sibling sits on the left."""
    level = [_leaf(h) for h in leaves]
    path, i = [], index
    while len(level) > 1:
        if i % 2 == 1:
            path.append(["L", level[i - 1].hex()])
        elif i + 1 < len(level):
            path.append(["R", level[i + 1].hex()])
        nxt = [_node(level[k], level[k + 1]) for k in range(0, len(level) - 1, 2)]
        if len(level) % 2:
            nxt.append(level[-1])
        level, i = nxt, i // 2
    return path


def root_from_proof(leaf_hex: str, path: list) -> str:
    h = _leaf(leaf_hex)
    for side, sib in path:
        h = _node(bytes.fromhex(sib), h) if side == "L" else _node(h, bytes.fromhex(sib))
    return h.hex()


# ---------------------------------------------------------------- backends
class LocalLedger:
    """HCS look-alike in a SQLite file. read_only=True refuses submits (non-anchor workers)."""

    def __init__(self, path: str, read_only: bool = False):
        self.path, self.read_only = path, read_only
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS topics(topic_id TEXT PRIMARY KEY, memo TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS messages(topic_id TEXT, seq INTEGER, consensus_ts TEXT, message BLOB,
                running_hash TEXT, PRIMARY KEY(topic_id, seq));
            CREATE TABLE IF NOT EXISTS tx_memos(topic_id TEXT, seq INTEGER, memo TEXT, PRIMARY KEY(topic_id, seq));""")

    def _ts(self) -> str:
        ns = time.time_ns()
        return f"{ns // 1_000_000_000}.{ns % 1_000_000_000:09d}"

    def create_topic(self, memo: str) -> str:
        if self.read_only:
            raise LedgerError("read-only ledger client cannot create topics")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            n = self.db.execute("SELECT COUNT(*) FROM topics").fetchone()[0] + 1
            tid = f"local.0.{1000 + n}"
            self.db.execute("INSERT INTO topics VALUES (?,?,?)", (tid, memo, self._ts()))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return tid

    def submit(self, topic_id: str, message: bytes, memo: Optional[str] = None) -> dict:
        if self.read_only:
            raise LedgerError("read-only ledger client cannot submit")
        if len(message) > MAX_MESSAGE:
            raise LedgerError(f"message {len(message)} bytes > {MAX_MESSAGE}")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if not self.db.execute("SELECT 1 FROM topics WHERE topic_id=?", (topic_id,)).fetchone():
                raise LedgerError(f"unknown topic {topic_id}")
            row = self.db.execute("SELECT seq, running_hash FROM messages WHERE topic_id=? ORDER BY seq DESC LIMIT 1",
                                  (topic_id,)).fetchone()
            seq, prev = (row[0] + 1, row[1]) if row else (1, "0" * 96)
            ts = self._ts()
            rh = hashlib.sha384(bytes.fromhex(prev) + canonical([topic_id, seq, ts]) + message).hexdigest()
            self.db.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (topic_id, seq, ts, message, rh))
            if memo:
                self.db.execute("INSERT INTO tx_memos VALUES (?,?,?)", (topic_id, seq, memo))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return {"topic_id": topic_id, "sequence_number": seq, "consensus_timestamp": ts, "running_hash": rh}

    def get(self, topic_id: str, seq: int) -> dict:
        row = self.db.execute("SELECT consensus_ts, message, running_hash FROM messages WHERE topic_id=? AND seq=?",
                              (topic_id, seq)).fetchone()
        if not row:
            raise LedgerError(f"no message {topic_id}#{seq}")
        memo = self.db.execute("SELECT memo FROM tx_memos WHERE topic_id=? AND seq=?", (topic_id, seq)).fetchone()
        return {"topic_id": topic_id, "sequence_number": seq, "consensus_timestamp": row[0],
                "message": bytes(row[1]), "running_hash": row[2], "memo": memo[0] if memo else None}

    def topic_memo(self, topic_id: str) -> Optional[str]:
        row = self.db.execute("SELECT memo FROM topics WHERE topic_id=?", (topic_id,)).fetchone()
        return row[0] if row else None


def _http_get_json(url: str, timeout: float = 20.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


class HederaLedger:
    """Hedera Consensus Service via hiero_sdk_python (writes) and the mirror node (reads). UNTESTED live.

    Env for the anchor worker: HEDERA_OPERATOR_ID (e.g. 0.0.1234), HEDERA_OPERATOR_KEY (DER-encoded ECDSA
    private key). Get a testnet account at portal.hedera.com. Topics are created with a submit key, so only
    this operator can post to them; anyone can read them through the mirror node."""

    def __init__(self, network: str = "testnet", read_only: bool = True,
                 http_get: Callable[[str], dict] = _http_get_json, sdk=None, poll_s: float = 2.0, poll_max: int = 20):
        if network not in MIRROR:
            raise LedgerError(f"unknown network {network}")
        self.network, self.read_only, self.http_get = network, read_only, http_get
        self.mirror = MIRROR[network]
        self.poll_s, self.poll_max = poll_s, poll_max
        self._sdk, self._client, self._key = sdk, None, None

    def _connect(self):
        if self.read_only:
            raise LedgerError("read-only ledger client cannot write")
        if self._client is None:
            sdk = self._sdk
            if sdk is None:
                import hiero_sdk_python as sdk  # pip install hiero_sdk_python
                self._sdk = sdk
            op_id = sdk.AccountId.from_string(os.environ["HEDERA_OPERATOR_ID"])
            self._key = sdk.PrivateKey.from_string_der(os.environ["HEDERA_OPERATOR_KEY"])
            self._client = sdk.Client(sdk.Network(self.network)) if hasattr(sdk, "Network") else sdk.Client()
            self._client.set_operator(op_id, self._key)
        return self._sdk, self._client, self._key

    def create_topic(self, memo: str) -> str:
        sdk, client, key = self._connect()
        tx = sdk.TopicCreateTransaction(memo=memo[:100], submit_key=key.public_key(), admin_key=key.public_key())
        receipt = tx.freeze_with(client).sign(key).execute(client)
        return str(receipt.topic_id)

    def submit(self, topic_id: str, message: bytes, memo: Optional[str] = None) -> dict:
        if len(message) > MAX_MESSAGE:
            raise LedgerError(f"message {len(message)} bytes > {MAX_MESSAGE}")
        sdk, client, key = self._connect()
        tx = sdk.TopicMessageSubmitTransaction().set_topic_id(sdk.TopicId.from_string(topic_id)).set_message(message)
        if memo and hasattr(tx, "set_transaction_memo"):  # HCS-10 operation memos (hcs-10:op:N:M)
            tx = tx.set_transaction_memo(memo)
        tx = tx.freeze_with(client).sign(key)
        receipt = tx.execute(client)
        ok = getattr(getattr(sdk, "ResponseCode", None), "SUCCESS", None)
        if ok is not None and getattr(receipt, "status", ok) != ok:
            raise LedgerError(f"HCS submit failed with status {getattr(receipt, 'status', '?')}")
        seq = getattr(receipt, "topic_sequence_number", None)
        # The receipt has no consensus timestamp; read the message back from the mirror node (a few seconds' lag).
        for _ in range(self.poll_max):
            try:
                if seq:
                    m = self.http_get(f"{self.mirror}/api/v1/topics/{topic_id}/messages/{int(seq)}")
                    if "message" in m and base64.b64decode(m["message"]) == message:
                        return {"topic_id": topic_id, "sequence_number": int(seq),
                                "consensus_timestamp": m["consensus_timestamp"], "running_hash": m.get("running_hash")}
                else:
                    page = self.http_get(f"{self.mirror}/api/v1/topics/{topic_id}/messages?order=desc&limit=25")
                    for m in page.get("messages", []):
                        if base64.b64decode(m["message"]) == message:
                            return {"topic_id": topic_id, "sequence_number": int(m["sequence_number"]),
                                    "consensus_timestamp": m["consensus_timestamp"], "running_hash": m.get("running_hash")}
            except Exception:  # mirror not caught up yet (404) or transient error
                pass
            time.sleep(self.poll_s)
        raise LedgerError("submitted, but the message did not appear on the mirror node in time")

    def get(self, topic_id: str, seq: int) -> dict:
        m = self.http_get(f"{self.mirror}/api/v1/topics/{topic_id}/messages/{seq}")
        if "message" not in m:
            raise LedgerError(f"no message {topic_id}#{seq}")
        return {"topic_id": topic_id, "sequence_number": int(m["sequence_number"]),
                "consensus_timestamp": m["consensus_timestamp"], "message": base64.b64decode(m["message"]),
                "running_hash": m.get("running_hash")}


def make_ledger(spec: Optional[str], write: bool = False):
    """spec: 'local:/path/ledger.db' or 'hedera:testnet'. write=True only for the anchor worker."""
    if not spec:
        return None
    kind, _, arg = spec.partition(":")
    if kind == "local":
        return LocalLedger(arg, read_only=not write)
    if kind == "hedera":
        return HederaLedger(arg or "testnet", read_only=not write)
    raise LedgerError(f"bad ledger spec {spec!r}")


def ledger_from_env():
    return make_ledger(os.environ.get("SWARM_LEDGER"), write=os.environ.get("SWARM_LEDGER_WRITE") == "1")


# ---------------------------------------------------------------- chain + anchors
def check_chain(events: list[dict], prev: str) -> list[str]:
    """Recompute every event hash and link. Returns problems (empty if intact)."""
    problems = []
    for e in events:
        if e["prev"] != prev:
            problems.append(f"event {e['seq']}: broken link (prev does not match the previous event)")
        h = event_hash(e["prev"], e["ts"], e["run_id"], e["task_id"], e["worker"], e["kind"], e["data"])
        if h != e["h"]:
            problems.append(f"event {e['seq']}: content does not match its hash (altered)")
        prev = e["h"]
    return problems


def anchor_run(store: Store, run_id: str, ledger, topic_id: str, kind: str, extra: Optional[dict] = None) -> Optional[dict]:
    """Post one HCS message committing to every not-yet-anchored event of this run."""
    prior = store.anchors(run_id)
    last = prior[-1] if prior else None
    from_seq = last["to_seq"] if last else 0
    evs = store.raw_events(run_id, from_seq)
    if not evs:
        return None
    problems = check_chain(evs, last["head"] if last else GENESIS)
    if problems:
        raise LedgerError("refusing to anchor a broken chain: " + "; ".join(problems[:3]))
    leaves = [e["h"] for e in evs]
    msg = {"app": "cipher_swarm", "v": 1, "kind": kind, "run": run_id, "anchor_no": len(prior) + 1,
           "from": from_seq, "to": evs[-1]["seq"], "n": len(evs), "root": merkle_root(leaves), "head": leaves[-1],
           "prev_hcs": last["hcs_seq"] if last else None, **(extra or {})}
    body = canonical(msg)
    if len(body) > MAX_MESSAGE:
        raise LedgerError(f"anchor message {len(body)} bytes > {MAX_MESSAGE}")
    ref = ledger.submit(topic_id, body)
    rec = {"run_id": run_id, "anchor_no": msg["anchor_no"], "kind": kind, "from_seq": from_seq, "to_seq": msg["to"],
           "n": msg["n"], "root": msg["root"], "head": msg["head"], "topic_id": ref["topic_id"],
           "hcs_seq": ref["sequence_number"], "consensus_ts": ref["consensus_timestamp"], "message": body.decode()}
    store.add_anchor(rec)
    return rec


def anchor_ref(rec: dict) -> dict:
    return {"topic_id": rec["topic_id"], "hcs_sequence": rec["hcs_seq"], "consensus_timestamp": rec["consensus_ts"]}


def find_anchor(store: Store, run_id: str, event_seq: int) -> Optional[dict]:
    for a in store.anchors(run_id):
        if a["from_seq"] < event_seq <= a["to_seq"]:
            return a
    return None


def prove(store: Store, run_id: str, event_seq: int) -> dict:
    a = find_anchor(store, run_id, event_seq)
    if a is None:
        raise LedgerError(f"event {event_seq} is not anchored (yet)")
    evs = store.raw_events(run_id, a["from_seq"], a["to_seq"])
    idx = next((i for i, e in enumerate(evs) if e["seq"] == event_seq), None)
    if idx is None:
        raise LedgerError(f"event {event_seq} not found in run {run_id}")
    e = evs[idx]
    return {"run_id": run_id, "event": {k: e[k] for k in ("seq", "ts", "run_id", "task_id", "worker", "kind", "data", "prev", "h")},
            "path": merkle_proof([x["h"] for x in evs], idx), "root": a["root"], "anchor": anchor_ref(a)}


def verify_proof(proof: dict, ledger) -> list[str]:
    """Check one step end to end: event content -> leaf hash -> Merkle path -> root -> on-ledger message."""
    e = proof["event"]
    problems = []
    if event_hash(e["prev"], e["ts"], e["run_id"], e["task_id"], e["worker"], e["kind"], e["data"]) != e["h"]:
        problems.append("event content does not match its hash")
    root = root_from_proof(e["h"], proof["path"])
    if root != proof["root"]:
        problems.append("Merkle path does not lead to the claimed root")
    try:
        on = ledger.get(proof["anchor"]["topic_id"], proof["anchor"]["hcs_sequence"])
        msg = json.loads(on["message"])
        if msg.get("root") != root or msg.get("run") != e["run_id"] or not msg["from"] < e["seq"] <= msg["to"]:
            problems.append("on-ledger anchor does not commit to this step")
    except (LedgerError, ValueError, KeyError) as ex:
        problems.append(f"ledger lookup failed: {ex}")
    return problems


def verify_run(store: Store, run_id: str, ledger) -> dict:
    """Full audit: the whole chain, every anchor against the events it covers and against the ledger."""
    evs = store.raw_events(run_id)
    problems = check_chain(evs, GENESIS)
    anchors = store.anchors(run_id)
    prev_to, prev_hcs = 0, None
    for a in anchors:
        if a["from_seq"] != prev_to:
            problems.append(f"anchor {a['anchor_no']}: gap or overlap (from {a['from_seq']}, expected {prev_to})")
        covered = [e for e in evs if a["from_seq"] < e["seq"] <= a["to_seq"]]
        if not covered or merkle_root([e["h"] for e in covered]) != a["root"]:
            problems.append(f"anchor {a['anchor_no']}: events no longer match the anchored root")
        try:
            msg = json.loads(ledger.get(a["topic_id"], a["hcs_seq"])["message"])
            if (msg.get("root"), msg.get("head"), msg.get("run"), msg.get("prev_hcs")) != (a["root"], a["head"], run_id, prev_hcs):
                problems.append(f"anchor {a['anchor_no']}: on-ledger message differs from the local record")
        except (LedgerError, ValueError) as ex:
            problems.append(f"anchor {a['anchor_no']}: ledger lookup failed: {ex}")
        prev_to, prev_hcs = a["to_seq"], a["hcs_seq"]
    tail = [e for e in evs if e["seq"] > prev_to]
    return {"ok": not problems, "events": len(evs), "anchors": len(anchors),
            "anchored_events": len(evs) - len(tail), "unanchored_tail": len(tail),
            "final": json.loads(anchors[-1]["message"]) if anchors and anchors[-1]["kind"] == "final" else None,
            "problems": problems}
