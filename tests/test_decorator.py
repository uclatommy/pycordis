"""The `inject` decorator on classes and on methods."""

from typing import Any

import pytest
from conftest import Recorder

from pycordis.context import Context
from pycordis.registry import inject
from pycordis.service import Service


class Foo(Service[Any]):
    def __init__(self, ctx: Context, config: object = None) -> None:
        super().__init__(ctx, "foo")


@pytest.mark.upstream("decorator.spec.ts::Decorator::@Inject on class method")
def test_a_decorated_method_runs_while_its_service_is_provided(root: Context) -> None:
    callback, dispose = Recorder(), Recorder()

    class Bar(Service[Any]):
        def __init__(self, ctx: Context, config: object = None) -> None:
            super().__init__(ctx, "bar")

        @inject("foo")
        def method(self) -> Any:
            callback()
            return dispose

    root.use(Bar)
    assert (len(callback.calls), len(dispose.calls)) == (0, 0)

    fiber = root.use(Foo)
    assert (len(callback.calls), len(dispose.calls)) == (1, 0)

    fiber.dispose()
    assert (len(callback.calls), len(dispose.calls)) == (1, 1)


@pytest.mark.parametrize("target", [42, "text", None])
def test_the_decorator_rejects_anything_but_a_class_or_a_function(target: Any) -> None:
    with pytest.raises(
        TypeError, match=r"@Inject\(\) can only be used on class or class methods"
    ):
        inject("foo")(target)
