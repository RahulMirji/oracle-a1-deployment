"""Exercise single-attempt scheduling, terminal email retries, and workflow shutdown."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/oracle"))
import retry_github as github


class GithubRetryTests(unittest.TestCase):
    def setUp(self):
        self.runner = Mock()
        self.runner.ledger = {"status": "waiting", "attempts": 1239, "pending": False}
        self.runner.run.return_value = 0
        for target in ("event",):
            p = patch.object(github.retry, target)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(github.hosted, "check_allocation_email")
        self.check = p.start()
        self.addCleanup(p.stop)

    def test_one_scheduled_attempt_never_starts_a_sleeping_loop(self):
        self.assertEqual(github.attempt(self.runner, 0, "run"), 0)
        self.runner.run.assert_called_once_with(once=True)

    def test_check_never_launches_or_changes_terminal_state(self):
        self.assertEqual(github.attempt(self.runner, 0, "check"), 0)
        self.runner.run.assert_called_once_with(check=True)

    def test_allocated_or_halted_ledger_never_calls_launcher(self):
        for status in ("created", "halted", "expired"):
            with self.subTest(status=status):
                self.runner.ledger["status"] = status
                github.attempt(self.runner, 0, "run")
                self.runner.run.assert_not_called()

    def test_recent_pending_owner_is_not_modified(self):
        self.runner.ledger.update(status="launching", pending=True)
        with patch.object(github.time, "time", return_value=1000):
            self.assertEqual(github.attempt(self.runner, 900, "run"), 0)
        self.runner.run.assert_not_called()
        self.runner.save.assert_not_called()

    def test_old_uncertain_launch_requires_inspection(self):
        self.runner.ledger.update(status="launching", pending=True)
        self.runner.run.return_value = 2
        with self.assertRaisesRegex(github.retry.CheckFailed, "unresolved launch"):
            github.attempt(self.runner, 0, "run")

    def test_capacity_rejection_does_not_email_or_disable_schedule(self):
        with patch.object(github.hosted, "notify_allocation") as notify, \
                patch.object(github, "disable_workflow") as disable:
            github.finish(self.runner)
        notify.assert_not_called()
        disable.assert_not_called()

    def test_email_failure_keeps_schedule_but_terminal_state_prevents_launch(self):
        self.runner.ledger.update(status="created", instance_id="test-instance")
        with patch.object(github.hosted, "notify_allocation"), \
                patch.object(github, "disable_workflow") as disable:
            with self.assertRaisesRegex(github.retry.CheckFailed, "next schedule"):
                github.finish(self.runner)
            github.attempt(self.runner, 0, "run")
        disable.assert_not_called()
        self.runner.run.assert_not_called()
        self.assertEqual(self.runner.ledger["instance_id"], "test-instance")

    def test_confirmed_allocation_email_disables_workflow(self):
        self.runner.ledger.update(status="created", allocation_email={"status": "sent"})
        with patch.object(github.hosted, "notify_allocation") as notify, \
                patch.object(github, "disable_workflow") as disable:
            github.finish(self.runner)
        notify.assert_called_once_with(self.runner)
        disable.assert_called_once_with()

    def test_historical_failure_email_cannot_disable_a_new_unnotified_halt(self):
        self.runner.ledger.update(status="halted", failed_at=42,
                                  failure_email={"status": "sent", "event_key": "halted:1:623"})
        with patch.object(github.hosted, "notify_allocation"), \
                patch.object(github, "disable_workflow") as disable:
            with self.assertRaises(github.retry.CheckFailed):
                github.finish(self.runner)
        disable.assert_not_called()

    def test_confirmed_current_failure_email_disables_workflow(self):
        self.runner.ledger.update(status="halted", failed_at=42,
                                  failure_email={"status": "sent", "event_key": "halted:42:1239"})
        with patch.object(github.hosted, "notify_allocation"), \
                patch.object(github, "disable_workflow") as disable:
            github.finish(self.runner)
        disable.assert_called_once_with()

    def test_stop_api_uses_job_token_and_requires_confirmation(self):
        response = Mock()
        response.__enter__ = Mock(return_value=SimpleNamespace(status=204))
        response.__exit__ = Mock(return_value=False)
        with patch.dict("os.environ", GITHUB_REPOSITORY="test-owner/test-repo", GITHUB_TOKEN="job-test-token"), \
                patch.object(github, "urlopen", return_value=response) as request:
            github.disable_workflow()
        call = request.call_args.args[0]
        self.assertEqual(call.method, "PUT")
        self.assertTrue(call.full_url.endswith("/actions/workflows/oracle-retry.yml/disable"))
        self.assertEqual(call.headers["Authorization"], "Bearer job-test-token")

    def test_public_logs_omit_cloud_identifier_and_admin_address(self):
        with patch.object(github, "_event") as event:
            github.public_event("checked", ssh_cidr="test-admin-address", instance_id="test-instance", attempts=1239)
        event.assert_called_once_with("checked", attempts=1239)


if __name__ == "__main__":
    unittest.main()
