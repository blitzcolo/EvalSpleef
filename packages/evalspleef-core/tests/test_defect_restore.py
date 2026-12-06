"""A tracker restored from a recorded snapshot observes exactly like the one it was taken from."""

from __future__ import annotations

import pytest

from evalspleef.core.defects import DefectTracker
from evalspleef.core.grade_inputs import GradingInputs

from .test_defects_feedback import make_catalog


def tracked() -> DefectTracker:
    tracker = DefectTracker(make_catalog())
    tracker.observe(1, ["R1", "R2"])
    tracker.observe(2, ["R2"])  # R1 fixed
    tracker.observe(3, ["R1", "R2"])  # R1 back: a regression, R1#3
    return tracker


def restored_from(tracker: DefectTracker) -> DefectTracker:
    """Restore through the JSON round trip a pause event stores."""
    recorded = GradingInputs("t", defects=tracker.defects, hard_gates=()).to_dict()
    return DefectTracker.restore(
        make_catalog(),
        GradingInputs.from_dict(recorded).defects,
        regressed=[d.defect_id for d in tracker.regressed_defects()],
        last_round=tracker.last_round,
    )


def test_a_restored_tracker_continues_like_the_original() -> None:
    original = tracked()
    restored = restored_from(original)

    assert restored.observe(4, ["R2"]) == original.observe(4, ["R2"])
    assert restored.to_dict() == original.to_dict()
    assert [d.defect_id for d in restored.regressed_defects()] == ["R1#3"]


def test_a_restored_tracker_keeps_the_round_order() -> None:
    restored = restored_from(tracked())

    with pytest.raises(ValueError):
        restored.observe(3, ["R2"])


def test_restoring_copies_the_defect_records() -> None:
    original = tracked()
    before = original.to_dict()
    restored = DefectTracker.restore(
        make_catalog(), original.defects, regressed=(), last_round=original.last_round
    )

    restored.observe(4, [])

    assert original.to_dict() == before
