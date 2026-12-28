"""Bounded, redacted check evidence shared by the dashboard and PR comments."""

import hashlib
import json
import re
from pathlib import Path

from localci.ci_report import evidence as ci_evidence
from localci.policy import workflow_files
from localci.results import BAD
from localci.review_evidence import (
    REVIEW_THRESHOLDS,
    budget_diagnostic,
    configuration_diagnostic,
    primary_evidence,
    recover_evidence,
)
from localci.review_profile import summarize as summarize_profile
from localci.runner import sanitize
from localci.workflow_review import ARTIFACT as WORKFLOW_REVIEW_ARTIFACT
from localci.workflow_review import report as workflow_review_report

TERMINAL = {"success", "failure", "error", "blocked", "cancelled", "skipped"}
DRAFT_NOTES_SENTENCE = (
    "The review stopped before it reached a result; these notes are unverified and are not findings."
)


def clean(value, secrets: list[str], limit=3000) -> str:
    # Redact, strip control characters, redact again; truncate only afterwards.
    return sanitize(str("" if value is None else value), secrets)[:limit]


def reports(run: dict, root: Path, store, secrets: list[str]) -> dict:
    steps = json.loads(run["steps"]) if isinstance(run["steps"], str) else run["steps"]
    config = json.loads(run["config"])
    final = run["state"] in TERMINAL
    review = next((s for s in steps if s["name"] == "mergeCraft"), None)
    ci = [s for s in steps if s["name"] != "mergeCraft"]
    result = {}
    # Parallel review can finish before CI. Publish each phase only after its
    # own configured checks are terminal, including blocked/skipped workflows.
    expected = set(workflow_files(config.get("workflows", [])).values())
    completed = {s["name"] for s in ci if s["state"] in TERMINAL}
    ci_complete = expected <= completed and all(s["state"] in TERMINAL for s in ci) and bool(ci)
    run_level = False
    # Review-only repositories have no CI workflows and therefore no CI report.
    if config.get("workflows") and (final or ci_complete):
        states = {s["state"] for s in ci}
        state = next((s for s in ("failure", "error", "blocked", "cancelled") if s in states), "success")
        policy_skipped = [
            s
            for s in ci
            if s["state"] == "skipped"
            and s.get("skipped_by_policy")
            and s["name"] != "Checkout"
        ]
        ran_or_policy = any(s["state"] == "success" and s["name"] != "Checkout" for s in ci) or bool(
            policy_skipped
        )
        if not ran_or_policy and state == "success":
            state = "skipped"
        # A run-level failure outside every check (e.g. the overall time limit) must
        # not be reported as CI success. A failed review explains its own run state.
        review_bad = bool(review and review["state"] in BAD | {"cancelled"})
        if final and run["state"] in BAD | {"cancelled"}:
            if not review:
                state = run["state"]
            elif not review_bad and state not in BAD | {"cancelled"}:
                state, run_level = run["state"], True
        result["ci"] = {"state": state, "checks": ci, "findings": [], "diagnostics": []}
    if (review and review["state"] in TERMINAL) or final:
        if review and review["state"] == "skipped":
            result["review"] = {"state": "skipped", "checks": [review], "findings": [], "diagnostics": []}
        elif config.get("review") and (not review or review.get("never_started")):
            # The run ended (blocked checkout, merge conflict, setup error, cancel...)
            # before the review began: not run, which is neither a skip nor a review error.
            result["review"] = {
                "state": "not run",
                "checks": [],
                "findings": [],
                "diagnostics": [clean(run.get("message") or run["state"], secrets)],
                "run_state": run["state"],
            }
        elif config.get("review"):
            result["review"] = {
                "state": review["state"] if review else "skipped",
                "checks": [review] if review else [],
                "findings": [],
                "diagnostics": [],
            }
            report = result["review"]
            report["failure_threshold"] = REVIEW_THRESHOLDS.get(
                config.get("review_failure_threshold"), "Legacy exit-code policy"
            )
            report["policy_adjustment"] = config.get("review_policy_adjustment")
            count = (review or {}).get("non_blocking_findings", 0) if report["state"] == "success" else 0
            report["non_blocking_findings"] = count
            report["result_label"] = (
                f"success with {count} non-blocking findings" if count else report["state"]
            )
            directory = root / "artifacts" / run["id"]
            values = None
            draft_notes = 0
            report["findings_source"] = "unavailable"
            try:
                values, draft_notes = primary_evidence(directory)
                report["findings_source"] = "primary"
            except (ValueError, TypeError, OSError):
                report["diagnostics"].append(
                    "No readable primary mergeCraft JSON report; it is missing, invalid or could not be parsed."
                )
                try:
                    values, draft_notes = recover_evidence(run, directory)
                    report["findings_source"] = "evidence"
                    report["diagnostics"].append(
                        "Findings recovered from run-bound evidence. Review completion remains governed by the CLI outcome; draft/final entries may overlap and are not unique confirmed defects."
                    )
                except (ValueError, TypeError, OSError):
                    report["diagnostics"].append(
                        "Findings unavailable: no supported evidence packet with matching run/revision provenance and digest."
                    )
            if values is not None:
                if draft_notes:
                    noun = "note" if draft_notes == 1 else "notes"
                    report["diagnostics"].append(
                        f"The review left {draft_notes} draft {noun}. {DRAFT_NOTES_SENTENCE}"
                    )
                report["finding_count"] = len(values)
                for item in values[:100]:
                    report["findings"].append(
                        {
                            key: clean(item.get(key), secrets)
                            for key in (
                                "severity",
                                "message",
                                "path",
                                "start_line",
                                "end_line",
                                "remediation",
                                "rule_id",
                                "source",
                                "fingerprint",
                            )
                        }
                        | {"evidence": [clean(e, secrets, 1000) for e in item.get("evidence", [])[:8]]}
                    )
        elif config.get("workflows") and config.get("publish_workflow_review") and final:
            # Native review is off; a CI workflow reviewed and uploaded its report.
            result["review"] = workflow_review_report(
                root / "artifacts" / run["id"], run["head"], lambda value, limit: clean(value, secrets, limit)
            )
        elif config.get("workflows"):
            result["review"] = {
                "state": "skipped",
                "checks": [],
                "findings": [],
                "diagnostics": ["mergeCraft was not enabled for this run."],
            }
    if "ci" in result:
        result["ci"]["jobs"] = ci_evidence(run, store, lambda value: clean(value, secrets, 1200))
    # A workflow's review carries its own record; my-ci's review evidence files do not apply.
    if (
        "review" in result
        and result["review"]["state"] not in {"skipped", "not run"}
        and result["review"].get("source") != "workflow"
    ):
        add_review_record(result["review"], root / "artifacts" / run["id"], secrets)
        if any(a.get("status") == "unavailable" for a in result["review"].get("analyzers", [])):
            rows = store.rows(
                """SELECT message FROM run_events WHERE run_id=? AND phase='mergeCraft'
                AND (message LIKE 'skipped %' OR message LIKE '%: provisioning failed%')
                ORDER BY id LIMIT 400""",
                (run["id"],),
            )
            explain_analyzers(
                result["review"]["analyzers"], [clean(e["message"], secrets, 500) for e in rows]
            )
    for kind, report in result.items():
        report["checks"] = [
            {
                "name": clean(s["name"], secrets, 200),
                "state": s["state"],
                "message": clean(s.get("message"), secrets),
                **({"skipped_by_policy": True} if s.get("skipped_by_policy") else {}),
            }
            for s in report["checks"]
        ]
        if report["state"] in BAD | {"cancelled"} and report.get("source") != "workflow":
            if kind == "ci":
                for job in report.get("jobs", []):
                    for check in job["checks"]:
                        if check["state"] == "failure":
                            excerpt = "\n".join(check.get("diagnostics", []))
                            if excerpt:
                                report["diagnostics"].append(
                                    clean(f"{job['name']} / {check['name']}:\n{excerpt}", secrets, 12000)
                                )
            if kind == "review":
                diagnostic = configuration_diagnostic(store, run["id"]) or budget_diagnostic(store, run["id"])
                if diagnostic:
                    report["diagnostics"].insert(0, clean(diagnostic, secrets, 12000))
                # The CLI labels semantic completion failures as ordinary output.
                # Keep these explanations even when generic error rows are noisy.
                completion_rows = store.rows(
                    """SELECT message FROM run_events WHERE run_id=? AND phase='mergeCraft'
                    AND (message LIKE '%submit_review_verdict terminal submission%'
                         OR message LIKE '%no terminal review verdict was submitted%'
                         OR message LIKE '%semantic_rejection%')
                    ORDER BY id DESC LIMIT 8""",
                    (run["id"],),
                )
                report["diagnostics"].extend(
                    dict.fromkeys(clean(e["message"], secrets, 1000) for e in reversed(completion_rows))
                )
            has_step_output = kind == "ci" and bool(report["diagnostics"])
            phases = [s["name"] for s in report["checks"] if s["state"] in BAD | {"cancelled"}]
            if phases and not has_step_output:
                placeholders = ",".join("?" for _ in phases)
                rows = store.rows(
                    f"SELECT phase,job,message FROM run_events WHERE run_id=? AND level='error' AND phase IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    # A review logs two error rows per finding, so read past them:
                    # filtering after a 20-row limit would leave no real diagnostics.
                    (run["id"], *phases, 400 if kind == "review" else 20),
                )
                # Findings are rendered once, from the report; their protocol
                # events and log echoes would repeat each one as raw text.
                kept = [e for e in rows if not (kind == "review" and repeats_finding(str(e["message"])))][:20]
                report["diagnostics"].extend(
                    dict.fromkeys(
                        clean(f"{e['job'] or e['phase']}: {e['message']}", secrets, 1000)
                        for e in reversed(kept)
                    )
                )
            if not report["checks"] or (kind == "ci" and (not review or run_level)):
                report["diagnostics"].append(clean(run.get("message"), secrets))
    return result


