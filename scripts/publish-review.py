#!/usr/bin/env python3
"""Transfer only the review verdict; render and publish it in a separate trusted job."""
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

SEVERITIES = ("important", "nit", "pre-existing")
SHA = re.compile(r"[0-9a-f]{40}")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
MAX_PAYLOAD = 60_000
MAX_FINDINGS = 100
REVIEW_AREAS = {"security-compliance", "code-quality", "integration-auditor", "dependencies-modified",
                "test-coverage-analysis", "docs-review", "iac-review"}


class InvalidVerdict(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvalidVerdict(message)


def public_text(value, limit):
    require(isinstance(value, str) and 0 < len(value.strip()) <= limit, "Invalid finding text")
    value = unicodedata.normalize("NFKC", value.strip())
    require(not any(unicodedata.category(c).startswith("C") for c in value), "Unsupported text character")
    require(not re.search(r"<|>|@|://|\b(?:www\.|data:|mailto:|javascript:)|\]\(|\b(?:gh[pousr]_|github_pat_|sk-ant-|AKIA)[A-Za-z0-9_-]+", value, re.I),
            "Finding contains markup, an address or a credential-shaped value")
    return value


def normalize(findings):
    require(isinstance(findings, list) and len(findings) <= MAX_FINDINGS, "Invalid findings list")
    result = []
    for item in findings:
        require(isinstance(item, dict), "Invalid finding")
        severity, feasible, line = (item.get(k) for k in ("severity", "feasible", "line"))
        require(severity in SEVERITIES and type(feasible) is bool, "Invalid severity or feasibility")
        require(type(line) is int and 0 <= line <= 2**31-1, "Invalid finding line")
        path = public_text(item.get("file"), 300)
        require(not any(p in ("", ".", "..") for p in path.split("/")) and "\\" not in path,
                "Invalid finding file")
        summary = public_text(item.get("short_summary"), 240)
        result.append(dict(severity=severity, feasible=feasible, file=path, line=line, short_summary=summary))
    return result


def coverage(areas, selected):
    selected = set(selected.split(","))
    require(selected <= REVIEW_AREAS, "Classifier returned an unknown area")
    selected.add("security-compliance")  # always included by the review command
    require(isinstance(areas, dict) and set(areas) == selected, "Verdict coverage differs from selected areas")
    require(all(v in ("ok", "empty") for v in areas.values()), "Review coverage is incomplete")
    return dict(sorted(areas.items()))


def extract(execution, selected):
    # claude-code-action exposes its JSON event array. Intermediate events include
    # tool results and private files. Only the final successful SDK result is eligible.
    event = execution[-1] if isinstance(execution, list) and execution else execution
    require(isinstance(event, dict) and event.get("type") == "result" and event.get("subtype") == "success"
            and event.get("is_error") is not True, "Missing successful final review result")
    final = event.get("result")
    require(isinstance(final, str), "Missing final review text")
    lines = final.rstrip().splitlines()
    require(lines.count("===REVIEW===") == lines.count("===END===") == 1
            and lines[-1] == "===END===", "Missing or ambiguous final review verdict")
    verdict = json.loads("\n".join(lines[lines.index("===REVIEW===") + 1:-1]))
    require(isinstance(verdict, dict), "Invalid verdict object")
    findings = normalize(verdict.get("findings"))
    counts = {k: sum(f["severity"] == k for f in findings) for k in SEVERITIES}
    reported = verdict.get("counts")
    require(reported == counts and all(type(n) is int for n in reported.values()),
            "Review counts disagree with findings")
    areas = coverage(verdict.get("areas"), selected)
    expected_assessment = "needs_attention" if counts["important"] else "minor" if findings else "clean"
    require(verdict.get("assessment") == expected_assessment, "Assessment disagrees with findings")
    return {"areas": areas, "findings": findings}


def changed_lines(patch):
    """Only added right-side lines can anchor the plugin's changed-line findings."""
    result, current = set(), None
    for line in (patch or "").splitlines():
        hunk = HUNK.match(line)
        if hunk:
            current = int(hunk[1])
        elif current is not None and line.startswith(("+", " ")):
            if line.startswith("+"):
                result.add(current)
            current += 1
    return result


def github(method, endpoint, payload=None):
    # Arguments and endpoint come only from this script and trusted event fields.
    # Never allow gh to echo a failed API payload or dump its contents to logs.
    args = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
    if payload is not None:
        args.extend(["--input", "-"])
    proc = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                          capture_output=True, text=True, check=False)
    require(proc.returncode == 0, f"GitHub {method} failed during review publication")
    return json.loads(proc.stdout)


