"""The Hi-Rez gate: pause through an outage, resume only what it paused.

The gate lives in files/ rather than src/ because it ships in a ConfigMap, not
the image, so it is loaded here by path.
"""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "hirez_gate", os.path.join(ROOT, "files", "hirez_gate.py")
)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

GATE = "smitele-bot-hirez-gate"
HOUR = datetime.timedelta(minutes=60)
NOW = datetime.datetime(2026, 12, 22, 9, 0, 0, tzinfo=datetime.timezone.utc)
PING_OK = json.dumps(
    "Smite API (ver 13.0.0) [PATCH - 13.0] - Ping successful. Server Date:12/22/2026"
).encode()
GATEWAY_502 = b"<html><head><title>502 Bad Gateway</title></head></html>"


def cronjob(name, suspend=False, annotation=None):
    annotations = {gate.PAUSED_ANNOTATION: annotation} if annotation else {}
    return {"metadata": {"name": name, "annotations": annotations}, "spec": {"suspend": suspend}}


def paused(name):
    return cronjob(name, suspend=True, annotation=gate.PAUSED_VALUE)


class FakeKube:
    """Holds CronJobs by name and applies merge patches to them."""

    def __init__(self, items, down_since=None):
        self.objects = {c["metadata"]["name"]: c for c in items}
        gate_annotations = {gate.DOWN_SINCE_ANNOTATION: down_since} if down_since else {}
        self.objects[GATE] = {"metadata": {"name": GATE, "annotations": gate_annotations}, "spec": {}}
        self.patches = []

    def gated(self):
        return [c for name, c in self.objects.items() if name != GATE]

    def get(self, name):
        return self.objects[name]

    def patch(self, name, patch):
        self.patches.append((name, patch))
        target = self.objects[name]
        for key, value in patch.get("metadata", {}).get("annotations", {}).items():
            if value is None:
                target["metadata"]["annotations"].pop(key, None)
            else:
                target["metadata"]["annotations"][key] = value
        target["spec"].update(patch.get("spec", {}))

    def suspended(self):
        return sorted(n for n, c in self.objects.items() if c["spec"].get("suspend"))

    def down_since(self):
        return self.objects[GATE]["metadata"]["annotations"].get(gate.DOWN_SINCE_ANNOTATION)


class FakeHirez:
    """Answers ping and createsession; records every URL it was asked for."""

    def __init__(self, ping=(200, PING_OK), session=(200, {"ret_msg": "Approved"})):
        self.ping = ping
        self.session = session
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if url.endswith("/pingJson"):
            return self.ping
        status, body = self.session
        return status, json.dumps(body).encode()

    def sessions(self):
        return [u for u in self.urls if "createsession" in u]


DOWN = dict(ping=(502, GATEWAY_502))


def run(kube, hirez, now=NOW, **kwargs):
    return gate.run(kube, hirez, "1", "key", GATE, HOUR, now=now, **kwargs)


# --- healthy -----------------------------------------------------------------


def test_healthy_and_nothing_paused_costs_one_ping_and_no_writes():
    kube = FakeKube([cronjob("collector")])
    hirez = FakeHirez()

    assert run(kube, hirez) == 0
    assert hirez.urls == [f"{gate.HIREZ_BASE}/pingJson"]
    assert kube.patches == []


def test_a_successful_ping_clears_the_outage_start():
    kube = FakeKube([cronjob("collector")], down_since="2026-12-22T08:40:00Z")

    run(kube, FakeHirez())
    assert kube.down_since() is None


# --- going down --------------------------------------------------------------


def test_first_failure_records_the_start_and_pauses_nothing():
    kube = FakeKube([cronjob("collector"), cronjob("aggregate")])
    hirez = FakeHirez(**DOWN)

    assert run(kube, hirez) == 0
    assert kube.down_since() == "2026-12-22T09:00:00Z"
    assert kube.suspended() == []
    # A dead gateway must not spend a session.
    assert hirez.sessions() == []


def test_a_blip_shorter_than_the_threshold_pauses_nothing():
    kube = FakeKube([cronjob("collector")], down_since="2026-12-22T08:01:00Z")

    run(kube, FakeHirez(**DOWN))
    assert kube.suspended() == []
    assert kube.down_since() == "2026-12-22T08:01:00Z"