def literal(value, *, block: bool = False) -> str:
    """Render untrusted repository/review text as text, not Markdown or mentions.

    Every ASCII punctuation character that can start Markdown structure is
    backslash-escaped (headings, quotes, lists, setext ``=``/``-`` underlines,
    tables, links, emphasis, math). Inline text (list items, headings, table
    cells) is collapsed to one line so it cannot end its container; ``block``
    text keeps its lines, each neutralised the same way.
    """
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "@\u200b")
    text = re.sub(r"([\\`*_{}\[\]()#+.!|~>=$-])", r"\\\1", text)
    lines = re.split(r"\r\n|\r|\n", text)
    if len(lines) == 1:
        return text
    if not block:
        return " ".join(line.strip() for line in lines if line.strip())
    # Leading indentation would turn lines into code blocks or list continuations.
    return "\n".join(line.lstrip(" \t") for line in lines)


def comment_body(run: dict, kind: str, report: dict, url: str) -> str:
    footer = f"Commit `{run['head']}` · run `{run['id']}`\n\n[Full run — Tailscale access required]({url})"
    # Before the generic skipped branch: a workflow that skipped its own review still
    # gets the workflow message and its disclaimer, not my-ci's "mergeCraft: skipped".
    if kind == "review" and report.get("source") == "workflow":
        return workflow_review_body(run, report, url)
    if kind == "review" and report["state"] == "not run":
        reason = "; ".join(report["diagnostics"]) or report.get("run_state", "")
        return f"### mergeCraft: not run\n\nThe run ended before the review started — {literal(reason)}\n\n{footer}"
    if kind == "review" and report["state"] == "skipped":
        reason = "; ".join(c["message"] for c in report["checks"]) or "; ".join(report["diagnostics"])
        title = (
            "skipped by policy" if any(c.get("skipped_by_policy") for c in report["checks"]) else "skipped"
        )
        return f"### mergeCraft: {title}\n\n{literal(reason, block=True)}\n\n{footer}"
    if kind == "review":
        return review_body(run, report, url)
    title = "my-ci"
    lines = [
        f"<!-- localci:ci:v2:{run['id']} -->",
        f"## {title}: {report['state']}",
        "",
        f"Commit `{run['head']}` · attempt {run.get('attempt', 1)} · run `{run['id']}`",
        "",
        f"[Full run, logs and artifacts — Tailscale access required]({url})",
        "",
    ]
    for check in report["checks"]:
        lines.append(f"- **{literal(check['name'])}: {check['state']}** — {literal(check['message'])}")
    if report.get("review_url"):
        lines += [
            "",
            f"mergeCraft review reported by the CI workflow: [review for this commit]({report['review_url']})",
        ]
    if report["diagnostics"]:
        lines += ["", "### Diagnostic details", "", "Bounded output from failed checks:", ""]
        for diagnostic in report["diagnostics"][:6]:
            lines += ["> " + literal(line) for line in diagnostic.splitlines()]
            lines.append("")
        lines += ["Full output is retained in the private run log."]
    lines += [
        "",
        "CI and mergeCraft are separate results. This comment reports workflow execution only.",
        "",
        "### Jobs and checks performed",
        "",
    ]
    lines += [
        "Workflow-step exit statuses are shown below; conditional subchecks can skip work even when their step succeeds.",
        "",
    ]
    for job in report.get("jobs", []):
        seconds = job["finished"] - job["started"] if job["finished"] else None
        duration = f"{seconds / 60:.1f} min" if seconds is not None else "duration unavailable"
        lines += [
            f"#### {literal(job['name'])} — {literal(job['state'])} · {duration}",
            f"Workflow: {literal(job['workflow'])}",
            "",
        ]
        for check in job["checks"][:80]:
            lines += [
                f"- {literal(check['name'])}: **{check['state']}** ({literal(check['duration']) or 'duration unavailable'})"
            ]
        if job["summaries"]:
            lines += [
                "",
                "Observed test/coverage/skip summaries:",
                *[f"- {literal(v)}" for v in job["summaries"]],
            ]
    skipped = [
        c
        for c in report["checks"]
        if c["state"] in {"skipped", "blocked"} and not c.get("skipped_by_policy")
    ]
    if skipped:
        lines += ["", "### Checks not executed", ""]
        lines += [
            f"- **{literal(c['name'])}: {c['state']}** — {literal(c['message'])}. This is not a passing check."
            for c in skipped
        ]
    policy_skipped = [c for c in report["checks"] if c.get("skipped_by_policy")]
    if policy_skipped:
        lines += ["", "### Checks skipped by policy", ""]
        lines += [
            f"- **{literal(c['name'])}: success (skipped by policy)** — {literal(c['message'])}"
            for c in policy_skipped
        ]
    if not report.get("jobs"):
        lines += [
            "Per-job execution evidence is unavailable for this run; see the workflow result and retained logs."
        ]
    body = "\n".join(lines)
    if len(body) > 60000:
        body = body[:59000] + "\n\nReport truncated. Full evidence is available in the private run artifacts."
    return body


