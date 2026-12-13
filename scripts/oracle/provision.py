#!/usr/bin/env python3
"""Provision only the dedicated Oracle host/network, using the existing OCI CLI.

Re-running discovers tagged resources instead of duplicating them. Runtime
secrets, data migration, worker activation, and DNS cutover are separate stages.
"""

import argparse
import base64
import configparser
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / ".oracle"
TAGS = {"project": "rahulmirji.com", "environment": "production", "managed-by": "oracle-provision"}


def oci(*args):
    result = subprocess.run(
        ["oci", *args, "--region", "ap-mumbai-1", "--profile", "DEFAULT",
         "--config-file", str(Path.home() / ".oci/config"),
         "--output", "json", "--no-retry", "--connection-timeout", "10", "--read-timeout", "60"],
        capture_output=True, text=True, timeout=180,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "OCI CLI failed without an error message.")
    return json.loads(result.stdout)["data"] if result.stdout.strip() else None


def ensure(list_command, create_command, name, field="display-name"):
    matches = [r for r in (oci(*list_command, "--all") or [])
               if r.get(field) == name and r.get("lifecycle-state") not in {"TERMINATED", "DELETED", "DELETING"}]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple resources named {name}; refusing an ambiguous deployment.")
    if matches:
        resource = matches[0]
        if resource.get("freeform-tags", {}).get("managed-by") != TAGS["managed-by"]:
            raise RuntimeError(f"{name} exists without deployment ownership tags; refusing to reuse it.")
        print(f"Reusing {name}", flush=True)
        return resource
    print(f"Creating {name}", flush=True)
    return oci(*create_command, "--freeform-tags", json.dumps(TAGS))


