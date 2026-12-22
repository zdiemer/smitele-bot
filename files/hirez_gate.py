"""Pause the Hi-Rez-dependent CronJobs through a Hi-Rez outage, and resume them.

Hi-Rez's API went dark around 2026-12-14: every route, `ping` included, came
back as an Azure Application Gateway 502. The collector, the aggregate and the
Smite 1 build eval all open a Hi-Rez session before doing anything else, so each
one failed every night and left its retries behind as Error pods — eight a day.
There is nothing to do about an outage on their side except stop asking.

This runs every half hour and keeps those CronJobs' `suspend` in step with
Hi-Rez:

  * **Pause.** When `ping` has failed continuously for `pauseAfterMinutes`, it
    suspends every gated CronJob that is still running, and marks each with
    `smitele.zachd/paused-for: hirez-api`. When the outage began is kept as an
    annotation on this gate's own CronJob, since a pod remembers nothing
    between runs, and is cleared by the first ping that succeeds. A blip
    shorter than the threshold pauses nothing.

  * **Resume.** Once Hi-Rez is healthy, it unsuspends the CronJobs it marked.

Only CronJobs carrying the chart's `smitele.zachd/needs-hirez=true` label are
ever touched, and only ones carrying the gate's annotation are ever resumed. A
CronJob already suspended for some other reason is neither marked nor resumed.

A pause costs little. Every gated CronJob has a one-hour startingDeadlineSeconds,
and a CronJob unsuspended within that hour of a missed schedule starts the
missed run, so a false pause that lifts promptly costs no run at all.

To pause by hand anyway (the gate will resume it like its own):

    kubectl -n discord patch cronjob smitele-bot-collector --type=merge -p \\
      '{"metadata":{"annotations":{"smitele.zachd/paused-for":"hirez-api"}},
        "spec":{"suspend":true}}'

The two directions take different evidence. Pausing rests on `ping` alone: it
needs no credentials and costs nothing, and a failing ping means every job would
fail too. Resuming also requires `createsession` to be Approved, because ping can
recover before sessions do, and a refused developer ID would fail the jobs just
the same. That spends one of the day's sessions, so it only happens while
something is paused and only once ping passes. Healthy and with nothing paused,
the gate's whole cost is one ping per run.

Pausing never happens on a createsession refusal. That is not an outage — a
revoked key or the daily cap — and the jobs failing loudly is the right signal.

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
PAUSED_AT_ANNOTATION = "smitele.zachd/paused-at"
# On the gate's own CronJob: when ping first failed in the current outage.
DOWN_SINCE_ANNOTATION = "smitele.zachd/hirez-down-since"

DEFAULT_PAUSE_AFTER_MINUTES = 60
SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
HTTP_TIMEOUT = 20
STAMP = "%Y-%m-%dT%H:%M:%SZ"

# (status, body) — the only two things either API is asked for.
Fetch = Callable[[str], Tuple[int, bytes]]


def log(message: str) -> None:
    print(f"hirez-gate: {message}", flush=True)


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.timezone.utc).strftime(STAMP)


def parse_stamp(value: Optional[str]) -> Optional[datetime.datetime]:
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, STAMP).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        # Hand-edited or corrupt. Treat the outage as starting now rather than
        # either crashing or pausing on a time we cannot read.
        return None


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
    moment = now.strftime("%Y%m%d%H%M%S")
    signature = hashlib.md5(
        f"{dev_id}createsession{auth_key}{moment}".encode()
    ).hexdigest()
    return f"{HIREZ_BASE}/createsessionJson/{dev_id}/{signature}/{moment}"


def decode(body: bytes) -> Optional[Any]:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


def ping(fetch: Fetch) -> Tuple[bool, str]:
    status, body = fetch(f"{HIREZ_BASE}/pingJson")
    pong = decode(body)
    if status != 200 or not isinstance(pong, str) or "successful" not in pong.lower():
        return False, f"ping: HTTP {status}, {body[:80]!r}"
    return True, "ping ok"


def session_ok(
    fetch: Fetch, dev_id: str, auth_key: str, now: Optional[datetime.datetime] = None
) -> Tuple[bool, str]:
    status, body = fetch(session_url(dev_id, auth_key, now or utcnow()))
    session = decode(body)
    message = session.get("ret_msg") if isinstance(session, dict) else None
    if status != 200 or message != "Approved":
        return False, f"createsession: HTTP {status}, ret_msg={message!r}"
    return True, "createsession Approved"


def annotations(obj: Dict[str, Any]) -> Dict[str, str]:
    return obj.get("metadata", {}).get("annotations") or {}


def suspended(cronjob: Dict[str, Any]) -> bool:
    return bool(cronjob.get("spec", {}).get("suspend"))


def paused_by_gate(cronjob: Dict[str, Any]) -> bool:
    return suspended(cronjob) and annotations(cronjob).get(PAUSED_ANNOTATION) == PAUSED_VALUE


def pause_patch(now: datetime.datetime) -> Dict[str, Any]:
    return {
        "metadata": {
            "annotations": {PAUSED_ANNOTATION: PAUSED_VALUE, PAUSED_AT_ANNOTATION: stamp(now)}
        },
        "spec": {"suspend": True},
    }


RESUME_PATCH = {
    "metadata": {"annotations": {PAUSED_ANNOTATION: None, PAUSED_AT_ANNOTATION: None}},
    "spec": {"suspend": False},
}


def down_since_patch(value: Optional[str]) -> Dict[str, Any]:
    return {"metadata": {"annotations": {DOWN_SINCE_ANNOTATION: value}}}


class Kube:
    """Just enough of the Kubernetes API: list, get and merge-patch CronJobs."""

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

    def get(self, name: str) -> Dict[str, Any]:
        return self._call("GET", f"{self.base}/{name}")

    def patch(self, name: str, patch: Dict[str, Any]) -> None:
        self._call("PATCH", f"{self.base}/{name}", json.dumps(patch).encode())


def run(
    kube: Any,
    fetch: Fetch,
    dev_id: str,
    auth_key: str,
    gate_name: str,
    pause_after: datetime.timedelta,
    now: Optional[datetime.datetime] = None,
    dry_run: bool = False,
) -> int:
    now = now or utcnow()
    items = kube.gated()
    paused = [c["metadata"]["name"] for c in items if paused_by_gate(c)]
    active = [c["metadata"]["name"] for c in items if not suspended(c)]
    recorded = annotations(kube.get(gate_name)).get(DOWN_SINCE_ANNOTATION)

    def write(name: str, patch: Dict[str, Any], verb: str) -> None:
        if dry_run:
            log(f"would {verb} {name}")
            return
        kube.patch(name, patch)

    up, why = ping(fetch)

    if not up:
        since = parse_stamp(recorded)
        if since is None:
            since = now
            write(gate_name, down_since_patch(stamp(now)), "record the outage start on")
        down_for = now - since
        minutes = int(down_for.total_seconds() // 60)
        if not active:
            log(f"Hi-Rez down {minutes}m ({why}); nothing left running to pause")
        elif down_for < pause_after:
            log(
                f"Hi-Rez down {minutes}m ({why}); pausing {', '.join(active)} "
                f"at {int(pause_after.total_seconds() // 60)}m"
            )
        else:
            log(f"Hi-Rez down {minutes}m ({why}); pausing")
            for name in active:
                write(name, pause_patch(now), "pause")
                log(f"paused {name}")
        return 0

    if recorded:
        write(gate_name, down_since_patch(None), "clear the outage start on")

    if not paused:
        log(f"Hi-Rez up ({why}); nothing paused")
        return 0

    ok, session_why = session_ok(fetch, dev_id, auth_key, now)
    if not ok:
        log(f"Hi-Rez half up ({why}, {session_why}); leaving {', '.join(paused)} paused")
        return 0

    log(f"Hi-Rez is back ({why}, {session_why})")
    for name in paused:
        write(name, RESUME_PATCH, "resume")
        log(f"resumed {name}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="probe, but change nothing")
    args = parser.parse_args(argv)

    with open(os.path.join(SERVICE_ACCOUNT, "namespace"), encoding="utf-8") as handle:
        namespace = handle.read().strip()

    try:
        dev_id = os.environ["SMITELE_HIREZ_DEV_ID"]
        auth_key = os.environ["SMITELE_HIREZ_AUTH_KEY"]
        gate_name = os.environ["SMITELE_GATE_CRONJOB"]
    except KeyError as missing:
        log(f"{missing.args[0]} is not set")
        return 2
    minutes = int(os.environ.get("SMITELE_GATE_PAUSE_AFTER_MINUTES", DEFAULT_PAUSE_AFTER_MINUTES))

    return run(
        Kube(namespace),
        http_get,
        dev_id,
        auth_key,
        gate_name,
        datetime.timedelta(minutes=minutes),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