EVIDENCE_LIMIT = 10_000_000


def read_artifact(path: Path, limit: int = EVIDENCE_LIMIT):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        return None
    return json.loads(path.read_text())


def add_review_record(report: dict, directory: Path, secrets: list[str]) -> None:
    """Project only public evidence fields; never export provider configuration."""
    record = {}
    report["record"] = record
    report["run_health"] = []
    report["analyzers"] = []
    try:
        packet = (
            read_artifact(directory / "mergecraft-evidence.json")
            if report.get("findings_source") != "unavailable"
            else None
        )
        if isinstance(packet, dict):
            agent = packet.get("agent") or {}
            trajectory = packet.get("trajectory") or {}
            retries = trajectory.get("retries", 0)
            record.update(
                provider=clean(agent.get("provider") or "Unavailable", secrets),
                model=clean(agent.get("executed_model") or agent.get("model") or "Unavailable", secrets),
                verdict=clean(packet.get("agent_terminal_verdict") or "Unavailable", secrets),
                files_changed=[clean(f, secrets, 500) for f in (packet.get("files_changed") or [])[:500]],
                files_read=[clean(f, secrets, 500) for f in (trajectory.get("files_read") or [])[:500]],
                tool_calls=len(trajectory.get("tool_calls") or []),
                tool_retries=retries if isinstance(retries, int) else len(retries or []),
                blast_radius=clean((packet.get("blast_radius") or {}).get("lane") or "Unavailable", secrets),
                scope_reason=clean((packet.get("blast_radius") or {}).get("reason"), secrets),
            )
            reported = {
                f.get("tool")
                for f in packet.get("findings") or []
                if isinstance(f, dict) and f.get("source") == "analyzer"
            }
            report["analyzers"] = [
                {k: clean(item.get(k), secrets, 500) for k in ("name", "status", "command")}
                # An analyzer that "failed" because it reported findings worked.
                | ({"status": "findings reported"} if analyzer_reported(item, reported) else {})
                for item in (packet.get("deterministic_checks") or [])[:100]
                if isinstance(item, dict)
            ]
            record.update(read_evidence(packet, secrets))
            report["run_health"] = [
                {k: clean(item.get(k), secrets, 1500) for k in ("severity", "message", "path", "remediation")}
                for item in (packet.get("run_health") or {}).get("findings", [])[:100]
                if isinstance(item, dict)
            ]
        else:
            report["diagnostics"].append("Detailed review evidence is unavailable for this run.")
        metrics = read_artifact(directory / "mergecraft-metrics.json", 100_000)
        if isinstance(metrics, dict):
            for key in ("tokens", "cost", "timing", "attempts"):
                if key in metrics:
                    record[key] = clean(metrics[key], secrets, 2000)
        if "cost" not in record and isinstance(packet, dict):
            # The packet carries the provider's cost even when the export is absent.
            measured = packet.get("run_metrics") or {}
            cost = measured.get("recorded_cost_usd")
            if (
                measured.get("cost_availability") == "available"
                and isinstance(cost, (int, float))
                and not isinstance(cost, bool)
                and 0 <= cost < 1_000_000
            ):
                record["cost"] = (
                    f"${cost:.6f} recorded in the evidence packet; subscription charges may differ"
                )
        runtime = read_artifact(directory / "mergecraft-runtime.json", 100_000)
        usage = read_artifact(directory / "mergecraft-usage.json", 100_000)
        if isinstance(usage, dict) and usage.get("schema_version") == 1:
            counts = usage.get("tokens", {})
            record["tokens"] = clean(
                f"{usage.get('total_tokens')} reported across {usage.get('steps')} model steps "
                f"(input {counts.get('input')}, cached read {counts.get('cache_read')}, "
                f"cached write {counts.get('cache_write')}, output {counts.get('output')}, "
                f"reasoning {counts.get('reasoning')}; ceiling {usage.get('ceiling')}; "
                f"duplicate events ignored {usage.get('duplicates_ignored')})",
                secrets,
                2000,
            )
            if usage.get("cost_availability") == "unknown_subscription_charge":
                record["cost"] = "NA"
                if not usage.get("total_tokens"):
                    record["tokens"] = "Unavailable: no reported token counts"
                elif usage.get("usage_partial"):
                    record["tokens"] += " (partial usage)"
                if usage.get("usage_partial"):
                    cause = clean(usage.get("accounting_error") or "", secrets, 200)
                    report["diagnostics"].append(
                        "Session usage was incomplete"
                        + (f" ({cause})" if cause else "")
                        + ". Only measured tokens are included."
                    )
            if usage.get("stopped"):
                report["diagnostics"].insert(0, clean(usage.get("reason"), secrets, 2000))
        if isinstance(runtime, dict):
            for key in ("image", "container_seconds", "timeout_seconds", "model_attempt_limit", "exit_code"):
                if key in runtime:
                    record[key] = clean(runtime[key], secrets, 500)
            evidence_path = directory / "mergecraft-evidence.json"
            expected = runtime.get("evidence_sha256")
            if (
                isinstance(expected, str)
                and evidence_path.is_file()
                and not evidence_path.is_symlink()
                and evidence_path.stat().st_size <= EVIDENCE_LIMIT
            ):
                with evidence_path.open("rb") as evidence:
                    actual = hashlib.file_digest(evidence, "sha256").hexdigest()
                report["review_trail"] = {"verified": actual == expected, "digest": expected[:7]}
        profile = summarize_profile(directory / "mergecraft-profile.jsonl")
        if profile:
            record["profile"] = profile
        narrative = directory / "mergecraft-review.md"
        if not narrative.is_symlink() and narrative.is_file() and narrative.stat().st_size <= 1_000_000:
            report["narrative"] = clean(narrative.read_text(), secrets, 18000)
    except (ValueError, TypeError, AttributeError, KeyError, OSError):
        report["diagnostics"].append("Detailed review evidence could not be parsed; inspect the artifacts.")


