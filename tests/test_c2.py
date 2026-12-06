"""Test suite for C2-Playroom.

Run from the repo root:
    .venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import json
import tempfile
import unittest

# Make repo root (shared/), server/ and agent/ importable regardless of CWD.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "server"))
sys.path.insert(0, os.path.join(_ROOT, "agent"))

from cryptography.fernet import Fernet

import shared.protocol as protocol

# Give the protocol module a valid throwaway key so tests exercise the
# real crypto path instead of the placeholder-key error.
protocol._cipher = Fernet(Fernet.generate_key())

import base as server                          # noqa: E402
from store import Store, MAX_RESULTS_PER_AGENT # noqa: E402
import beacon as agent                         # noqa: E402


def _enc(obj: dict) -> str:
    """Encrypt a dict the way the agent does."""
    return protocol.encrypt_data(json.dumps(obj))


class ProtocolTests(unittest.TestCase):

    def test_roundtrip(self):
        plaintext = '{"id": "abc", "task": null}'
        token = protocol.encrypt_data(plaintext)
        self.assertEqual(protocol.decrypt_data(token), plaintext)

    def test_placeholder_key_raises_clear_error(self):
        saved = protocol._cipher
        protocol._cipher = None
        try:
            with self.assertRaises(ValueError) as ctx:
                protocol.encrypt_data("x")
            self.assertIn("Fernet.generate_key()", str(ctx.exception))
        finally:
            protocol._cipher = saved

    def test_invalid_token_rejected(self):
        with self.assertRaises(ValueError):
            protocol.decrypt_data("not-a-fernet-token")


class ServerFlowTests(unittest.TestCase):
    """End-to-end: beacon → register → push → deliver → results."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store_path = os.path.join(self._tmp.name, "store.json")
        server.store = Store(self.store_path)
        self.client = server.app.test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def _beacon(self, agent_id="agent-001", meta=None):
        payload = {"id": agent_id}
        if meta is not None:
            payload["meta"] = meta
        resp = self.client.post("/api/status", json={"data": _enc(payload)})
        self.assertEqual(resp.status_code, 200)
        return json.loads(protocol.decrypt_data(resp.get_json()["payload"]))

    def _upload(self, agent_id, output):
        return self.client.post("/api/upload",
                                json={"data": _enc({"id": agent_id,
                                                    "output": output})})

    def test_checkin_registers_session(self):
        self._beacon(meta={"hostname": "victim-pc", "platform": "Linux",
                           "user": "john", "pid": 42})
        listing = self.client.get("/api/sessions").get_json()
        self.assertEqual(listing["count"], 1)
        agent_row = listing["agents"][0]
        self.assertEqual(agent_row["id"], "agent-001")
        self.assertEqual(agent_row["hostname"], "victim-pc")
        self.assertEqual(agent_row["beacons"], 1)

    def test_beacon_count_increments(self):
        self._beacon()
        self._beacon()
        listing = self.client.get("/api/sessions").get_json()
        self.assertEqual(listing["agents"][0]["beacons"], 2)

    def test_push_unknown_agent_rejected(self):
        resp = self.client.post("/api/push",
                                json={"id": "ghost", "command": "whoami"})
        self.assertEqual(resp.status_code, 404)

    def test_push_missing_fields_rejected(self):
        self._beacon()
        self.assertEqual(
            self.client.post("/api/push", json={"command": "id"}).status_code,
            400)
        self.assertEqual(
            self.client.post("/api/push", json={"id": "agent-001"}).status_code,
            400)

    def test_task_delivered_on_next_beacon(self):
        self._beacon()
        resp = self.client.post("/api/push",
                                json={"id": "agent-001", "command": "whoami"})
        self.assertEqual(resp.status_code, 200)

        parsed = self._beacon()
        self.assertEqual(parsed["task"],
                         {"type": "shell", "command": "whoami"})
        # Queue is now empty
        parsed = self._beacon()
        self.assertIsNone(parsed["task"])

    def test_tasks_delivered_fifo(self):
        self._beacon()
        self.client.post("/api/push",
                         json={"id": "agent-001", "command": "first"})
        self.client.post("/api/push",
                         json={"id": "agent-001", "command": "second"})
        self.assertEqual(self._beacon()["task"]["command"], "first")
        self.assertEqual(self._beacon()["task"]["command"], "second")

    def test_results_persisted_and_listed(self):
        self._beacon()
        self._upload("agent-001", "uid=0(root)")

        body = self.client.get("/api/results").get_json()
        self.assertEqual(body["results"]["agent-001"][0]["output"],
                         "uid=0(root)")

        filtered = self.client.get("/api/results?id=agent-001&limit=5").get_json()
        self.assertEqual(list(filtered["results"].keys()), ["agent-001"])

    def test_results_endpoint_errors(self):
        self.assertEqual(
            self.client.get("/api/results?id=ghost").status_code, 404)
        self.assertEqual(
            self.client.get("/api/results?limit=abc").status_code, 400)

    def test_results_capped_per_agent(self):
        self._beacon("agent-flood")
        for i in range(MAX_RESULTS_PER_AGENT + 50):
            self._upload("agent-flood", f"out-{i}")

        # Reload from disk to prove the cap survived persistence
        reloaded = Store(self.store_path)
        reloaded.load()
        history = reloaded.results["agent-flood"]
        self.assertEqual(len(history), MAX_RESULTS_PER_AGENT)
        self.assertEqual(history[-1]["output"],
                         f"out-{MAX_RESULTS_PER_AGENT + 49}")

    def test_state_survives_restart(self):
        self._beacon(meta={"hostname": "victim-pc"})
        self.client.post("/api/push",
                         json={"id": "agent-001", "command": "whoami"})
        self._upload("agent-001", "uid=0(root)")

        # Simulate a restart: fresh store reading the same file
        reloaded = Store(self.store_path)
        reloaded.load()
        self.assertIn("agent-001", reloaded.sessions)
        self.assertEqual(reloaded.task_queue["agent-001"],
                         [{"type": "shell", "command": "whoami"}])
        self.assertEqual(reloaded.results["agent-001"][0]["output"],
                         "uid=0(root)")

    def test_corrupt_store_starts_empty(self):
        with open(self.store_path, "w") as fh:
            fh.write("{corrupt!!")
        fresh = Store(self.store_path)
        fresh.load()  # must not raise
        self.assertEqual(fresh.sessions, {})
        self.assertEqual(fresh.task_queue, {})
        self.assertEqual(fresh.results, {})


