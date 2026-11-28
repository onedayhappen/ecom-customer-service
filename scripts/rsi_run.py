# 文件说明：RSI 主循环，串起守卫、基线、归因、提案、校验、配对判定与 test 验收。
"""Run the RSI loop over the dev split.

The loop never promotes a candidate by itself. It produces a decision document
that a human reads; adoption is a separate, deliberate act. Everything expensive
(one scenario run per package) happens in a child process, because the tool
schema is built once at import time and therefore one process can only ever
observe one package.

Exit codes: 0 finished, 1 finished with at least one rejected round, 2 aborted,
3 waiting for a manual answer. With ``--static-only`` the round stops at the
static gate: 0 means a candidate is ready for human review, 1 means the gate
rejected it.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rsi import attribute, evidence, guard, meta, package, validate  # noqa: E402
from app.rsi.journal import Journal, JournalError, replay  # noqa: E402
from app.rsi.registry import SEATS, allowed_assets  # noqa: E402
from app.evaluation.agent.contracts import digest as json_digest  # noqa: E402
from app.rsi.selection import case_key, decide, evaluation_errors, is_invalid, is_pass  # noqa: E402
from app import model_transport  # noqa: E402
from app.model_transport import AwaitingResponse  # noqa: E402
from app.rsi.tuner import propose  # noqa: E402
from scripts import rsi_static_eval  # noqa: E402

DEFAULT_SPLITS = ROOT / "rsi/datasets/splits.json"
DEFAULT_RUNS = ROOT / "rsi/runs"
RUNNER = ROOT / "scripts/run_customer_scenarios.py"
MAX_CONSECUTIVE_REJECTS = 3


class Abort(RuntimeError):
    """A condition that invalidates the whole run."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def collect_reports(root):
    """Keep one report per case/repetition; a retry supersedes a failed attempt."""
    reports = {}
    root = Path(root)
    for path in sorted(root.glob("**/report.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        if not document.get("case_id"):
            document["case_id"] = path.parent.name.split("-")[0]
        document["_path"] = str(path)
        relative = path.relative_to(root)
        repetition = relative.parts[0] if relative.parts[0].startswith("rep-") else None
        key = (repetition, case_key(document)) if repetition else (None, str(path))
        # The newest attempt can also invalidate a stale successful report.
        rank = (path.stat().st_mtime_ns, str(path))
        if key not in reports or rank > reports[key][0]:
            reports[key] = (rank, document)
    return [item[1] for item in reports.values()]


def pass_rate(reports):
    """Per-case pass rate averaged over cases, counting repetitions inside."""
    groups = {}
    for report in reports:
        if is_invalid(report) or evaluation_errors(report):
            continue
        groups.setdefault(case_key(report), []).append(report)
    if not groups:
        return None
    rates = [sum(1 for item in items if is_pass(item)) / len(items) for items in groups.values()]
    return sum(rates) / len(rates)


def load_capture(report):
    """Return the first capture recorded next to a report, if any."""
    path = Path(report.get("_path", "")).with_name("captures.json")
    if not path.is_file():
        return None
    try:
        captures = json.loads(path.read_text(encoding="utf-8")).get("captures") or []
    except (OSError, ValueError):
        return None
    return captures[0] if captures else None


def build_evidence(cases, reports, allowed_seats):
    """Attribute failures and project them, one case at a time.

    A case may contribute several failing repetitions. Picking the first one is
    wrong when a later repetition carries a signal the first lacks: the case did
    fail, and the strongest available explanation is the one worth showing the
    Tuner. Keeping the first would discard exactly the attributable run and leave
    the case looking unattributable.
    """
    chosen, skipped = {}, []
    for report in reports:
        if is_invalid(report) or evaluation_errors(report) or is_pass(report):
            continue
        key = case_key(report)
        case = cases.get(key)
        capture = load_capture(report)
        if case is None or capture is None:
            skipped.append({"case_id": key, "reason": "capture_missing"})
            continue
        # A judged failure whose capture never started is not a policy failure at
        # all: the agent never ran, so there is no behaviour to attribute. It must
        # be skipped rather than classified, and it must not abort the round.
        if capture.get("started") is not True:
            skipped.append({"case_id": key, "reason": "capture_not_started"})
            continue
        attribution = attribute.classify(case, report, capture)
        current = chosen.get(key)
        if current is None or (current[1]["seat"] == "unknown" and attribution["seat"] != "unknown"):
            chosen[key] = (report, attribution, capture, case)

    attributions, projections = [], []
    for key, (report, attribution, capture, case) in chosen.items():
        attributions.append(attribution)
        try:
            projections.append(
                evidence.project(case, report, capture, allowed_seats=allowed_seats, attribution=attribution)
            )
        except evidence.EvidenceLeak as error:
            skipped.append({"case_id": key, "reason": "evidence_leak", "hits": error.hits})
    merged = evidence.merge(projections, allowed_seats=allowed_seats) if projections else {
        "schema": evidence.SCHEMA,
        "seat_candidates": [],
        "cases": [],
    }
    return attributions, merged, skipped


def assemble(assets, patches, *, allowed_seats, ground_truths):
    """Validate patches serially against the text each one actually edits."""
    staged = dict(assets)
    applied, rejected = [], []
    for patch in patches:
        result = validate.check(
            patch,
            staged,
            allowed_seats=allowed_seats,
            ground_truths=ground_truths,
            round_patch_count=len(patches),
        )
        if not result["ok"]:
            rejected.append({"patch": patch, "reasons": result["reasons"]})
            continue
        staged[patch["target"]] = validate.apply(patch, staged)
        applied.append(patch)
    return staged, applied, rejected


def _trailing_rejects(decisions):
    """Count how many of the most recent rounds were rejected."""
    count = 0
    for decision in reversed(decisions):
        if decision.get("accepted"):
            break
        count += 1
    return count


class CaseRunner:
    """Execute a package over a case list in a child process per repetition."""

    def __init__(self, python=None, script=None, env=None, transport="api", *, business_date=None, deadline=None):
        self.python = python or sys.executable
        self.script = str(script or RUNNER)
        self.env = dict(env or {})
        self.transport = transport
        self.business_date = business_date
        self.deadline = deadline

    def __call__(self, package_dir, case_ids, out_dir, repetitions):
        out_dir = Path(out_dir)
        if not case_ids:
            return []
        env = dict(os.environ, **self.env)
        env.pop("RSI_PACKAGE_ROOT", None)
        expected_package = package.digest(package.read(package_dir)[0]) if package_dir is not None and (Path(package_dir) / "package.json").is_file() else package.digest({})
        out_dir.mkdir(parents=True, exist_ok=True)
        for repetition in range(1, repetitions + 1):
            target = out_dir / f"rep-{repetition:02d}"
            command = [
                self.python,
                self.script,
                "--ids",
                *case_ids,
                "--output",
                str(target),
                "--resume",
                "--transport",
                self.transport,
            ]
            if package_dir is not None:
                command += ["--package-root", str(package_dir)]
            if self.business_date:
                command += ["--business-date", self.business_date]
            remaining = None if self.deadline is None else self.deadline - time.time()
            if remaining is not None and remaining <= 0:
                raise Abort("deadline_exceeded")
            try:
                completed = subprocess.run(
                    command, cwd=str(ROOT), env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=remaining,
                )
            except subprocess.TimeoutExpired as error:
                raise Abort("deadline_exceeded") from error
            if completed.returncode != 0:
                raise Abort(f"runner_exit_{completed.returncode}")
            if '"event": "environment_unavailable"' in completed.stdout:
                raise Abort("environment_unavailable")
        reports = collect_reports(out_dir)
        for report in reports:
            if not is_invalid(report) and report.get("package_digest") != expected_package:
                raise Abort("runner_package_digest_mismatch")
        return reports


def _deadline(value):
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return datetime.fromisoformat(value).timestamp()
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("deadline_seconds_invalid")
    return time.time() + seconds


class Loop:
    def __init__(
        self,
        *,
        journal,
        paths,
        cases,
        splits,
        seats,
        repetitions,
        rounds,
        runner,
        proposer,
        model,
        deadline=None,
        partial=False,
        dry_run=False,
        static_only=False,
        static_evidence=None,
        static_evidence_path=None,
        resume=None,
        dev_ids=None,
        skip_test=False,
    ):
        self.journal = journal
        self.paths = paths
        self.cases = cases
        self.splits = splits
        self.dev_ids = list(splits["dev"] if dev_ids is None else dev_ids)
        self.skip_test = skip_test
        self.seats = tuple(seats)
        self.repetitions = repetitions
        self.rounds = rounds
        self.runner = runner
        self.proposer = proposer
        self.model = model
        self.deadline = deadline
        self.partial = partial
        self.dry_run = dry_run
        self.static_only = static_only
        # Evidence an earlier run already built. Static-only executes no case, so
        # without this the round could never reach a patch: attribution needs
        # reports, and reports are exactly what this mode refuses to produce.
        self.static_evidence = static_evidence
        self.static_evidence_path = static_evidence_path
        # A resumed run must continue the timeline it left, not start a new one:
        # earlier decisions keep counting toward meta and toward the stall guard.
        state = resume or {}
        self.last_round = state.get("round", 0)
        self.baseline_round = state.get("baseline_round")
        self.completed_rounds = list(state.get("completed_rounds") or [])
        self.decisions = [self._load_decision(item) for item in state.get("decisions", [])]
        self.consecutive_rejects = _trailing_rejects(self.completed_rounds)
        self.guard_before = guard.snapshot()
        # Seed from the text actually in effect: a patch is anchored against it,
        # and the resulting digest names the baseline content.
        self.assets = package.current(self.seats)
        self.digest = package.digest(self.assets)
        if resume and resume.get("baseline_digest"):
            self._restore(resume["baseline_digest"])

    # -- helpers ---------------------------------------------------------
    def _restore(self, digest):
        """Re-adopt the package an earlier session of this run accepted.

        Without this a resumed run silently falls back to the shipped text and
        loses every round that already won, which makes ``--resume`` worse than
        starting over: the journal would claim a history the run no longer has.
        """
        if self.baseline_round is None:
            if digest != self.digest:
                raise Abort("resume_digest_mismatch")
            return
        expected = f"round-{self.baseline_round:02d}/package"
        record = self.paths["root"] / "current-package.json"
        data = json.loads(record.read_text(encoding="utf-8")) if record.is_file() else None
        if data is not None and data != {"digest": digest, "directory": expected}:
            # The pointer may still name an earlier committed round after a crash.
            old_digest = next((d.get("candidate_digest") for d in self.decisions
                               if d.get("accepted") and f"round-{d['round']:02d}/package" == data.get("directory")), None)
            if old_digest is None or old_digest != data.get("digest"):
                raise Abort("resume_digest_mismatch")
        try:
            assets, _ = package.read(self.paths["root"] / expected)
        except (OSError, ValueError) as error:
            raise Abort("resume_digest_mismatch") from error
        if package.digest(assets) != digest:
            raise Abort("resume_digest_mismatch")
        self.assets, self.digest = assets, digest
        if data != {"digest": digest, "directory": expected}:
            self._write("current-package.json", {"digest": digest, "directory": expected})

    def _load_decision(self, record):
        path = self.paths["root"] / f"round-{record['round']:02d}" / "decision.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("accepted") != record.get("accepted") or doc.get("reasons") != record.get("reasons"):
            raise Abort("resume_decision_mismatch")
        if record.get("decision_digest") and record["decision_digest"] != json_digest(doc):
            raise Abort("resume_decision_mismatch")
        return doc

    def _check_guard(self):
        result = guard.verify(self.guard_before)
        if not result["ok"]:
            raise Abort("eval_tree_mutated")

    def _check_deadline(self):
        if self.deadline is not None and datetime.now().timestamp() > self.deadline:
            raise Abort("deadline_exceeded")

    def _check_evidence(self, projected):
        if not isinstance(projected, dict) or projected.get("schema") != evidence.SCHEMA:
            raise Abort("evidence_schema_mismatch")
        rows, seats = projected.get("cases"), projected.get("seat_candidates")
        if not isinstance(rows, list) or not isinstance(seats, list) or any(seat not in self.seats for seat in seats):
            raise Abort("evidence_scope_mismatch")
        if any(not isinstance(row, dict) or row.get("case_id") not in self.splits["dev"] for row in rows):
            raise Abort("evidence_scope_mismatch")
        try:
            evidence.assert_clean(projected)
        except ValueError as error:
            raise Abort("evidence_leak") from error
        payload = json.dumps(projected, ensure_ascii=False)
        test_ids = self.splits["test"]
        for case_id in test_ids:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(case_id)}(?![A-Za-z0-9_])", payload, re.IGNORECASE):
                raise Abort("evidence_leak")
            case = self.cases.get(case_id, {})
            if evidence.leak_hits(projected, case.get("ground_truth")) > evidence.MAX_LEAK_HITS:
                raise Abort("evidence_leak")

    def _ground_truths(self):
        return tuple(case.get("ground_truth") or "" for case in self.cases.values())

    def _write(self, name, document):
        path = self.paths["root"] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        return path

    def _materialize(self, directory, assets, *, seats, parent_digest, round_number):
        if directory.exists():
            actual, manifest = package.read(directory)
            if actual != assets or manifest.get("parent_digest") != parent_digest or manifest.get("round") != round_number:
                raise Abort("resume_digest_mismatch")
            return
        directory.parent.mkdir(parents=True, exist_ok=True)
        temporary = directory.with_name(f".{directory.name}-{uuid4().hex}.tmp")
        package.write(temporary, assets, seats=seats, parent_digest=parent_digest, round_number=round_number)
        temporary.rename(directory)

    def _skip_round(self, number, reason):
        self.consecutive_rejects += 1
        self.journal.append("round_skipped", {"round": number, "accepted": False, "reason": reason})

    # -- phases ----------------------------------------------------------
    def _run_cases(self, package_dir, case_ids, out_dir, repetitions=None):
        self._check_guard()
        self._check_deadline()
        reports = self.runner(package_dir, list(case_ids), out_dir, repetitions or self.repetitions)
        self._check_guard()
        self._check_deadline()
        return reports

    def _baseline(self):
        if self.static_only:
            # Static-only means no case is executed, so the evidence has to come
            # from something an earlier session already paid for. Running a
            # baseline here would defeat the point of the mode and make the run's
            # cost indistinguishable from a dynamic one.
            if self.static_evidence is not None:
                self.journal.append(
                    "baseline_reused",
                    {"evidence": str(self.static_evidence_path or ""), "reports": 0, "package_digest": self.digest},
                )
                return []
            existing = [r for r in collect_reports(self.paths["baseline"]) if case_key(r) in self.splits["dev"]]
            if not existing:
                raise Abort("static_only_needs_evidence")
            self.journal.append(
                "baseline_reused", {"reports": len(existing), "pass_rate": pass_rate(existing), "package_digest": self.digest}
            )
            return existing
        case_ids = self.splits["smoke"] if self.dry_run else self.dev_ids
        repetitions = 1 if self.dry_run else self.repetitions
        if self.skip_test and not self.dry_run and not case_ids:
            return []
        package_dir, out = None, self.paths["baseline"]
        if self.baseline_round is not None:
            out = self.paths["root"] / f"round-{self.baseline_round:02d}"
            package_dir = out / "package"
        self.journal.append("baseline_start", {"cases": len(case_ids), "repetitions": repetitions})
        reports = self._run_cases(package_dir, case_ids, out, repetitions)
        self.journal.append(
            "baseline_finish", {"reports": len(reports), "pass_rate": pass_rate(reports), "package_digest": self.digest}
        )
        return reports

    def _round(self, number):
        self._check_guard()
        self._check_deadline()
        round_path = self.paths["root"] / f"round-{number:02d}"
        if (round_path / "evidence.json").is_file():
            projected = json.loads((round_path / "evidence.json").read_text(encoding="utf-8"))
            skipped = []
        elif self.static_evidence is not None:
            # Reused verbatim. It is a record of what an earlier dynamic run saw,
            # so re-deriving an unknown ratio from it would report a measurement
            # this round did not take.
            projected = self.static_evidence
            attributions, skipped = {}, []
            self.journal.append(
                "evidence_built",
                {"cases": len(projected.get("cases") or []), "unknown_ratio": None, "skipped": 0, "reused": True},
            )
        else:
            allowed_ids = set(self.splits["dev"])
            reports = [report for report in self.baseline_reports if case_key(report) in allowed_ids]
            attributions, projected, skipped = build_evidence(self.cases, reports, self.seats)
            ratio = attribute.check_reliable(attributions) if attributions else 0.0
            self.journal.append(
                "evidence_built",
                {"cases": len(projected["cases"]), "unknown_ratio": round(ratio, 4), "skipped": len(skipped)},
            )
        self._check_evidence(projected)
        self._write(f"round-{number:02d}/evidence.json", projected)
        for item in skipped:
            self.journal.append("case_fail", item)
        # Only seats a failure actually pointed at may be edited this round.
        seats = tuple(projected["seat_candidates"])
        if not seats or len(projected["cases"]) < 2:
            self._skip_round(number, "evidence_insufficient")
            return None

        if (round_path / "patches.json").is_file():
            patches = json.loads((round_path / "patches.json").read_text(encoding="utf-8"))["patches"]
        else:
            self.journal.append("tuner_start", {"round": number, "seats": list(seats), "model": self.model})
            patches = self.proposer(projected, self.assets, seats)
            self._check_guard()
            self._check_deadline()
            self._write(f"round-{number:02d}/patches.json", {"patches": patches})
            self.journal.append("tuner_finish", {"patches": len(patches)})
        if not patches:
            self._skip_round(number, "tuner_empty")
            return None

        staged, applied, rejected = assemble(
            self.assets, patches, allowed_seats=seats, ground_truths=self._ground_truths()
        )
        self._write(f"round-{number:02d}/validation.json", {"applied": applied, "rejected": rejected})
        if not applied:
            self.journal.append("validation_failed", {"rejected": [item["reasons"] for item in rejected]})
            self._skip_round(number, "validation_all_rejected")
            return None

        candidate_digest = package.digest(staged)
        if candidate_digest == self.digest:
            self._skip_round(number, "unchanged_package")
            return None

        directory = round_path / "package"
        self._materialize(directory, staged, seats=self.seats, parent_digest=self.digest, round_number=number)
        self.journal.append(
            "candidate_start", {"package_digest": candidate_digest, "assets": len(applied)}
        )

        # The static gate runs before any case does. It is free, it is
        # reproducible, and it catches the failures a case run would only show
        # indirectly — a deleted guard rail, a rule contradicting the one it sits
        # next to, a package that is not the product of its own patches. A
        # candidate that fails here is rejected without spending a single call.
        static = rsi_static_eval.evaluate(
            directory,
            patches=applied,
            evidence=projected,
            ground_truths=self._ground_truths(),
            parent_assets=self.assets,
            patch_seats=seats,
        )
        self._write(f"round-{number:02d}/static-eval.json", static)
        self.journal.append(
            "static_eval",
            {
                "passed": static["summary"]["passed"],
                "warned": static["summary"]["warned"],
                "failed": static["summary"]["failed"],
            },
        )
        if static["summary"]["failed"]:
            self._skip_round(number, "static_eval_failed")
            self.journal.append(
                "static_eval_failed",
                {"round": number, "package_digest": candidate_digest, "failed": static["summary"]["failed"]},
            )
            return None

        if self.static_only:
            # The gate is all this mode has. Passing it means the patch is
            # well-formed and internally consistent, which is not the same claim
            # as "the agent got better" — so the round is recorded for a human
            # and the baseline is left exactly where it was.
            return self._pending_review(number, candidate_digest, static)

        reports = self._run_cases(directory, self.dev_ids, round_path)
        self.journal.append("candidate_finish", {"reports": len(reports)})

        decision = decide(
            self.baseline_reports,
            reports,
            repetitions=self.repetitions,
            run_id=self.journal.run_id,
            round_number=number,
            digests={
                "baseline_digest": self.digest,
                "candidate_digest": candidate_digest,
                "dev_suite_digest": json_digest(sorted({(case_key(r), r["suite_digest"]) for r in self.baseline_reports if r.get("suite_digest")})),
            },
            expected_case_ids=self.dev_ids,
        )
        if self.partial:
            decision["accepted"] = False
            decision["reasons"] = ["partial_coverage"]
            decision["partial_coverage"] = True
        self._write(f"round-{number:02d}/decision.json", decision)
        self.decisions.append(decision)

        self.journal.append(
            "decision",
            {
                "round": number,
                "accepted": decision["accepted"],
                "reasons": decision["reasons"],
                "package_digest": candidate_digest if decision["accepted"] else self.digest,
                "decision_digest": json_digest(decision),
            },
        )
        if decision["accepted"]:
            self.consecutive_rejects = 0
            self.assets = staged
            self.digest = candidate_digest
            self.baseline_round = number
            self.baseline_reports = reports
            self._write("current-package.json", {"digest": self.digest, "directory": f"round-{number:02d}/package"})
        else:
            self.consecutive_rejects += 1
        return decision

    def _pending_review(self, number, candidate_digest, static):
        """Record a candidate the static gate passed, for a human to adopt.

        A static pass proves the patch is well formed and internally consistent.
        It says nothing about behaviour, so this deliberately leaves the baseline
        where it was and keeps the round out of ``self.decisions``: ``meta``
        derives accept and improvement rates over decisions, and a round that was
        never measured would land in them as a zero — "measured, and the answer
        was zero" rather than "not measured".
        """
        summary = static["summary"]
        decision = {
            "schema": "ecom.rsi.decision/v1",
            "run_id": self.journal.run_id,
            "round": number,
            "accepted": False,
            "reasons": ["static_only_pending_human_review"],
            "verdict": "pending_human_review",
            "static_only": True,
            "improved": [],
            "regressed": [],
            "tied": [],
            "excluded": [],
            "metrics": {
                "improved_count": None,
                "regressed_count": None,
                "tied_count": None,
                "compared_cases": 0,
                "weighted_gain_pp": None,
                "latency_p50_delta_ratio": None,
                "latency_available": False,
                "evaluation_errors": None,
                "invalid_simulations": None,
                "repetitions": self.repetitions,
            },
            "static": {
                "schema": static["schema"],
                "passed": summary["passed"],
                "warned": summary["warned"],
                "failed": summary["failed"],
                "limits": static["limits"],
            },
            "digests": {"baseline_digest": self.digest, "candidate_digest": candidate_digest},
        }
        self._write(f"round-{number:02d}/decision.json", decision)
        self.journal.append(
            "decision",
            {
                "round": number,
                "accepted": False,
                "reasons": decision["reasons"],
                "package_digest": self.digest,
                "candidate_digest": candidate_digest,
                "static_only": True,
            },
        )
        return decision

    def run(self):
        self.baseline_reports = self._baseline()
        if self.dry_run:
            expected = self.splits["smoke"]
            valid = [case_key(r) for r in self.baseline_reports if not is_invalid(r) and not evaluation_errors(r)]
            complete = sorted(valid) == sorted(expected) and len(self.baseline_reports) == len(expected)
            self.journal.append("run_finish", {"dry_run": True, "reports": len(self.baseline_reports), "complete": complete})
            return 0 if complete else 1

        # A static round never moves the baseline, so a second one would rebuild
        # the same evidence and ask for the same patch. One round is the whole
        # useful output of this mode.
        rounds = 1 if self.static_only else self.rounds
        decision = None
        if self.consecutive_rejects >= MAX_CONSECUTIVE_REJECTS:
            raise Abort("stalled")
        for number in range(self.last_round + 1, rounds + 1):
            if not self.static_only and self.skip_test and not self.dev_ids:
                break
            self.active_round = number
            decision = self._round(number)
            if self.static_only:
                break
            if self.consecutive_rejects >= MAX_CONSECUTIVE_REJECTS:
                raise Abort("stalled")

        if self.static_only:
            self.journal.append(
                "run_finish",
                {
                    "static_only": True,
                    "rounds": rounds,
                    "final_digest": self.digest,
                    "verdict": (decision or {}).get("verdict"),
                    "static": (decision or {}).get("static"),
                },
            )
            return 0 if (decision or {}).get("static_only") else 1

        test_rate = None
        test_complete = None
        directory = self.paths["root"] / "final-package"
        if self.assets:
            self._materialize(directory, self.assets, seats=self.seats, parent_digest=None, round_number=self.rounds)
        if not self.skip_test:
            test_ids = self.splits["test"]
            self.journal.append("test_start", {"cases": len(test_ids), "package_digest": self.digest})
            test_reports = self._run_cases(directory if self.assets else None, test_ids, self.paths["root"] / "test", 1)
            test_valid = [case_key(r) for r in test_reports if not is_invalid(r) and not evaluation_errors(r)]
            test_complete = sorted(test_valid) == sorted(test_ids) and len(test_reports) == len(test_ids)
            test_rate = pass_rate(test_reports) if test_complete else None
            self._write("test-report.json", {
                "package_digest": self.digest, "pass_rate": test_rate, "complete": test_complete,
                "expected_cases": len(test_ids), "valid_cases": len(test_valid), "reports": test_reports,
            })
            self.journal.append("test_finish", {"pass_rate": test_rate, "complete": test_complete})

        dev_valid = [case_key(r) for r in self.baseline_reports if not is_invalid(r) and not evaluation_errors(r)]
        dev_complete = sorted(dev_valid) == sorted(self.splits["dev"] * self.repetitions)
        record = meta.row(self.decisions, round_number=self.rounds, test_pass_rate=test_rate,
                          dev_pass_rate=pass_rate(self.baseline_reports) if dev_complete else None)
        meta_path = self.paths["root"] / "meta.jsonl"
        if not meta_path.is_file() or meta.read(meta_path)[-1:] != [record]:
            meta.append(meta_path, record)
        self._check_guard()
        self.journal.append(
            "run_finish",
            {
                "rounds": len(self.decisions),
                "accepted": sum(1 for item in self.decisions if item["accepted"]),
                "final_digest": self.digest,
                "test_pass_rate": test_rate,
            },
        )
        rejected = any(not item["accepted"] for item in self.decisions) or self.consecutive_rejects > 0
        return 1 if self.partial or rejected or test_complete is False else 0


def _split_payload():
    from app.evaluation.agent.customer_scenarios import DATA

    return json.loads(DATA.read_text(encoding="utf-8"))


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seats", required=True, help="逗号分隔，如 capability")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--model", required=True, help="Tuner 使用的模型")
    parser.add_argument(
        "--runner-transport",
        choices=("api", "manual", "codex"),
        default="api",
        help="跑批（Agent 侧）的模型通道",
    )
    parser.add_argument(
        "--tuner-transport",
        choices=("api", "manual", "codex"),
        default="api",
        help="Tuner 的模型通道；manual 落盘请求并由人工/外部模型代答",
    )
    parser.add_argument("--splits", type=Path, default=DEFAULT_SPLITS)
    parser.add_argument("--output", type=Path, default=None, help="默认 rsi/runs/<run_id>")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="只跑静态闸门，不执行任何场景；结论为待人审，不改基线",
    )
    parser.add_argument(
        "--evidence",
        type=Path,
        default=None,
        help="配合 --static-only：复用已有证据文件，不再跑基线",
    )
    parser.add_argument("--max-simulations", type=int, default=72)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--skip-test", action="store_true", help="只在 dev 迭代，保留 test 到人工冻结候选后再评估")
    parser.add_argument("--deadline", default=None, help="ISO8601 或秒数")
    return parser