def analyzer_reported(item: dict, reported: set) -> bool:
    return item.get("status") == "failed" and item.get("name") in reported


def whole(value) -> int | None:
    """A non-negative integer from untrusted evidence, or nothing."""
    return value if type(value) is int and 0 <= value < 10**9 else None


def read_evidence(packet: dict, secrets: list[str]) -> dict:
    """What the reviewer read: diff lines, source files and the packet's own coverage.

    Reads of the supplied diff carry no file path, so a count of files read
    alone understates the work and hides what was skipped.
    """
    result: dict = {}
    trajectory = packet.get("trajectory") or {}
    spans, sources = [], set()
    for call in trajectory.get("tool_calls") or []:
        if not isinstance(call, dict) or call.get("tool") != "read":
            continue
        span = call.get("diff_read")
        if call.get("diff_read_path"):
            if isinstance(span, list) and len(span) == 2 and all(whole(v) is not None for v in span):
                spans.append((span[0], span[1]))
        else:
            sources.update(str(path) for path in call.get("paths") or [] if isinstance(path, str))
    total = whole((packet.get("run_metrics") or {}).get("diff_lines"))
    if total:
        covered, end = 0, 0
        for first, last in sorted(spans):
            first, last = max(first, end + 1), min(last, total)
            if last >= first:
                covered, end = covered + last - first + 1, last
        result["diff_lines"], result["diff_lines_read"] = total, covered
        result["source_files_read"] = len(sources)
    coverage = packet.get("coverage")
    if isinstance(coverage, dict):
        numbers = {
            k: whole(coverage.get(k))
            for k in ("hunks_total", "hunks_covered", "lines_total", "lines_covered")
        }
        if all(v is not None for v in numbers.values()):
            result["coverage"] = numbers
    unread = [
        f.get("path")
        for f in (packet.get("run_health") or {}).get("findings", [])
        if isinstance(f, dict) and f.get("rule_id") == "changed-unread-file" and f.get("path")
    ]
    if unread:
        result["unread_files"] = [clean(path, secrets, 500) for path in dict.fromkeys(unread)][:500]
    return result


