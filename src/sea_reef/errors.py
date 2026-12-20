"""Structured errors and lint/read findings for sea-reef."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal


class ReefError(Exception):
    """Error raised when a sea-reef store operation or check fails."""

    def __init__(
        self,
        kind: str,
        message: str,
        notes: tuple[str, ...] = (),
        exit_code: int = 1,
        warnings: Sequence[Finding] = (),
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.notes = tuple(notes)
        self.exit_code = exit_code
        self.warnings = tuple(warnings)


@dataclass(frozen=True, slots=True)
class Finding:
    """A structural error or warning reported by store reads and lint."""

    level: Literal["error", "warning"]
    kind: str
    message: str
    notes: tuple[str, ...] = ()
    fields: tuple[tuple[str, Any], ...] = ()


def dedup_findings(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    """Return unique findings in first-seen order."""
    seen: set[tuple[str, str, str, tuple[str, ...], tuple[tuple[str, Any], ...]]] = set()
    unique: list[Finding] = []
    for finding in findings:
        key = (finding.level, finding.kind, finding.message, finding.notes, finding.fields)
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return tuple(unique)