def main(argv=None, *, runner=None, proposer=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    seats = tuple(dict.fromkeys(item.strip() for item in args.seats.split(",") if item.strip()))
    if args.rounds < 1 or args.repetitions < 1 or args.max_simulations < 1:
        parser.error("轮数、重复次数与模拟预算必须为正整数")
    if args.dry_run and args.static_only:
        parser.error("--dry-run 与 --static-only 不能同时使用")
    if os.environ.get("RSI_PACKAGE_ROOT"):
        parser.error("请先清除 RSI_PACKAGE_ROOT；RSI 循环以出厂资产启动")
    try:
        deadline = _deadline(args.deadline)
    except (ValueError, OverflowError) as error:
        parser.error(f"无效截止时间：{error}")
    unknown = set(seats) - set(SEATS)
    if unknown:
        parser.error("未知座位：" + ",".join(sorted(unknown)))
    if not allowed_assets(seats):
        parser.error("所选座位没有任何可编辑资产")
    if args.evidence is not None and not args.static_only:
        parser.error("--evidence 只在 --static-only 下有意义：动态模式自己产生证据")

    try:
        document = json.loads(args.splits.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"无法读取划分文件：{error}")
    from scripts.rsi_split import validate as validate_splits

    problems = validate_splits(_split_payload(), document)
    if problems:
        parser.error("划分文件不可用：" + ",".join(problems))
    splits = dict(document["splits"])
    try:
        business_date = date.fromisoformat(document["business_date"]).isoformat()
    except (KeyError, TypeError, ValueError):
        parser.error("划分文件需要有效的 business_date")
    if args.dry_run:
        args.repetitions = 1
    planned = 0 if args.static_only else len(splits["smoke"]) if args.dry_run else len(splits["dev"]) * args.repetitions * 2
    partial = planned > args.max_simulations
    if partial and (not args.allow_partial or args.dry_run):
        parser.error(f"需要 {planned} 次模拟，超过 --max-simulations={args.max_simulations}；动态模式可加 --allow-partial")
    dev_ids = splits["dev"][:args.max_simulations // (2 * args.repetitions)] if partial else splits["dev"]
    if partial and not dev_ids:
        parser.error("模拟预算不足以完成一个场景的配对重复")

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", run_id):
        parser.error("run-id 仅允许字母、数字、下划线和连字符")
    root = (args.output or DEFAULT_RUNS / run_id).resolve()
    root.mkdir(parents=True, exist_ok=True)

    from app.evaluation.agent.customer_scenarios import load_cases

    cases = {case["id"]: case for case in load_cases()}
    paths = {"root": root, "baseline": root / "baseline"}

    static_evidence = None
    if args.evidence is not None:
        try:
            static_evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            parser.error(f"无法读取证据文件：{error}")

    journal = Journal(root / "journal.jsonl", run_id)
    try:
        journal.open(resume=args.resume)
    except JournalError as error:
        print(f"journal_error: {error.code}", file=sys.stderr)
        return 2
    with journal:
        state = replay(journal.events)
        if state["abort"]:
            print(f"run_already_aborted: {state['abort']}", file=sys.stderr)
            return 2
        if state["finished"]:
            print("run_already_finished", file=sys.stderr)
            return 0
        from app.evaluation.agent.run import provenance

        config = json_digest({
            "seats": seats, "rounds": args.rounds, "repetitions": args.repetitions, "splits": document,
            "model": args.model, "runner_transport": args.runner_transport, "tuner_transport": args.tuner_transport,
            "partial": partial, "dev_ids": dev_ids, "dry_run": args.dry_run, "static_only": args.static_only,
            "skip_test": args.skip_test, "evidence": static_evidence,
            "source": provenance()["source_digest"], "guard": guard.snapshot(),
            "entrypoints": [json_digest(path.read_text(encoding="utf-8")) for path in (Path(__file__), RUNNER, Path(rsi_static_eval.__file__))],
        })
        start = next((event for event in journal.events if event["event"] == "run_start"), None)
        if start is None:
            journal.append("run_start", {"config_digest": config, "baseline_digest": package.digest(package.current(seats))})
        elif start["data"].get("config_digest") != config:
            print("resume_config_mismatch: 运行设置或评测文件已变更，请使用新 run-id", file=sys.stderr)
            return 2
        journal.append("split_loaded", {"dev": len(dev_ids), "test": len(splits["test"]), "business_date": business_date})

        def propose_round(projected, assets, allowed):
            return propose(projected, assets, client=_client(root / f"round-{loop.active_round:02d}" / "tuner-calls", args.tuner_transport),
                           model=args.model, allowed_seats=allowed, on_event=journal.append)

        try:
            loop = Loop(
                journal=journal, paths=paths, cases=cases, splits=splits, seats=seats,
                repetitions=args.repetitions, rounds=args.rounds,
                runner=runner or CaseRunner(transport=args.runner_transport, business_date=business_date, deadline=deadline),
                proposer=proposer or propose_round, model=args.model, deadline=deadline,
                partial=partial, dry_run=args.dry_run, static_only=args.static_only,
                static_evidence=static_evidence, static_evidence_path=args.evidence, resume=state,
                dev_ids=dev_ids, skip_test=args.skip_test or partial,
            )
            journal.append("guard_snapshot", {"files": len(loop.guard_before)})
            return loop.run()
        except AwaitingResponse as error:
            # Not a failure: the manual transport is waiting for an answer that
            # has not been written yet. Report the exact path and keep the run
            # resumable.
            journal.append("tuner_awaiting_response", {"path": str(error.response_path)})
            print(f"tuner_awaiting_response: {error.response_path}", file=sys.stderr)
            return 3
        except Abort as error:
            journal.append("run_abort", {"reason": error.reason})
            print(f"run_abort: {error.reason}", file=sys.stderr)
            return 2
        except attribute.AttributionUnreliable as error:
            journal.append(
                "run_abort",
                {"reason": "attribution_unreliable", "ratio": round(error.ratio, 4), "unknown": error.unknown},
            )
            print("run_abort: attribution_unreliable", file=sys.stderr)
            return 2
        except (OSError, ValueError) as error:
            journal.append("run_abort", {"reason": "invalid_run_artifact", "error_type": type(error).__name__})
            print(f"run_abort: invalid_run_artifact: {error}", file=sys.stderr)
            return 2


def _client(directory, transport="api"):
    """Return the Tuner's model channel.

    The directory only matters on the file-mediated channels, which record each
    call under its own numbered folder. A shared directory would restart the
    counter at 1 on every process and then fail on the first existing
    ``tuner-001``, losing the run to a bookkeeping collision rather than to a
    model problem.
    """
    return model_transport.build(transport, directory, "tuner")


if __name__ == "__main__":
    raise SystemExit(main())
