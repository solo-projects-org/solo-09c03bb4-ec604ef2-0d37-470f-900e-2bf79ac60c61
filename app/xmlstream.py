"""A small, deterministic incremental XML tokenizer.

Python's expat wrapper defers end-element callbacks when a chunk happens to
end exactly at a tag boundary, which would make a measure unplayable until
the next chunk arrives.  For this service the precise moment a ``</measure>``
is consumed matters, so the outer document is scanned here instead.  Each
completed measure is handed to the measure parser as a standalone fragment.

Only the token classes MusicXML needs are recognised; anything exotic is a
well-defined error rather than a guess.
"""

from __future__ import annotations

import re
from typing import List, Optional

from .errors import MusicXMLError

_NAME_RE = re.compile(r"^[A-Za-z_:][A-Za-z0-9_.:-]*$")
_ATTR_RE = re.compile(
    r"""([A-Za-z_:][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)


class Tag:
    __slots__ = ("name", "raw", "attrs", "self_closing")

    def __init__(self, name: str, raw: str, attrs: dict, self_closing: bool) -> None:
        self.name = name
        self.raw = raw
        self.attrs = attrs
        self.self_closing = self_closing


class Tokenizer:
    """Feeds text tokens to a handler; never holds more than one chunk extra.

    Handler methods: ``start(Tag)``, ``end(name)``, ``text(str)``,
    ``comment(raw)``, ``cdata(raw)``, ``pi(raw)``, ``declaration(raw)``.
    """

    COMPACT_AT = 64 * 1024
    MAX_TOKEN = 1024 * 1024

    def __init__(self, handler) -> None:
        # ``handler`` is a callable ``handler(kind, payload)``.
        self.handler = _Dispatcher(handler)
        self.buf = ""
        self.pos = 0

    # -- public --------------------------------------------------------
    def feed(self, text: str) -> None:
        if not text:
            return
        self.buf += text
        self._run(final=False)

    def finish(self) -> None:
        self._run(final=True)

    # -- internals -----------------------------------------------------
    def _truncated(self, what: str) -> MusicXMLError:
        return MusicXMLError(
            "truncated", "upload ended in the middle of %s" % what
        )

    def _too_large(self) -> MusicXMLError:
        return MusicXMLError(
            "token_too_large",
            "a single XML token exceeds the %d byte limit" % self.MAX_TOKEN,
        )

    def _run(self, final: bool) -> None:
        buf = self.buf
        pos = self.pos
        n = len(buf)
        while True:
            i = buf.find("<", pos)
            if i < 0:
                if pos < n:
                    self.handler.text(buf[pos:n])
                pos = n
                break
            if i > pos:
                self.handler.text(buf[pos:i])
                pos = i

            if buf.startswith("<!--", i):
                j = buf.find("-->", i + 4)
                if j < 0:
                    if n - i > self.MAX_TOKEN:
                        raise self._too_large()
                    if final:
                        raise self._truncated("a comment")
                    break
                self.handler.comment(buf[i:j + 3])
                pos = j + 3
                continue

            if buf.startswith("<![CDATA[", i):
                j = buf.find("]]>", i + 9)
                if j < 0:
                    if n - i > self.MAX_TOKEN:
                        raise self._too_large()
                    if final:
                        raise self._truncated("a CDATA section")
                    break
                self.handler.cdata(buf[i:j + 3])
                pos = j + 3
                continue

            if buf.startswith("<!", i):
                j = _scan_declaration(buf, i)
                if j < 0:
                    if n - i > self.MAX_TOKEN:
                        raise self._too_large()
                    if final:
                        raise self._truncated("a declaration")
                    break
                self.handler.declaration(buf[i:j + 1])
                pos = j + 1
                continue

            if buf.startswith("<?", i):
                j = buf.find("?>", i + 2)
                if j < 0:
                    if n - i > self.MAX_TOKEN:
                        raise self._too_large()
                    if final:
                        raise self._truncated("a processing instruction")
                    break
                self.handler.pi(buf[i:j + 2])
                pos = j + 2
                continue

            if buf.startswith("</", i):
                j = buf.find(">", i + 2)
                if j < 0:
                    if n - i > self.MAX_TOKEN:
                        raise self._too_large()
                    if final:
                        raise self._truncated("an end tag")
                    break
                name = buf[i + 2:j].strip()
                if not _NAME_RE.match(name):
                    raise MusicXMLError(
                        "xml_error", "invalid end tag name </%s>" % name
                    )
                self.handler.end(name)
                pos = j + 1
                continue

            end = _scan_start_tag(buf, i)
            if end < 0:
                if n - i > self.MAX_TOKEN:
                    raise self._too_large()
                if final:
                    raise self._truncated("a start tag")
                break
            raw = buf[i:end + 1]
            self.handler.start(_make_tag(raw))
            pos = end + 1

        self.pos = pos
        if pos >= self.COMPACT_AT:
            self.buf = buf[pos:]
            self.pos = 0


class _Dispatcher:
    __slots__ = ("fn",)

    def __init__(self, fn) -> None:
        self.fn = fn

    def start(self, tag) -> None:
        self.fn("start", tag)

    def end(self, name: str) -> None:
        self.fn("end", name)

    def text(self, text: str) -> None:
        self.fn("text", text)

    def comment(self, raw: str) -> None:
        self.fn("comment", raw)

    def cdata(self, raw: str) -> None:
        self.fn("cdata", raw)

    def pi(self, raw: str) -> None:
        self.fn("pi", raw)

    def declaration(self, raw: str) -> None:
        self.fn("declaration", raw)


def _scan_start_tag(buf: str, start: int) -> int:
    """Return the index of the '>' closing a start tag, or -1."""
    quote = ""
    i = start + 1
    n = len(buf)
    while i < n:
        ch = buf[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == ">":
            return i
        elif ch == "<":
            # A '<' inside a tag is never legal XML.
            raise MusicXMLError(
                "xml_error", "unexpected '<' inside a tag", byte_offset=start
            )
        i += 1
    return -1


def _scan_declaration(buf: str, start: int) -> int:
    """Return the '>' ending a <!...> declaration, honouring [ ... ]."""
    depth = 0
    quote = ""
    i = start + 2
    n = len(buf)
    while i < n:
        ch = buf[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == ">" and depth <= 0:
            return i
        i += 1
    return -1


def _make_tag(raw: str) -> Tag:
    body = raw[1:-1]
    self_closing = body.rstrip().endswith("/")
    if self_closing:
        body = body.rstrip()[:-1]
    match = re.match(r"\s*([A-Za-z_:][A-Za-z0-9_.:-]*)", body)
    if not match:
        raise MusicXMLError("xml_error", "invalid start tag %r" % raw[:80])
    name = match.group(1)
    attrs = {}
    last = match.end()
    for m in _ATTR_RE.finditer(body, match.end()):
        gap = body[last:m.start()]
        if gap.strip():
            raise MusicXMLError("xml_error", "malformed attributes in %r" % raw[:80])
        key = m.group(1)
        if key in attrs:
            raise MusicXMLError(
                "xml_error", "duplicate attribute %r in %r" % (key, raw[:80])
            )
        attrs[key] = m.group(2) if m.group(2) is not None else m.group(3)
        last = m.end()
    if body[last:].strip():
        raise MusicXMLError("xml_error", "malformed attributes in %r" % raw[:80])
    return Tag(name, raw, attrs, self_closing)


def check_text_entities(text: str) -> None:
    """A bare '&' outside a measure is still a well-formedness error."""
    i = text.find("&")
    while i >= 0:
        semi = text.find(";", i + 1)
        if semi < 0 or semi - i > 32:
            raise MusicXMLError("xml_error", "invalid entity reference in text")
        ref = text[i + 1:semi]
        if not (
            ref in ("amp", "lt", "gt", "quot", "apos")
            or (ref.startswith("#x") and re.match(r"^#x[0-9A-Fa-f]+$", ref))
            or (ref[:1] == "#" and ref[1:].isdigit())
        ):
            raise MusicXMLError(
                "xml_error", "unknown entity reference &%s;" % ref
            )
        i = text.find("&", semi + 1)