def test_an_outage_past_the_threshold_pauses_every_running_gated_job():
    kube = FakeKube(
        [cronjob("collector"), cronjob("aggregate"), cronjob("backfill", suspend=True)],
        down_since="2026-12-22T08:00:00Z",
    )

    assert run(kube, FakeHirez(**DOWN)) == 0
    assert kube.suspended() == ["aggregate", "backfill", "collector"]
    for name in ("collector", "aggregate"):
        assert gate.paused_by_gate(kube.objects[name])
        assert kube.objects[name]["metadata"]["annotations"][gate.PAUSED_AT_ANNOTATION] == (
            "2026-12-22T09:00:00Z"
        )
    # Suspended by someone else: not marked, so never the gate's to resume.
    assert not gate.paused_by_gate(kube.objects["backfill"])


def test_an_unreadable_outage_start_restarts_the_clock_rather_than_pausing():
    kube = FakeKube([cronjob("collector")], down_since="last tuesday")

    run(kube, FakeHirez(**DOWN))
    assert kube.suspended() == []
    assert kube.down_since() == "2026-12-22T09:00:00Z"


def test_unreachable_gateway_counts_as_down():
    assert gate.ping(FakeHirez(ping=(0, b"timed out"))) == (False, "ping: HTTP 0, b'timed out'")


def test_a_refused_session_with_ping_up_never_pauses():
    # A revoked key or the daily cap is not an outage; the jobs should fail loudly.
    kube = FakeKube([cronjob("collector")], down_since="2026-12-20T00:00:00Z")
    hirez = FakeHirez(session=(200, {"ret_msg": "Invalid Developer Id"}))

    run(kube, hirez)
    assert kube.suspended() == []


# --- coming back -------------------------------------------------------------


def test_recovery_resumes_only_what_the_gate_owns():
    kube = FakeKube(
        [
            paused("collector"),
            paused("aggregate"),
            cronjob("backfill", suspend=True),
            # Marked, but someone already resumed it.
            cronjob("buildeval", annotation=gate.PAUSED_VALUE),
        ],
        down_since="2026-12-20T00:00:00Z",
    )

    assert run(kube, FakeHirez()) == 0
    assert kube.suspended() == ["backfill"]
    assert kube.down_since() is None
    for name in ("collector", "aggregate"):
        assert kube.objects[name]["metadata"]["annotations"] == {}


def test_ping_without_sessions_stays_paused():
    kube = FakeKube([paused("collector")])
    hirez = FakeHirez(session=(200, {"ret_msg": "Invalid Developer Id", "session_id": None}))

    run(kube, hirez)
    assert kube.suspended() == ["collector"]


def test_a_full_outage_round_trip():
    kube = FakeKube([cronjob("collector"), cronjob("aggregate")])
    down, up = FakeHirez(**DOWN), FakeHirez()
    minutes = lambda m: NOW + datetime.timedelta(minutes=m)  # noqa: E731

    run(kube, down, now=minutes(0))
    run(kube, down, now=minutes(30))
    assert kube.suspended() == []
    run(kube, down, now=minutes(60))
    assert kube.suspended() == ["aggregate", "collector"]
    run(kube, down, now=minutes(90))
    run(kube, up, now=minutes(120))
    assert kube.suspended() == []
    assert kube.down_since() is None
    assert len(up.sessions()) == 1


def test_dry_run_changes_nothing():
    kube = FakeKube([cronjob("collector")], down_since="2026-12-22T07:00:00Z")
    run(kube, FakeHirez(**DOWN), dry_run=True)
    kube2 = FakeKube([paused("collector")])
    run(kube2, FakeHirez(), dry_run=True)

    assert kube.patches == [] and kube2.patches == []


# --- wire formats ------------------------------------------------------------


def test_resume_patch_unsuspends_and_clears_both_annotations():
    assert gate.RESUME_PATCH["spec"] == {"suspend": False}
    assert gate.RESUME_PATCH["metadata"]["annotations"] == {
        gate.PAUSED_ANNOTATION: None,
        gate.PAUSED_AT_ANNOTATION: None,
    }


def test_session_signature_matches_hirez_scheme():
    now = datetime.datetime(2026, 12, 22, 9, 5, 7)
    expected = hashlib.md5(b"4406createsessionSECRET20261222090507").hexdigest()

    assert gate.session_url("4406", "SECRET", now) == (
        f"{gate.HIREZ_BASE}/createsessionJson/4406/{expected}/20261222090507"
    )


@pytest.mark.parametrize("body", [b"", b"null", json.dumps("Ping failed").encode(), GATEWAY_502])
def test_ping_body_must_say_successful(body):
    assert gate.ping(FakeHirez(ping=(200, body)))[0] is False
