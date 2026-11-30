"""Offline tests for the publisher state machine (no network, no git, no Instagram)."""
import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import publisher.main as pm

TZ = pm.TZ
ENV = {"IG_USER_ID": "17841400000000000", "IG_USERNAME": "nocontextbureau", "GITHUB_REPOSITORY": "owner/repo"}


def item(i, status="approved"):
    return {"id": f"NCB-{i:03d}", "status": status, "approved_at": "2026-11-30T10:00:00+03:00" if status == "approved" else None,
            "caption": f"caption {i}"}


class FakeAPI:
    def __init__(self, statuses=None, user_id=ENV["IG_USER_ID"], username="nocontextbureau"):
        self.calls = []
        self.statuses = statuses or {}
        self.user_id, self.username = user_id, username
        self.n = 0

    def __call__(self, path, data=None, method=None):
        self.calls.append(path)
        if path.startswith("me?"):
            return {"user_id": self.user_id, "username": self.username, "account_type": "CREATOR"}
        if path.endswith("/media"):
            self.n += 1
            return {"id": f"c{self.n}"}
        if path.endswith("/media_publish"):
            return {"id": "m-" + data["creation_id"]}
        cid = path.split("?")[0]
        q = self.statuses.get(cid, ["FINISHED"])
        return {"status_code": q.pop(0) if len(q) > 1 else q[0]}

    def published(self):
        return [c for c in self.calls if c.endswith("/media_publish")]


def fake_git(*args):
    return "deadbeef" if args[0] == "rev-parse" else ""


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(pm, "STATE", root / "state" / "state.json"),
            mock.patch.object(pm, "MEDIA", root / "media"),
            mock.patch.object(pm, "render_reel", lambda it, out: {"video": out / "reel.mp4", "cover": out / "cover.jpg", "duration": 7.0, "size": 1}),
        ]
        for p in self.patches:
            p.start()
        self.now = lambda: datetime(2026, 11, 30, 19, 7, tzinfo=TZ)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_publish(self, queue, state, api):
        return pm.publish(api, fake_git, queue, state, ENV, now_fn=self.now, sleep=lambda s: None)

    def test_only_approved_items_are_published(self):
        queue = {"items": [item(5, "pending_review"), item(6)]}
        state = {"entries": {}}
        api = FakeAPI()
        self.run_publish(queue, state, api)
        self.assertNotIn("NCB-005", state["entries"])
        self.assertEqual(state["entries"]["NCB-006"]["status"], "done")
        self.assertEqual(state["entries"]["NCB-006"]["media_id"], "m-c1")
        self.assertIn("raw.githubusercontent.com/owner/repo/deadbeef/media/NCB-006/reel.mp4", state["entries"]["NCB-006"]["video_url"])

    def test_item_without_approved_at_is_not_published(self):
        it = item(6)
        it["approved_at"] = None
        self.assertIsNone(pm.next_approved({"items": [it]}, {"entries": {}}))

    def test_one_publication_per_day(self):
        queue = {"items": [item(6), item(7)]}
        state = {"entries": {}}
        api = FakeAPI()
        self.run_publish(queue, state, api)
        msg = self.run_publish(queue, state, api)
        self.assertIn("already published today", msg)
        self.assertEqual(len(api.published()), 1)
        self.assertNotIn("NCB-007", state["entries"])

    def test_wrong_account_stops_before_any_write(self):
        api = FakeAPI(username="someoneelse")
        with self.assertRaises(pm.StopForReview):
            self.run_publish({"items": [item(6)]}, {"entries": {}}, api)
        self.assertEqual(api.calls, ["me?fields=user_id,username,account_type"])

    def test_resume_processing_container(self):
        state = {"entries": {"NCB-006": {"status": "container", "container": "c9", "ig_user_id": ENV["IG_USER_ID"],
                                          "video_url": "v", "cover_url": "c", "caption": "x"}}}
        api = FakeAPI({"c9": ["IN_PROGRESS", "FINISHED"]})
        self.run_publish({"items": [item(6)]}, state, api)
        self.assertEqual(state["entries"]["NCB-006"]["status"], "done")
        self.assertEqual(api.published(), [f"{ENV['IG_USER_ID']}/media_publish"])

    def test_uncertain_publish_is_never_retried_blindly(self):
        state = {"entries": {"NCB-006": {"status": "publishing", "container": "c9", "ig_user_id": ENV["IG_USER_ID"]}}}
        api = FakeAPI({"c9": ["FINISHED"]})
        with self.assertRaises(pm.StopForReview):
            self.run_publish({"items": [item(6)]}, state, api)
        self.assertEqual(api.published(), [])

    def test_uncertain_publish_confirmed_when_container_published(self):
        state = {"entries": {"NCB-006": {"status": "publishing", "container": "c9", "ig_user_id": ENV["IG_USER_ID"]}}}
        api = FakeAPI({"c9": ["PUBLISHED"]})
        self.run_publish({"items": [item(6)]}, state, api)
        self.assertEqual(state["entries"]["NCB-006"]["status"], "done")
        self.assertEqual(api.published(), [])

    def test_failed_container_recreated_once_then_stops(self):
        queue = {"items": [item(6)]}
        state = {"entries": {}}
        api = FakeAPI({"c1": ["ERROR"], "c2": ["ERROR"]})
        with self.assertRaises(RuntimeError):
            self.run_publish(queue, state, api)
        self.assertEqual(state["entries"]["NCB-006"]["status"], "failed")
        with self.assertRaises(RuntimeError):
            self.run_publish(queue, state, api)  # recreated once (c2), fails again
        self.assertEqual(state["entries"]["NCB-006"]["retries"], 1)
        with self.assertRaises(pm.StopForReview):
            self.run_publish(queue, state, api)
        self.assertEqual(api.published(), [])

    def test_interrupted_creation_is_retried(self):
        state = {"entries": {"NCB-006": {"status": "creating", "ig_user_id": ENV["IG_USER_ID"], "video_url": "v", "cover_url": "c", "caption": "x"}}}
        api = FakeAPI()
        self.run_publish({"items": [item(6)]}, state, api)
        self.assertEqual(state["entries"]["NCB-006"]["status"], "done")

    def test_empty_queue(self):
        self.assertIn("no approved items", self.run_publish({"items": [item(5, "pending_review")]}, {"entries": {}}, FakeAPI()))


class QueueFileTests(unittest.TestCase):
    def test_queue_items_render_cleanly(self):
        from render.reel import validate

        queue = json.loads((pm.ROOT / "queue" / "queue.json").read_text(encoding="utf-8"))
        ids = [i["id"] for i in queue["items"]]
        self.assertEqual(len(ids), len(set(ids)), "duplicate ids in queue")
        for it in queue["items"]:
            validate(copy.deepcopy(it))
            self.assertIn(it["status"], ("pending_review", "approved", "rejected"))
            if it["status"] == "approved":
                self.assertTrue(it["approved_at"])


if __name__ == "__main__":
    unittest.main()
