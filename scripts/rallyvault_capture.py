#!/usr/bin/env python3
"""Operational bridge: RallyVault -> LearningVault integration-queue.

Scans configured RallyVault directories for new/modified markdown files,
converts them to session payloads matching the LearningVault integration contract,
and writes them into EVIDENCE/integration-queue as JSON files.

Idempotent: maintains a state file to avoid re-importing the same files.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEARNINGVAULT_PATH = "/storage/emulated/0/MasterVault/LearningVault"
if LEARNINGVAULT_PATH not in sys.path:
    sys.path.insert(0, LEARNINGVAULT_PATH)

RALLY_VAULTS = [
    {
        "name": "RallyVault Active",
        "path": "/storage/emulated/0/RallyVault/Rally Onchain",
        "content_type": "campaign_draft",
    },
    {
        "name": "RallyVault LFO Drop",
        "path": "/storage/emulated/0/RallyVault/LearningFromOthers",
        "content_type": "blog_post",
    },
    {
        "name": "RallyVault Comments",
        "path": "/storage/emulated/0/RallyVault/CommentsCheck",
        "content_type": "reply",
    },
    {
        "name": "RallyVault Submissions",
        "path": "/storage/emulated/0/RallyVault/my submission & results",
        "content_type": "standalone_tweet",
    },
]

STATE_FILE = "/storage/emulated/0/MasterVault/LearningVault/EVIDENCE/.rallyvault-capture-state.json"


def _state_load() -> dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {"processed": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {"processed": {}}


def _state_save(state: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_FILE)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_drafts(text: str) -> list[str]:
    """Extract code blocks as drafts, or fall back to whole text."""
    lines = text.splitlines()
    drafts: list[str] = []
    in_block = False
    buf: list[str] = []
    for line in lines:
        if line.startswith("```"):
            if not in_block:
                in_block = True
                buf = []
            else:
                draft = "\n".join(buf).strip()
                if draft:
                    drafts.append(draft)
                in_block = False
        elif in_block:
            buf.append(line)
    if not drafts:
        whole = text.strip()
        if whole:
            drafts.append(whole)
    return drafts


def _parse_md(path: str, vault_name: str) -> dict[str, Any] | None:
    text = Path(path).read_text(encoding="utf-8")
    stem = Path(path).stem

    vault_cfg = next((v for v in RALLY_VAULTS if v["name"] == vault_name), None)
    content_type = vault_cfg["content_type"] if vault_cfg else "other"

    # Extract campaign-ish metadata from markdown
    campaign_id = ""
    task_description = stem
    for line in text.splitlines()[:20]:
        low = line.lower()
        if low.startswith("campaign:") or low.startswith("**campaign"):
            campaign_id = line.split(":", 1)[1].strip() if ":" in line else line.strip()
            campaign_id = campaign_id.strip("*_ ")
            break
        if "campaign" in low and ":" in line:
            campaign_id = line.split(":", 1)[1].strip()
            campaign_id = campaign_id.strip("*_ ")
            break

    if not campaign_id:
        task_description = f"{vault_name}: {stem}"
    else:
        task_description = f"{vault_name} | {campaign_id}: {stem}"

    mode = ""
    if "LFO" in vault_name:
        mode = "lfo-drop"
    elif "Comments" in vault_name:
        mode = "comments"
    elif "Submissions" in vault_name:
        mode = "submissions"
    else:
        mode = "active"

    drafts = _extract_drafts(text)
    if not drafts:
        return None

    # file mtime as timestamp if present
    timestamp = datetime.now(timezone.utc).isoformat()
    try:
        mtime = os.path.getmtime(path)
        timestamp = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
    except OSError:
        pass

    return {
        "session_source": "rallyvault",
        "content_type": content_type,
        "task_description": task_description,
        "drafts": drafts,
        "draft_count": len(drafts),
        "timestamp": timestamp,
        "mode": mode,
        "campaign_id": campaign_id or None,
        "platform": "x",
        "metadata": {
            "source_system": "rallyvault",
            "source_path": path,
            "vault_name": vault_name,
            "file_hash": _sha256_file(path),
            "campaign_id": campaign_id or None,
            "adapter_version": "1.0",
            "import_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    }


def main() -> int:
    queue_dir = os.path.join(LEARNINGVAULT_PATH, "EVIDENCE", "integration-queue")
    os.makedirs(queue_dir, exist_ok=True)

    state = _state_load()
    processed = state.setdefault("processed", {})

    imported = 0
    skipped = 0
    failed = 0

    for vault in RALLY_VAULTS:
        vault_path = vault["path"]
        if not os.path.isdir(vault_path):
            continue

        for root, _, files in os.walk(vault_path):
            # Skip .obsidian, .trash, archive style dirs that contain old data
            if any(part.startswith(".") for part in Path(root).parts if part not in (".obsidian",)):
                pass
            if ".obsidian" in root or ".trash" in root:
                continue

            for filename in files:
                if not filename.endswith(".md"):
                    continue
                rel = os.path.relpath(os.path.join(root, filename), vault_path)
                src_path = os.path.join(vault_path, rel)
                file_hash = _sha256_file(src_path)
                state_key = f"{vault['name']}:{rel}"
                if processed.get(state_key) == file_hash:
                    skipped += 1
                    continue

                payload = _parse_md(src_path, vault["name"])
                if payload is None:
                    skipped += 1
                    processed[state_key] = file_hash
                    continue

                ts = int(datetime.now(timezone.utc).timestamp() * 1000)
                idx = len([f for f in os.listdir(queue_dir) if f.endswith(".json")])
                queue_name = f"{ts:013d}-{hashlib.sha256(state_key.encode()).hexdigest()[:8]}-{idx:04d}.json"
                queue_path = os.path.join(queue_dir, queue_name)

                try:
                    tmp = queue_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2)
                        f.write("\n")
                    os.replace(tmp, queue_path)
                    processed[state_key] = file_hash
                    imported += 1
                except OSError:
                    failed += 1

    _state_save(state)

    metrics = {"imported": imported, "skipped": skipped, "failed": failed, "run_at": datetime.now(timezone.utc).isoformat()}
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