class AgentTests(unittest.TestCase):

    def test_beacon_delay_clamped(self):
        for _ in range(200):
            delay = agent._compute_beacon_delay()
            self.assertGreaterEqual(delay, 5)
            self.assertLessEqual(delay, 7200)

    def test_update_sleep_bounds(self):
        agent._update_sleep(10, 20)
        self.assertEqual((agent.SLEEP_MIN, agent.SLEEP_MAX), (10, 20))
        # min must stay below max
        agent._update_sleep(50, 10)
        self.assertLess(agent.SLEEP_MIN, agent.SLEEP_MAX)
        # invalid values fall back to defaults
        agent._update_sleep("nope", None)
        self.assertEqual((agent.SLEEP_MIN, agent.SLEEP_MAX), (30, 120))

    def test_pareto_draw_positive(self):
        for _ in range(50):
            self.assertGreater(agent.pareto_draw(alpha=1.5, scale=100), 0)

    def test_task_handlers_cover_protocol(self):
        self.assertEqual(
            set(agent._TASK_HANDLERS.keys()), {"shell", "download", "sleep"})

    def test_agent_meta_fields(self):
        meta = agent._agent_meta()
        for field in ("hostname", "platform", "user", "pid"):
            self.assertIn(field, meta)

    def test_sleep_task_updates_window(self):
        agent._update_sleep()  # reset to defaults
        agent._dispatch_task({"type": "sleep", "min": 5, "max": 15})
        self.assertEqual((agent.SLEEP_MIN, agent.SLEEP_MAX), (5, 15))
        agent._update_sleep()  # restore for other tests


if __name__ == "__main__":
    unittest.main()
