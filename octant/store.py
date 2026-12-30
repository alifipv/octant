"""Durable, append-only-ish storage for the paper desk.

``state.json`` is the resumable checkpoint. ``ledger.jsonl`` is the audit log:
one JSON object per line, appended in chronological order and never rewritten
during a session. Resets move both files into ``data/archive``.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Iterable


class StateStore:
    def __init__(self, data_dir: str | os.PathLike[str]):
        self.data_dir = Path(data_dir)
        self.archive_dir = self.data_dir / "archive"
        self.state_path = self.data_dir / "state.json"
        self.ledger_path = self.data_dir / "ledger.jsonl"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    # ---- checkpoint -----------------------------------------------------
    def load_state(self) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return None
        try:
            with self.state_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save_state(self, state: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self.state_path.with_suffix(".json.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self.state_path)

    # ---- audit ledger ---------------------------------------------------
    def append_events(self, events: Iterable[dict[str, Any]]) -> None:
        events = list(events)
        if not events:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()

    def read_ledger(self, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        events: list[dict[str, Any]] = []
        try:
            with self.ledger_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except OSError:
            return []
        if limit is not None and limit >= 0:
            return events[-limit:] if limit else []
        return events

    def ledger_size(self) -> int:
        try:
            return self.ledger_path.stat().st_size
        except OSError:
            return 0

    def tag_ledger_session(self, session_id: str, session_index: int) -> int:
        """Attach session tags to legacy ledger lines written before sessions existed.

        One-time migration: rewrites the ledger atomically only when at least one
        line lacks ``session_id``. Returns the number of tagged lines.
        """
        if not self.ledger_path.exists():
            return 0
        lines_out: list[str] = []
        changed = 0
        try:
            with self.ledger_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event = json.loads(stripped)
                    except ValueError:
                        lines_out.append(line if line.endswith("\n") else line + "\n")
                        continue
                    if isinstance(event, dict) and not event.get("session_id"):
                        tagged = {"session_id": session_id, "session_index": int(session_index)}
                        tagged.update(event)
                        event = tagged
                        changed += 1
                    lines_out.append(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            return 0
        if not changed:
            return 0
        temp_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".tmp")
        try:
            with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.writelines(lines_out)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.ledger_path)
        except OSError:
            try:
                temp_path.unlink()
            except OSError:
                pass
            return 0
        return changed

    # ---- reset ----------------------------------------------------------
    def archive_active(self) -> list[str]:
        """Move the active checkpoint and ledger aside. Returns archive paths."""
        archived: list[str] = []
        files = [self.state_path, self.ledger_path]
        if not any(path.exists() for path in files):
            return archived
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        for source in files:
            if not source.exists():
                continue
            target = self.archive_dir / f"{source.stem}-{stamp}{source.suffix}"
            counter = 2
            while target.exists():
                target = self.archive_dir / f"{source.stem}-{stamp}-{counter}{source.suffix}"
                counter += 1
            try:
                shutil.move(str(source), str(target))
                archived.append(str(target))
            except OSError:
                continue
        return archived
