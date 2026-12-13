# Oracle production infrastructure

This repository contains the allocation stage for the rahulmirji.com deployment.
It requests one Ubuntu 24.04 ARM instance in Mumbai with **2 OCPUs, 12 GB RAM,
and one 200 GB boot disk**. It uses the existing, approved Oracle network.

GitHub Actions makes at most one allocation request per scheduled job, about every
five minutes. Jobs exit after each capacity rejection; they do not hold a sleeping
runner. Standard hosted runners in public repositories are free:
https://docs.github.com/en/actions/concepts/billing-and-usage

## State, credentials, and duplicate prevention

- OCI API signing credentials and notification identifiers are GitHub Actions
  repository Secrets. The VM's private SSH key is not uploaded.
- The canonical ledger stays in the existing private Oracle Object Storage
  bucket. Conditional writes fence concurrent workers before a launch.
- Every attempt checks existing instances, unused A1 allowance, all live boot
  and block disks, and network ownership. The requested 200 GB must fit entirely
  within the free 200 GB storage allowance.
- Only explicit host-capacity rejections and HTTP 429 permit another attempt.
  Timeouts or uncertain launch responses stop for inspection.
- Workflows run only on the schedule or an owner's manual dispatch. They do not
  run on pull requests. Public logs omit instance IDs and the administrator IP.

## Email and automatic stop

On acceptance, the runner atomically records the instance ID before sending an
email through the already confirmed Oracle Notifications subscription. It then
disables its own workflow using the short-lived GitHub job token.

If email delivery fails, later jobs retry the email without another VM launch.
An acknowledged email is deduplicated; an ambiguous publish timeout can repeat
the email. Allocation does not repeat. A terminal error sends a stopped-run alert
and disables the workflow after email acceptance.

Allocation confirmation means Oracle accepted the instance. SSH verification and
application deployment remain separate steps.

## Operation

In Actions, dispatch **Allocate Oracle production VM** with `mode=check` to run
read-only Oracle preflight and verify the job token can disable the schedule.
That check intentionally disables this workflow. Enable it again before starting
`mode=run`. Check mode does not launch or change the Oracle ledger.

Required Secrets: `ORACLE_AUTH_JSON`, `ORACLE_SSH_PUBLIC_KEY`,
`ORACLE_STATE_NAMESPACE`, `ORACLE_ALERT_TOPIC_ID`,
`ORACLE_ALERT_SUBSCRIPTION_ID`, `ORACLE_ALERT_ENDPOINT`.

To pause, disable the workflow in Actions. Do not clear a pending launch or
terminal ledger without inspecting Oracle inventory first.

GitHub schedules can be delayed or dropped under load. Public repository
schedules also disable after 60 days without repository activity; they then
require an owner to re-enable them. This is not a guaranteed perpetual service:
https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule

No paid runners, artifacts, or paid storage are used. Python dependency caching
uses the repository's included cache allowance.
