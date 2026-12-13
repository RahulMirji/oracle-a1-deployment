#!/usr/bin/env python3
"""Make one durable deployment attempt per scheduled GitHub Actions run."""

import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from urllib.request import Request, urlopen

import retry_capacity as retry
import retry_vercel as hosted


TERMINAL = {"created", "halted", "expired"}
_event = retry.event


def public_event(status, **fields):
    # Actions logs are public. Cloud identifiers and administrator IP stay private.
    fields.pop("ssh_cidr", None)
    fields.pop("instance_id", None)
    _event(status, **fields)


def disable_workflow():
    """Disable this deployment schedule with its short-lived job token."""
    repository = os.environ["GITHUB_REPOSITORY"]
    request = Request(
        f"https://api.github.com/repos/{repository}/actions/workflows/oracle-retry.yml/disable",
        data=b"", method="PUT",
        headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                 "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    with urlopen(request, timeout=20) as response:
        if response.status != 204:
            raise retry.CheckFailed("GitHub did not confirm workflow shutdown.")
    retry.event("github-workflow-disabled")


def attempt(runner, updated_at, mode):
    if mode == "check":
        hosted.check_allocation_email()
        return runner.run(check=True)
    if mode != "run":
        raise retry.CheckFailed("Unknown GitHub runner mode.")
    if runner.ledger.get("status") in TERMINAL:
        retry.event("terminal-ledger", previous_status=runner.ledger["status"],
                    attempts=runner.ledger["attempts"])
        return 0 if runner.ledger["status"] == "created" else 2
    if (runner.ledger.get("pending") and runner.ledger.get("status") == "launching"
            and time.time() - updated_at < 600):
        retry.event("pending-launch-waiting-for-owner")
        return 0
    hosted.check_allocation_email()
    result = runner.run(once=True)
    if result == 2 and runner.ledger.get("status") not in TERMINAL:
        raise retry.CheckFailed("An unresolved launch requires Oracle inventory inspection before restarting.")
    return result


def finish(runner):
    """Keep a terminal ledger inert while retrying email delivery if necessary."""
    if runner is None or runner.ledger.get("status") not in TERMINAL:
        return
    hosted.notify_allocation(runner)
    field = "allocation_email" if runner.ledger["status"] == "created" else "failure_email"
    receipt = runner.ledger.get(field, {})
    event_key = f"{runner.ledger['status']}:{runner.ledger.get('failed_at')}:{runner.ledger['attempts']}"
    if (receipt.get("status") != "sent"
            or (field == "failure_email" and receipt.get("event_key") != event_key)):
        raise retry.CheckFailed("Email was not confirmed; the next schedule will retry delivery without launching.")
    disable_workflow()


def main():
    os.umask(0o077)
    retry.event = public_event
    signal.signal(signal.SIGINT, retry.stop)
    signal.signal(signal.SIGTERM, retry.stop)
    mode = os.environ.get("ORACLE_RETRY_MODE", "check")
    runner = None
    result = 2
    ownership_changed = False
    with tempfile.TemporaryDirectory(prefix="oracle-retry-") as directory:
        try:
            import oci
            hosted.configure_auth()
            client = oci.object_storage.ObjectStorageClient(
                oci.config.from_file(), retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 60))
            store = hosted.ObjectLedger(client, os.environ["ORACLE_STATE_NAMESPACE"], "rahulmirji-oracle-retry")
            runner = hosted.HostedRunner(Path(directory), store)
            result = attempt(runner, store.record["updated_at"], mode)
        except hosted.OwnershipChanged:
            ownership_changed = True
            retry.event("ownership-changed-worker-stopped")
        except Exception as error:
            retry.event("inspection-required", reason=retry.failure_reason(error))
            if mode == "run" and runner is not None and runner.ledger.get("status") != "created":
                try:
                    runner.save(status="halted", last_error=retry.failure_reason(error),
                                error_type=type(error).__name__, failure_phase="github-runner", failed_at=time.time())
                except Exception:
                    retry.event("canonical-state-preserved")
        if mode == "run" and not ownership_changed:
            try:
                finish(runner)
            except Exception as error:
                retry.event("terminal-delivery-or-shutdown-failed", reason=retry.failure_reason(error))
                result = 2
        retry.event("github-attempt-finished", result=result,
                    attempts=runner.ledger["attempts"] if runner else None)
    return result


if __name__ == "__main__":
    sys.exit(main())
