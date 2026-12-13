#!/usr/bin/env python3
"""Retry one Mumbai A1 VM: 2 OCPUs, 12 GB RAM, and a 200 GB boot disk.

Uses the existing network and public SSH key. Never runs the provisioner's
network mutations. Only a confirmed capacity error or HTTP 429 permits retry.
"""

import argparse
import base64
import configparser
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from urllib.request import Request, urlopen

import provision


NAME = "rahulmirji-prod-01"
REGION = "ap-mumbai-1"
SHAPE = "VM.Standard.A1.Flex"
BOOT_GB = 200
STOP = False


class CheckFailed(RuntimeError):
    """A runner-owned message that contains no CLI output or credentials."""


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(value, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def event(status, **fields):
    print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "status": status, **fields}), flush=True)


def notify(status, attempts):
    """Outbound alerts only. Never include credentials or raw CLI errors."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    token_file = os.environ.get("TELEGRAM_BOT_TOKEN_FILE")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token or token_file) or not chat:
        return
    try:
        token = Path(token_file).read_text().strip() if token_file else token
        payload = json.dumps({"chat_id": chat, "text": (
            f"Oracle A1: {status}. Attempts: {attempts}. "
            "Mumbai, 2 OCPUs / 12 GB. Check the runner log for details."
        )}).encode()
        request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=10) as response:
            if not json.loads(response.read(65536)).get("ok"):
                event("notification-failed")
    except Exception:
        # HTTP errors may contain the bot token in their URL; do not print them.
        event("notification-failed")


def classification(error):
    """Unstructured output is uncertain, not evidence that a launch failed."""
    message = str(error)
    try:
        details, _ = json.JSONDecoder().raw_decode(message[message.index("{"):])
    except (ValueError, TypeError):
        return "uncertain"
    if details.get("status") == 429 and details.get("code") == "TooManyRequests":
        return "throttled"
    if (details.get("status") == 500 and details.get("code") in {"InternalError", "InternalServerError"}
            and details.get("message", "").strip().lower().rstrip(".") == "out of host capacity"):
        return "capacity"
    return "halted"


def failure_reason(error):
    if isinstance(error, CheckFailed):
        return str(error)
    try:
        message = str(error)
        details, _ = json.JSONDecoder().raw_decode(message[message.index("{"):])
        code = details.get("code", "")
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", code):
            return code
    except (ValueError, TypeError, AttributeError):
        pass
    for kind in ("SSLError", "ConnectTimeout", "ReadTimeout", "ConnectionError", "RemoteDisconnected"):
        if kind in str(error):
            return kind
    return type(error).__name__


class Runner:
    def __init__(self, directory, interval=180, max_hours=None):
        self.directory = directory
        self.interval = interval
        self.max_hours = max_hours
        self.state_path = directory / "state.json"
        self.path = directory / "retry-capacity.json"
        self.state = json.loads(self.state_path.read_text())
        self.ledger = json.loads(self.path.read_text()) if self.path.exists() else {
            "status": "new", "attempts": 0, "pending": False,
        }
        self.public_key = (directory / "ssh_ed25519.pub").read_text().strip()
        if not self.public_key.startswith("ssh-ed25519 "):
            raise CheckFailed("The original deployment public SSH key is required.")
        if self.state.get("region") != REGION:
            raise CheckFailed("Deployment state must remain in Mumbai.")
        address = ipaddress.ip_network(self.state["ssh_cidr"], strict=True)
        if address.version != 4 or address.prefixlen != 32 or not address.network_address.is_global:
            raise CheckFailed("The recorded SSH administrator must be a public IPv4 /32.")

    def save(self, **changes):
        self.ledger.update(changes)
        write_json(self.path, self.ledger)

    def existing(self):
        instances = provision.oci("compute", "instance", "list", "--compartment-id",
                                  self.state["compartment_id"], "--all") or []
        matches = [i for i in instances if
                   (i.get("display-name") == NAME or i.get("id") in {
                       self.state.get("instance_id"), self.ledger.get("instance_id")})
                   and i.get("lifecycle-state") not in {"TERMINATED", "DELETED"}]
        if len(matches) > 1:
            raise CheckFailed("Multiple deployment instances require manual inspection.")
        if not matches:
            return None
        instance = matches[0]
        shape = instance.get("shape-config") or {}
        if (instance.get("shape") != SHAPE or shape.get("ocpus") != 2 or shape.get("memory-in-gbs") != 12
                or instance.get("freeform-tags", {}).get("managed-by") != provision.TAGS["managed-by"]
                or instance.get("metadata", {}).get("ssh_authorized_keys", "").strip() != self.public_key):
            raise CheckFailed("An existing instance differs from the requested configuration; inspect it.")
        if instance.get("lifecycle-state") not in {"PROVISIONING", "STARTING", "RUNNING"}:
            raise CheckFailed("An existing instance needs inspection; no replacement will be launched.")
        return instance

    def preflight(self):
        """Read-only checks. The runner's egress IP is not the SSH administrator IP."""
        config = configparser.ConfigParser()
        config.read(Path.home() / ".oci/config")
        if config["DEFAULT"]["region"].strip() != REGION:
            raise CheckFailed("The DEFAULT OCI profile must use Mumbai.")
        tenancy = config["DEFAULT"]["tenancy"].strip()
        regions = provision.oci("iam", "region-subscription", "list", "--tenancy-id", tenancy, "--all")
        if not any(r["region-name"] == REGION and r["is-home-region"] for r in regions):
            raise CheckFailed("Mumbai must remain the home region.")
        domains = provision.oci("iam", "availability-domain", "list", "--compartment-id", tenancy, "--all")
        if not domains:
            raise CheckFailed("No availability domain was returned.")
        domain = domains[0]["name"]
        for name, required in [("standard-a1-core-count", 2), ("standard-a1-memory-count", 12)]:
            allowance = provision.oci("limits", "resource-availability", "get", "--service-name", "compute",
                                      "--limit-name", name, "--compartment-id", tenancy,
                                      "--availability-domain", domain)
            if allowance["used"] != 0 or allowance["available"] < required:
                raise CheckFailed("The free A1 allowance is no longer unused; inspect it.")
        compartments = provision.oci("iam", "compartment", "list", "--compartment-id", tenancy,
                                      "--compartment-id-in-subtree", "true", "--access-level", "ACCESSIBLE", "--all") or []
        ids = [tenancy] + [c["id"] for c in compartments if c["lifecycle-state"] == "ACTIVE"]
        total = 0
        for compartment in ids:
            for kind in ("boot-volume", "volume"):
                volumes = provision.oci("bv", kind, "list", "--compartment-id", compartment, "--all") or []
                total += sum(v["size-in-gbs"] for v in volumes if v["lifecycle-state"] != "TERMINATED")
        if total + BOOT_GB > 200:
            raise CheckFailed("No free storage headroom for the 200 GB boot disk; existing disks must be removed first.")
        subnet = provision.oci("network", "subnet", "get", "--subnet-id", self.state["subnet_id"])
        nsg = provision.oci("network", "nsg", "get", "--nsg-id", self.state["nsg_id"])
        for resource in (subnet, nsg):
            if (resource["compartment-id"] != self.state["compartment_id"]
                    or resource["vcn-id"] != self.state["vcn_id"]
                    or resource.get("freeform-tags", {}).get("managed-by") != provision.TAGS["managed-by"]):
                raise CheckFailed("Existing network ownership changed; inspect it.")
        if subnet.get("prohibit-public-ip-on-vnic") or subnet.get("availability-domain") not in {None, domain}:
            raise CheckFailed("The existing subnet cannot support this launch.")
        rules = provision.oci("network", "nsg", "rules", "list", "--nsg-id", self.state["nsg_id"], "--all") or []
        signatures = set()
        for rule in rules:
            ports = (rule.get("tcp-options") or {}).get("destination-port-range") or {}
            if rule["direction"] == "INGRESS":
                signatures.add((rule["protocol"], rule.get("source"), rule.get("source-type"),
                                ports.get("min"), ports.get("max"), rule.get("is-stateless", False)))
        desired = {("6", source, "CIDR_BLOCK", port, port, False) for port, source in
                   [(22, self.state["ssh_cidr"]), (80, "0.0.0.0/0"), (443, "0.0.0.0/0")]}
        if signatures != desired:
            raise CheckFailed("Ingress rules differ from the approved SSH / HTTP / HTTPS rules.")
        for security_list in subnet["security-list-ids"]:
            rules = provision.oci("network", "security-list", "get", "--security-list-id", security_list)
            if rules["ingress-security-rules"]:
                raise CheckFailed("Unexpected subnet ingress rules require inspection.")
        images = provision.oci("compute", "image", "list", "--compartment-id", tenancy, "--shape", SHAPE,
                               "--operating-system", "Canonical Ubuntu", "--operating-system-version", "24.04", "--all")
        images = [i for i in images if i["lifecycle-state"] == "AVAILABLE"]
        if not images:
            raise CheckFailed("No compatible Ubuntu 24.04 platform image is available.")
        return domain, max(images, key=lambda i: i["time-created"])["id"]

    def launch(self, domain, image):
        return provision.oci(
            "compute", "instance", "launch", "--compartment-id", self.state["compartment_id"],
            "--availability-domain", domain, "--display-name", NAME, "--shape", SHAPE,
            "--shape-config", json.dumps({"ocpus": 2, "memoryInGBs": 12}),
            "--source-details", json.dumps({"sourceType": "image", "imageId": image,
                                            "bootVolumeSizeInGBs": BOOT_GB, "bootVolumeVpusPerGB": 10}),
            "--subnet-id", self.state["subnet_id"], "--nsg-ids", json.dumps([self.state["nsg_id"]]),
            "--assign-public-ip", "true", "--capacity-reservation-id", "",
            "--instance-options", json.dumps({"areLegacyImdsEndpointsDisabled": True}),
            "--freeform-tags", json.dumps(provision.TAGS),
            "--metadata", json.dumps({"ssh_authorized_keys": self.public_key,
                "user_data": base64.b64encode(provision.cloud_init(self.state["ssh_cidr"]).encode()).decode()}),
        )

    def created(self, instance):
        instance_id = instance["id"]
        # Persist acceptance before optional reads/alerts. A later failure must not trigger another launch.
        self.save(status="created", pending=False, instance_id=instance_id)
        self.state.update(instance_id=instance_id, stage="vm-created-awaiting-host-verification")
        write_json(self.state_path, self.state)
        event("created", instance_id=instance_id, lifecycle=instance.get("lifecycle-state"),
              attempts=self.ledger["attempts"], host_verification="pending")
        notify("VM allocated; host verification pending", self.ledger["attempts"])
        return 0

    def run(self, check=False, once=False):
        instance = self.existing()
        if check:
            if instance:
                event("existing-instance", lifecycle=instance.get("lifecycle-state"))
            else:
                self.preflight()
                event("checked", region=REGION, ocpus=2, memory_gb=12, boot_gb=BOOT_GB,
                      ssh_cidr=self.state["ssh_cidr"], ledger_status=self.ledger["status"])
            return 0
        if instance:
            return self.created(instance)
        if self.ledger["status"] in {"created", "halted", "expired", "interrupted"} or self.ledger.get("pending"):
            event("inspection-required", previous_status=self.ledger["status"])
            return 2
        if self.ledger["status"] == "new":
            now = time.time()
            self.save(status="waiting", started_at=now,
                      deadline=now + self.max_hours * 3600 if self.max_hours else None)
        event("started", attempts=self.ledger["attempts"], interval_seconds=self.interval)
        notify("runner started", self.ledger["attempts"])
        next_summary = time.time() + 3600
        while not STOP:
            now = time.time()
            deadline = self.ledger.get("deadline")
            if deadline is not None and now >= deadline:
                self.save(status="expired")
                event("expired", attempts=self.ledger["attempts"])
                notify("time limit reached", self.ledger["attempts"])
                return 3
            if now < self.ledger.get("next_at", 0):
                if once:
                    event("retry-not-due", attempts=self.ledger["attempts"])
                    return 0
                time.sleep(min(1, self.ledger["next_at"] - now))
                continue
            if now >= next_summary:
                notify("still waiting for capacity", self.ledger["attempts"])
                next_summary = now + 3600
            # Check inventory before every request, including after a restart.
            instance = self.existing()
            if instance:
                return self.created(instance)
            domain, image = self.preflight()
            if STOP:
                break
            if deadline is not None and time.time() >= deadline:
                continue
            self.save(status="launching", pending=True, attempts=self.ledger["attempts"] + 1)
            try:
                instance = self.launch(domain, image)
                if not isinstance(instance, dict) or not instance.get("id"):
                    raise CheckFailed("Missing instance ID; inspect Oracle before retrying.")
            except Exception as error:
                kind = classification(error)
                # Even a definitive error requires a successful inventory read before another request.
                found = self.existing()
                if found:
                    return self.created(found)
                if kind not in {"capacity", "throttled"}:
                    self.save(status="halted", last_error=failure_reason(error),
                              error_type=type(error).__name__, failure_phase="launch", failed_at=time.time())
                    event("halted", reason=failure_reason(error), attempts=self.ledger["attempts"])
                    notify("halted; manual inspection required", self.ledger["attempts"])
                    return 2
                delay = self.interval
                throttles = self.ledger.get("throttles", 0) + 1 if kind == "throttled" else 0
                if throttles:
                    delay = max(self.interval, min(self.interval * 2 ** min(throttles, 4), 1800))
                self.save(status="waiting", pending=False, next_at=time.time() + delay, throttles=throttles)
                event(kind, attempts=self.ledger["attempts"], retry_in_seconds=delay)
                if once:
                    return 0
            else:
                return self.created(instance)
        self.save(status="interrupted")
        event("interrupted", attempts=self.ledger["attempts"])
        notify("runner stopped", self.ledger["attempts"])
        return 130


