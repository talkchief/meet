# meet-health: Meet health check-in to Sentry

A CronJob that checks Meet once a minute from inside the zone1 cluster and checks in to the Sentry cron
monitor **`meet-health`** (org `talkchief`, project `talkchief-meetings`; interval 1 minute, margin 2
minutes, max runtime 1 minute, environment `production`).

## Why it exists

The monitor was fed by `deploy/monitor/monitor.py`, a docker compose service on the old Meet host. When
that host (Hetzner server 118917361) became the zone1 worker `cowork-nbg1-worker2` on 2026-11-27, the
compose stack and its monitor went with it. Meet itself moved into this repository's `k8s-pods/`, but the
monitor did not. Sentry's last `ok` check-in was 2026-11-27 09:39:22 UTC, followed by about 720 missed
check-ins a day (issue TALKCHIEF-MEETINGS-M).

The old monitor's health checks assumed one host: Jicofo and the bridge on the host's loopback, the web
container on 443, and Docker log files on disk. None of these exist in the cluster. This base keeps the
same monitor and the same meaning (Meet answers and has a working video bridge), with checks that work
in Kubernetes.

## What it checks

`k8s/meet_health.py` (Python standard library only, on the upstream `python:3.13.17-alpine3.24` image
pinned by digest, the same image as meet-jvb's sidecar) runs all checks at once. Each check is retried
once after 2 s.

| Check | Request | Passes when |
| --- | --- | --- |
| `meet-haproxy` | `http://meet-haproxy/talkchief-haproxy-health` | 200: HAProxy runs and reaches at least one shard |
| `meet-shard-N-web` | `http://meet-shard-N/config.js` | 200 |
| `meet-shard-N-prosody` | `http://meet-shard-N/http-bind` (the web's BOSH proxy to Prosody) | below 500 |
| `meet-shard-N-jicofo` | `http://meet-shard-N/talkchief-shard-health` with the `X-Talkchief-Shard-Check: 1` header (Jicofo's `/stats`) | 200, and Jicofo counts at least one operational video bridge |

The video bridges' REST API listens only on their node's loopback (`meet-jvb`), so a pod sees the
bridges through Jicofo. Every bridge registers with both shards, so each shard's Jicofo should count all
of them. A count below `EXPECTED_BRIDGES` (2, meet-jvb's replicas without KEDA) is logged but does not
fail the check.

If every check passes, the job sends check-in `ok`. If any check fails, it sends `error` and exits 1, and
the failed Job keeps its log, which names the check (`failedJobsHistoryLimit: 3`). Sentry opens its
monitor issue after two failed or missed check-ins, and alerts when check-ins stop arriving altogether.

The check-in is one GET to Sentry's HTTP crons endpoint, built from the DSN:
`https://<ingest host>/api/<project id>/cron/meet-health/<public key>/?environment=production&status=ok|error`.

## Secret (owner step, once, from the operator)

The DSN is in no file in Git. Argo CD's project `cowork-zone1` refuses Secrets; zone1 Secrets are created
from the operator (talkchief_cowork `pods/overlays/hetzner/cluster/argocd/ZONE1-GITOPS.md`, "Secrets, by
design"). The DSN is the `talkchief-meetings` project's client key (Sentry: Project Settings > Client
Keys).

```sh
read -rs DSN && kubectl -n meet create secret generic meet-health-sentry --from-literal=dsn="$DSN"; unset DSN
```

The CronJob reads it with `optional: true`. Until the Secret exists, the runs check and log but send no
check-in, so the monitor stays in "missed" without any pod failing to start.

## Pieces

- `k8s/cronjob.yaml`: schedule `* * * * *` (UTC), `concurrencyPolicy: Forbid`, `backoffLimit: 0`,
  `activeDeadlineSeconds: 50`, history limits 1 and 3. The pod runs on the workers (`cowork-wk`) as
  non-root, with a read-only root file system and no API token.
- `k8s/networkpolicy.yaml`: NetworkPolicies add up, so the other pods' policies are unchanged and new ones
  add the paths this job needs:
  - out from the health pods: HAProxy 8080, the shards' web 8000, and HTTPS outside the private ranges
    for Sentry;
  - in to HAProxy (8080) and the shards (8000): from the health pods only.

  Pod selectors are used on both sides because under Cilium an ipBlock does not match a pod of this
  cluster.
- `k8s/kustomization.yaml`: composed by `overlays/cowork` and applied by Argo CD (Application
  `meet-zone1`, auto-sync). CronJob, ConfigMap and NetworkPolicy are already allowed kinds in project
  `cowork-zone1`.

## Verify after merge and sync

- `kubectl -n meet get cronjob meet-health` shows a last schedule time within the last minute.
- `kubectl -n meet logs job/<latest meet-health job>` shows every check `ok` and `check-in ok sent HTTP 202`.
- In Sentry, `talkchief-meetings` > Crons > `meet-health` > production turns OK, and issue
  TALKCHIEF-MEETINGS-M resolves after one OK check-in (recovery threshold 1).

## Not covered (old monitor features not carried over)

- TURN/STUN (coturn runs on the workers' host network in namespace `media`, Cowork's pods; reaching it
  from a pod is a separate policy question).
- Forwarding of the Meet services' error log lines to Sentry (the old monitor read Docker's log files).
- Jicofo's problem counters (ICE failures, bridges lost) as Sentry issues.
- The public path through the Hetzner load balancer and the TLS certificate (the checks stay inside the
  cluster).

## Test

`python3 scripts/test-k8s-pods.py` checks the CronJob, its Secret reference and its NetworkPolicies. It
also runs `meet_health.py` against a stand-in of HAProxy, the shards and Sentry, covering ok, one bridge
of two, no bridge, Prosody down, no shard behind HAProxy, an unreachable shard, and a missing Secret.
