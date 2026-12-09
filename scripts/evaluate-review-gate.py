#!/usr/bin/env python3
"""Gate evaluator for the shared AI review.

The Review and Gate jobs run this file from the trusted checkout, and
scripts/test-review-workflows.py imports it, so Actions and tests run the same code.

  evaluate-review-gate.py fingerprint --comments comments.json
  evaluate-review-gate.py gate --comments comments.json --threads threads.json \
      --head-sha SHA --mode fresh|sync [--report-id ID (fresh)] [--prior-fingerprint ID:UPDATED_AT] [--summary-file F]

comments.json: [{id, updated_at, user: {login}, body}, ...]
threads.json:  [{resolved: bool, body: str}, ...]  (body = the trusted review bot's root comment)
"""
import argparse
import json
import re
import sys

BOT_LOGIN = "github-actions[bot]"
REPORT_MARKER = "<!-- clozd-ai-review -->"
FINDINGS_PREFIX = "<!-- clozd-ai-review-findings-v1 "
SHA_RE = re.compile(r"<!-- ai-review-head-sha:([0-9a-f]{40}) -->")
THREAD_RE = re.compile(r"<!-- clozd-finding-id:([a-z0-9-]+) -->")
ID_RE = re.compile(r"[a-z0-9-]+")
SEVERITIES = ("important", "nit", "pre-existing")


class ReportError(Exception):
    """The report cannot be trusted or parsed."""


def newest_report(comments):
    trusted = [
        c
        for c in comments
        if isinstance(c, dict)
        and isinstance(c.get("user"), dict)
        and c["user"].get("login") == BOT_LOGIN
        and isinstance(c.get("body"), str)
        and REPORT_MARKER in c["body"]
    ]
    if not trusted:
        return None
    return max(trusted, key=lambda c: (str(c.get("updated_at")), int(c.get("id", 0))))


def fingerprint(comments):
    report = newest_report(comments)
    return "" if report is None else f"{report['id']}:{report['updated_at']}"


def parse_findings(body):
    # Count even incomplete markers so a second payload cannot override the first.
    marker = FINDINGS_PREFIX.rstrip()
    if body.count(marker) != 1:
        raise ReportError("review report needs exactly one findings block")
    line = next(line.rstrip() for line in body.splitlines() if marker in line)
    if not line.startswith(FINDINGS_PREFIX) or not line.endswith("-->"):
        raise ReportError("malformed findings block")
    try:
        data = json.loads(line[len(FINDINGS_PREFIX):-3])
    except ValueError as err:
        raise ReportError(f"findings block is not valid JSON: {err}") from err
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ReportError("findings block has no findings list")
    findings = data["findings"]
    for i, f in enumerate(findings):
        if not isinstance(f, dict):
            raise ReportError(f"finding {i} is not an object")
        if not (isinstance(f.get("id"), str) and ID_RE.fullmatch(f["id"])):
            raise ReportError(f"finding {i} has an invalid id")
        if f.get("severity") not in SEVERITIES:
            raise ReportError(f"finding {f['id']} has an invalid severity")
        if not isinstance(f.get("feasible"), bool):
            raise ReportError(f"finding {f['id']} has a non-boolean feasible")
        if not isinstance(f.get("file"), str) or not isinstance(f.get("short_summary"), str):
            raise ReportError(f"finding {f['id']} needs string file and short_summary")
        if not isinstance(f.get("line"), int) or isinstance(f["line"], bool):
            raise ReportError(f"finding {f['id']} has a non-integer line")
    return findings


def report_sha(body):
    markers = [line for line in body.splitlines() if line.startswith("<!-- ai-review-head-sha:")]
    if len(markers) != 1:
        return None
    match = SHA_RE.fullmatch(markers[0])
    return match.group(1) if match else None


def thread_states(threads):
    """Map finding id -> list of resolved flags, one per matching thread."""
    states = {}
    for t in threads:
        body = t.get("body")
        if not isinstance(body, str):
            continue
        for fid in set(THREAD_RE.findall(body)):
            states.setdefault(fid, []).append(t.get("resolved") is True)
    return states


def judge(finding, states):
    """Return ('block'|'warn'|'pass', reason)."""
    if finding["severity"] != "important":
        return "pass", ""
    flags = states.get(finding["id"], [])
    # A resolved matching thread records human acknowledgment for either kind of Important.
    if any(flags):
        return "pass", ""
    if flags:
        return "block", "open thread"
    if finding["feasible"]:
        return "block", "no thread"
    return "warn", "no thread (infeasible)"


def evaluate(comments, threads, head_sha, fresh, prior_fingerprint="", report_id=None):
    """Return {passed, status, blocking, warnings, error}."""
    result = {"passed": False, "status": "", "blocking": [], "warnings": [], "error": ""}
    if fresh:
        if not report_id or not re.fullmatch(r"[1-9][0-9]*", str(report_id)):
            result["error"] = "missing or invalid published report ID"
            return result
        comments = [c for c in comments if isinstance(c, dict) and str(c.get("id")) == str(report_id)]
    report = newest_report(comments)
    if report is None:
        result["error"] = "no trusted review report"
        return result
    if fresh and fingerprint(comments) == (prior_fingerprint or ""):
        result["error"] = "review report unchanged since before this run"
        return result
    sha = report_sha(report["body"])
    if sha is None:
        result["error"] = "review report needs exactly one valid head SHA marker"
        return result
    if fresh and sha != head_sha:
        result["error"] = f"stale review report for {sha}, expected {head_sha}"
        return result
    try:
        findings = parse_findings(report["body"])
    except ReportError as err:
        result["error"] = str(err)
        return result
    result["status"] = f"fresh {head_sha}" if sha == head_sha else f"carried forward {sha} to {head_sha}"
    states = thread_states(threads)
    for f in findings:
        verdict, reason = judge(f, states)
        if verdict == "block":
            result["blocking"].append(f"{f['id']}: {reason}")
        elif verdict == "warn":
            result["warnings"].append(f"{f['id']}: {reason}")
    result["passed"] = not result["blocking"]
    return result


def render(result):
    lines = []
    if result["error"]:
        lines.append(f"Gate failed: {result['error']}")
        return "\n".join(lines)
    lines.append(result["status"])
    lines.append("Gate passed" if result["passed"] else "Gate failed")
    if result["passed"] and not result["warnings"] and not result["blocking"]:
        lines.append("No blocking findings")
    lines += [f"Blocking: {b}" for b in result["blocking"]]
    lines += [f"Warning: {w}" for w in result["warnings"]]
    return "\n".join(lines)


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    fp = sub.add_parser("fingerprint")
    fp.add_argument("--comments", required=True)
    gate = sub.add_parser("gate")
    gate.add_argument("--comments", required=True)
    gate.add_argument("--threads", required=True)
    gate.add_argument("--head-sha", required=True)
    gate.add_argument("--mode", choices=("fresh", "sync"), required=True)
    gate.add_argument("--prior-fingerprint", default="")
    gate.add_argument("--report-id", help="comment ID returned by this run’s publisher (fresh mode)")
    gate.add_argument("--summary-file")
    args = parser.parse_args(argv)

    if args.cmd == "fingerprint":
        print(fingerprint(_load(args.comments)))
        return 0
    result = evaluate(
        _load(args.comments),
        _load(args.threads),
        args.head_sha,
        args.mode == "fresh",
        args.prior_fingerprint,
        args.report_id,
    )
    text = render(result)
    print(text)
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