SKIPPED_ANALYZER = re.compile(r"^skipped ([\w.+-]+): (.+)$")
UNPROVISIONED_ANALYZER = re.compile(r"^([\w.+-]+): provisioning failed\b")


def explain_analyzers(analyzers: list[dict], messages: list[str]) -> None:
    """Say why an analyzer did not run: withheld by policy is not a broken tool."""
    skipped, unprovisioned = {}, set()
    for message in messages:
        text = str(message).strip()
        if match := SKIPPED_ANALYZER.match(text):
            skipped.setdefault(match[1], match[2])
        elif match := UNPROVISIONED_ANALYZER.match(text):
            unprovisioned.add(match[1])
    for analyzer in analyzers:
        if analyzer.get("status") != "unavailable":
            continue
        if analyzer["name"] in skipped:
            analyzer["status"], analyzer["reason"] = "skipped", skipped[analyzer["name"]][:300]
        elif analyzer["name"] in unprovisioned:
            analyzer["status"] = "provisioning failed"


def repeats_finding(message: str) -> bool:
    """A log line that only restates a finding the report already renders."""
    text = message.strip()
    if text.startswith("{"):
        try:
            return json.loads(text).get("event") in {"finding", "tool_call", "usage_step"}
        except (ValueError, AttributeError):
            # Truncated protocol lines are cut mid-JSON by the event store.
            return bool(re.match(r'^\{"event": ?"(finding|tool_call|usage_step)"', text))
    # The runner's own echo of a finding: "mergeCraft <severity>: <path>:<line> — …".
    return bool(re.match(r"^mergeCraft (Critical|Major|Minor|Info|Nit)?: .*:\d* — ", text, re.I))


