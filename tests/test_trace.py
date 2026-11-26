"""Tests for the retroactive check-impact trace ("回查") API and engine."""

import time
import uuid
from decimal import Decimal

import pytest

from app import db
from app.main import app, get_conn
from app.services import Check, evaluate_batch
from app.traceback import target_supply_centi, trace_impact


def _unique_batch(prefix="T"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _create_5_batch(client, batch_id):
    resp = client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 5, "temp_code": 50},
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 3, "temp_code": 30},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 4, "temp_code": 40},
        ],
    })
    assert resp.status_code == 201, resp.text


def _add_check(client, batch_id, sample_id, low, high, seen):
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": sample_id,
        "low_c": low,
        "high_c": high,
        "seen_version": seen,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Validation / rejection
# ---------------------------------------------------------------------------

def test_trace_rejects_unknown_batch(client):
    resp = client.get(
        "/api/batches/no-such-batch/trace",
        params={"check_id": 1, "sample_id": 2},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "batch not found"


def test_trace_rejects_check_from_other_batch(client):
    b1 = _unique_batch("TA")
    b2 = _unique_batch("TB")
    _create_5_batch(client, b1)
    _create_5_batch(client, b2)
    created = _add_check(client, b2, 2, "0.20", "0.30", 0)
    foreign_check_id = created["check_id"]

    resp = client.get(
        f"/api/batches/{b1}/trace",
        params={"check_id": foreign_check_id, "sample_id": 2},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["error"] == "check_not_found_in_batch"


def test_trace_rejects_sample_not_in_batch(client):
    bid = _unique_batch("TS")
    _create_5_batch(client, bid)
    created = _add_check(client, bid, 2, "0.20", "0.30", 0)

    resp = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": created["check_id"], "sample_id": 999},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["error"] == "sample_not_found_in_batch"


def test_trace_requires_parameters(client):
    bid = _unique_batch("TM")
    _create_5_batch(client, bid)
    resp = client.get(f"/api/batches/{bid}/trace")
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Core semantics over HTTP
# ---------------------------------------------------------------------------

def test_trace_predecessor_gives_two_sided_temperature_flip(client):
    bid = _unique_batch("TF")
    _create_5_batch(client, bid)

    # v1: correct-looking field sheet for sample 2 at the 0.1 C reading.
    _add_check(client, bid, 2, "2.40", "2.60", 0)
    # v2: the erroneous sheet (resolution misread -> 0.25 C).
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 1)
    wrong_id = wrong["check_id"]
    # v3: the wrong sheet is corrected back to the 2.5 C interval.
    _add_check(client, bid, 2, "2.40", "2.60", 2)

    resp = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong_id, "sample_id": 2},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["start_version"] == 2
    assert body["correction_version"] == 3
    assert body["end_version"] == 2
    assert body["upper_version"] == 3
    assert body["version_upper_bound"] == 3
    assert body["snapshot_version"] == 3
    assert body["version"] == 3
    assert body["from_version"] == 2 and body["to_version"] == 2
    assert body["difference_count"] == 1
    assert body["affected_version_numbers"] == [2]
    diff = body["differences"][0]
    assert diff["version"] == 2
    assert diff["sample_id"] == 2
    assert diff["actual_temperature_c"] == 0.25
    assert diff["assumed_temperature_c"] == 2.5
    assert diff["hypothetical_temperature_c"] == 2.5
    # affected_versions carries the same detail objects.
    assert body["affected_versions"] == body["differences"]


def test_trace_first_sheet_counterfactual_has_no_checks_null(client):
    bid = _unique_batch("TN")
    _create_5_batch(client, bid)
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 0)

    # Head sample 1 is actually supplied at 1.0 C; with the only check removed
    # the counterfactual is the no-checks state -> null -> difference.
    resp = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 1},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["correction_version"] is None
    assert body["start_version"] == body["end_version"] == 1
    assert body["upper_version"] == 1
    assert [(d["version"], d["actual_temperature_c"],
             d["assumed_temperature_c"]) for d in body["differences"]] == [
        (1, 1.0, None)
    ]

    # The wrong sample itself: actual 0.25 C vs no-check counterfactual null.
    resp2 = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    )
    assert [(d["actual_temperature_c"], d["assumed_temperature_c"])
            for d in resp2.json()["differences"]] == [(0.25, None)]

    # Sample 3 is pending in actuality and unsupplied in the counterfactual:
    # both sides null -> no difference listed.
    resp3 = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 3},
    )
    assert resp3.json()["differences"] == []