def metadata(findings, areas):
    encoded = json.dumps({"findings": findings, "areas": areas}, ensure_ascii=True, separators=(",", ":"))
    # HTML comment data may never contain a close delimiter. JSON escapes are
    # decoded by the evaluator, preserving the exact public file names and text.
    for char in "<>&-":
        encoded = encoded.replace(char, f"\\u{ord(char):04x}")
    return f"<!-- clozd-ai-review-findings-v1 {encoded} -->"


def code_text(value):
    # A literal HTML code span escapes model text and disables Markdown markup.
    return "<code>" + html.escape(value, quote=True) + "</code>"


def publish(verdict, repo, pr, base_sha, head_sha, selected, api=github):
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            and all(p not in (".", "..") for p in repo.split("/"))
            and type(pr) is int and pr > 0 and SHA.fullmatch(base_sha) and SHA.fullmatch(head_sha),
            "Invalid GitHub event identity")
    require(isinstance(verdict, dict) and set(verdict) == {"areas", "findings"}, "Invalid review transfer")
    findings = normalize(verdict["findings"])  # the read-only job's artifact is untrusted
    areas = coverage(verdict["areas"], selected)
    api_root = f"repos/{repo}"
    files = api("GET", f"{api_root}/compare/{base_sha}...{head_sha}?per_page=1")["files"]
    anchors = {f["filename"]: changed_lines(f.get("patch")) for f in files}
    previous_ids = {}
    inline = []
    published_findings = []
    report = ["<!-- clozd-ai-review -->", f"<!-- ai-review-head-sha:{head_sha} -->", "",
              f"AI review completed with {len(findings)} finding(s).",
              "Coverage: " + ", ".join(f"{area} ({status})" for area, status in areas.items()) + "."]
    for finding in sorted(findings, key=lambda f: (f["file"], f["line"], f["short_summary"])):
        path, line, summary = finding["file"], finding["line"], finding["short_summary"]
        require(path in anchors, "Finding outside the reviewed comparison")
        # Line shifts retain the ID. Repeated descriptions in one file are
        # distinguished by position order rather than by the absolute line.
        digest = hashlib.sha256(json.dumps([path, summary], ensure_ascii=True).encode()).hexdigest()[:24]
        count = previous_ids.get(digest, 0) + 1
        previous_ids[digest] = count
        fid = f"finding-{digest}-{count}"
        published_findings.append(dict(finding, id=fid))
        description = f"**{finding['severity']}** · {code_text(summary)}"
        report.append(f"\n- {code_text(path + ':' + str(line))} · {description}")
        if line in anchors[path]:
            inline.append({"path": path, "line": line, "side": "RIGHT",
                           "body": f"{description}\n\n<!-- clozd-finding-id:{fid} -->"})
    report.extend(["", metadata(published_findings, areas)])
    body = "\n".join(report)
    require(len(body.encode()) <= MAX_PAYLOAD, "Review exceeds the comment size limit")
    # Publish inline findings first: a partial publication must never appear as a
    # complete trusted report to Gate. Each batch uses the immutable event commit.
    for i in range(0, len(inline), 25):
        api("POST", f"{api_root}/pulls/{pr}/reviews",
            {"event": "COMMENT", "body": "AI review findings for this commit.",
             "commit_id": head_sha, "comments": inline[i:i + 25]})
    receipt = api("POST", f"{api_root}/issues/{pr}/comments", {"body": body})
    require(type(receipt.get("id")) is int and receipt["id"] > 0, "Missing report receipt")
    return receipt["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    reader = commands.add_parser("extract")
    reader.add_argument("--areas", required=True)
    reader.add_argument("--execution-file", type=Path, required=True)
    reader.add_argument("--output", type=Path, required=True)
    writer = commands.add_parser("publish")
    writer.add_argument("--areas", required=True)
    writer.add_argument("--verdict", type=Path, required=True)
    writer.add_argument("--repo", required=True)
    writer.add_argument("--pr", type=int, required=True)
    writer.add_argument("--base-sha", required=True)
    writer.add_argument("--head-sha", required=True)
    args = parser.parse_args()
    try:
        if args.command == "extract":
            verdict = extract(json.loads(args.execution_file.read_text()), args.areas)
            args.output.write_text(json.dumps(verdict))
        else:
            require(args.verdict.stat().st_size <= 2 * MAX_PAYLOAD, "Review transfer too large")
            receipt = publish(json.loads(args.verdict.read_text()), args.repo, args.pr, args.base_sha, args.head_sha, args.areas)
            if os.getenv("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                    print(f"report_id={receipt}", file=output)
            print(f"Published review report {receipt}")
    except InvalidVerdict as err:
        sys.exit(str(err))
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("Review data could not be processed")


if __name__ == "__main__":
    main()
