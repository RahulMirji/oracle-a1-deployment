#!/usr/bin/env python3
"""Run the existing OCI CLI retry loop with a durable conditional ledger."""

import configparser
import copy
import json
import os
from pathlib import Path
import signal
import time
from urllib.request import Request, urlopen
import uuid

import retry_capacity as retry


class OwnershipChanged(retry.CheckFailed):
    """Another worker changed the canonical state; this process must stop."""


def configure_auth():
    """Materialize only the API signing key; the deployment SSH key stays local."""
    auth = json.loads(os.environ["ORACLE_AUTH_JSON"])
    directory = Path.home() / ".oci"
    directory.mkdir(mode=0o700, exist_ok=True)
    key = directory / "api.pem"
    key.write_text(auth["key_content"])
    key.chmod(0o600)
    config = configparser.ConfigParser()
    config["DEFAULT"] = {name: auth[name] for name in ("user", "tenancy", "fingerprint")}
    config["DEFAULT"].update(region=retry.REGION, key_file=str(key))
    if auth.get("pass_phrase"):
        config["DEFAULT"]["pass_phrase"] = auth["pass_phrase"]
    with (directory / "config").open("w") as handle:
        config.write(handle)
    (directory / "config").chmod(0o600)


class ObjectLedger:
    def __init__(self, client, namespace, bucket):
        self.client = client
        self.namespace = namespace
        self.bucket = bucket
        self.record = None
        self.etag = None

    def load(self):
        response = self.client.get_object(self.namespace, self.bucket, "runner.json")
        self.record = json.loads(response.data.content)
        self.etag = response.headers["etag"]
        if self.record.get("schema") != 1 or not self.etag:
            raise retry.CheckFailed("Invalid canonical retry state; inspect it.")
        return self.record

    def commit(self, ledger, state):
        # A fresh revision also prevents identical content from restoring an old ETag.
        record = {"schema": 1, "revision": uuid.uuid4().hex, "updated_at": time.time(),
                  "ledger": copy.deepcopy(ledger), "state": copy.deepcopy(state)}
        try:
            response = self.client.put_object(
                self.namespace, self.bucket, "runner.json", json.dumps(record).encode(),
                if_match=self.etag, content_type="application/json")
        except Exception as error:
            if getattr(error, "status", None) == 412:
                raise OwnershipChanged("Canonical state changed; this worker will not launch.") from None
            raise
        self.etag = response.headers["etag"]
        self.record = record


class HostedRunner(retry.Runner):
    def __init__(self, directory, store):
        self.store = store
        record = store.load()
        retry.write_json(directory / "state.json", record["state"])
        retry.write_json(directory / "retry-capacity.json", record["ledger"])
        (directory / "ssh_ed25519.pub").write_text(os.environ["ORACLE_SSH_PUBLIC_KEY"])
        super().__init__(directory)

    def save(self, **changes):
        ledger = {**self.ledger, **changes}
        if changes.get("status") == "interrupted" and not ledger.get("pending"):
            # A clean platform restart can resume. An uncertain launch stays pending.
            ledger.update(status="waiting", interrupted_at=time.time())
        self.store.commit(ledger, self.state)
        self.ledger = ledger
        retry.write_json(self.path, ledger)

    def created(self, instance):
        # Store the accepted ID and original deployment state together, atomically.
        self.state.update(instance_id=instance["id"], stage="vm-created-awaiting-host-verification")
        self.save(status="created", pending=False, instance_id=instance["id"])
        retry.write_json(self.state_path, self.state)
        retry.event("created", attempts=self.ledger["attempts"],
                    lifecycle=instance.get("lifecycle-state"), host_verification="pending")
        return 0


def send_allocation_email(runner, client, message_factory):
    """Publish a durable terminal outcome; a mail failure cannot relaunch a VM."""
    status = runner.ledger.get("status")
    if status not in {"created", "halted", "expired"}:
        return
    success = status == "created"
    field = "allocation_email" if success else "failure_email"
    event_key = f"{status}:{runner.ledger.get('failed_at')}:{runner.ledger['attempts']}"
    previous = runner.ledger.get(field, {})
    if previous.get("status") == "sent" and (success or previous.get("event_key") == event_key):
        return
    subscription = client.get_subscription(os.environ["ORACLE_ALERT_SUBSCRIPTION_ID"]).data
    if subscription.lifecycle_state != "ACTIVE":
        raise retry.CheckFailed("Allocation email subscription is not active.")
    attempts = previous.get("attempts", 0) + 1
    runner.save(**{field: {"status": "sending", "attempts": attempts, "event_key": event_key}})
    if success:
        title = "Oracle VM allocated: 12 GB A1 in Mumbai"
        body = ("Oracle accepted your VM allocation.\n\n"
              f"Name: {retry.NAME}\nRegion: {retry.REGION}\n"
              "Shape: VM.Standard.A1.Flex, 2 OCPUs, 12 GB RAM\n"
              f"Boot disk: {retry.BOOT_GB} GB\n"
              f"Total launch attempts: {runner.ledger['attempts']}\n"
              f"Instance: {runner.ledger['instance_id']}\n\n"
              "Allocation retries have stopped. Host verification and application deployment are still pending.\n")
    else:
        title = "Oracle VM retries stopped: inspection required"
        body = ("This is a stopped-run alert, not an allocation confirmation.\n\n"
                f"Region: {retry.REGION}\nTotal launch attempts: {runner.ledger['attempts']}\n"
                f"Saved reason: {runner.ledger.get('last_error', status)}\n"
                f"Phase: {runner.ledger.get('failure_phase', 'runner')}\n\n"
                "No accepted instance ID was recorded. Check Oracle inventory before restarting.\n"
                "The worker stopped to avoid duplicate or unintended VM launches.\n")
    message = message_factory(title=title, body=body)
    result = client.publish_message(os.environ["ORACLE_ALERT_TOPIC_ID"], message,
                                    message_type="RAW_TEXT")
    runner.save(**{field: {"status": "sent", "attempts": attempts, "event_key": event_key,
                          "message_id": result.data.message_id, "sent_at": time.time()}})
    retry.event("allocation-email-queued" if success else "failure-email-queued",
                attempts=runner.ledger["attempts"])