def test_trace_lists_versions_until_first_correction(client):
    bid = _unique_batch("TL")
    _create_5_batch(client, bid)
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 0)
    # v2 adds a check on sample 3; trace must cover it.
    _add_check(client, bid, 3, "0.25", "0.35", 1)

    before_fix = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    ).json()
    assert before_fix["correction_version"] is None
    assert before_fix["end_version"] == 2
    assert [d["version"] for d in before_fix["differences"]] == [1, 2]

    # v3 corrects the wrong sample -> range stops at v2 forever.
    _add_check(client, bid, 2, "2.40", "2.60", 2)
    after_fix = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    ).json()
    assert after_fix["correction_version"] == 3
    assert after_fix["end_version"] == 2
    assert after_fix["upper_version"] == 3
    assert [d["version"] for d in after_fix["differences"]] == [1, 2]
    # At v2 the counterfactual (only sample-3 check remains) leaves sample 2
    # inconsistent -> assumed null while actual stays 0.25 C.
    by_version = {d["version"]: d for d in after_fix["differences"]}
    assert by_version[2]["actual_temperature_c"] == 0.25
    assert by_version[2]["assumed_temperature_c"] is None


def test_trace_stopped_batch_is_null_on_actual_side(client):
    bid = _unique_batch("TX")
    _create_5_batch(client, bid)
    _add_check(client, bid, 2, "0.20", "0.30", 0)
    wrong = _add_check(client, bid, 2, "9.00", "9.50", 1)

    # Sanity: actual supply at v2 is a 409 check conflict.
    assert client.get(f"/api/batches/{bid}/supply").status_code == 409

    body = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    ).json()
    assert body["start_version"] == body["end_version"] == 2
    assert len(body["differences"]) == 1
    diff = body["differences"][0]
    assert diff["version"] == 2
    assert diff["actual_temperature_c"] is None
    assert diff["assumed_temperature_c"] == 0.25


def test_trace_snapshot_upper_bound_keeps_new_commits_out(client):
    bid = _unique_batch("TU")
    _create_5_batch(client, bid)
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 0)

    first = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 1},
    ).json()
    assert first["upper_version"] == 1
    assert first["end_version"] == 1

    # Inspectors keep submitting while the trace is being worked on.
    _add_check(client, bid, 3, "0.25", "0.35", 1)

    # The already-returned snapshot payload is unchanged and never mentions v2.
    assert first["upper_version"] == 1
    assert [d["version"] for d in first["differences"]] == [1]

    second = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 1},
    ).json()
    assert second["upper_version"] == 2
    assert second["end_version"] == 2


def test_trace_does_not_modify_checks_or_supply(client):
    bid = _unique_batch("TZ")
    _create_5_batch(client, bid)
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 0)
    _add_check(client, bid, 3, "0.25", "0.35", 1)

    supply_before = client.get(f"/api/batches/{bid}/supply").json()
    meta_before = client.get(f"/api/batches/{bid}").json()

    resp = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    )
    assert resp.status_code == 200

    supply_after = client.get(f"/api/batches/{bid}/supply").json()
    meta_after = client.get(f"/api/batches/{bid}").json()
    assert supply_before == supply_after
    assert meta_before["version"] == meta_after["version"] == 2


def test_trace_post_nested_and_alias_routes(client):
    bid = _unique_batch("TR")
    _create_5_batch(client, bid)
    wrong = _add_check(client, bid, 2, "0.20", "0.30", 0)

    get_body = client.get(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    ).json()

    post_resp = client.post(
        f"/api/batches/{bid}/trace",
        json={"check_id": wrong["check_id"], "sample_id": 2},
    )
    assert post_resp.status_code == 200
    assert post_resp.json()["differences"] == get_body["differences"]

    # IDs may also be passed as query parameters on POST with no body.
    post_qs = client.post(
        f"/api/batches/{bid}/trace",
        params={"check_id": wrong["check_id"], "sample_id": 2},
    )
    assert post_qs.status_code == 200
    assert post_qs.json()["differences"] == get_body["differences"]

    nested = client.get(
        f"/api/batches/{bid}/checks/{wrong['check_id']}/trace",
        params={"sample_id": 2},
    )
    assert nested.status_code == 200
    assert nested.json()["differences"] == get_body["differences"]

    alias = client.get(
        f"/api/batches/{bid}/impact",
        params={"check_order_id": wrong["check_id"], "sample_id": 2},
    )
    assert alias.status_code == 200
    assert alias.json()["differences"] == get_body["differences"]


# ---------------------------------------------------------------------------
# Engine edge cases
# ---------------------------------------------------------------------------

def test_zero_code_is_supplied_even_when_placements_differ():
    # Three records: only candidate is (1, 2), so force mixed placements via
    # a slightly larger batch where no check constrains anything.
    records = [(1, 10), (2, 0), (3, 30), (4, 40), (5, 50)]
    entries, passing = evaluate_batch(records, [])
    ref = next(e for e in entries if e.sample_id == 2)
    # Reference: no checks -> all segments pass; code 0 converts to 0 at both
    # resolutions, so it is available at 0.0.
    assert passing
    assert ref.status == "available" and ref.temperature_c == 0.0

    fast = target_supply_centi(
        len(records), target_index=1, target_code=0, active_modes={}
    )
    # Empty active modes means the API-level no_checks state -> unsupplied.
    assert fast is None
    # With an unrestrictive (both modes allowed) check, the engine must agree
    # with evaluate_batch and still supply 0.
    from app.traceback import Mode
    fast2 = target_supply_centi(
        len(records), 1, 0, {2: Mode(True, True)}
    )
    assert fast2 == 0


