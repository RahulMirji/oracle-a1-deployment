"""Exercise portable retries without contacting Oracle or Telegram."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch


SCRIPT = Path(__file__).parents[1] / "scripts/oracle/retry_capacity.py"
spec = importlib.util.spec_from_file_location("oracle_capacity_retry", SCRIPT)
retry = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
    spec.loader.exec_module(retry)
SEND_NOTIFICATION = retry.notify


def error(code="InternalError", status=500, message="Out of host capacity."):
    return RuntimeError("ServiceError:\n" + json.dumps({"code": code, "status": status, "message": message}))


class CapacityRetryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = {"region": "ap-mumbai-1", "compartment_id": "production-test",
                      "vcn_id": "vcn-test", "subnet_id": "subnet-test", "nsg_id": "nsg-test",
                      "ssh_cidr": "8.8.8.8/32", "stage": "vm-capacity-blocked"}
        (self.root / "state.json").write_text(json.dumps(self.state))
        (self.root / "ssh_ed25519.pub").write_text("ssh-ed25519 TEST-ONLY-PUBLIC-KEY")
        (self.root / ".oci").mkdir()
        (self.root / ".oci/config").write_text("[DEFAULT]\ntenancy=tenancy-test\nregion=ap-mumbai-1\n")
        self.clock = 10000.0
        self.volume_size = 0
        self.used = 0
        self.instances = []
        self.calls = []
        self.launch_results = []
        self.start_patch(patch.object(Path, "home", return_value=self.root))
        self.start_patch(patch.object(retry, "STOP", False))
        self.start_patch(patch.object(retry.time, "time", side_effect=lambda: self.clock))
        self.sleep = self.start_patch(patch.object(retry.time, "sleep", side_effect=self.advance))
        self.events = self.start_patch(patch.object(retry, "event"))
        self.alerts = self.start_patch(patch.object(retry, "notify"))
        self.start_patch(patch.object(retry.provision, "oci", side_effect=self.cloud))

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def advance(self, seconds):
        self.clock += seconds

    def instance(self):
        return {"id": "instance-test", "display-name": retry.NAME, "lifecycle-state": "PROVISIONING",
                "shape": retry.SHAPE, "shape-config": {"ocpus": 2, "memory-in-gbs": 12},
                "freeform-tags": retry.provision.TAGS,
                "metadata": {"ssh_authorized_keys": "ssh-ed25519 TEST-ONLY-PUBLIC-KEY"}}

    def cloud(self, *args):
        self.calls.append(args)
        command = args[:3]
        if command == ("compute", "instance", "list"):
            return self.instances
        if command == ("iam", "region-subscription", "list"):
            return [{"region-name": "ap-mumbai-1", "is-home-region": True}]
        if command == ("iam", "availability-domain", "list"):
            return [{"name": "Mumbai-AD-1"}]
        if command == ("limits", "resource-availability", "get"):
            return {"used": self.used, "available": 12}
        if command == ("iam", "compartment", "list"):
            return [{"id": "production-test", "lifecycle-state": "ACTIVE"}]
        if args[:2] == ("bv", "boot-volume"):
            return [{"size-in-gbs": self.volume_size, "lifecycle-state": "AVAILABLE"}] if "tenancy-test" in args else []
        if args[:2] == ("bv", "volume"):
            return []
        if command in {("network", "subnet", "get"), ("network", "nsg", "get")}:
            return {"compartment-id": "production-test", "vcn-id": "vcn-test",
                    "freeform-tags": retry.provision.TAGS, "security-list-ids": ["security-test"]}
        if command == ("network", "nsg", "rules"):
            return [{"direction": "INGRESS", "protocol": "6", "source": source, "source-type": "CIDR_BLOCK",
                     "tcp-options": {"destination-port-range": {"min": port, "max": port}}}
                    for port, source in [(22, "8.8.8.8/32"), (80, "0.0.0.0/0"), (443, "0.0.0.0/0")]]
        if command == ("network", "security-list", "get"):
            return {"ingress-security-rules": []}
        if command == ("compute", "image", "list"):
            return [{"id": "ubuntu-arm-test", "lifecycle-state": "AVAILABLE", "time-created": "2026-12-09"}]
        if command == ("compute", "instance", "launch"):
            result = self.launch_results.pop(0) if self.launch_results else self.instance()
            if isinstance(result, BaseException):
                raise result
            if isinstance(result, dict) and result.get("id"):
                self.instances = [result]
            return result
        raise AssertionError(f"Unexpected OCI call: {args}")

    def launches(self):
        return [c for c in self.calls if c[:3] == ("compute", "instance", "launch")]

    def ledger(self):
        return json.loads((self.root / "retry-capacity.json").read_text())

    def test_check_reads_only_and_needs_no_ssh_private_key(self):
        self.assertEqual(retry.Runner(self.root).run(check=True), 0)
        self.assertFalse(self.launches())
        self.assertFalse((self.root / "retry-capacity.json").exists())
        self.assertFalse((self.root / "ssh_ed25519").exists())
        self.alerts.assert_not_called()
        self.assertEqual(json.loads((self.root / "state.json").read_text()), self.state)
        for call in self.calls:
            self.assertTrue("list" in call or "get" in call)

    def test_capacity_retries_at_least_180_seconds_then_stops_after_allocation(self):
        self.launch_results = [error(), error(), self.instance()]
        self.assertEqual(retry.Runner(self.root).run(), 0)
        self.assertEqual(len(self.launches()), 3)
        self.assertEqual(self.clock, 10360.0)
        self.assertEqual(self.ledger()["status"], "created")
        self.assertFalse(self.ledger()["pending"])
        self.assertEqual((self.root / "retry-capacity.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.root / "state.json").read_text())["instance_id"], "instance-test")

    def test_payload_has_only_twelve_gb_and_preserves_bootstrap(self):
        self.assertEqual(retry.Runner(self.root).run(), 0)
        command = self.launches()[0]
        self.assertEqual(json.loads(command[command.index("--shape-config") + 1]), {"ocpus": 2, "memoryInGBs": 12})
        self.assertEqual(json.loads(command[command.index("--source-details") + 1])["bootVolumeSizeInGBs"], 200)
        metadata = json.loads(command[command.index("--metadata") + 1])
        self.assertEqual(metadata["ssh_authorized_keys"], "ssh-ed25519 TEST-ONLY-PUBLIC-KEY")
        self.assertIn("user_data", metadata)
        self.assertNotIn("--fault-domain", command)

    def test_existing_vm_stops_without_launch_or_free_quota_checks(self):
        self.instances = [self.instance()]
        self.assertEqual(retry.Runner(self.root).run(), 0)
        self.assertFalse(self.launches())
        self.assertEqual(len(self.calls), 1)

    def test_scheduled_capacity_rejection_returns_without_sleeping_or_second_launch(self):
        self.launch_results = [error()]
        runner = retry.Runner(self.root)
        self.assertEqual(runner.run(once=True), 0)
        self.assertEqual(len(self.launches()), 1)
        self.assertFalse(runner.ledger["pending"])
        self.assertEqual(runner.ledger["status"], "waiting")
        self.sleep.assert_not_called()

    def test_scheduled_attempt_respects_persisted_backoff_without_sleeping(self):
        retry.write_json(self.root / "retry-capacity.json", {
            "status": "waiting", "attempts": 1239, "pending": False, "next_at": self.clock + 180})
        self.assertEqual(retry.Runner(self.root).run(once=True), 0)
        self.assertFalse(self.launches())
        self.sleep.assert_not_called()

    def test_wrong_memory_existing_vm_is_not_treated_as_success(self):
        instance = self.instance()
        instance["shape-config"]["memory-in-gbs"] = 8
        self.instances = [instance]
        with self.assertRaisesRegex(RuntimeError, "differs"):
            retry.Runner(self.root).run()
        self.assertFalse(self.launches())

    def test_auth_and_quota_errors_halt_without_fallback_or_retry(self):
        for failure in [error("NotAuthenticated", 401, "credential invalid"),
                        error("LimitExceeded", 400, "quota exhausted")]:
            with self.subTest(failure=failure):
                (self.root / "retry-capacity.json").unlink(missing_ok=True)
                self.calls.clear()
                self.launch_results = [failure]
                self.assertEqual(retry.Runner(self.root).run(), 2)
                self.assertEqual(retry.Runner(self.root).run(), 2)
                self.assertEqual(len(self.launches()), 1)

    def test_ambiguous_timeout_never_relaunches_on_restart(self):
        self.launch_results = [subprocess.TimeoutExpired("oci", 180)]
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertTrue(self.ledger()["pending"])
        self.assertEqual(self.ledger()["last_error"], "TimeoutExpired")
        self.assertEqual(self.ledger()["failure_phase"], "launch")
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertEqual(len(self.launches()), 1)

    def test_crash_with_pending_request_requires_inspection(self):
        self.launch_results = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            retry.Runner(self.root).run()
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertEqual(len(self.launches()), 1)

    def test_pending_request_is_reconciled_if_vm_appears(self):
        self.launch_results = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            retry.Runner(self.root).run()
        self.instances = [self.instance()]
        self.assertEqual(retry.Runner(self.root).run(), 0)
        self.assertEqual(len(self.launches()), 1)

    def test_429_has_exponential_backoff(self):
        self.launch_results = [error("TooManyRequests", 429, "slow down"),
                               error("TooManyRequests", 429, "slow down"), self.instance()]
        self.assertEqual(retry.Runner(self.root).run(), 0)
        self.assertEqual(self.clock, 10000 + 360 + 720)

    def test_deadline_does_not_launch_again(self):
        self.launch_results = [error()]
        self.assertEqual(retry.Runner(self.root, max_hours=0.01).run(), 3)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(retry.Runner(self.root, max_hours=12).run(), 2)
        self.assertEqual(len(self.launches()), 1)

    def test_restart_preserves_next_retry_and_original_deadline(self):
        retry.write_json(self.root / "retry-capacity.json", {
            "status": "waiting", "pending": False, "attempts": 1, "deadline": 11000, "next_at": 10180,
        })
        self.assertEqual(retry.Runner(self.root, max_hours=12).run(), 0)
        self.assertEqual(self.clock, 10180)
        self.assertEqual(self.ledger()["deadline"], 11000)

    def test_free_storage_headroom_and_used_a1_block_launch(self):
        self.volume_size = 1
        with self.assertRaisesRegex(RuntimeError, "storage headroom"):
            retry.Runner(self.root).run()
        self.assertFalse(self.launches())
        self.volume_size = 0
        self.used = 1
        with self.assertRaisesRegex(RuntimeError, "A1 allowance"):
            retry.Runner(self.root).run()
        self.assertFalse(self.launches())

    def test_failed_inventory_after_launch_error_never_permits_retry(self):
        original = self.cloud
        def cloud(*args):
            if args[:3] == ("compute", "instance", "list") and self.launches():
                raise RuntimeError("inventory unavailable")
            return original(*args)
        self.launch_results = [error()]
        with patch.object(retry.provision, "oci", side_effect=cloud):
            with self.assertRaisesRegex(RuntimeError, "inventory unavailable"):
                retry.Runner(self.root).run()
        self.assertTrue(self.ledger()["pending"])
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertEqual(len(self.launches()), 1)

    def test_malformed_success_cannot_trigger_another_launch(self):
        self.launch_results = [{}]
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertEqual(retry.Runner(self.root).run(), 2)
        self.assertEqual(len(self.launches()), 1)

    def test_main_takes_lock_and_sanitizes_errors(self):
        self.launch_results = [error("NotAuthenticated", 401, "sensitive-value")]
        with patch.object(sys, "argv", [str(SCRIPT), "--state-dir", str(self.root)]):
            self.assertEqual(retry.main(), 2)
        self.assertNotIn("sensitive-value", str(self.events.call_args_list))
        self.assertNotIn("sensitive-value", json.dumps(self.ledger()))
        self.assertEqual(self.ledger()["last_error"], "NotAuthenticated")
        self.assertTrue((self.root / "retry-window.lock").exists())

    def test_second_process_cannot_launch_while_lock_is_held(self):
        with open(self.root / "retry-window.lock", "a") as lock:
            retry.fcntl.flock(lock, retry.fcntl.LOCK_EX | retry.fcntl.LOCK_NB)
            with patch.object(sys, "argv", [str(SCRIPT), "--state-dir", str(self.root)]):
                self.assertEqual(retry.main(), 2)
        self.assertFalse(self.calls)

    def test_429_never_shortens_a_slower_configured_interval(self):
        self.launch_results = [error("TooManyRequests", 429, "slow down")]
        self.assertEqual(retry.Runner(self.root, interval=3600, max_hours=0.01).run(), 3)
        self.assertEqual(self.ledger()["next_at"], 13600)

    def test_notification_failure_does_not_affect_vm_allocation(self):
        with patch.object(retry, "notify", wraps=SEND_NOTIFICATION), \
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "secret-token", "TELEGRAM_CHAT_ID": "123"}, clear=True), \
                patch.object(retry, "urlopen", side_effect=RuntimeError("secret-token")):
            self.assertEqual(retry.Runner(self.root).run(), 0)
        self.assertEqual(len(self.launches()), 1)
        self.assertNotIn("secret-token", str(self.events.call_args_list))


class TelegramTest(unittest.TestCase):
    def test_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(retry, "urlopen") as request:
            retry.notify("started", 0)
        request.assert_not_called()

    def test_notification_failure_never_exposes_token(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "secret-token", "TELEGRAM_CHAT_ID": "123"}, clear=True), \
                patch.object(retry, "urlopen", side_effect=RuntimeError("secret-token")), \
                patch.object(retry, "event") as events:
            retry.notify("created", 117)
        self.assertNotIn("secret-token", str(events.call_args_list))

    def test_notification_uses_post_and_contains_no_credentials(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok":true}'
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "secret-token", "TELEGRAM_CHAT_ID": "123"}, clear=True), \
                patch.object(retry, "urlopen", return_value=response) as request:
            retry.notify("created", 117)
        payload = request.call_args.args[0]
        self.assertEqual(payload.method, "POST")
        self.assertNotIn("secret-token", payload.data.decode())
        self.assertEqual(json.loads(payload.data)["chat_id"], "123")


if __name__ == "__main__":
    unittest.main()