def save(state):
    path = STATE_DIR / "state.json"
    temporary = STATE_DIR / "state.json.tmp"
    with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        json.dump(state, handle, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def cloud_init(cidr):
    # Cloud-init accepts JSON after the cloud-config header. No credentials belong here.
    return "#cloud-config\n" + json.dumps({
        "ssh_pwauth": False,
        "disable_root": True,
        "package_update": True,
        "package_upgrade": True,
        "write_files": [{
            "path": "/usr/local/sbin/rahulmirji-bootstrap",
            "permissions": "0700", "owner": "root:root",
            "content": (ROOT / "infra/oracle/bootstrap.sh").read_text(),
        }],
        "runcmd": [["/usr/local/sbin/rahulmirji-bootstrap", cidr]],
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-cidr", required=True, help="Your trusted administrator public IPv4 /32")
    parser.add_argument("--memory-gb", type=int, choices=(8, 12), default=8,
                        help="A1 RAM within the free allowance; defaults to 8 GB")
    args = parser.parse_args()
    network = ipaddress.ip_network(args.ssh_cidr, strict=True)
    if network.version != 4 or network.prefixlen != 32 or not network.network_address.is_global:
        parser.error("--ssh-cidr must be one globally routable administrator IPv4 /32")
    cidr = str(network)
    config = configparser.ConfigParser()
    config.read(Path.home() / ".oci/config")
    tenancy = config["DEFAULT"]["tenancy"].strip()
    region = config["DEFAULT"]["region"].strip()
    if region != "ap-mumbai-1":
        raise RuntimeError("This deployment is scoped to ap-mumbai-1; select that region in the default OCI profile.")
    regions = oci("iam", "region-subscription", "list", "--tenancy-id", tenancy, "--all")
    if not any(r["region-name"] == region and r["is-home-region"] for r in regions):
        raise RuntimeError("Mumbai must be the tenancy home region for this deployment.")

    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    state_file = STATE_DIR / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    key = STATE_DIR / "ssh_ed25519"
    if state.get("instance_id") and not key.exists():
        raise RuntimeError("Recover the existing deployment SSH key before retrying a provisioned VM.")
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rahulmirji-prod", "-f", str(key)], check=True)
    if not key.with_suffix(".pub").exists():
        raise RuntimeError("The deployment SSH public key is missing; recover the matching key before retrying.")
    os.chmod(key, 0o600)
    state.update({"region": region, "ssh_cidr": cidr, "ssh_key": str(key)})

    compartment = ensure(
        ["iam", "compartment", "list", "--compartment-id", tenancy],
        ["iam", "compartment", "create", "--compartment-id", tenancy, "--name", "rahulmirji-prod",
         "--description", "Production infrastructure for rahulmirji.com"], "rahulmirji-prod", "name",
    )
    compartment_id = compartment["id"]
    state["compartment_id"] = compartment_id
    save(state)
    vcn = ensure(
        ["network", "vcn", "list", "--compartment-id", compartment_id],
        ["network", "vcn", "create", "--compartment-id", compartment_id, "--display-name", "rahulmirji-prod-vcn",
         "--cidr-block", "10.24.0.0/16", "--dns-label", "rmirjiprod"], "rahulmirji-prod-vcn",
    )
    state["vcn_id"] = vcn["id"]
    save(state)
    # Only this newly tagged, dedicated VCN is modified. NSG rules own all access.
    oci("network", "security-list", "update", "--security-list-id", vcn["default-security-list-id"],
        "--ingress-security-rules", "[]", "--egress-security-rules", "[]", "--force")
    gateway = ensure(
        ["network", "internet-gateway", "list", "--compartment-id", compartment_id, "--vcn-id", vcn["id"]],
        ["network", "internet-gateway", "create", "--compartment-id", compartment_id, "--vcn-id", vcn["id"],
         "--display-name", "rahulmirji-prod-internet", "--is-enabled", "true"], "rahulmirji-prod-internet",
    )
    route = ensure(
        ["network", "route-table", "list", "--compartment-id", compartment_id, "--vcn-id", vcn["id"]],
        ["network", "route-table", "create", "--compartment-id", compartment_id, "--vcn-id", vcn["id"],
         "--display-name", "rahulmirji-prod-route", "--route-rules", json.dumps([
             {"destination": "0.0.0.0/0", "destinationType": "CIDR_BLOCK", "networkEntityId": gateway["id"]}])],
        "rahulmirji-prod-route",
    )
    nsg = ensure(
        ["network", "nsg", "list", "--compartment-id", compartment_id, "--vcn-id", vcn["id"]],
        ["network", "nsg", "create", "--compartment-id", compartment_id, "--vcn-id", vcn["id"],
         "--display-name", "rahulmirji-prod-edge"], "rahulmirji-prod-edge",
    )
    desired = [{"direction": "INGRESS", "protocol": "6", "source": source, "sourceType": "CIDR_BLOCK",
                "description": description, "isStateless": False,
                "tcpOptions": {"destinationPortRange": {"min": port, "max": port}}}
               for port, source, description in [(22, cidr, "SSH from deployment administrator"),
                                                (80, "0.0.0.0/0", "HTTP for HTTPS redirect and ACME"),
                                                (443, "0.0.0.0/0", "HTTPS website and webhook")]]
    desired.append({"direction": "EGRESS", "protocol": "all", "destination": "0.0.0.0/0",
                    "destinationType": "CIDR_BLOCK", "description": "Outbound updates and required APIs", "isStateless": False})
    existing = oci("network", "nsg", "rules", "list", "--nsg-id", nsg["id"], "--all") or []
    if existing:
        def signature(rule):
            tcp = rule.get("tcp-options") or rule.get("tcpOptions") or {}
            ports = tcp.get("destination-port-range") or tcp.get("destinationPortRange") or {}
            return (rule["direction"], rule["protocol"], rule.get("source"), rule.get("destination"),
                    ports.get("min"), ports.get("max"), rule.get("is-stateless", rule.get("isStateless", False)))
        if {signature(r) for r in existing} != {signature(r) for r in desired}:
            raise RuntimeError("Existing NSG rules differ from the requested rules. Review drift before changing access.")
    else:
        oci("network", "nsg", "rules", "add", "--nsg-id", nsg["id"], "--security-rules", json.dumps(desired))
    state["nsg_id"] = nsg["id"]
    subnet = ensure(
        ["network", "subnet", "list", "--compartment-id", compartment_id, "--vcn-id", vcn["id"]],
        ["network", "subnet", "create", "--compartment-id", compartment_id, "--vcn-id", vcn["id"],
         "--display-name", "rahulmirji-prod-subnet", "--cidr-block", "10.24.10.0/24", "--dns-label", "prod",
         "--route-table-id", route["id"], "--security-list-ids", json.dumps([vcn["default-security-list-id"]])],
        "rahulmirji-prod-subnet",
    )
    state["subnet_id"] = subnet["id"]
    save(state)
    images = oci("compute", "image", "list", "--compartment-id", tenancy, "--shape", "VM.Standard.A1.Flex",
                 "--operating-system", "Canonical Ubuntu", "--operating-system-version", "24.04", "--all")
    images = [i for i in images if i["lifecycle-state"] == "AVAILABLE"]
    if not images:
        raise RuntimeError("No compatible Ubuntu 24.04 platform image is available.")
    image = max(images, key=lambda i: i["time-created"])
    domains = oci("iam", "availability-domain", "list", "--compartment-id", tenancy, "--all")
    domain = domains[0]["name"]
    launch_command = ["compute", "instance", "launch", "--compartment-id", compartment_id, "--availability-domain", domain,
         "--display-name", "rahulmirji-prod-01", "--shape", "VM.Standard.A1.Flex",
         "--shape-config", json.dumps({"ocpus": 2, "memoryInGBs": args.memory_gb}),
         "--source-details", json.dumps({"sourceType": "image", "imageId": image["id"], "bootVolumeSizeInGBs": 50}),
         "--subnet-id", subnet["id"], "--nsg-ids", json.dumps([nsg["id"]]), "--assign-public-ip", "true",
         "--instance-options", json.dumps({"areLegacyImdsEndpointsDisabled": True}),
         "--metadata", json.dumps({"ssh_authorized_keys": key.with_suffix(".pub").read_text().strip(),
                                   "user_data": base64.b64encode(cloud_init(cidr).encode()).decode()})]
    try:
        instance = ensure(
            ["compute", "instance", "list", "--compartment-id", compartment_id],
            launch_command, "rahulmirji-prod-01",
        )
    except RuntimeError as error:
        state["stage"] = "vm-capacity-blocked" if "out of host capacity" in str(error).lower() else "vm-provisioning-error"
        save(state)
        raise
    if instance["shape"] != "VM.Standard.A1.Flex" or instance["shape-config"]["ocpus"] != 2 or instance["shape-config"]["memory-in-gbs"] != args.memory_gb:
        raise RuntimeError(f"The existing VM does not match the requested 2 OCPU / {args.memory_gb} GB A1 configuration.")
    if instance.get("metadata", {}).get("ssh_authorized_keys", "").strip() != key.with_suffix(".pub").read_text().strip():
        raise RuntimeError("The local SSH public key does not match the existing VM. Recover the matching key before continuing.")
    state["instance_id"] = instance["id"]
    state["image_id"] = instance["image-id"]
    save(state)
    deadline = time.monotonic() + 600
    while instance["lifecycle-state"] != "RUNNING":
        if time.monotonic() > deadline or instance["lifecycle-state"] not in {"PROVISIONING", "STARTING"}:
            raise RuntimeError(f"VM state is {instance['lifecycle-state']}; inspect it before proceeding.")
        print(f"VM state: {instance['lifecycle-state']}", flush=True)
        time.sleep(10)
        instance = oci("compute", "instance", "get", "--instance-id", instance["id"])
    vnics = oci("compute", "instance", "list-vnics", "--instance-id", instance["id"], "--all")
    primary = next(v for v in vnics if v["is-primary"])
    state["public_ip"] = primary["public-ip"]
    state["stage"] = "vm-running-awaiting-host-verification"
    save(state)
    print("VM is running. Verify cloud-init, SSH hardening, and Docker before starting the data/services stage.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError, OSError, KeyError, ValueError) as error:
        print(f"Provisioning stopped: {error}", file=sys.stderr)
        sys.exit(1)