def stop(_signum, _frame):
    global STOP
    STOP = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=provision.STATE_DIR)
    parser.add_argument("--check", action="store_true", help="Read-only Oracle preflight; never launch")
    parser.add_argument("--interval-seconds", type=int, default=180, help="At least 180 seconds after each capacity rejection")
    parser.add_argument("--max-hours", type=float, help="Optional time limit, persisted across restarts; otherwise retry until allocated")
    args = parser.parse_args()
    if args.interval_seconds < 180 or (args.max_hours is not None and not 0 < args.max_hours <= 168):
        parser.error("Use an interval of at least 180 seconds and a time limit above 0 and at most 168 hours.")
    os.umask(0o077)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    runner = None
    try:
        with open(args.state_dir / "retry-window.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                event("already-running")
                return 2
            runner = Runner(args.state_dir, args.interval_seconds, args.max_hours)
            return runner.run(check=args.check)
    except Exception as error:
        # CLI/config errors may contain credentials, OCIDs, or local signing-key paths.
        if runner is not None and not args.check:
            if runner.ledger["status"] != "created":
                runner.save(status="halted", last_error=failure_reason(error),
                            error_type=type(error).__name__, failure_phase="runner", failed_at=time.time())
            notify("inspection required; no further launches", runner.ledger["attempts"])
        event("inspection-required", reason=failure_reason(error))
        return 2


if __name__ == "__main__":
    sys.exit(main())
