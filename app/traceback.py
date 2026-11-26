"""Retroactive impact trace ("回查") for a single erroneous check sheet.

Question answered here
----------------------
QC finds that one field check sheet (``wrong_check_id``) was wrong. Starting at
the check version where that sheet was stored, and ending immediately before the
sheet was first corrected by a later check of the *same* sample (or at a pinned
snapshot version if never corrected), compare, for one queried sample, the
supplied temperature under:

* the **actual** history; and
* a **counterfactual** history in which the wrong sheet was never submitted, so
  the wrong sheet's sample falls back to its previous check sheet (if any),
  while every other check keeps its original version.

Only versions where the two supply results differ are returned. A sample that
is not supplied at a version (pending / batch stopped by a check conflict /
no checks at all yet) has temperature ``None`` on that side.

Complexity
----------
A batch may carry tens of thousands of versions. We therefore read the check
stream exactly once and never recompute whole-batch supply per version. For the
queried sample we only need to know, per version, whether *some* passing
candidate segment contains its sorted position and whether *some* passing
segment leaves it outside. Those two existence questions are answered in O(n)
per traced version (``n <= 200`` records) directly from the active per-sample
interval constraints, without enumerating O(n^2) segments.

The O(n) existence scan is mathematically equivalent to running
``evaluate_batch`` and inspecting the target sample; the differential test
suite verifies that equivalence on randomized histories.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from .services import SCALE_HIGH, SCALE_LOW, Check


@dataclass(frozen=True)
class Mode:
    """Whether a check interval accepts the inside / outside conversion."""

    allow_inside: bool
    allow_outside: bool


@dataclass(frozen=True)
class TraceDifference:
    version: int
    actual_centi: Optional[int]
    assumed_centi: Optional[int]


@dataclass(frozen=True)
class TraceResult:
    batch_id: str
    check_id: int
    sample_id: int
    wrong_sample_id: int
    start_version: int
    end_version: int
    upper_version: int
    correction_version: Optional[int]
    differences: list[TraceDifference]

    @property
    def difference_count(self) -> int:
        return len(self.differences)


def check_modes(check: Check, temp_code: int) -> Mode:
    """Determine which resolution placements satisfy one check interval.

    Mirrors ``segment_passes`` exactly: conversion is an exact Decimal and the
    closed interval test is ``low <= value <= high``.
    """
    inside_value = Decimal(temp_code * SCALE_HIGH) / Decimal(100)
    outside_value = Decimal(temp_code * SCALE_LOW) / Decimal(100)
    return Mode(
        allow_inside=check.low_c <= inside_value <= check.high_c,
        allow_outside=check.low_c <= outside_value <= check.high_c,
    )


def target_supply_centi(
    n: int,
    target_index: int,
    target_code: int,
    active_modes: dict[int, Mode],
) -> Optional[int]:
    """Return the target sample's supplied centi-degree value at a version.

    ``active_modes`` maps *sorted record index* -> the mode of the newest check
    for that sample. Returns ``None`` when the sample is not supplied:

    * no active check at all (the API treats "no checks yet" as unsupplied);
    * no candidate segment passes (whole batch stopped);
    * passing segments yield two different conversions for the target
      (pending / inconsistent).

    A zero temperature code converts to zero under both resolutions, so mixed
    placements still supply ``0``.
    """
    if not active_modes:
        # "无核查也算未供": vacuous segment passes from the domain engine are
        # not released by the supply API in the no_checks_yet state.
        return None

    in_required_min: Optional[int] = None
    in_required_max: Optional[int] = None
    outside_required = [False] * n

    for i, mode in active_modes.items():
        if not mode.allow_inside and not mode.allow_outside:
            # This check cannot be satisfied by any placement -> conflict.
            return None
        if mode.allow_inside and not mode.allow_outside:
            if in_required_min is None or i < in_required_min:
                in_required_min = i
            if in_required_max is None or i > in_required_max:
                in_required_max = i
        elif not mode.allow_inside and mode.allow_outside:
            outside_required[i] = True
        # both allowed -> check imposes no segment constraint

    # next_out[s] = smallest outside-required index i >= s, or n if none.
    next_out = [n] * (n + 1)
    nxt = n
    for i in range(n - 1, -1, -1):
        if outside_required[i]:
            nxt = i
        next_out[i] = nxt

    any_passing = False
    has_inside = False
    has_outside = False

    # Candidate starts satisfy 1 <= start <= n - 2 (need end <= n - 1).
    for start in range(1, n - 1):
        # Every inside-required index must be >= start.
        if in_required_min is not None and start > in_required_min:
            break

        low_end = start + 1
        if in_required_max is not None:
            low_end = max(low_end, in_required_max + 1)

        high_end = n - 1  # exclusive candidate end upper bound
        q = next_out[start]
        if q < high_end:
            # The first outside-required index at/after start must stay out:
            # end <= q.
            high_end = q

        if low_end > high_end:
            continue

        any_passing = True

        # Does a feasible end place the target strictly inside [start, end)?
        if start <= target_index:
            inside_low_end = max(low_end, target_index + 1)
            if inside_low_end <= high_end:
                has_inside = True

        # Does a feasible end leave the target outside?
        if start > target_index:
            # Target lies before the segment start.
            has_outside = True
        elif low_end <= min(high_end, target_index):
            # start <= target: choosing end <= target leaves it outside.
            has_outside = True

    if not any_passing:
        return None
    if has_inside and has_outside:
        # Two resolutions among passing segments -> inconsistent -> pending,
        # unless code 0 converts identically under both resolutions.
        return 0 if target_code == 0 else None
    if has_inside:
        return target_code * SCALE_HIGH
    if has_outside:
        return target_code * SCALE_LOW
    return None  # pragma: no cover - any_passing implies one placement exists


def trace_impact(
    *,
    batch_id: str,
    records: list[tuple[int, int]],
    checks: list[Check],
    wrong_check: Check,
    target_sample_id: int,
    upper_version: int,
) -> TraceResult:
    """Compare actual vs assumed supply for one sample over the affected range.

    ``checks`` must contain every check of the batch with
    ``version <= upper_version``, ordered by ``check_id``. The wrong check must
    be part of that list and the target sample must exist in ``records``.
    """
    n = len(records)
    sample_index = {sid: idx for idx, (sid, _) in enumerate(records)}
    target_index = sample_index[target_sample_id]
    target_code = records[target_index][1]

    start_version = wrong_check.version
    wrong_sample_id = wrong_check.sample_id

    correction_version: Optional[int] = None
    for ch in checks:
        if (
            ch.sample_id == wrong_sample_id
            and ch.version > start_version
            and (correction_version is None or ch.version < correction_version)
        ):
            correction_version = ch.version

    end_version = (
        correction_version - 1
        if correction_version is not None
        else upper_version
    )
    # Defensive clamp: the range can never exceed the pinned snapshot.
    if end_version > upper_version:
        end_version = upper_version

    modes_by_check: dict[int, Mode] = {}
    for ch in checks:
        idx = sample_index.get(ch.sample_id)
        if idx is None:
            # Mirrors segment_passes(): unknown sample makes every segment fail.
            modes_by_check[ch.check_id] = Mode(False, False)
        else:
            modes_by_check[ch.check_id] = check_modes(ch, records[idx][1])

    by_version = {ch.version: ch for ch in checks}

    actual_latest: dict[int, Mode] = {}
    assumed_latest: dict[int, Mode] = {}

    # Fold all history before the wrong sheet identically into both states.
    # Checks arrive ordered by check_id, which matches ascending versions.
    for ch in checks:
        if ch.version >= start_version:
            continue
        idx = sample_index.get(ch.sample_id)
        if idx is None:
            continue
        mode = modes_by_check[ch.check_id]
        actual_latest[idx] = mode
        assumed_latest[idx] = mode

    differences: list[TraceDifference] = []

    for version in range(start_version, end_version + 1):
        row = by_version.get(version)
        if row is not None:
            idx = sample_index.get(row.sample_id)
            mode = modes_by_check[row.check_id]
            if idx is not None:
                actual_latest[idx] = mode
                # Counterfactual: the wrong sheet was never stored, so skip it
                # and keep the previous check for the wrong sample in force.
                # Every other check applies at its original version.
                if row.check_id != wrong_check.check_id:
                    assumed_latest[idx] = mode

        actual_value = target_supply_centi(
            n, target_index, target_code, actual_latest
        )
        assumed_value = target_supply_centi(
            n, target_index, target_code, assumed_latest
        )

        if actual_value != assumed_value:
            differences.append(
                TraceDifference(version, actual_value, assumed_value)
            )

    return TraceResult(
        batch_id=batch_id,
        check_id=wrong_check.check_id,
        sample_id=target_sample_id,
        wrong_sample_id=wrong_sample_id,
        start_version=start_version,
        end_version=end_version,
        upper_version=upper_version,
        correction_version=correction_version,
        differences=differences,
    )


def centi_to_temperature_c(centi: Optional[int]) -> Optional[float]:
    if centi is None:
        return None
    return float(Decimal(centi) / Decimal(100))
