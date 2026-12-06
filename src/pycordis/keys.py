"""Typed service keys.

A service is found by its name, a `str`. A string says nothing about the type of the
value, so a type checker cannot see that a plugin provides a value of the wrong type,
or uses the value as the wrong type. A `Key[T]` is a name that also carries the type:
`ctx.provide(key, value)` checks that `value` is a `T`, and `ctx.get(key)` gives a
`T | None`. Define a key once, next to the service, and import it where the service is
used. `ctx[key]` is not typed: use `get` where the type matters.

`Key[T]` names a service and carries the type of its value. Every pycordis function
that takes a key also takes the plain `str` name.
"""


class Key[T]:
    """The name of a service whose value has type `T`.

    Use a key in place of a `str` name so that a type checker can check the code that
    provides and reads the service (see the module description).

    A `Key` equals its name and has the hash of its name, so `Key("db")` and `"db"`
    select the same service.

    Examples:
        ```python
        >>> db = Key[dict]("db")
        >>> db == "db"
        True
        >>> {"db": 1}[db]
        1
        ```
    """

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        if not isinstance(name, str):
            raise TypeError(f"a key name must be a str, not {name!r}")
        self._name = name

    @property
    def name(self) -> str:
        """The service name."""
        return self._name

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Key):
            return self._name == other._name
        if isinstance(other, str):
            return self._name == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._name)

    def __repr__(self) -> str:
        return f"Key({self._name!r})"


type Keyable[T] = Key[T] | str
"""A service key, or its plain name."""


def key_name(key: Keyable[object]) -> str:
    """Return the service name that `key` selects.

    Raises:
        TypeError: If `key` is neither a `Key` nor a `str`.
    """
    if isinstance(key, Key):
        return key.name
    if isinstance(key, str):
        return key
    raise TypeError(f"a service key must be a Key or a str, not {key!r}")
