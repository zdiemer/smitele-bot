"""The Hi-Rez gate: resume only what it paused, and only when Hi-Rez works.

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

PING_OK = json.dumps(
    "Smite API (ver 13.0.0) [PATCH - 13.0] - Ping successful. Server Date:12/22/2026"
).encode()
GATEWAY_502 = b"<html><head><title>502 Bad Gateway</title></head></html>"


def cronjob(name, suspend=True, annotation=gate.PAUSED_VALUE):
    annotations = {gate.PAUSED_ANNOTATION: annotation} if annotation else {}
    return {"metadata": {"name": name, "annotations": annotations}, "spec": {"suspend": suspend}}


class FakeKube:
    def __init__(self, items):
        self.items = items
        self.resumed = []

    def gated(self):
        return self.items

    def resume(self, name):
        self.resumed.append(name)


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


def test_nothing_paused_makes_no_request_to_hirez():
    hirez = FakeHirez()
    kube = FakeKube([cronjob("collector", suspend=False, annotation=None)])

    assert gate.run(kube, hirez, "1", "key") == 0
    assert hirez.urls == []
    assert kube.resumed == []


def test_outage_leaves_jobs_paused_and_exits_zero():
    hirez = FakeHirez(ping=(502, GATEWAY_502))
    kube = FakeKube([cronjob("collector"), cronjob("aggregate")])

    assert gate.run(kube, hirez, "1", "key") == 0
    assert kube.resumed == []
    # A dead gateway must not spend a session.
    assert len(hirez.urls) == 1


def test_unreachable_gateway_is_down_not_a_crash():
    hirez = FakeHirez(ping=(0, b"timed out"))
    assert gate.probe(hirez, "1", "key") == (False, "ping: HTTP 0, b'timed out'")


def test_ping_without_sessions_is_still_down():
    hirez = FakeHirez(session=(200, {"ret_msg": "Invalid Developer Id", "session_id": None}))
    kube = FakeKube([cronjob("collector")])

    gate.run(kube, hirez, "1", "key")
    assert kube.resumed == []


def test_recovery_resumes_only_what_the_gate_owns():
    kube = FakeKube(
        [
            cronjob("collector"),
            cronjob("aggregate"),
            # Suspended for some other reason: not the gate's to undo.
            cronjob("backfill", annotation=None),
            # Marked, but someone already resumed it.
            cronjob("buildeval", suspend=False),
        ]
    )

    assert gate.run(kube, FakeHirez(), "1", "key") == 0
    assert kube.resumed == ["collector", "aggregate"]


def test_dry_run_resumes_nothing():
    kube = FakeKube([cronjob("collector")])
    gate.run(kube, FakeHirez(), "1", "key", dry_run=True)
    assert kube.resumed == []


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
    assert gate.probe(FakeHirez(ping=(200, body)), "1", "key")[0] is False
