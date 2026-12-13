# Cloudflare allocation clock

This small Worker starts the existing GitHub allocation workflow about every
three minutes. It makes no Oracle API calls and receives no Oracle signing key.
It skips active jobs and stops dispatching after the workflow disables itself.
The Oracle ledger remains the final guard against duplicate launches.

Use a Cloudflare Workers Free account with a free Cron slot. The clock
uses 480 invocations per day and at most three GitHub requests per tick. Confirm
the account's Workers plan before deployment; do not upgrade it. The free
Worker CPU allowance is 10 ms per invocation, so verify deployed CPU usage.

Required Worker Secrets:

- `GITHUB_DISPATCH_TOKEN`: preferably restricted to this one repository with
  Actions read/write permissions. Do not use a token belonging to another person.
- `TRIGGER_TOKEN`: a random token protecting the optional manual `/tick` endpoint.
  The production Worker has no public HTTP route; this secret is only needed if
  that endpoint is enabled for an authenticated manual check.

Pin the explicitly approved Cloudflare `account_id` in the local deployment
config. Keep the account-specific config and credential values outside Git.

The production account's Free plan was confirmed on 2026-12-13 by Cloudflare's
deployment validator, error `100328`, which explicitly reported that account as
Free. No paid plan was enabled. A validation-only configuration was rejected
before the secrets and schedule were installed; the production Worker uses its
Free plan defaults.

Wrangler's deployment-history lookup returned HTTP 403 under the available OAuth
grant. The supported multipart Script Upload API accepted the deployment. The
secret and Cron APIs also succeeded. This did not require broader permissions.
The deployment uses these API paths under the selected account:

- `PUT /workers/scripts/oracle-a1-allocation-cron`: module upload and configuration.
- `PUT /workers/scripts/oracle-a1-allocation-cron/secrets`: encrypted secret values.
- `PUT /workers/scripts/oracle-a1-allocation-cron/schedules`: `[{"cron":"*/3 * * * *"}]`.
- `GET /workers/scripts/oracle-a1-allocation-cron/schedules`: verify the clock.

Future code uploads must preserve existing secret bindings; do not replace the
binding list with only plain-text variables.

After deployment, observe a real Cron invocation and successful GitHub job.
Only then remove GitHub's native schedule. External
dispatch avoids relying on GitHub's best-effort Cron service and its 60-day
inactivity policy for native scheduled workflows.

After allocation, GitHub's workflow state becomes disabled. The clock then only
checks that state and makes no new dispatches. To remove the clock completely,
set `triggers.crons` to an empty list and deploy that config.

The core Oracle runner enforces at least 180 seconds after a rejection. A clock
tick can therefore start a job that exits without launching because the saved
backoff has not elapsed. GitHub startup and queue time also affect launch timing.

Free-plan limits:
https://developers.cloudflare.com/workers/platform/limits/

Cron behavior, including initial propagation delay:
https://developers.cloudflare.com/workers/configuration/cron-triggers/
