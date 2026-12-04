"""Tests for the effect forms, effect handles, and root disposal."""

import logging
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.fiber import EffectMeta, FiberState

Run = Callable[[Coroutine[Any, Any, Any]], Deferred[Any]]


def test_an_invalid_sync_yield_reverts_and_closes_the_iterator(root: Context) -> None:
    seq: list[str] = []

    def setup() -> Any:
        try:
            yield lambda: seq.append("inverse")
            yield 1
        finally:
            seq.append("finally")

    with pytest.raises(TypeError, match="Invalid effect"):
        root.effect(setup)

    assert seq == ["finally", "inverse"]


@pytest.mark.contract("EFF-REVERT")
def test_root_dispose_reverts_every_root_effect_and_keeps_the_root_in_use(
    root: Context,
) -> None:
    seq: list[str] = []
    states: list[FiberState] = []

    def setup() -> Any:
        yield root.effect(lambda: lambda: seq.append("child"), "child")
        yield lambda: seq.append("parent")

    def first() -> None:
        seq.append("first")
        states.append(root.fiber.state)

    root.effect(lambda: first)
    root.effect(setup, "parent")
    assert root.fiber.state is FiberState.ACTIVE

    done = root.fiber.dispose()

    assert done.done()
    assert seq == ["parent", "child", "first"]
    assert states == [FiberState.UNLOADING]
    assert root.fiber.get_effects() == []
    assert root.fiber.uid == 0
    assert root.fiber.state is FiberState.ACTIVE

    # the root is in use again, and the next disposal reverts its next effect
    root.effect(lambda: lambda: seq.append("again"))
    root.fiber.dispose()
    assert seq[-1] == "again"


def _starting(started: list[str], name: str, gate: Deferred[None]) -> Any:
    def inverse() -> Deferred[None]:
        started.append(name)
        return gate

    return inverse


def test_a_failing_inverse_is_logged_with_its_label_and_the_others_still_run(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    seq: list[str] = []

    def explode() -> None:
        raise RuntimeError("inverse failed")

    root.effect(lambda: lambda: seq.append("before"), "ok-1")
    root.effect(lambda: explode, "bad-effect")
    root.effect(lambda: lambda: seq.append("after"), "ok-2")

    with caplog.at_level(logging.ERROR, logger="pycordis.root"):
        done = root.fiber.dispose()

    assert done.done()
    assert seq == ["after", "before"]
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "bad-effect" in record.getMessage()
    assert record.exc_info is not None and record.exc_info[1] is not None
    assert str(record.exc_info[1]) == "inverse failed"


@pytest.mark.divergence("root-late-effect")
def test_an_effect_registered_during_root_disposal_stays_and_is_logged(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    def inverse() -> None:
        root.effect(lambda: None, "late")

    root.effect(lambda: inverse, "early")

    with caplog.at_level(logging.DEBUG, logger="pycordis.root"):
        root.fiber.dispose()

    assert root.fiber.get_effects() == [EffectMeta("late", [])]
    [record] = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert "late" in record.getMessage()
