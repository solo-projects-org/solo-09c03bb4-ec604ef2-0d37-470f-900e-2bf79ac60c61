"""Error types shared by the parser, storage and HTTP layers."""

from __future__ import annotations

from typing import Optional


class MusicXMLError(Exception):
    """A fatal problem in the uploaded stream.

    The ``code`` is stable and machine readable.  Measures that were closed
    before the error remain valid; the caller keeps serving them.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Optional[str] = None,
        line: Optional[int] = None,
        column: Optional[int] = None,
        byte_offset: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.line = line
        self.column = column
        self.byte_offset = byte_offset

    def as_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.detail is not None:
            out["detail"] = self.detail
        if self.line is not None:
            out["line"] = self.line
        if self.column is not None:
            out["column"] = self.column
        if self.byte_offset is not None:
            out["byte_offset"] = self.byte_offset
        return out


class RequestError(Exception):
    """A client-side request problem (HTTP 4xx)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message}
