"""TalkChief Meet: health check-in to the Sentry cron monitor meet-health (project talkchief-meetings).

Run once a minute by CronJob meet-health (k8s-pods/meet-health/README.md). It replaces the health half of
deploy/monitor/monitor.py, which ran beside docker compose on the old Meet host and stopped when that
host became the zone1 worker cowork-nbg1-worker2 (2026-11-27). Python standard library only, so the
pinned upstream python image runs it as it is (no pip, no image of our own).

Checks, all inside the cluster, all at once, each retried once after RETRY_DELAY seconds:

* meet-haproxy: HAProxy's own health page (/talkchief-haproxy-health on the Service's port 80). It
  answers 200 while HAProxy runs and can reach at least one shard (meet-haproxy/k8s/haproxy.cfg.template).
* per shard (SHARDS, the shard Services):
  - <shard>-web: the branded web answers (/config.js, 200);
  - <shard>-prosody: Prosody answers through the web's BOSH proxy (/http-bind, below 500);
  - <shard>-jicofo: Jicofo's /stats through the shard health page (/talkchief-shard-health, the
    header HAProxy's checks send) answers 200 and Jicofo counts at least one operational video
    bridge. The bridges' own REST API listens on their node's loopback only (meet-jvb), so this is
    how a pod sees them; every bridge registers with both shards.

All pass: one check-in with status ok; any fails: status error and exit 1 (the failed Job keeps its log,
which names the check). Sentry opens its monitor issue after two failed or missed check-ins.

Environment: SENTRY_DSN (Secret meet-health-sentry, key dsn; without it the checks run and no check-in
is sent), SENTRY_ENVIRONMENT (production), HEALTH_MONITOR (meet-health), SHARDS, HAPROXY,
EXPECTED_BRIDGES (a count below it is logged, not failed), PROBE_TIMEOUT.
"""
import concurrent.futures
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

RETRY_DELAY = 2
SHARD_CHECK_HEADER = {'X-Talkchief-Shard-Check': '1'}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def log(*parts):
    print(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), *parts, flush=True)


def split_list(value):
    return [item.strip() for item in (value or '').split(',') if item.strip()]


def fetch(url, timeout, headers=None):
    """GET url -> (HTTP status, body). Redirects are not followed; network errors raise."""
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read(65536)
    except urllib.error.HTTPError as error:
        return error.code, b''


def http_check(url, timeout, ok=lambda status: status == 200, headers=None):
    def check():
        try:
            status, _ = fetch(url, timeout, headers)
        except Exception as error:  # noqa: BLE001 - any failure is a failed check
            return False, repr(error)[:200]
        return ok(status), 'HTTP %d' % status
    return check


def jicofo_check(base, timeout, expected_bridges):
    def check():
        try:
            status, body = fetch(base + '/talkchief-shard-health', timeout, SHARD_CHECK_HEADER)
        except Exception as error:  # noqa: BLE001
            return False, repr(error)[:200]
        if status != 200:
            return False, 'HTTP %d' % status
        try:
            stats = json.loads(body)
            bridges = (stats.get('bridge_selector') or {}).get('operational_bridge_count', 0)
        except (ValueError, AttributeError):
            return False, 'no Jicofo stats in the answer'
        if not isinstance(bridges, int) or isinstance(bridges, bool):
            bridges = 0
        detail = '%d of %d video bridges operational' % (bridges, expected_bridges)
        if 1 <= bridges < expected_bridges:
            detail += ' (fewer than expected, not failed)'
        return bridges >= 1, detail
    return check


def build_checks(shards, haproxy, timeout, expected_bridges):
    """name -> check(); each check returns (ok, detail)."""
    checks = {
        'meet-haproxy': http_check('http://%s/talkchief-haproxy-health' % haproxy, timeout),
    }
    for shard in shards:
        base = 'http://%s' % shard
        checks[shard + '-web'] = http_check(base + '/config.js', timeout)
        checks[shard + '-prosody'] = http_check(base + '/http-bind', timeout, ok=lambda status: status < 500)
        checks[shard + '-jicofo'] = jicofo_check(base, timeout, expected_bridges)
    return checks


def run_with_retry(check, retry_delay, sleep):
    ok, detail = check()
    if not ok:
        sleep(retry_delay)
        ok, detail = check()
    return ok, detail


def run_checks(checks, retry_delay=RETRY_DELAY, sleep=time.sleep):
    """Runs every check at once -> [(name, ok, detail)] in the checks' order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(checks))) as pool:
        futures = dict((name, pool.submit(run_with_retry, check, retry_delay, sleep)) for name, check in checks.items())
        return [(name,) + futures[name].result() for name in checks]


def checkin_url(dsn, slug, environment, status):
    """Sentry's HTTP check-in URL from a DSN https://<key>@<host>[/<prefix>]/<project id>."""
    parts = urllib.parse.urlsplit(dsn.strip())
    path = parts.path.strip('/').split('/')
    if parts.scheme not in ('http', 'https') or not parts.username or not parts.hostname or not path[-1].isdigit():
        raise ValueError('SENTRY_DSN is not a Sentry DSN')
    host = parts.hostname + (':%d' % parts.port if parts.port else '')
    prefix = ''.join('/' + p for p in path[:-1])
    query = urllib.parse.urlencode({'environment': environment, 'status': status})
    return '%s://%s%s/api/%s/cron/%s/%s/?%s' % (parts.scheme, host, prefix, path[-1], urllib.parse.quote(slug),
                                                parts.username, query)


def send_checkin(url, timeout):
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as response:
            return 200 <= response.status < 300, 'HTTP %d' % response.status
    except urllib.error.HTTPError as error:
        return False, 'HTTP %d' % error.code
    except Exception as error:  # noqa: BLE001
        return False, repr(error)[:200]


def main(environ=os.environ):
    timeout = float(environ.get('PROBE_TIMEOUT') or 5)
    shards = split_list(environ.get('SHARDS', 'meet-shard-0,meet-shard-1'))
    expected = int(environ.get('EXPECTED_BRIDGES') or 1)
    checks = build_checks(shards, environ.get('HAPROXY') or 'meet-haproxy', timeout, expected)
    results = run_checks(checks)
    healthy = all(ok for _, ok, _ in results)
    for name, ok, detail in results:
        log('ok  ' if ok else 'FAIL', name, detail)
    status = 'ok' if healthy else 'error'
    dsn = environ.get('SENTRY_DSN', '').strip()
    if not dsn:
        log('SENTRY_DSN is empty (Secret meet-health-sentry missing): no check-in sent, status would be', status)
        return 0 if healthy else 1
    url = checkin_url(dsn, environ.get('HEALTH_MONITOR') or 'meet-health', environ.get('SENTRY_ENVIRONMENT') or 'production', status)
    sent, detail = send_checkin(url, timeout)
    log('check-in', status, 'sent' if sent else 'NOT sent', detail)
    if not sent:
        return 2
    return 0 if healthy else 1


if __name__ == '__main__':
    sys.exit(main())
