#!/usr/bin/env python3
"""Operational bridge: DraftsVault output -> LearningVault integration-queue.

Scans /storage/emulated/0/DraftsVault/Output for new markdown files,
converts them to session payloads matching the LearningVault integration contract,
and writes them into EVIDENCE/integration-queue as JSON files.

Idempotent: maintains a state file to avoid re-importing the same outputs.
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

OUTPUT_DIR = "/storage/emulated/0/DraftsVault/Output"
STATE_FILE = "/storage/emulated/0/MasterVault/LearningVault/EVIDENCE/.draftsvault-capture-state.json"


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


def _parse_output_md(path: str) -> dict[str, Any] | None:
    text = Path(path).read_text(encoding="utf-8")
    lines = text.splitlines()

    # Extract front matter-ish metadata
    task_description = ""
    timestamp = datetime.now(timezone.utc).isoformat()
    skill = ""
    mode = ""
    for line in lines:
        if line.startswith("task:"):
            task_description = line.split(":", 1)[1].strip()
        elif line.startswith("processed:"):
            raw = line.split(":", 1)[1].strip()
            try:
                # naive parse: "2026-07-01 12:35 IST"
                dt = datetime.strptime(raw, "%Y-%m-%d %H:%M %Z").replace(tzinfo=timezone.utc)
                timestamp = dt.isoformat()
            except ValueError:
                pass
        elif line.startswith("skill:"):
            skill = line.split(":", 1)[1].strip()
        elif line.startswith("mode:"):
            # Handled in parse, but not used directly
            pass

    if not task_description:
        task_description = Path(path).stem

    # Extract code blocks (drafts)
    drafts: list[str] = []
    in_block = False
    buf: list[str] = []
    fence = ""
    for line in lines:
        if line.startswith("```"):
            if not in_block:
                fence = line.strip()
                in_block = True
                buf = []
            else:
                drafts.append("\n".join(buf).strip())
                in_block = False
        elif in_block:
            buf.append(line)

    if not drafts:
        return None

    content_type = "standalone_tweet"
    low = task_description.lower()
    if "reply" in low:
        content_type = "reply"
    elif "thread" in low:
        content_type = "thread"
    elif "campaign" in low:
        content_type = "campaign_draft"
    elif "blog" in low or "article" in low:
        content_type = "blog_post"
    elif "gm" in low or "good morning" in low or "morning" in low:
        content_type = "standalone_tweet"

    return {
        "session_source": "draftsvault",
        "content_type": content_type,
        "task_description": task_description,
        "drafts": drafts,
        "draft_count": len(drafts),
        "timestamp": timestamp,
        "metadata": {
            "source_system": "draftsvault",
            "source_path": path,
            "file_hash": _sha256_file(path),
            "skill": skill,
            "adapter_version": "1.0",
            "import_timestamp": datetime.now(timezone.utc).isoformat(),
        },
    }


def main() -> int:
    if not os.path.isdir(OUTPUT_DIR):
        print(f"Output dir missing: {OUTPUT_DIR}")
        return 0

    state = _state_load()
    processed = state.setdefault("processed", {})

    queue_dir = os.path.join(LEARNINGVAULT_PATH, "EVIDENCE", "integration-queue")
    os.makedirs(queue_dir, exist_ok=True)

    imported = 0
    skipped = 0
    failed = 0

    for filename in sorted(os.listdir(OUTPUT_DIR)):
        if not filename.endswith(".md"):
            continue
        src_path = os.path.join(OUTPUT_DIR, filename)
        file_hash = _sha256_file(src_path)
        if processed.get(filename) == file_hash:
            skipped += 1
            continue

        payload = _parse_output_md(src_path)
        if payload is None:
            skipped += 1
            processed[filename] = file_hash
            continue

        # Deterministic queue filename: timestamp + hash + index
        ts = int(datetime.now(timezone.utc).timestamp() * 1000)
        idx = len([f for f in os.listdir(queue_dir) if f.endswith(".json")])
        queue_name = f"{ts:013d}-{hashlib.sha256(filename.encode()).hexdigest()[:8]}-{idx:04d}.json"
        queue_path = os.path.join(queue_dir, queue_name)

        try:
            tmp = queue_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.write("\n")
            os.replace(tmp, queue_path)
            processed[filename] = file_hash
            imported += 1
        except OSError:
            failed += 1

    _state_save(state)

    metrics = {"imported": imported, "skipped": skipped, "failed": failed, "run_at": datetime.now(timezone.utc).isoformat()}
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
