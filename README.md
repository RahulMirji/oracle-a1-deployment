# Oracle production infrastructure

This repository contains the allocation stage for the rahulmirji.com deployment.
It requests one Ubuntu 24.04 ARM instance in Mumbai with **2 OCPUs, 12 GB RAM,
and one 200 GB boot disk**. It uses the existing, approved Oracle network.

Cloudflare Cron dispatches this GitHub workflow about every three minutes.
GitHub Actions makes at most one allocation request per job. Jobs exit after a
capacity rejection or when the saved backoff has not elapsed. The core waits at
least 180 seconds after a rejection, and runner startup adds time, so some clock
ticks do not make an Oracle launch request. Standard hosted runners in public
repositories are free:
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
- Workflows run only on an authorized dispatch. They do not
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

Cloudflare is the production clock; this workflow has no native GitHub Cron
schedule. Its `workflow_dispatch` trigger avoids the inactivity policy for native
GitHub schedules. The clock skips busy jobs and stops dispatching when this
workflow disables itself. Clock source and operations are under
`infra/oracle/cloudflare/`.

The clock uses 480 invocations per day on Cloudflare Workers Free, without a paid
subscription. First production Cron execution used 2 ms CPU and successfully
started a GitHub job. Cloudflare configuration changes can take up to 15 minutes
to propagate:
https://developers.cloudflare.com/workers/configuration/cron-triggers/

No paid runners, artifacts, or paid storage are used. Python dependency caching
uses the repository's included cache allowance.
