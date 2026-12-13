"""Prove hosted persistence fences concurrent launchers and preserves uncertainty."""

import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/oracle"))
import retry_vercel as hosted


class FakeObjects:
    def __init__(self):
        self.record = {"schema": 1, "ledger": {"status": "waiting", "attempts": 370, "pending": False},
                       "state": {"region": "ap-mumbai-1"}}
        self.version = 1

    def get_object(self, *_args):
        return SimpleNamespace(data=SimpleNamespace(content=json.dumps(self.record).encode()),
                               headers={"etag": str(self.version)})

    def put_object(self, *_args, if_match, **_kwargs):
        if if_match != str(self.version):
            error = RuntimeError("precondition")
            error.status = 412
            raise error
        self.record = json.loads(_args[3])
        self.version += 1
        return SimpleNamespace(headers={"etag": str(self.version)})


class HostedPersistenceTests(unittest.TestCase):
    def test_only_one_concurrent_launcher_can_mark_pending(self):
        objects = FakeObjects()
        first = hosted.ObjectLedger(objects, "namespace", "bucket")
        second = hosted.ObjectLedger(objects, "namespace", "bucket")
        first.load()
        second.load()
        pending = {"status": "launching", "attempts": 371, "pending": True}
        first.commit(pending, first.record["state"])
        with self.assertRaises(hosted.OwnershipChanged):
            second.commit(pending, second.record["state"])
        self.assertTrue(objects.record["ledger"]["pending"])

    def test_failed_durable_save_leaves_local_state_and_counter_unchanged(self):
        runner = object.__new__(hosted.HostedRunner)
        runner.ledger = {"status": "waiting", "attempts": 370, "pending": False}
        runner.state = {}
        runner.store = SimpleNamespace(commit=lambda *_: (_ for _ in ()).throw(OSError("offline")))
        before = copy.deepcopy(runner.ledger)
        with patch.object(hosted.retry, "write_json") as write:
            with self.assertRaises(OSError):
                runner.save(status="launching", pending=True, attempts=371)
            write.assert_not_called()
        self.assertEqual(runner.ledger, before)

    def test_signal_never_clears_uncertain_launch(self):
        runner = object.__new__(hosted.HostedRunner)
        runner.ledger = {"status": "launching", "attempts": 371, "pending": True}
        runner.state = {}
        runner.path = Path("unused")
        records = []
        runner.store = SimpleNamespace(commit=lambda ledger, state: records.append(copy.deepcopy(ledger)))
        with patch.object(hosted.retry, "write_json"):
            runner.save(status="interrupted")
        self.assertTrue(records[0]["pending"])
        self.assertEqual(records[0]["status"], "interrupted")


class AllocationEmailTests(unittest.TestCase):
    def setUp(self):
        events = patch.object(hosted.retry, "event")
        events.start()
        self.addCleanup(events.stop)
        self.runner = SimpleNamespace(ledger={"status": "created", "attempts": 374,
                                              "pending": False, "instance_id": "test-instance"})
        self.records = []

        def save(**changes):
            self.runner.ledger.update(changes)
            self.records.append(copy.deepcopy(self.runner.ledger))

        self.runner.save = save
        self.client = Mock()
        self.client.get_subscription.return_value.data.lifecycle_state = "ACTIVE"
        self.client.publish_message.return_value.data.message_id = "test-message"
        self.environment = patch.dict("os.environ", ORACLE_ALERT_SUBSCRIPTION_ID="test-subscription",
                                      ORACLE_ALERT_TOPIC_ID="test-topic")
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_capacity_rejection_sends_no_email(self):
        self.runner.ledger["status"] = "waiting"
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.client.publish_message.assert_not_called()

    def test_inactive_subscription_never_marks_notification_sent(self):
        self.client.get_subscription.return_value.data.lifecycle_state = "PENDING"
        with self.assertRaises(hosted.retry.CheckFailed):
            hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.client.publish_message.assert_not_called()
        self.assertNotIn("allocation_email", self.runner.ledger)

    def test_alert_is_deduplicated_after_acknowledged_delivery(self):
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.client.publish_message.assert_called_once()
        self.assertEqual(self.runner.ledger["allocation_email"]["status"], "sent")

    def test_email_failure_keeps_allocated_vm_id_and_terminal_state(self):
        self.client.publish_message.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.assertEqual(self.runner.ledger["status"], "created")
        self.assertEqual(self.runner.ledger["instance_id"], "test-instance")
        self.assertFalse(self.runner.ledger["pending"])
        self.assertNotEqual(self.runner.ledger["allocation_email"]["status"], "sent")

    def test_halt_alert_preserves_pending_request_and_repeats_only_for_a_new_failure(self):
        self.runner.ledger.update(status="halted", pending=True, last_error="ReadTimeout", failed_at=100)
        self.runner.ledger.pop("instance_id")
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.client.publish_message.assert_called_once()
        message = self.client.publish_message.call_args.args[1]
        self.assertIn("retries stopped", message.title)
        self.assertIn("not an allocation confirmation", message.body)
        self.assertTrue(self.runner.ledger["pending"])
        self.runner.ledger["failed_at"] = 200
        hosted.send_allocation_email(self.runner, self.client, SimpleNamespace)
        self.assertEqual(self.client.publish_message.call_count, 2)


if __name__ == "__main__":
    unittest.main()
