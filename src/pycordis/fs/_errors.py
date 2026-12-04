"""The error type of the file-system service."""

from typing import Literal

from pycordis.errors import CordisError

type FsErrorCode = Literal[
    "InvalidPath",
    "NoProvider",
    "NotSupported",
]


class FsError(CordisError):
    """A file-system failure of `pycordis.fs`.

    The code classifies the failure, the path names the failed location, and the
    message states the reason in words. The set of codes grows, so a caller keeps a
    default branch when it reads `code` instead of listing the values.

    Examples:
        ```python
        >>> try:
        ...     fs.resolve("notes.txt")
        ... except FsError as error:
        ...     print(error.code, error.path)
        InvalidPath notes.txt
        ```

    Attributes:
        code: The failure category. A watch raises `InvalidPath` for a relative path,
            `NoProvider` when no mount contains the path, and `NotSupported` when the
            provider that serves the path has no `watch` method.
        path: The location that the failed operation targets, or `None` when the
            failure does not name one.
    """

    def __init__(self, code: FsErrorCode, path: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path