def reading(record: dict) -> str:
    if "diff_lines" not in record:
        return f"{len(record.get('files_read', []))} files read"
    return (
        f"{record['diff_lines_read']} of {record['diff_lines']} diff lines read · "
        f"{record['source_files_read']} source files opened beyond the diff"
    )


def coverage_line(record: dict) -> str:
    coverage = record.get("coverage")
    if not coverage:
        return "- Coverage: file reads listed below; hunk coverage was not recorded. A file read is not proof of complete review."
    unread = len(record.get("unread_files", []))
    return (
        f"- Coverage: the evidence packet reports {coverage['hunks_covered']} of {coverage['hunks_total']} hunks and "
        f"{coverage['lines_covered']} of {coverage['lines_total']} changed lines covered; "
        + (
            f"run health lists {unread} changed files with unread ranges, which takes precedence. "
            if unread
            else "run health lists no unread changed files. "
        )
        + "A read is not proof of complete review."
    )


def unread_lines(record: dict) -> list[str]:
    unread = record.get("unread_files", [])
    if not unread:
        return []
    more = f" and {len(unread) - 10} more" if len(unread) > 10 else ""
    return [f"- Changed files with unread ranges: {', '.join(literal(f) for f in unread[:10])}{more}"]


def analyzer_lines(analyzers: list[dict]) -> list[str]:
    """One line per analyzer that ran or broke; one line per reason for those withheld."""
    lines, withheld = [], {}
    for analyzer in analyzers:
        if analyzer.get("status") == "skipped":
            withheld.setdefault(analyzer.get("reason", ""), []).append(analyzer["name"])
        else:
            lines.append(f"- Analyzer {literal(analyzer['name'])}: **{literal(analyzer['status'])}**")
    for reason, names in withheld.items():
        # The reason names the analyzer's own runtime, which differs within a group.
        reason = re.sub(r"^runtime '[^']*' ", "", reason)
        lines.append(
            f"- Analyzers not run ({len(names)}): {', '.join(literal(n) for n in names)} — {literal(reason)}. Not run is not a pass."
        )
    return lines


