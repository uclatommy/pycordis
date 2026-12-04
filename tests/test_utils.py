"""Tests for `DisposableList` and call-site notes."""

import pytest

from pycordis.disposables import DisposableList

a, b, c, d = object(), object(), object(), object()


@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::iterates unshifted entries before pushed ones"
)
def test_iteration_gives_unshifted_entries_newest_first_then_pushed_entries() -> None:
    entries = DisposableList[object]()
    entries.push(a)
    entries.unshift(b)
    entries.push(c)
    entries.unshift(d)

    assert list(entries) == [d, b, a, c]
    assert len(entries) == 4


@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::disposer removes its own entry after a later push"
)
@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::disposer removes its own entry "
    "after a later unshift"
)
@pytest.mark.parametrize("add", ["push", "unshift"])
def test_disposer_removes_its_own_entry(add: str) -> None:
    entries = DisposableList[object]()
    insert = getattr(entries, add)
    dispose_a = insert(a)
    dispose_b = insert(b)

    dispose_a()
    assert list(entries) == [b]

    dispose_b()
    assert list(entries) == []


@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::delete removes the entry it was given"
)
@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::delete removes an unshifted entry"
)
@pytest.mark.parametrize("add", ["push", "unshift"])
def test_delete_removes_the_given_entry_once(add: str) -> None:
    entries = DisposableList[object]()
    entries.push(c)
    getattr(entries, add)(a)

    assert entries.delete(a) is True
    assert list(entries) == [c]
    assert entries.delete(a) is False


@pytest.mark.upstream(
    "utils.spec.ts::DisposableList::clear removes every entry and returns them in order"
)
def test_clear_returns_the_entries_in_iteration_order() -> None:
    entries = DisposableList[object]()
    dispose_a = entries.push(a)
    entries.unshift(b)

    assert entries.clear() == [b, a]
    assert list(entries) == []
    assert len(entries) == 0
    assert entries.delete(a) is False
    dispose_a()
    assert list(entries) == []
