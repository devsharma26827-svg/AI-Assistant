"""
Strict Task State Machine & Independent Verification Engine for Cynthia AI Computer-Use.

Prevents false-success claims by enforcing observable post-action evidence before
allowing `SUCCEEDED`, and classifies incomplete/ambiguous/unobserved outcomes as
`PARTIALLY_SUCCEEDED`, `BLOCKED`, `FAILED`, or `UNVERIFIED`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import os
from pathlib import Path
from typing import Any


class TaskStatus(str, Enum):
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    PARTIALLY_SUCCEEDED = "PARTIALLY_SUCCEEDED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    UNVERIFIED = "UNVERIFIED"


TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset({
    TaskStatus.SUCCEEDED,
    TaskStatus.PARTIALLY_SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.BLOCKED,
    TaskStatus.UNVERIFIED,
})

# Phrases forbidden whenever a task did not achieve verified SUCCEEDED status.
FORBIDDEN_UNVERIFIED_PHRASES: tuple[str, ...] = (
    "done",
    "successfully completed",
    "i clicked it",
    "file created",
    "submitted",
)


@dataclass
class VerificationEvidence:
    status: TaskStatus
    summary: str
    checks: list[str] = field(default_factory=list)
    failure_reason: str = ""


@dataclass
class StepOutcome:
    step_index: int
    action: str
    target: str
    app_name: str = ""
    provider_used: str = ""
    status: TaskStatus = TaskStatus.PLANNED
    actions_attempted: list[str] = field(default_factory=list)
    verification_evidence: list[str] = field(default_factory=list)
    failure_reason: str = ""
    raw_message: str = ""


@dataclass
class TaskExecutionReport:
    task_id: str
    objective: str
    status: TaskStatus = TaskStatus.PLANNED
    steps: list[StepOutcome] = field(default_factory=list)
    provider_used: str = ""
    verification_evidence: list[str] = field(default_factory=list)
    failure_reason: str = ""
    logs: list[str] = field(default_factory=list)

    def finalize(self) -> TaskStatus:
        """
        Computes the authoritative terminal TaskStatus strictly from step outcomes.
        `SUCCEEDED` is permitted ONLY if every planned step executed cleanly AND verified.
        """
        if not self.steps:
            self.status = TaskStatus.FAILED
            self.failure_reason = self.failure_reason or "No steps executed."
            return self.status

        succeeded = [s for s in self.steps if s.status == TaskStatus.SUCCEEDED]
        blocked = [s for s in self.steps if s.status == TaskStatus.BLOCKED]
        unverified = [s for s in self.steps if s.status == TaskStatus.UNVERIFIED]
        failed = [s for s in self.steps if s.status == TaskStatus.FAILED]
        partial = [s for s in self.steps if s.status == TaskStatus.PARTIALLY_SUCCEEDED]
        incomplete = [s for s in self.steps if s.status in {TaskStatus.PLANNED, TaskStatus.RUNNING}]

        if len(succeeded) == len(self.steps) and all(bool(s.verification_evidence) for s in self.steps):
            self.status = TaskStatus.SUCCEEDED
            return self.status

        if len(succeeded) == len(self.steps):
            # Missing verification evidence must never claim SUCCEEDED
            self.status = TaskStatus.UNVERIFIED
            self.failure_reason = self.failure_reason or "One or more steps lacked independent verification evidence."
            return self.status

        if succeeded or partial:
            self.status = TaskStatus.PARTIALLY_SUCCEEDED
            if not self.failure_reason:
                reasons = [s.failure_reason for s in self.steps if s.failure_reason]
                self.failure_reason = "; ".join(reasons) if reasons else (
                    f"{len(succeeded)}/{len(self.steps)} steps verified succeeded; remaining steps incomplete."
                )
            return self.status

        if blocked and not failed:
            self.status = TaskStatus.BLOCKED
            self.failure_reason = self.failure_reason or "; ".join(s.failure_reason for s in blocked if s.failure_reason)
            return self.status

        if unverified and not failed:
            self.status = TaskStatus.UNVERIFIED
            self.failure_reason = self.failure_reason or "; ".join(s.failure_reason for s in unverified if s.failure_reason)
            return self.status

        if incomplete and not failed:
            self.status = TaskStatus.UNVERIFIED
            self.failure_reason = self.failure_reason or "Workflow stopped before completing all steps."
            return self.status

        self.status = TaskStatus.FAILED
        if not self.failure_reason:
            reasons = [s.failure_reason for s in failed if s.failure_reason]
            self.failure_reason = "; ".join(reasons) if reasons else "All steps failed."
        return self.status

    def format_summary(self) -> str:
        """Formats an honest user-facing summary obeying Phase 2 phrasing constraints."""
        final_status = self.finalize() if self.status not in TERMINAL_STATUSES else self.status
        done_count = sum(1 for s in self.steps if s.status == TaskStatus.SUCCEEDED)
        total = len(self.steps)

        if final_status == TaskStatus.SUCCEEDED:
            evidence_text = "; ".join(self.verification_evidence[:4]) or "; ".join(
                ev for s in self.steps for ev in s.verification_evidence[:1]
            )
            return (
                f"[SUCCEEDED] {self.objective or 'Desktop task'} ({done_count}/{total} steps verified). "
                f"Evidence: {evidence_text}"
            )

        if final_status == TaskStatus.PARTIALLY_SUCCEEDED:
            return (
                f"[PARTIALLY_SUCCEEDED] {done_count}/{total} steps completed and verified; task did NOT finish completely. "
                f"Reason: {self.failure_reason}"
            )

        if final_status == TaskStatus.BLOCKED:
            return (
                f"[BLOCKED] Could not safely complete task ({done_count}/{total} steps). "
                f"Reason: {self.failure_reason}"
            )

        if final_status == TaskStatus.UNVERIFIED:
            return (
                f"[UNVERIFIED] Action ran ({done_count}/{total} verified), but final result could not be independently confirmed. "
                f"Details: {self.failure_reason}"
            )

        return f"[FAILED] Task failed ({done_count}/{total} steps succeeded). Reason: {self.failure_reason}"

    def to_report_dict(self) -> dict[str, Any]:
        """Returns a sanitized structured report excluding secrets or private field values."""
        final_status = self.finalize() if self.status not in TERMINAL_STATUSES else self.status
        return {
            "task_id": self.task_id,
            "expected_outcome": self.objective,
            "actual_outcome": final_status.value,
            "provider_used": self.provider_used or "none",
            "actions_attempted": [a for s in self.steps for a in s.actions_attempted],
            "verification_evidence": self.verification_evidence or [
                ev for s in self.steps for ev in s.verification_evidence
            ],
            "passed": final_status == TaskStatus.SUCCEEDED,
            "failure_reason": self.failure_reason,
            "logs": list(self.logs),
        }


def contains_forbidden_success_phrase(text: str, status: TaskStatus) -> bool:
    """Checks whether text violates Phase 2 restriction by claiming unverified completion."""
    if status == TaskStatus.SUCCEEDED:
        return False
    lowered = f" {(text or '').lower()} "
    return any(
        f" {phrase} " in lowered or lowered.strip().startswith(phrase)
        for phrase in FORBIDDEN_UNVERIFIED_PHRASES
    )


class IndependentVerifier:
    """Performs independent filesystem, window-state, and UI-state assertions."""

    @staticmethod
    def _file_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()

    @classmethod
    def verify_file_exists(
        cls,
        file_path: str | os.PathLike[str],
        *,
        expected_content: str | None = None,
        exact: bool = True,
    ) -> VerificationEvidence:
        p = Path(file_path)
        if not p.exists():
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary=f"Expected file does not exist at '{p.name}'.",
                failure_reason=f"File missing: {p}",
            )
        if not p.is_file():
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary=f"Path '{p.name}' is not a regular file.",
                failure_reason=f"Not a file: {p}",
            )
        checks = [f"file_exists:{p.name}", f"size_bytes:{p.stat().st_size}"]
        if expected_content is not None:
            actual = p.read_text(encoding="utf-8", errors="replace")
            matched = (actual == expected_content) if exact else (expected_content in actual)
            if not matched:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"File '{p.name}' content mismatch.",
                    checks=checks,
                    failure_reason="File contents do not match expected text.",
                )
            checks.append(f"content_verified(sha256={cls._file_sha256(p)[:12]})")
        return VerificationEvidence(
            status=TaskStatus.SUCCEEDED,
            summary=f"Verified file '{p.name}' on disk.",
            checks=checks,
        )

    @classmethod
    def verify_directory_exists(cls, dir_path: str | os.PathLike[str]) -> VerificationEvidence:
        p = Path(dir_path)
        if p.exists() and p.is_dir():
            return VerificationEvidence(
                status=TaskStatus.SUCCEEDED,
                summary=f"Verified folder '{p.name}' exists.",
                checks=[f"dir_exists:{p.name}"],
            )
        return VerificationEvidence(
            status=TaskStatus.FAILED,
            summary=f"Folder '{p.name}' does not exist.",
            failure_reason=f"Directory missing: {p}",
        )

    @classmethod
    def verify_copy_and_source(
        cls,
        src_path: str | os.PathLike[str],
        dst_path: str | os.PathLike[str],
        *,
        expected_content: str | None = None,
    ) -> VerificationEvidence:
        src = Path(src_path)
        dst = Path(dst_path)
        if not src.exists() or not src.is_file():
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary="Original source file missing after copy.",
                failure_reason=f"Source missing: {src}",
            )
        if not dst.exists() or not dst.is_file():
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary="Copied destination file missing.",
                failure_reason=f"Destination missing: {dst}",
            )
        src_hash = cls._file_sha256(src)
        dst_hash = cls._file_sha256(dst)
        if src_hash != dst_hash:
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary="Copied file hash differs from source.",
                failure_reason=f"Hash mismatch ({src_hash[:8]} != {dst_hash[:8]})",
            )
        if expected_content is not None:
            actual = dst.read_text(encoding="utf-8", errors="replace")
            if actual != expected_content:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary="Copied file does not contain expected content.",
                    failure_reason="Copied content mismatch.",
                )
        return VerificationEvidence(
            status=TaskStatus.SUCCEEDED,
            summary=f"Verified copy '{dst.name}' matches unchanged source '{src.name}'.",
            checks=[f"src_intact:{src.name}", f"dst_verified:{dst.name}", f"sha256:{dst_hash[:12]}"],
        )

    @staticmethod
    def verify_window_present(
        windows: list[dict[str, Any]],
        *,
        app_name: str = "",
        window_title: str = "",
        window_id: str = "",
    ) -> VerificationEvidence:
        app_l = (app_name or "").strip().lower()
        title_l = (window_title or "").strip().lower()
        for w in windows:
            wid = str(w.get("id") or w.get("window_id") or "")
            w_app = str(w.get("app") or w.get("app_name") or "").lower()
            w_title = str(w.get("title") or w.get("name") or "").lower()
            if window_id and wid == window_id:
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified window present (id={wid}).",
                    checks=[f"window_present:{wid}"],
                )
            if (not app_l or app_l in w_app or app_l in w_title) and (not title_l or title_l in w_title or title_l in w_app):
                return VerificationEvidence(
                    status=TaskStatus.SUCCEEDED,
                    summary=f"Verified window present ('{w.get('title') or w.get('app')}').",
                    checks=[f"window_present:{wid or w_app or w_title}"],
                )
        return VerificationEvidence(
            status=TaskStatus.FAILED,
            summary="Expected window is not present in OS window list.",
            failure_reason=f"Window not found (app='{app_name}', title='{window_title}', id='{window_id}').",
        )

    @staticmethod
    def verify_window_closed(
        windows: list[dict[str, Any]],
        *,
        window_id: str = "",
        app_name: str = "",
        window_title: str = "",
    ) -> VerificationEvidence:
        for w in windows:
            wid = str(w.get("id") or w.get("window_id") or "")
            w_app = str(w.get("app") or w.get("app_name") or "").lower()
            w_title = str(w.get("title") or w.get("name") or "").lower()
            if window_id and wid == window_id:
                return VerificationEvidence(
                    status=TaskStatus.BLOCKED,
                    summary="Close sent, but target window is still open (possible save/confirmation prompt).",
                    failure_reason=f"Window id={wid} remained open after close.",
                )
            if not window_id and app_name and app_name.lower() in w_app:
                if not window_title or window_title.lower() in w_title:
                    return VerificationEvidence(
                        status=TaskStatus.BLOCKED,
                        summary=f"Window for '{app_name}' remained open after close.",
                        failure_reason=f"Window '{w.get('title')}' still open.",
                    )
        return VerificationEvidence(
            status=TaskStatus.SUCCEEDED,
            summary="Verified target window is closed.",
            checks=[f"window_closed:{window_id or window_title or app_name}"],
        )

    @staticmethod
    def verify_window_geometry(
        windows: list[dict[str, Any]],
        window_id: str,
        *,
        expected_x: int | None = None,
        expected_y: int | None = None,
        expected_width: int | None = None,
        expected_height: int | None = None,
        expected_focused: bool | None = None,
        expected_minimized: bool | None = None,
        expected_maximized: bool | None = None,
        tolerance_px: int = 12,
    ) -> VerificationEvidence:
        win = next((w for w in windows if str(w.get("id") or w.get("window_id") or "") == window_id), None)
        if win is None:
            return VerificationEvidence(
                status=TaskStatus.FAILED,
                summary=f"Window id={window_id} disappeared before verification.",
                failure_reason="Target window not found during post-action check.",
            )
        checks: list[str] = []
        bounds = win.get("bounds") if isinstance(win.get("bounds"), dict) else {}

        if expected_x is not None or expected_y is not None:
            if not bounds or "x" not in bounds or "y" not in bounds:
                return VerificationEvidence(
                    status=TaskStatus.UNVERIFIED,
                    summary="Window position changed could not be verified (bounds unavailable).",
                    failure_reason="Window bounds missing from list-windows response.",
                )
            ax, ay = int(bounds["x"]), int(bounds["y"])
            if expected_x is not None and abs(ax - expected_x) > tolerance_px:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window X={ax} != expected {expected_x}.",
                    failure_reason="Window move position mismatch.",
                )
            if expected_y is not None and abs(ay - expected_y) > tolerance_px:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window Y={ay} != expected {expected_y}.",
                    failure_reason="Window move position mismatch.",
                )
            checks.append(f"bounds_pos=({ax},{ay})")

        if expected_width is not None or expected_height is not None:
            if not bounds or "width" not in bounds or "height" not in bounds:
                return VerificationEvidence(
                    status=TaskStatus.UNVERIFIED,
                    summary="Window size change could not be verified (bounds unavailable).",
                    failure_reason="Window width/height missing from list-windows response.",
                )
            aw, ah = int(bounds["width"]), int(bounds["height"])
            if expected_width is not None and abs(aw - expected_width) > tolerance_px:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window width={aw} != expected {expected_width}.",
                    failure_reason="Window resize width mismatch.",
                )
            if expected_height is not None and abs(ah - expected_height) > tolerance_px:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window height={ah} != expected {expected_height}.",
                    failure_reason="Window resize height mismatch.",
                )
            checks.append(f"bounds_size=({aw}x{ah})")

        if expected_focused is not None:
            actual_focused = win.get("focused") if "focused" in win else win.get("is_focused")
            if actual_focused is None:
                return VerificationEvidence(
                    status=TaskStatus.UNVERIFIED,
                    summary="Window focus state unavailable for readback.",
                    failure_reason="Missing focused attribute in window list.",
                )
            if bool(actual_focused) is not expected_focused:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window focused={actual_focused} != expected {expected_focused}.",
                    failure_reason="Window focus did not change as requested.",
                )
            checks.append(f"focused={actual_focused}")

        if expected_minimized is not None:
            actual_min = win.get("minimized") if "minimized" in win else win.get("is_minimized")
            if actual_min is None:
                return VerificationEvidence(
                    status=TaskStatus.UNVERIFIED,
                    summary="Window minimized state unavailable in window list.",
                    failure_reason="Missing minimized attribute.",
                )
            if bool(actual_min) is not expected_minimized:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window minimized={actual_min} != {expected_minimized}.",
                    failure_reason="Minimize/restore state mismatch.",
                )
            checks.append(f"minimized={actual_min}")

        if expected_maximized is not None:
            actual_max = win.get("maximized") if "maximized" in win else win.get("is_maximized")
            if actual_max is None:
                return VerificationEvidence(
                    status=TaskStatus.UNVERIFIED,
                    summary="Window maximized state unavailable in window list.",
                    failure_reason="Missing maximized attribute.",
                )
            if bool(actual_max) is not expected_maximized:
                return VerificationEvidence(
                    status=TaskStatus.FAILED,
                    summary=f"Window maximized={actual_max} != {expected_maximized}.",
                    failure_reason="Maximize/restore state mismatch.",
                )
            checks.append(f"maximized={actual_max}")

        if not checks:
            return VerificationEvidence(
                status=TaskStatus.UNVERIFIED,
                summary="No verifiable window condition checked.",
                failure_reason="No post-action assertion available.",
            )

        return VerificationEvidence(
            status=TaskStatus.SUCCEEDED,
            summary="Window state verified independently.",
            checks=checks,
        )