def review_body(run: dict, report: dict, url: str) -> str:
    record = report.get("record", {})
    lines = [
        "<!-- mergecraft-deterministic-record:v1 -->",
        "### mergeCraft run record",
        "",
        f"- Outcome: **{literal(report.get('result_label', report['state']))}**",
        f"- Failure threshold: {literal(report.get('failure_threshold', 'Legacy exit-code policy'))}",
        f"- Signals behind the outcome: CLI exit code {literal(record.get('exit_code', 'Not recorded'))} · agent verdict {literal(record.get('verdict', 'Unavailable'))} (diagnostic only; the outcome above applies the my-ci failure threshold)",
        f"- Change: {literal(run['repo'])}#{run['pr']}",
        f"- Reviewed commit: `{run['head']}` · base `{run.get('base', 'unavailable')}`",
        f"- Blast radius: {literal(record.get('blast_radius', 'Unavailable'))} — {literal(record.get('scope_reason', ''))}",
        f"- Provider: {literal(record.get('provider', 'Unavailable'))}",
        f"- Model: {literal(record.get('model', 'Unavailable'))}",
        f"- CI attempt: {run.get('attempt', 1)} · model attempts: {literal(record.get('attempts', 'Not recorded'))}",
        f"- Tokens: {literal(record.get('tokens', 'Not recorded by this run'))}",
        f"- Cost: {literal(record.get('cost', 'Not recorded by this run'))}",
        f"- Timing: {literal(record.get('timing', 'Not recorded by this run'))}",
        f"- Review work: {record.get('tool_calls', 'unknown')} tool calls · {reading(record)} · {record.get('tool_retries', 'unknown')} tool retries",
        coverage_line(record),
        *unread_lines(record),
        f"- Run: `{run['id']}` · [Full run, logs and artifacts — Tailscale access required]({url})",
        f"- Review image: {literal(record.get('image') or 'Not recorded by this run')}",
        f"- Container wall time: {literal(record.get('container_seconds', 'Not recorded'))} seconds · deadline {literal(record.get('timeout_seconds', 'Not recorded'))} seconds · model attempt cap {literal(record.get('model_attempt_limit', 'Not recorded'))}",
        "- Publication path: my-ci native GitHub COMMENT review",
        "",
        "### Pre-merge checks",
        "",
        "- Review sandbox: separate Docker container; shell, push, approval and auto-merge disabled.",
        "- CI runs independently. Its outcome is reported separately by my-ci.",
    ]
    lines += [
        f"- {literal(c['name'])}: **{literal(c['state'])}** — {literal(c['message'])}"
        for c in report["checks"]
    ]
    lines += analyzer_lines(report.get("analyzers", []))
    lines += ["", "<details><summary>Review scope and files read</summary>", "", "Changed files:"]
    lines += [f"- {literal(f)}" for f in record.get("files_changed", [])]
    lines += ["", "Files recorded as read:"]
    lines += [f"- {literal(f)}" for f in record.get("files_read", [])]
    if report.get("policy_adjustment"):
        lines += [
            "",
            "This legacy exit-10 result was re-evaluated from retained evidence using the displayed threshold. CI was not rerun.",
        ]
    lines += ["", "</details>", "", "<details open><summary>Change-scoped findings</summary>", ""]
    if report.get("findings_source") == "evidence":
        lines += [
            f"Recovered {report.get('finding_count', len(report['findings']))} finding entries from retained evidence; the primary JSON report was unavailable.",
            "These are retained review claims, not independently verified defects. Draft/final entries may overlap; counts are entries, not unique defects. An incomplete review remains incomplete after recovery.",
            "",
        ]
    for f in report["findings"]:
        lines += [
            f"#### {literal(f['severity'])} — {literal(f['path'])}:{literal(f['start_line'])}",
            "",
            literal(f["message"], block=True),
            "",
        ]
        if report.get("findings_source") == "evidence":
            lines += [
                f"- Provenance: {literal(f.get('rule_id'))} · {literal(f.get('source'))} · fingerprint {literal(f.get('fingerprint'))}"
            ]
        lines += [f"- Evidence: {literal(e)}" for e in f["evidence"]]
        if f["remediation"]:
            lines += [f"- Suggested fix: {literal(f['remediation'])}"]
    if not report["findings"]:
        lines += [
            "Change-scoped findings are unavailable; do not interpret missing evidence as a clean review."
            if report.get("findings_source") == "unavailable"
            else "No change-scoped findings in the available report. This alone is not an approval."
        ]
    if report.get("finding_count", 0) > len(report["findings"]):
        lines += ["Additional finding entries are retained in the private artifact."]
    lines += [
        "",
        "</details>",
        "",
        "<details><summary>Run health (review coverage and execution)</summary>",
        "",
    ]
    for f in report.get("run_health", []):
        lines += [
            f"- **{literal(f['severity'])}** — {literal(f['path'])}: {literal(f['message'])} {literal(f['remediation'])}"
        ]
    if not report.get("run_health"):
        lines += ["No run-health evidence was recorded."]
    lines += ["", "</details>", "", "<!-- mergecraft-review-body:v1 -->", "### Review summary", ""]
    lines += [
        literal(
            report.get("narrative")
            or "Agent narrative was not preserved by this run. The findings and deterministic evidence above are the available review record.",
            block=True,
        )
    ]
    if report["diagnostics"]:
        lines += ["", "### Diagnostic details", *[f"- {literal(d)}" for d in report["diagnostics"] if d]]
    body = "\n".join(lines)
    if len(body) > 60000:
        body = (
            body[:58000]
            + "\n\n</details>\nReport truncated. Full evidence is available in the private run artifacts."
        )
    return body


