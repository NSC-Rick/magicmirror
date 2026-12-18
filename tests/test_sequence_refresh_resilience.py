"""Summoning Sequences — Studio refresh resilience regression cover.

Defect: a saved sequence "disappeared and reappeared" in Studio —
any transient fetch failure set SEQS=null and blanked the panel to
'sequence data unavailable'. Contributing factors: no fetch timeout,
overlapping 2 s polls could resolve out of order, and the runtime
endpoint waited on the engine lock that the activation path holds
across director.start (subsystem calls can block).

Required: preserve last-good data on transient failure, show a stale
indicator, recover automatically, reject stale responses, keep form
edits, and distinguish empty from unavailable.
"""

import re
import threading
import time

from tests.test_speech import make_engine, rule
from tests.test_summoning_sequences import seq


# -- engine: bounded lock wait + cached view ----------------------------------

def _eng():
    return _eng_with()[0]


def _eng_with():
    rules = [rule(id="summon", phrase="bring santa",
                  experience_id=None, sequence_id="np", cooldown_s=0)]
    eng, prov, clock = make_engine(
        cfg={"activation_cooldown_s": 0,
             "inhibit_during_experience": False},
        rules=rules,
        activation=lambda e, c=None: {"outcome": "activated",
                                      "exec_id": "e-1"},
        sequences=[seq()])
    return eng, prov, clock


def test_sequences_serves_cache_under_lock_contention():
    """An activation holding the engine lock must not stall the
    management read — the bounded wait serves the last-good view."""
    eng = _eng()
    view = eng.sequences()
    assert view and view[0]["id"] == "np"
    eng._lock.acquire()                    # main thread holds the lock
    try:
        out, done = [], threading.Event()

        def reader():
            out.append(eng.sequences())
            done.set()

        t0 = time.monotonic()
        threading.Thread(target=reader, daemon=True).start()
        assert done.wait(3.0), "sequences() stalled behind the lock"
        assert time.monotonic() - t0 < 2.0
        assert out[0] and out[0][0]["id"] == "np"   # cached view
    finally:
        eng._lock.release()


def test_sequences_cache_refreshed_on_writes():
    eng = _eng()
    eng.upsert_sequence({"id": "s2", "members": ["x", "y"]})
    assert {s["id"] for s in eng._sequences_cache} == {"np", "s2"}
    eng.delete_sequence("s2")
    assert {s["id"] for s in eng._sequences_cache} == {"np"}


def test_referenced_by_updates_in_cache_on_rule_change():
    eng = _eng()
    assert eng._sequences_cache[0]["referenced_by"] == ["summon"]
    eng.delete_rule("summon")
    assert eng._sequences_cache[0]["referenced_by"] == []


# -- Studio template: resilience contract --------------------------------------

def _page(client):
    r = client.get("/interaction/")
    assert r.status_code == 200
    return r.get_data(as_text=True)


def _fn(html, name):
    m = re.search(r'(?:async )?function ' + name + r'\(.*?\n}', html,
                  re.S)
    assert m, f"{name} missing"
    return m.group(0)


def test_failed_fetch_keeps_last_good_list(client):
    """The defect itself — a failed refresh must not null the data."""
    html = _page(client)
    body = _fn(html, "refreshSequences")
    catch = body.split("catch", 1)[1]
    assert "SEQS = null" not in catch
    assert "seqStale = true" in catch


def test_stale_banner_shows_last_refresh_time(client):
    html = _page(client)
    body = _fn(html, "renderSeqList")
    assert "seqStale" in body and "seqLastOk" in body
    assert "last good" in body or "last known data" in body


def test_response_ordering_guard(client):
    """An older response must never overwrite a newer one."""
    html = _page(client)
    body = _fn(html, "refreshSequences")
    assert "seqReqGen" in body and "gen !== seqReqGen" in body


def test_overlapping_requests_prevented(client):
    html = _page(client)
    body = _fn(html, "refreshSequences")
    assert "seqReqActive" in body


def test_fetch_is_time_bounded(client):
    """A wedged device must not pin the refresh loop forever."""
    html = _page(client)
    body = _fn(html, "refreshSequences")
    assert "AbortController" in body and "abort()" in body


def test_empty_vs_unavailable_distinguished(client):
    html = _page(client)
    body = _fn(html, "renderSeqList")
    assert "no summoning sequences configured" in body     # valid []
    assert "unavailable" in body                          # failure
    assert "loading" in body                              # first paint


def test_refresh_preserves_unsaved_form_edits(client):
    """The member editor + form fields are NOT touched by refresh —
    only the list and the rule-target dropdown are rebuilt."""
    html = _page(client)
    body = _fn(html, "refreshSequences")
    assert "renderSeqMembers" not in body
    assert "seq_name'" not in body and "seq_id'" not in body
    opt = _fn(html, "rebuildRuleSeqOptions")
    # dropdown value preserved + not rebuilt while focused
    assert "sel.value = cur" in opt
    assert "activeElement" in opt


def test_diagnostics_logged_on_failure(client):
    html = _page(client)
    body = _fn(html, "refreshSequences")
    assert "console.warn" in body and "seqLastErr" in body
