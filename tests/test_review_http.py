"""Review ticket actions are reachable through the generic HTTP action route."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.http_api import ApiServer


class ReviewHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.app = Application(Path(directory.name) / "review-api.sqlite3",
                              configure, ACTIONS, REPLAY_ACTIONS)
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def post(self, action, body):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", f"/v1/actions/{action}", json.dumps(body).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_ledger_and_batch_flow_over_http(self):
        for shift in (1, 2):
            status, payload = self.post("record-patrol-sheet", {
                "sheet_id": f"http-{shift}", "tank": "T-http", "shift_no": shift,
                "observed": 10, "recorded_at": 1000 + shift})
            self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["open_case_no"], "RC-0001")
        status, payload = self.post("find-handover-case",
                                    {"tank": "T-http", "shift_no": 2})
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["review_case_no"], "RC-0001")

        roster = [{
            "person": "solo", "can_tanks": ["T-http"], "available_slots": ["am"],
            "ticket_preferences": ["flex"],
        }]
        status, payload = self.post("open-review-batch", {
            "created_at": 2000, "cases": [{"case_no": "RC-0001"}],
            "slots": [{"slot": "am", "capacity": 1}], "roster": roster})
        self.assertEqual(status, 200)
        ticket = payload["result"]["tickets"][0]
        status, payload = self.post("redeem-review-ticket",
                                    {"ticket_no": ticket["ticket_no"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["assigned_case"], "RC-0001")
        self.assertEqual(payload["result"]["assigned_slot"], "am")

    def test_business_validation_returns_422_envelope(self):
        status, payload = self.post("record-patrol-sheet", {
            "sheet_id": "bad", "tank": "T-x", "shift_no": 1,
            "observed": -3, "recorded_at": 1})
        self.assertEqual(status, 422)
        self.assertIn("code", payload["error"])


if __name__ == "__main__":
    unittest.main()