def workflow_review_body(run: dict, report: dict, url: str) -> str:
    """The review a CI workflow ran and uploaded, in the shape of the native review message."""
    footer = f"Commit `{run['head']}` · run `{run['id']}`\n\n[Full run, logs and artifacts — Tailscale access required]({url})"
    origin = (
        "This review ran inside a CI job of this pull request through mergeCraft's OpenAI Agents SDK "
        "integration, not in my-ci's review sandbox. my-ci publishes what the workflow reported: "
        "it is the workflow's claim, and CI's own result is reported separately."
    )
    if report["state"] == "unavailable":
        reason = "; ".join(report["diagnostics"]) or "no report"
        return (
            "### mergeCraft review (OpenAI Agents SDK): no report\n\n"
            f"{literal(reason)} A missing report is not a clean review; see the CI workflow's log.\n\n"
            f"{origin}\n\n{footer}"
        )
    review = report["workflow_review"]
    record = report["record"]
    lines = [
        "### mergeCraft review (OpenAI Agents SDK, run by CI)",
        "",
        f"- Outcome: **{literal(report['result_label'])}**",
        f"- Failure threshold: {literal(report['failure_threshold'])}",
        f"- Change: {literal(run['repo'])}#{run['pr']}",
        f"- Reviewed commit: `{run['head']}` · base `{run.get('base', 'unavailable')}`",
        f"- Provider: {literal(record['provider'])}",
        f"- Model: {literal(record['model'])}",
        f"- Tokens: {literal(record['tokens'])}",
        f"- Scope: {len(review['changed_files'])} files reviewed · "
        f"{len(review['omitted_files'])} generated files listed without content",
        f"- Dropped findings: {len(review['dropped'])} removed by mergeCraft's guardrails",
        f"- Run: `{run['id']}` · [Full run, logs and artifacts — Tailscale access required]({url})",
        f"- Publication path: my-ci native GitHub COMMENT review, from the CI artifact {WORKFLOW_REVIEW_ARTIFACT}",
        "",
        origin,
        "",
        "<details><summary>Review scope</summary>",
        "",
        "Files reviewed:",
    ]
    lines += [f"- {literal(f)}" for f in review["changed_files"]] or ["- none recorded"]
    lines += ["", "Changed files listed without content (generated, lockfiles):"]
    lines += [f"- {literal(f)}" for f in review["omitted_files"]] or ["- none"]
    lines += ["", "</details>", "", "<details open><summary>Change-scoped findings</summary>", ""]
    for f in report["findings"]:
        location = f"{f['path']}:{f['start_line']}" if f["start_line"] else f["path"]
        lines += [
            f"#### {literal(f['severity'])} — {literal(location)}",
            "",
            literal(f["message"], block=True),
            "",
        ]
        if f["remediation"]:
            lines += [f"- Suggested fix: {literal(f['remediation'])}", ""]
    if not report["findings"]:
        lines += [
            "No findings in the workflow's report. This alone is not an approval."
            if review["status"] == "reviewed"
            else "The workflow completed no review, so there are no findings to show."
        ]
    if report["finding_count"] > len(report["findings"]):
        lines += ["", "Additional findings are in the CI artifact."]
    lines += ["", "</details>", "", "<details><summary>Dropped findings</summary>", ""]
    lines += [f"- {literal(d)}" for d in review["dropped"]] or ["No findings were dropped."]
    lines += ["", "</details>", "", "### Review summary", ""]
    lines += [literal(report.get("narrative") or "The workflow reported no summary.", block=True)]
    if report["diagnostics"]:
        lines += ["", "### Diagnostic details", *[f"- {literal(d)}" for d in report["diagnostics"] if d]]
    body = "\n".join(lines)
    if len(body) > 60000:
        body = body[:58000] + "\n\n</details>\nReview truncated. The full report is in the CI artifact."
    return body