def allocation_email_client():
    import oci
    return oci.ons.NotificationDataPlaneClient(
        oci.config.from_file(), service_endpoint=os.environ["ORACLE_ALERT_ENDPOINT"],
        retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 20))


def check_allocation_email():
    subscription = allocation_email_client().get_subscription(
        os.environ["ORACLE_ALERT_SUBSCRIPTION_ID"]).data
    if subscription.lifecycle_state != "ACTIVE":
        raise retry.CheckFailed("Allocation email subscription is not active.")
    retry.event("allocation-email-ready")


def notify_allocation(runner):
    if runner is None or runner.ledger.get("status") not in {"created", "halted", "expired"}:
        return
    import oci
    client = allocation_email_client()
    # Delivery may be repeated after an ambiguous publish timeout. Allocation never is.
    for attempt in range(3):
        try:
            send_allocation_email(runner, client, oci.ons.models.MessageDetails)
            return
        except OwnershipChanged:
            retry.event("allocation-email-owner-changed")
            return
        except Exception as error:
            retry.event("allocation-email-failed", reason=retry.failure_reason(error))
            if attempt < 2:
                time.sleep(5)


def stop_daemon():
    """Scale only this project daemon to zero after a terminal outcome."""
    project = os.environ["RETRY_VERCEL_PROJECT_ID"]
    team = os.environ["RETRY_VERCEL_TEAM_ID"]
    request = Request(
        f"https://api.vercel.com/v1/projects/{project}/daemons/oracle-retry/instances?teamId={team}",
        data=json.dumps({"iad1": 0}).encode(), method="PUT",
        headers={"Authorization": "Bearer " + os.environ["RETRY_VERCEL_STOP_TOKEN"],
                 "Content-Type": "application/json"})
    with urlopen(request, timeout=20) as response:
        if not json.loads(response.read(65536)).get("ok"):
            raise retry.CheckFailed("Vercel did not confirm worker shutdown.")
    retry.event("daemon-scaled-to-zero")


def main():
    os.umask(0o077)
    signal.signal(signal.SIGINT, retry.stop)
    signal.signal(signal.SIGTERM, retry.stop)
    runner = None
    result = 2
    ownership_changed = False
    try:
        import oci
        configure_auth()
        config = oci.config.from_file()
        client = oci.object_storage.ObjectStorageClient(
            config, retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 60))
        store = ObjectLedger(client, os.environ["ORACLE_STATE_NAMESPACE"], "rahulmirji-oracle-retry")
        directory = Path("/tmp/oracle-retry")
        directory.mkdir(mode=0o700, exist_ok=True)
        runner = HostedRunner(directory, store)
        check_allocation_email()
        mode = os.environ.get("ORACLE_RETRY_MODE", "check")
        if mode not in {"check", "run"}:
            raise retry.CheckFailed("Unknown hosted runner mode.")
        if (mode == "run" and runner.ledger.get("pending")
                and runner.ledger.get("status") == "launching"
                and time.time() - store.record["updated_at"] < 600):
            # An older instance may still be finishing an accepted launch during rollout.
            # Do not launch, change its state, or scale that instance down.
            retry.event("pending-launch-waiting-for-owner")
            return 2
        if mode == "run" and runner.ledger.get("status") in {"created", "halted", "expired", "interrupted"}:
            retry.event("terminal-ledger", previous_status=runner.ledger["status"],
                        attempts=runner.ledger["attempts"])
            result = 0 if runner.ledger["status"] == "created" else 2
        else:
            result = runner.run(check=mode == "check")
    except OwnershipChanged:
        ownership_changed = True
        retry.event("ownership-changed-worker-stopped")
    except Exception as error:
        retry.event("inspection-required", reason=retry.failure_reason(error))
        if runner is not None and runner.ledger.get("status") != "created":
            try:
                runner.save(status="halted", last_error=retry.failure_reason(error),
                            error_type=type(error).__name__, failure_phase="runner", failed_at=time.time())
            except Exception:
                retry.event("canonical-state-preserved")
    # Alert errors must never change the accepted allocation or prevent shutdown.
    try:
        notify_allocation(runner)
    except Exception as error:
        retry.event("allocation-email-failed", reason=retry.failure_reason(error))
    # A rollout signals the old process. It must not turn off the replacement.
    if retry.STOP or ownership_changed:
        return result
    retry.event("runner-finished", result=result,
                attempts=runner.ledger["attempts"] if runner else None)
    # Failed shutdown calls can be retried; no further OCI launch is permitted.
    for attempt in range(3):
        try:
            stop_daemon()
            return result
        except Exception as error:
            retry.event("daemon-shutdown-failed", reason=type(error).__name__)
            if attempt < 2:
                time.sleep(5)
    # Remain inert if the control plane is down. A restart reads the durable terminal ledger.
    while not retry.STOP:
        time.sleep(30)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
