"""Resume the Hi-Rez-dependent CronJobs once Hi-Rez's API answers again.

Hi-Rez's API went dark around 2026-12-14: every route, `ping` included, came
back as an Azure Application Gateway 502. The collector, the aggregate and the
Smite 1 build eval all open a Hi-Rez session before doing anything else, so each
one failed every night and left its retries behind as Error pods — eight a day.
There is nothing to do about an outage on their side except stop asking.

So the jobs that need Hi-Rez are paused by hand, by setting `suspend: true` and
marking them with the annotation below, and this runs every half hour to undo
that the first time Hi-Rez is healthy:

    kubectl -n discord patch cronjob smitele-bot-collector --type=merge -p \\
      '{"metadata":{"annotations":{"smitele.zachd/paused-for":"hirez-api"}},
        "spec":{"suspend":true}}'

Only CronJobs carrying BOTH the chart's `smitele.zachd/needs-hirez=true` label
and that annotation are touched. A CronJob suspended for any other reason —
the backfill is suspended in values — is never resumed by this.

"Healthy" is deliberately two checks. `ping` needs no credentials, so it proves
the gateway has a backend again and costs nothing. `createsession` proves the
part the jobs actually depend on — that our developer ID is still accepted —
and spends one of the day's sessions, so it only runs after ping passes and
only while something is paused. With nothing paused this makes no request to
Hi-Rez at all.

An outage is the normal state while this is useful, so "still down" exits 0:
a gate that failed every half hour would replace eight Error pods a day with
forty-eight. A non-zero exit means the gate itself is broken (the Kubernetes
API refused it), which is worth an Error pod.

Standard library only. It runs in the bot's image from a ConfigMap, so changing
it never needs an image build.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

HIREZ_BASE = "https://api.smitegame.com/smiteapi.svc"
NEEDS_LABEL = "smitele.zachd/needs-hirez"
PAUSED_ANNOTATION = "smitele.zachd/paused-for"
PAUSED_VALUE = "hirez-api"
# Written alongside the marker when pausing by hand. Cleared with it on resume
# so a resumed CronJob carries no stale note about an outage that ended.
PAUSED_AT_ANNOTATION = "smitele.zachd/paused-at"

SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
HTTP_TIMEOUT = 20

# (status, body) — the only two things either API is asked for.
Fetch = Callable[[str], Tuple[int, bytes]]


def log(message: str) -> None:
    print(f"hirez-gate: {message}", flush=True)


def http_get(url: str) -> Tuple[int, bytes]:
    """A GET that reports failure as a status rather than raising.

    The 502s this exists for arrive as HTTPError; a gateway that is fully gone
    arrives as URLError or a timeout. All of them mean "not healthy", and the
    caller should not have to know which.
    """
    request = urllib.request.Request(url, headers={"User-Agent": "smitele-hirez-gate"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return 0, str(error).encode()


def session_url(dev_id: str, auth_key: str, now: datetime.datetime) -> str:
    stamp = now.strftime("%Y%m%d%H%M%S")
    signature = hashlib.md5(
        f"{dev_id}createsession{auth_key}{stamp}".encode()
    ).hexdigest()
    return f"{HIREZ_BASE}/createsessionJson/{dev_id}/{signature}/{stamp}"


def decode(body: bytes) -> Optional[Any]:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


def probe(
    fetch: Fetch,
    dev_id: str,
    auth_key: str,
    now: Optional[datetime.datetime] = None,
) -> Tuple[bool, str]:
    """Whether Hi-Rez is usable, and a line saying why or why not."""
    status, body = fetch(f"{HIREZ_BASE}/pingJson")
    pong = decode(body)
    if status != 200 or not isinstance(pong, str) or "successful" not in pong.lower():
        return False, f"ping: HTTP {status}, {body[:80]!r}"

    now = now or datetime.datetime.now(datetime.timezone.utc)
    status, body = fetch(session_url(dev_id, auth_key, now))
    session = decode(body)
    message = session.get("ret_msg") if isinstance(session, dict) else None
    if status != 200 or message != "Approved":
        # ping can recover before sessions do, and a session refusal (a revoked
        # key, the daily cap) would fail the jobs just the same as the outage.
        return False, f"ping ok, createsession: HTTP {status}, ret_msg={message!r}"

    return True, "ping ok, createsession Approved"


def paused_by_gate(cronjob: Dict[str, Any]) -> bool:
    metadata = cronjob.get("metadata", {})
    annotations = metadata.get("annotations") or {}
    return bool(cronjob.get("spec", {}).get("suspend")) and (
        annotations.get(PAUSED_ANNOTATION) == PAUSED_VALUE
    )


RESUME_PATCH = {
    "metadata": {"annotations": {PAUSED_ANNOTATION: None, PAUSED_AT_ANNOTATION: None}},
    "spec": {"suspend": False},
}


class Kube:
    """Just enough of the Kubernetes API: list and merge-patch CronJobs."""

    def __init__(self, namespace: str, root: str = SERVICE_ACCOUNT) -> None:
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host:
            host = f"[{host}]"
        self.base = f"https://{host}:{port}/apis/batch/v1/namespaces/{namespace}/cronjobs"
        with open(os.path.join(root, "token"), encoding="utf-8") as handle:
            self.token = handle.read().strip()
        self.context = ssl.create_default_context(cafile=os.path.join(root, "ca.crt"))

    def _call(self, method: str, url: str, body: Optional[bytes] = None) -> Any:
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/json")
        if body is not None:
            request.add_header("Content-Type", "application/merge-patch+json")
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT, context=self.context) as response:
            return json.loads(response.read())

    def gated(self) -> List[Dict[str, Any]]:
        selector = urllib.parse.quote(f"{NEEDS_LABEL}=true")
        return self._call("GET", f"{self.base}?labelSelector={selector}").get("items", [])

    def resume(self, name: str) -> None:
        self._call("PATCH", f"{self.base}/{name}", json.dumps(RESUME_PATCH).encode())


def run(kube: Any, fetch: Fetch, dev_id: str, auth_key: str, dry_run: bool = False) -> int:
    paused = [c["metadata"]["name"] for c in kube.gated() if paused_by_gate(c)]
    if not paused:
        log("nothing paused for Hi-Rez; not probing")
        return 0

    healthy, why = probe(fetch, dev_id, auth_key)
    if not healthy:
        log(f"Hi-Rez still down ({why}); leaving {', '.join(paused)} paused")
        return 0

    log(f"Hi-Rez is back ({why})")
    for name in paused:
        if dry_run:
            log(f"would resume {name}")
            continue
        kube.resume(name)
        log(f"resumed {name}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="probe, but resume nothing")
    args = parser.parse_args(argv)

    namespace_file = os.path.join(SERVICE_ACCOUNT, "namespace")
    with open(namespace_file, encoding="utf-8") as handle:
        namespace = handle.read().strip()

    try:
        dev_id = os.environ["SMITELE_HIREZ_DEV_ID"]
        auth_key = os.environ["SMITELE_HIREZ_AUTH_KEY"]
    except KeyError as missing:
        log(f"{missing.args[0]} is not set")
        return 2

    return run(Kube(namespace), http_get, dev_id, auth_key, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
