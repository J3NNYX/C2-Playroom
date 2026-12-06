"""JSON-file-backed persistence for sessions, tasks and results."""

import json
import logging
import os
import tempfile
from datetime import datetime
from typing import Optional

log = logging.getLogger("store")

# Default location: <repo>/data/store.json — override with C2_STORE_PATH.
_DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "store.json",
)

# Cap on stored results per agent, so the JSON file can't grow unbounded.
MAX_RESULTS_PER_AGENT = 200


class Store:
    """Holds the session registry, task queues and result history.

    sessions[agent_id]   -> session dict (first_seen, last_seen, beacons, meta)
    task_queue[agent_id] -> list of pending task dicts
    results[agent_id]    -> list of {"ts": ..., "output": ...} dicts,
                            oldest first, capped at MAX_RESULTS_PER_AGENT

    State is kept in memory and flushed to a JSON file on every change
    (atomic write: temp file + os.replace, so a crash mid-write can't
    corrupt the store).
    """

    def __init__(self, path: Optional[str] = None):
        self.path = path or os.environ.get("C2_STORE_PATH") or _DEFAULT_PATH
        self.sessions   = {}
        self.task_queue = {}
        self.results    = {}

    def load(self) -> None:
        """Load persisted state from disk. Starts empty if none exists."""
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.sessions   = data.get("sessions", {})
            self.task_queue = data.get("task_queue", {})
            self.results    = data.get("results", {})
            log.info("Loaded store: %d session(s), %d queued task(s), "
                     "%d result(s)",
                     len(self.sessions),
                     sum(len(q) for q in self.task_queue.values()),
                     sum(len(r) for r in self.results.values()))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Could not load store at %s: %s — starting empty",
                        self.path, exc)
            self.sessions   = {}
            self.task_queue = {}
            self.results    = {}

    def record_result(self, agent_id: str, output: str) -> None:
        """Append an execution result for an agent, trimming the oldest."""
        entry = {
            "ts":     datetime.now().isoformat(timespec="seconds"),
            "output": output,
        }
        history = self.results.setdefault(agent_id, [])
        history.append(entry)
        if len(history) > MAX_RESULTS_PER_AGENT:
            del history[:len(history) - MAX_RESULTS_PER_AGENT]

    def save(self) -> None:
        """Atomically flush sessions, task queues and results to disk."""
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)

        data = {
            "sessions":   self.sessions,
            "task_queue": self.task_queue,
            "results":    self.results,
        }
        fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp_path, self.path)
        except OSError:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
