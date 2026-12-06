"""Repository index check: are all files named by the repository's indices present.

The check works on an inventory (``files.json`` shape: ``type``, ``size``, ``sha256``,
``target`` per path) and reads only the index files from the tree. Files the indices
name are looked up in the inventory, symlinks resolved through it; no file in pool/
is opened or hashed. Together with a tree check (tree = inventory) this shows the
tree satisfies its indices.

    plan = collect(inventory, root)        # read the indices
    report = evaluate(plan, inventory)     # compare; repeat after digests are known

Formats: APT (:mod:`.apt`) and Arch (:mod:`.arch`). A tree without known indices
gives an empty report with no formats. SHA-256 is compared only where both the index
and the inventory give one (an export fills missing digests while packing; evaluate
again afterwards). Standard library only, plus the ``zstd`` tool for .zst files.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mirrorhub.indexcheck import apt, arch
from mirrorhub.indexcheck.common import Finding, Inventory, Plan, Progress, Reference, resolve

__all__ = [
    "MESSAGE_PREFIX",
    "Finding",
    "Plan",
    "Reference",
    "Report",
    "check",
    "collect",
    "evaluate",
]

# Findings kept in a summary (manifest.json, job message); the count is always complete.
SUMMARY_LINES = 200
# Start of Report.message() when something was found (job summaries are matched on it).
MESSAGE_PREFIX = "repository index check found"


@dataclass
class Report:
    """Result of an index check."""

    formats: list[str]
    indices: int
    references: int
    findings: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True if nothing was found."""
        return not self.findings

    def lines(self) -> list[str]:
        """Return every finding as a report line, sorted."""
        return [finding.line() for finding in self.findings]

    def summary(self, limit: int = SUMMARY_LINES) -> dict[str, Any]:
        """Return a JSON-friendly summary with at most limit finding lines."""
        counts: dict[str, int] = {}
        for finding in self.findings:
            counts[finding.kind] = counts.get(finding.kind, 0) + 1
        return {
            "formats": self.formats,
            "indices": self.indices,
            "references": self.references,
            "findings": len(self.findings),
            "kinds": dict(sorted(counts.items())),
            "lines": self.lines()[:limit],
        }

    def message(self, limit: int = 5) -> str:
        """Return a one-line description for a job error."""
        if self.ok:
            return "repository indices are consistent"
        shown = "; ".join(self.lines()[:limit])
        more = len(self.findings) - limit
        suffix = f"; … and {more} more" if more > 0 else ""
        return f"{MESSAGE_PREFIX} {len(self.findings)} problem(s): {shown}{suffix}"


def collect(
    inventory: Inventory,
    root: Path,
    progress: Progress | None = None,
    verified: Mapping[str, str | None] | None = None,
) -> Plan:
    """Read every known index in the inventory below root; return what they reference.

    ``verified``: APT Release paths → signed text (None: signature failed, not parsed),
    from the sender's upstream signature check; the receiver reads Release files as
    they are.
    """
    plan = Plan()
    apt.collect(inventory, root, plan, progress, verified)
    arch.collect(inventory, root, plan, progress)
    return plan


def evaluate(plan: Plan, inventory: Inventory) -> Report:
    """Compare the references of plan with the inventory."""
    findings: set[Finding] = set(plan.findings)
    for reference in plan.references:
        resolved = resolve(inventory, reference.path)
        if resolved is None:
            if reference.required:
                findings.add(Finding("missing", reference.path, reference.source))
            continue
        entry = inventory[resolved]
        if reference.size is not None and entry.get("size") != reference.size:
            findings.add(
                Finding(
                    "size",
                    reference.path,
                    reference.source,
                    f"expected {reference.size}, found {entry.get('size')}",
                )
            )
        elif reference.sha256 and entry.get("sha256") and entry["sha256"] != reference.sha256:
            findings.add(Finding("sha256", reference.path, reference.source))
    return Report(
        formats=sorted(plan.formats),
        indices=len(plan.indices),
        references=len({reference.path for reference in plan.references}),
        findings=sorted(findings),
    )


def check(inventory: Inventory, root: Path, progress: Progress | None = None) -> Report:
    """Collect and evaluate in one step."""
    return evaluate(collect(inventory, root, progress), inventory)
