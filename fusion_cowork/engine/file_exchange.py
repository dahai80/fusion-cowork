"""issue #714: file-first cross-engine collaboration protocol (Tier 1).

Structured markdown messages with metadata front-matter in a conventionally
placed exchange directory — one file per message, append-only naming. Any
agent that can read/write the directory can participate with no shared
runtime, memory, or conversation server: the shared file tree IS the
coordination medium (tap, arXiv 2606.14445 — Tier 1 file inspection path).

Message file contract (see docs/file-exchange-protocol.md):

    ---
    message_id: msg_<hex12>
    sender: <engine-or-agent-id>
    kind: task | reply | note
    ts: 1733462400.0
    in_reply_to: <message_id>   (optional, replies only)
    run_id: <execution_id>      (optional)
    ---
    free-form markdown body

Correctness never depends on Tier 2 (real-time notification): Tier 1
polling alone completes a full exchange.
"""

import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_component(value: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(value or "x").strip()).strip("-")
    return cleaned[:40] or "x"


def parse_message(path: Path) -> Optional[Dict[str, Any]]:
    # Parse one message file: front-matter metadata dict + "body" key. Malformed
    # files return None (skipped by list_messages, never crash the mailbox).
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("file_exchange: read failed %s: %s", path.name, e)
        return None
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return None
    meta: Dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if key in ("ts",):
            try:
                val = float(val)  # type: ignore[assignment]
            except ValueError:
                pass
        meta[key] = val
    if "message_id" not in meta or "sender" not in meta or "kind" not in meta:
        return None
    meta["body"] = m.group(2)
    meta["path"] = str(path)
    return meta


class FileExchangeMailbox:
    """Append-only message directory shared between heterogeneous agents."""

    def __init__(self, root: Any):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def post(self, sender: str, kind: str, body: str, in_reply_to: str = "", run_id: str = "") -> Dict[str, Any]:
        # Write one message file with append-only naming
        # {seq:06d}_{sender}_{kind}_{msgid}.md — seq keeps list order stable across
        # filesystems that don't sort by mtime precisely.
        seq = len(self.list_messages_raw()) + 1
        msg_id = f"msg_{uuid.uuid4().hex[:12]}"
        ts = time.time()
        lines = [
            "---",
            f"message_id: {msg_id}",
            f"sender: {_safe_component(sender)}",
            f"kind: {_safe_component(kind)}",
            f"ts: {ts}",
        ]
        if in_reply_to:
            lines.append(f"in_reply_to: {_safe_component(in_reply_to)}")
        if run_id:
            lines.append(f"run_id: {_safe_component(run_id)}")
        lines.append("---")
        fname = f"{seq:06d}_{_safe_component(sender)}_{_safe_component(kind)}_{msg_id}.md"
        path = self.root / fname
        tmp = self.root / f".tmp_{fname}"
        tmp.write_text("\n".join(lines) + "\n" + body.strip() + "\n", encoding="utf-8")
        os.replace(tmp, path)
        logger.info("file_exchange: posted %s kind=%s sender=%s", msg_id, kind, sender)
        return {"message_id": msg_id, "path": str(path), "ts": ts}

    def list_messages_raw(self) -> List[Path]:
        # All message files in name order (append-only seq prefix = stable order)
        try:
            return sorted(p for p in self.root.glob("*.md") if not p.name.startswith("."))
        except OSError:
            return []

    def list_messages(self, kind: str = "", in_reply_to: str = "", sender: str = "") -> List[Dict[str, Any]]:
        out = []
        for p in self.list_messages_raw():
            msg = parse_message(p)
            if msg is None:
                continue
            if kind and msg.get("kind") != kind:
                continue
            if in_reply_to and msg.get("in_reply_to") != in_reply_to:
                continue
            if sender and msg.get("sender") != sender:
                continue
            out.append(msg)
        return out

    def read(self, message_id: str) -> Optional[Dict[str, Any]]:
        for msg in self.list_messages():
            if msg.get("message_id") == message_id:
                return msg
        return None