def _bruteforce_centi(records, checks, sample_id):
    if not checks:
        return None
    entries, passing = evaluate_batch(records, checks)
    if not passing:
        return None
    entry = next(e for e in entries if e.sample_id == sample_id)
    if entry.status != "available":
        return None
    return int(Decimal(str(entry.temperature_c)) * 100)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_trace_engine_matches_bruteforce_random_histories(seed):
    import random

    rng = random.Random(seed)
    for _ in range(150):
        n = rng.randint(3, 10)
        records = [
            (sid, rng.choice([0, 1, 10, 25, 30, 40, 50]))
            for sid in range(1, n + 1)
        ]
        n_versions = rng.randint(1, 20)
        checks = []
        check_id = 0
        for version in range(1, n_versions + 1):
            sid = rng.randint(1, n)
            check_id += 1
            code = dict(records)[sid]
            center = code * rng.choice([1, 10]) / 100
            width = rng.choice([0.01, 0.05, 0.2, 1.0, 5.0])
            lo = Decimal(str(round(center - width, 2)))
            hi = Decimal(str(round(center + width, 2)))
            checks.append(Check(check_id, version, sid, lo, hi))

        wrong = rng.choice(checks)
        target = rng.randint(1, n)
        upper = n_versions

        result = trace_impact(
            batch_id="b",
            records=records,
            checks=checks,
            wrong_check=wrong,
            target_sample_id=target,
            upper_version=upper,
        )

        correction = min(
            (c.version for c in checks
             if c.sample_id == wrong.sample_id and c.version > wrong.version),
            default=None,
        )
        end = correction - 1 if correction is not None else upper

        expected = []
        for version in range(wrong.version, end + 1):
            actual_checks = [c for c in checks if c.version <= version]
            assumed_checks = [
                c for c in actual_checks if c.check_id != wrong.check_id
            ]
            actual_value = _bruteforce_centi(records, actual_checks, target)
            assumed_value = _bruteforce_centi(records, assumed_checks, target)
            if actual_value != assumed_value:
                expected.append((version, actual_value, assumed_value))

        got = [
            (d.version, d.actual_centi, d.assumed_centi)
            for d in result.differences
        ]
        assert got == expected
        assert result.end_version == end
        assert result.correction_version == correction


# ---------------------------------------------------------------------------
# Scale: tens of thousands of versions, one check-stream read
# ---------------------------------------------------------------------------

def test_trace_ten_thousand_versions_is_linear_and_single_read(client):
    batch_id = _unique_batch("SCALE")
    n_records = 20
    resp = client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-scale",
        "records": [
            {"sample_id": i, "temp_code": (i * 7) % 60 - 5}
            for i in range(1, n_records + 1)
        ],
    })
    assert resp.status_code == 201, resp.text

    total_versions = 10_000
    conn = db.connect()
    wrong_id = None
    try:
        with db.transaction(conn):
            # v1: the wrong sheet on sample 1, never corrected afterwards.
            wrong_id = db.insert_check(
                conn, batch_id, 1, 1, Decimal("0.10"), Decimal("0.30")
            )
            for version in range(2, total_versions + 1):
                # All later checks touch samples 2..20, so sample 1's wrong
                # sheet is never corrected -> worst-case traced range.
                sid = 2 + (version % (n_records - 1))
                code = (sid * 7) % 60 - 5
                center = code * (1 if version % 2 else 10) / 100
                db.insert_check(
                    conn,
                    batch_id,
                    version,
                    sid,
                    Decimal(str(round(center - 0.2, 2))),
                    Decimal(str(round(center + 0.2, 2))),
                )
    finally:
        conn.close()

    statements: list[str] = []
    _real_connect = db.connect

    def override_get_conn():
        c = _real_connect()
        c.set_trace_callback(lambda sql: statements.append(sql))
        try:
            yield c
        finally:
            c.close()

    app.dependency_overrides[get_conn] = override_get_conn
    try:
        started = time.perf_counter()
        resp = client.get(
            f"/api/batches/{batch_id}/trace",
            params={"check_id": wrong_id, "sample_id": 3},
        )
        elapsed = time.perf_counter() - started
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["upper_version"] == total_versions
    assert body["end_version"] == total_versions
    assert body["start_version"] == 1

    # The check stream must be read a constant number of times, not once per
    # version: one MAX(version) and one version<=upper batch SELECT.
    check_reads = [
        sql for sql in statements
        if "from checks" in sql.lower() and sql.lstrip().upper().startswith("SELECT")
    ]
    assert len(check_reads) <= 3, check_reads

    # Generous ceiling for a 10k-version worst-case trace on a slow CI box.
    assert elapsed < 10.0, f"trace took {elapsed:.2f}s"
