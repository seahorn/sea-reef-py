"""Line-oriented text and JSONL output formatting for sea-reef."""

from __future__ import annotations

import json
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, TextIO

from sea_reef.errors import Finding

OutputFormat = Literal["text", "jsonl"]

_NAMED_ESCAPES: dict[str, str] = {
    "\\": "\\\\",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _is_format_char(ch: str) -> bool:
    return unicodedata.category(ch) == "Cf"


def _needs_base_escape(ch: str) -> bool:
    if ch in _NAMED_ESCAPES:
        return True
    code = ord(ch)
    return (
        code < 0x20
        or 0x7F <= code <= 0x9F
        or code in (0x2028, 0x2029)
        or 0xD800 <= code <= 0xDFFF
        or _is_format_char(ch)
    )


def _escape_base_text(value: str) -> str:
    parts: list[str] = []
    for ch in value:
        named = _NAMED_ESCAPES.get(ch)
        if named is not None:
            parts.append(named)
            continue
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            parts.append(f"\\x{code:02x}")
        elif code in (0x2028, 0x2029) or 0xD800 <= code <= 0xDFFF or _is_format_char(ch):
            parts.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            parts.append(ch)
    return "".join(parts)


def format_text_scalar(value: str) -> str:
    """Format one scalar token or key=value RHS per the reversible text line grammar."""
    escaped = _escape_base_text(value)
    needs_quote = not value or any(
        ch.isspace() or ch in '\\"=,[]' or _needs_base_escape(ch) for ch in value
    )
    if needs_quote:
        return '"' + escaped.replace('"', '\\"') + '"'
    return escaped


def format_text_list(items: Sequence[str]) -> str:
    """Format a sequence of string items as `[...]` with escaped scalar elements."""
    return "[" + ",".join(format_text_scalar(item) for item in items) + "]"


def encode_label_segment(segment: str) -> str:
    """Injectively escape '%' and '/' in one path-label segment."""
    return segment.replace("%", "%25").replace("/", "%2F")


def decode_label_segment(segment: str) -> str:
    """Decode one path-label segment escaped by encode_label_segment."""
    parts: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        if segment[i] == "%" and i + 2 < n:
            code = segment[i + 1 : i + 3]
            if code in ("2F", "2f"):
                parts.append("/")
                i += 3
                continue
            if code == "25":
                parts.append("%")
                i += 3
                continue
        parts.append(segment[i])
        i += 1
    return "".join(parts)


def join_label(parent: str, segment: str) -> str:
    """Join a parent path label and child role segment using '/' separator."""
    return f"{parent}/{encode_label_segment(segment)}"


def format_utc_ms(time_ms: int) -> str:
    """Format epoch milliseconds as UTC ISO-8601 (YYYY-MM-DDTHH:MM:SS.mmmZ)."""
    sec, ms = divmod(time_ms, 1000)
    try:
        dt = datetime.fromtimestamp(sec, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return f"{time_ms}ms"
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{ms:03d}Z"


def escape_text_value(value: str, *, field: bool = False) -> str:
    """Escape control, line-break, bidi, and surrogate characters for parseable text output.

    When field=True, delegates to format_text_scalar so the entire value is quoted
    whenever needed rather than opening quotes mid-token. Whole-line scalars that are
    all ASCII spaces or begin with '\"' are quoted to stay visible and injective.
    """
    if field:
        return format_text_scalar(value)
    escaped = _escape_base_text(value)
    if value and (all(ch == " " for ch in value) or value.startswith('"')):
        return '"' + escaped.replace('"', '\\"') + '"'
    return escaped


def escape_json_line(raw_json: str) -> str:
    """Escape DEL/C1 controls, Unicode line separators, surrogates, and Cf chars in JSON lines."""
    out: list[str] = []
    for ch in raw_json:
        code = ord(ch)
        if (
            0x7F <= code <= 0x9F
            or code in (0x2028, 0x2029)
            or 0xD800 <= code <= 0xDFFF
            or _is_format_char(ch)
        ):
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else json.dumps(ch)[1:-1])
        else:
            out.append(ch)
    return "".join(out)


def extract_format_from_argv(argv: Sequence[str]) -> OutputFormat:
    """Scan argv up to '--' for the last valid '--format=text|jsonl' option."""
    fmt: OutputFormat = "text"
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            break
        if arg.startswith("--format="):
            val = arg.split("=", 1)[1]
            if val == "text":
                fmt = "text"
            elif val == "jsonl":
                fmt = "jsonl"
        elif arg == "--format" and i + 1 < n:
            val = argv[i + 1]
            if val == "text":
                fmt = "text"
            elif val == "jsonl":
                fmt = "jsonl"
            i += 1
        i += 1
    return fmt


def _dump_jsonl(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return escape_json_line(raw)


class Emitter:
    """Emit structured command records and diagnostics in text or jsonl mode."""

    def __init__(
        self,
        fmt: OutputFormat = "text",
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        diag_prefix: str | None = None,
        extra_diag_fields: Mapping[str, Any] | None = None,
    ) -> None:
        self.fmt: OutputFormat = fmt
        self.stdout: TextIO = sys.stdout if stdout is None else stdout
        self.stderr: TextIO = sys.stderr if stderr is None else stderr
        self.diag_prefix: str | None = diag_prefix
        self.extra_diag_fields: dict[str, Any] = (
            dict(extra_diag_fields) if extra_diag_fields is not None else {}
        )

    def with_diag_context(
        self,
        *,
        diag_prefix: str | None = None,
        extra_diag_fields: Mapping[str, Any] | None = None,
    ) -> Emitter:
        """Return a child Emitter sharing streams/format with custom diagnostic context."""
        merged_fields = dict(self.extra_diag_fields)
        if extra_diag_fields is not None:
            merged_fields.update(extra_diag_fields)
        return Emitter(
            self.fmt,
            stdout=self.stdout,
            stderr=self.stderr,
            diag_prefix=diag_prefix if diag_prefix is not None else self.diag_prefix,
            extra_diag_fields=merged_fields,
        )

    def emit(self, kind: str, text: str, **fields: Any) -> None:
        """Emit one command output record."""
        if self.fmt == "text":
            print(text, file=self.stdout)
            return
        payload: dict[str, Any] = {"kind": kind, **fields, "text": text}
        print(_dump_jsonl(payload), file=self.stdout)

    def emit_raw_json(self, payload: dict[str, Any]) -> None:
        """Emit one raw JSON object line directly to stdout (used by export)."""
        print(_dump_jsonl(payload), file=self.stdout)

    def diag(
        self,
        level: Literal["error", "warning"],
        kind: str | None,
        message: str,
        *,
        notes: Sequence[str] = (),
        extra_fields: dict[str, Any] | None = None,
        flush_stdout: bool = True,
    ) -> None:
        """Emit an error or warning diagnostic in text (stderr) or jsonl (stdout) mode."""
        prefix = "Error" if level == "error" else "Warning"
        if self.diag_prefix:
            prefix = f"{prefix} ({self.diag_prefix})"
        first_line = f"{prefix}: {escape_text_value(message)}"
        if kind:
            first_line = f"{first_line} [{kind}]"
        note_prefix = f"  ({self.diag_prefix}) " if self.diag_prefix else "  "
        note_lines = [f"{note_prefix}{escape_text_value(note)}" for note in notes]
        text_rendering = "\n".join([first_line, *note_lines])

        if self.fmt == "text":
            if flush_stdout:
                self.stdout.flush()
            print(text_rendering, file=self.stderr)
            if not flush_stdout:
                self.stderr.flush()
            return

        payload: dict[str, Any] = {"kind": "diag", "level": level, **self.extra_diag_fields}
        if extra_fields:
            for key, val in extra_fields.items():
                if key not in ("kind", "level", "tag", "message", "notes", "text"):
                    payload.setdefault(key, val)
        if kind:
            payload["tag"] = kind
        payload["message"] = message
        if notes:
            payload["notes"] = list(notes)
        payload["text"] = text_rendering
        print(_dump_jsonl(payload), file=self.stdout)

    def emit_finding(self, finding: Finding) -> None:
        """Emit a store Finding as a diagnostic."""
        self.diag(
            finding.level,
            finding.kind,
            finding.message,
            notes=finding.notes,
            extra_fields=dict(finding.fields) if finding.fields else None,
        )

    def emit_findings(self, findings: Sequence[Finding]) -> None:
        """Emit a sequence of store Findings as diagnostics."""
        for finding in findings:
            self.emit_finding(finding)
