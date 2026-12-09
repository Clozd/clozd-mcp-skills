#!/usr/bin/env python3
"""Offline contract tests for the shared AI review workflows and Gate evaluator."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CALLER = os.path.join(ROOT, ".github", "workflows", "ai-code-review.yml")
SHARED = os.path.join(ROOT, ".github", "workflows", "shared-ai-review.yml")
EVALUATOR = os.path.join(ROOT, "scripts", "evaluate-review-gate.py")

_spec = importlib.util.spec_from_file_location("evaluate_review_gate", EVALUATOR)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

IDENTITY = {
    "anthropic_federation_rule_id": "ANTHROPIC_FEDERATION_RULE_ID",
    "anthropic_organization_id": "ANTHROPIC_ORGANIZATION_ID",
    "anthropic_workspace_id": "ANTHROPIC_WORKSPACE_ID",
    "anthropic_service_account_id": "ANTHROPIC_SERVICE_ACCOUNT_ID",
}


def load_yaml(path):
    import yaml

    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    # YAML 1.1 parsers read the bare key `on` as True.
    if True in doc:
        doc["on"] = doc.pop(True)
    return doc


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def normalized(expr):
    return " ".join(str(expr).split())


class WorkflowContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caller = load_yaml(CALLER)
        cls.shared = load_yaml(SHARED)

    def test_ci_provisions_yaml_before_review_tests(self):
        ci = load_yaml(os.path.join(ROOT, ".github", "workflows", "ci.yml"))
        runs = [s.get("run", "").strip() for s in ci["jobs"]["versions"]["steps"]]
        install = next(i for i, run in enumerate(runs) if "pip install" in run and "PyYAML==" in run)
        for suite in ("test-review-workflows.py", "test-publish-review.py"):
            self.assertLess(install, runs.index("python3 scripts/" + suite))

    def test_caller_trigger_and_permissions(self):
        self.assertEqual(self.caller["on"], {"pull_request": {"types": ["opened", "ready_for_review", "synchronize"]}})
        self.assertEqual(self.caller["permissions"], {})
        self.assertEqual(list(self.caller["jobs"]), ["review"])

    def test_caller_job(self):
        job = self.caller["jobs"]["review"]
        self.assertEqual(job["uses"], "Clozd/clozd-mcp-skills/.github/workflows/shared-ai-review.yml@main")
        self.assertEqual(job["secrets"], "inherit")
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "write", "id-token": "write"})
        self.assertEqual(job["with"], {"skip_below_lines": 0, "sensitive_patterns": ".github/workflows/*"})

    def test_caller_guards(self):
        cond = normalized(self.caller["jobs"]["review"]["if"])
        for part in (
            "vars.SHARED_AI_REVIEW_ENABLED == 'true'",
            "github.event.pull_request.draft == false",
            "github.event.pull_request.base.ref == 'main'",
            "github.event.pull_request.head.repo.full_name == github.repository",
            "github.event.pull_request.user.type != 'Bot'",
        ):
            self.assertIn(part, cond)

    def test_no_forbidden_triggers(self):
        for doc in (self.caller, self.shared):
            text = json.dumps(doc["on"])
            for banned in ("pull_request_target", "labeled", "workflow_dispatch", "issue_comment"):
                self.assertNotIn(banned, text)

    def test_shared_is_workflow_call(self):
        self.assertEqual(list(self.shared["on"]), ["workflow_call"])
        inputs = self.shared["on"]["workflow_call"]["inputs"]
        self.assertEqual(sorted(inputs), ["sensitive_patterns", "skip_below_lines"])
        self.assertEqual(self.shared["permissions"], {})

    def test_shared_jobs(self):
        jobs = self.shared["jobs"]
        self.assertEqual(jobs["review"]["name"], "Review")
        self.assertEqual(jobs["gate"]["name"], "Gate")
        self.assertEqual(set(jobs["gate"]["needs"]), {"review", "publish"})
        self.assertEqual(jobs["publish"]["needs"], "review")
        self.assertNotIn("needs", jobs["review"])

    def test_only_review_gets_id_token(self):
        jobs = self.shared["jobs"]
        self.assertEqual(jobs["review"]["permissions"], {"contents": "read", "pull-requests": "read", "id-token": "write"})
        self.assertEqual(jobs["publish"]["permissions"], {"contents": "read", "pull-requests": "write"})
        self.assertEqual(jobs["gate"]["permissions"], {"contents": "read", "pull-requests": "read"})

    def test_shared_trust_rechecked(self):
        for name in ("review", "gate"):
            cond = normalized(self.shared["jobs"][name]["if"])
            for part in (
                "vars.SHARED_AI_REVIEW_ENABLED == 'true'",
                "github.event_name == 'pull_request'",
                "github.event.pull_request.draft == false",
                "github.event.pull_request.base.ref == 'main'",
                "github.event.pull_request.head.repo.full_name == github.repository",
                "github.event.pull_request.user.type != 'Bot'",
            ):
                self.assertIn(part, cond, name)
        review = normalized(self.shared["jobs"]["review"]["if"])
        self.assertIn("github.event.action == 'opened'", review)
        self.assertIn("github.event.action == 'ready_for_review'", review)
        self.assertNotIn("synchronize", review)
        self.assertIn("always()", normalized(self.shared["jobs"]["gate"]["if"]))

    def test_trusted_ref_is_main(self):
        for name in ("review", "publish", "gate"):
            checkouts = [
                s for s in self.shared["jobs"][name]["steps"]
                if s.get("with", {}).get("path") == ".trusted-review"
            ]
            self.assertEqual(len(checkouts), 1, name)
            self.assertEqual(checkouts[0]["with"]["repository"], "Clozd/clozd-mcp-skills")
            self.assertEqual(checkouts[0]["with"]["ref"], "main")
            self.assertIs(checkouts[0]["with"]["persist-credentials"], False)
            runs = "\n".join(s.get("run", "") for s in self.shared["jobs"][name]["steps"])
            trusted_script = "publish-review.py" if name == "review" else "evaluate-review-gate.py"
            self.assertIn(".trusted-review/scripts/" + trusted_script, runs)
            if name == "publish":
                self.assertEqual(len([s for s in self.shared["jobs"][name]["steps"] if "uses" in s]), 1)
            self.assertNotIn(" scripts/evaluate-review-gate.py", runs)

    def test_identity_variables(self):
        steps = self.shared["jobs"]["review"]["steps"]
        claude = [s for s in steps if str(s.get("uses", "")).startswith("anthropics/claude-code-action")]
        self.assertEqual(len(claude), 1)
        for key, var in IDENTITY.items():
            self.assertEqual(claude[0]["with"][key], "${{ vars.%s }}" % var)
        check = next(s for s in steps if s["name"] == "Require identity variables")
        for var in IDENTITY.values():
            self.assertEqual(check["env"][var], "${{ vars.%s }}" % var)
        self.assertIn('echo "::error::Missing $name"', check["run"])
        self.assertIn("exit 1", check["run"])
        names = [s["name"] for s in steps]
        self.assertEqual(names[0], "Require identity variables")
        self.assertLess(names.index("Require identity variables"), names.index("Fetch the review plugin"))
        publish = [s["name"] for s in self.shared["jobs"]["publish"]["steps"]]
        self.assertLess(publish.index("Fingerprint the newest report comment"), publish.index("Publish the validated findings"))

    def test_missing_variable_fails_with_message(self):
        steps = self.shared["jobs"]["review"]["steps"]
        script = next(s for s in steps if s["name"] == "Require identity variables")["run"]
        env = {k: "x" for k in IDENTITY.values()}
        env["PATH"] = os.environ["PATH"]
        ok = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        for var in IDENTITY.values():
            missing = dict(env)
            del missing[var]
            res = subprocess.run(["bash", "-c", script], env=missing, capture_output=True, text=True)
            self.assertEqual(res.returncode, 1, var)
            self.assertIn("Missing " + var, res.stdout)

    def test_fetch_credential_only_at_fetch(self):
        text = read(SHARED)
        self.assertEqual(text.count("secrets.SHARED_AI_REVIEW_FETCH_TOKEN"), 1)
        step = next(s for s in self.shared["jobs"]["review"]["steps"] if s["name"] == "Fetch the review plugin")
        self.assertEqual(step["env"]["FETCH_TOKEN"], "${{ secrets.SHARED_AI_REVIEW_FETCH_TOKEN }}")
        for field in ("REPO", "PATH"):
            secret = "SHARED_AI_REVIEW_PLUGIN_" + field
            self.assertEqual(step["env"]["PLUGIN_" + field], "${{ secrets.%s }}" % secret)
            self.assertNotIn("vars." + secret, text)
            self.assertEqual(text.count("secrets." + secret), 1)

    def test_prompt_and_classifier(self):
        steps = self.shared["jobs"]["review"]["steps"]
        classify = next(s for s in steps if s["name"] == "Select review areas")["run"]
        self.assertIn('git diff --name-status "${BASE_SHA}...${HEAD_SHA}"', classify)
        self.assertIn("classify-diff.sh", classify)
        self.assertIn("""awk '$1 == "RUN" { print $2 }'""", classify)
        self.assertIn("paste -sd, -", classify)
        claude = next(s for s in steps if str(s.get("uses", "")).startswith("anthropics/claude-code-action"))
        prompt = normalized(claude["with"]["prompt"])
        self.assertIn("/clozd-engineering-ai-code-review:code-review ${{ github.repository }}#${{ github.event.pull_request.number }}", prompt)
        self.assertIn("--emit-verdict", prompt)
        self.assertIn("--diff-range ${{ github.event.pull_request.base.sha }}...${{ github.event.pull_request.head.sha }}", prompt)
        for write_tool in ("gh pr comment", "gh api:"):
            self.assertNotIn(write_tool, claude["with"]["claude_args"])
        self.assertEqual(str(claude["with"]["show_full_output"]).lower(), "false")
        self.assertIn("--head-sha ${{ github.event.pull_request.head.sha }}", prompt)
        self.assertIn("--areas ${{ steps.classify.outputs.areas }}", prompt)

    def run_step(self, script, cwd, **env):
        self.assertEqual(self.shared["defaults"]["run"]["shell"], "bash")
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                              cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True)

    def test_pilot_inputs_and_admission_are_exact(self):
        for name in ("review", "gate"):
            guard = next(s for s in self.shared["jobs"][name]["steps"] if s["name"] == "Enforce pilot inputs")
            cases = [
                ("0", ".github/workflows/*", "main", "true", True),
                ("1", ".github/workflows/*", "main", "true", False),
                ("0", "*", "main", "true", False),
                ("0", ".github/workflows/*", "MAIN", "true", False),
                ("0", ".github/workflows/*", "main", "TRUE", False),
            ]
            for size, pattern, base, enabled, valid in cases:
                run = self.run_step(guard["run"], ROOT, SKIP_BELOW_LINES=size, SENSITIVE_PATTERNS=pattern,
                                    BASE_REF=base, PILOT_ENABLED=enabled)
                self.assertEqual(run.returncode == 0, valid)

    def test_partial_classifier_output_fails(self):
        step = next(s for s in self.shared["jobs"]["review"]["steps"] if s.get("id") == "classify")
        for var in ("base", "head"):
            self.assertEqual(step["env"][var.upper() + "_SHA"], "${{ github.event.pull_request.%s.sha }}" % var)
        with tempfile.TemporaryDirectory() as tmp:
            classifier = Path(tmp, "review-plugin/skills/review-dispatch/scripts/classify-diff.sh")
            classifier.parent.mkdir(parents=True)
            classifier.write_text("cat >/dev/null\necho 'RUN code-quality'\nexit 9\n")
            # Both sides of the comparison exist. The only failing stage is the classifier.
            run = self.run_step(step["run"], ROOT, BASE_SHA="HEAD", HEAD_SHA="HEAD", RUNNER_TEMP=tmp,
                                GITHUB_OUTPUT=str(Path(tmp, "output")))
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(Path(tmp, "output").exists())

    def test_partial_github_read_never_reaches_gate(self):
        step = next(s for s in self.shared["jobs"]["gate"]["steps"] if s["name"] == "Evaluate the review")
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "gh")
            fake.write_text("#!/bin/bash\nif [[ $2 == graphql ]]; then\n"
                            """echo '{"data":{"repository":{"pullRequest":{"reviewThreads":{"nodes":[]}}}}}'"""
                            "\nelse echo '[]'; fi\n[[ $2 != $FAIL_AT ]]\n")
            fake.chmod(0o755)
            for api in ("--paginate", "graphql"):
                run = self.run_step(step["run"], tmp, PATH=tmp + os.pathsep + os.environ["PATH"],
                                    FAIL_AT=api, REPO="fixture/test", PR_NUMBER="1", RUNNER_TEMP=tmp)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertNotIn("evaluate-review-gate.py", run.stderr)

    def test_thread_query_accepts_only_trusted_root_markers(self):
        step = next(s for s in self.shared["jobs"]["gate"]["steps"] if s["name"] == "Evaluate the review")
        query = step["run"]
        self.assertIn("comments(first: 1)", query)
        start = query.index("jq -s '[.[].data.repository.pullRequest.reviewThreads.nodes[]") + len("jq -s '")
        expression = query[start:query.index("'", start)]
        def root(kind, login, body):
            return {"author": {"__typename": kind, "login": login}, "body": body}
        trusted = root("Bot", "github-actions", "trusted marker")
        user = root("User", "github-actions", "untrusted marker")
        rows = [{"isResolved": True, "comments": {"nodes": comments}} for comments in
                ([user, trusted], [trusted, user], [root("Bot", "other-bot", "other")])]
        payload = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": rows}}}}}
        result = subprocess.run(["jq", "-s", expression], input=json.dumps(payload),
                                text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), [{"resolved": True, "body": "trusted marker"}])

    def test_no_private_literals_or_artifacts(self):
        text = read(SHARED) + read(CALLER)
        self.assertNotIn("upload-artifact", text)
        self.assertNotIn("engineering-claude", text)
        self.assertNotIn("claude-plugins/", text)


def comment(cid, updated, body, login="github-actions[bot]"):
    return {"id": cid, "updated_at": updated, "user": {"login": login}, "body": body}


def finding(fid="code-quality-x", severity="important", feasible=True, **extra):
    f = {"id": fid, "severity": severity, "feasible": feasible, "file": "a.ts", "line": 3, "short_summary": "s"}
    f.update(extra)
    return f


def report(sha, findings, sha_marker=True, blob=True):
    lines = ["<!-- clozd-ai-review -->"]
    if sha_marker:
        lines.append(f"<!-- ai-review-head-sha:{sha} -->")
    lines.append("## Review")
    if blob:
        lines.append("<!-- clozd-ai-review-findings-v1 " + json.dumps({"findings": findings}) + " -->")
    return "\n".join(lines)


def thread(fid, resolved):
    return {"resolved": resolved, "body": f"text\n<!-- clozd-finding-id:{fid} -->"}


B = "b" * 40
A = "a" * 40
T1 = "2026-01-01T00:00:00Z"
T2 = "2026-01-02T00:00:00Z"


def fresh(comments, threads=(), prior="", head=B, report_id=1):
    return gate.evaluate(comments, list(threads), head, True, prior, report_id)


def sync(comments, threads=(), head=B):
    return gate.evaluate(comments, list(threads), head, False, "")


class GateEvaluator(unittest.TestCase):
    def test_fingerprint(self):
        self.assertEqual(gate.fingerprint([]), "")
        cs = [comment(1, T1, report(A, [])), comment(2, T2, report(A, [])), comment(3, "2027", report(A, []), "mallory")]
        self.assertEqual(gate.fingerprint(cs), f"2:{T2}")
        self.assertEqual(gate.fingerprint([comment(4, T1, "no marker")]), "")

    def test_current_clean(self):
        r = fresh([comment(1, T1, report(B, []))])
        self.assertTrue(r["passed"])
        self.assertEqual(r["status"], f"fresh {B}")

    def test_feasible_important(self):
        cs = [comment(1, T1, report(B, [finding()]))]
        self.assertFalse(fresh(cs)["passed"])  # missing thread
        self.assertFalse(fresh(cs, [thread("code-quality-x", False)])["passed"])  # open
        self.assertTrue(fresh(cs, [thread("code-quality-x", True)])["passed"])  # resolved
        self.assertTrue(fresh(cs, [thread("code-quality-x", False), thread("code-quality-x", True)])["passed"])

    def test_advisory_important(self):
        cs = [comment(1, T1, report(B, [finding(feasible=False)]))]
        missing = fresh(cs)
        self.assertTrue(missing["passed"])
        self.assertEqual(len(missing["warnings"]), 1)
        self.assertFalse(fresh(cs, [thread("code-quality-x", False)])["passed"])  # open
        resolved = fresh(cs, [thread("code-quality-x", True)])
        self.assertTrue(resolved["passed"])
        self.assertEqual(resolved["warnings"], [])

    def test_nit_and_pre_existing_pass(self):
        for sev in ("nit", "pre-existing"):
            for feasible in (True, False):
                cs = [comment(1, T1, report(B, [finding(severity=sev, feasible=feasible)]))]
                self.assertTrue(fresh(cs)["passed"], sev)
                self.assertTrue(fresh(cs, [thread("code-quality-x", False)])["passed"], sev)

    def test_thread_marker_is_exact(self):
        cs = [comment(1, T1, report(B, [finding("abc")]))]
        self.assertFalse(fresh(cs, [thread("abcd", True)])["passed"])

    def test_spoofed_author_ignored(self):
        cs = [comment(1, T1, report(B, [finding()])), comment(2, T2, report(B, []), "mallory")]
        r = fresh(cs)
        self.assertFalse(r["passed"])
        self.assertEqual(gate.fingerprint(cs), f"1:{T1}")
        self.assertFalse(fresh([comment(2, T2, report(B, []), "mallory")])["passed"])
        self.assertFalse(sync([comment(2, T2, report(B, []), "mallory")])["passed"])

    def test_missing_report(self):
        self.assertFalse(fresh([])["passed"])
        self.assertFalse(sync([])["passed"])

    def test_unchanged_report_fails_fresh(self):
        cs = [comment(1, T1, report(B, []))]
        r = fresh(cs, prior=f"1:{T1}")
        self.assertFalse(r["passed"])
        self.assertIn("unchanged", r["error"])
        self.assertTrue(fresh(cs, prior=f"1:{T2}")["passed"])
        self.assertTrue(fresh(cs, prior="")["passed"])

    def test_fresh_uses_the_published_comment_id(self):
        cs = [comment(1, T1, report(B, [finding()])), comment(2, T2, report(B, []))]
        self.assertFalse(fresh(cs, report_id=1)["passed"])
        self.assertTrue(fresh(cs, report_id=2)["passed"])
        for missing in (None, "", 999):
            self.assertFalse(fresh(cs, report_id=missing)["passed"])

    def test_duplicate_or_truncated_findings_fail_closed(self):
        complete = report(B, []).splitlines()[-1]
        for extra in (complete, complete[:-3], "<!-- clozd-ai-review-findings-v1", "  " + complete):
            for body in (report(B, [finding()]) + "\n" + extra, extra + "\n" + report(B, [])):
                cs = [comment(1, T1, body)]
                for run in (fresh, sync):
                    self.assertFalse(run(cs)["passed"])

    def test_stale_sha_fails_fresh(self):
        r = fresh([comment(1, T1, report(A, []))])
        self.assertFalse(r["passed"])
        self.assertIn("stale", r["error"])
        self.assertFalse(fresh([comment(1, T1, report(B, []), "github-actions[bot]")], head="c" * 40)["passed"])

    def test_malformed_reports(self):
        bad_blobs = [
            "<!-- clozd-ai-review-findings-v1 {not json} -->",
            '<!-- clozd-ai-review-findings-v1 {"findings":"x"} -->',
            '<!-- clozd-ai-review-findings-v1 {"findings":[1]} -->',
        ]
        for blob in bad_blobs:
            body = f"<!-- clozd-ai-review -->\n<!-- ai-review-head-sha:{B} -->\n{blob}"
            self.assertFalse(fresh([comment(1, T1, body)])["passed"], blob)
            self.assertFalse(sync([comment(1, T1, body)])["passed"], blob)
        no_blob = report(B, [], blob=False)
        self.assertFalse(fresh([comment(1, T1, no_blob)])["passed"])
        no_sha = report(B, [], sha_marker=False)
        self.assertFalse(fresh([comment(1, T1, no_sha)])["passed"])
        self.assertFalse(sync([comment(1, T1, no_sha)])["passed"])

    def test_ambiguous_or_malformed_head(self):
        for body in (report("not-a-sha", []), report(A, []) + f"\n<!-- ai-review-head-sha:{B} -->"):
            self.assertFalse(fresh([comment(1, T1, body)])["passed"])
            self.assertFalse(sync([comment(1, T1, body)])["passed"])

    def test_invalid_finding_fields(self):
        cases = [
            finding(fid="Bad_ID"),
            finding(severity="critical"),
            finding(feasible="yes"),
            finding(feasible=1),
            finding(line="3"),
            finding(line=True),
            finding(file=None),
            finding(short_summary=5),
        ]
        for f in cases:
            self.assertFalse(fresh([comment(1, T1, report(B, [f]))])["passed"], f)
        missing = finding()
        del missing["id"]
        self.assertFalse(fresh([comment(1, T1, report(B, [missing]))])["passed"])

    def test_carry_forward_blocking(self):
        cs = [comment(1, T1, report(A, [finding()]))]
        r = sync(cs)
        self.assertFalse(r["passed"])
        self.assertEqual(r["status"], f"carried forward {A} to {B}")
        self.assertIn(f"carried forward {A} to {B}", gate.render(r))
        self.assertTrue(sync(cs, [thread("code-quality-x", True)])["passed"])

    def test_carry_forward_clean(self):
        r = sync([comment(1, T1, report(A, []))])
        self.assertTrue(r["passed"])
        self.assertEqual(r["status"], f"carried forward {A} to {B}")
        self.assertIn("No blocking findings", gate.render(r))

    def test_sync_on_current_sha(self):
        r = sync([comment(1, T1, report(B, []))])
        self.assertTrue(r["passed"])
        self.assertEqual(r["status"], f"fresh {B}")

    def test_newest_trusted_report_wins(self):
        cs = [comment(1, T1, report(A, [finding()])), comment(2, T2, report(B, []))]
        r = sync(cs)
        self.assertTrue(r["passed"])
        self.assertEqual(r["status"], f"fresh {B}")


class GateCli(unittest.TestCase):
    def run_gate(self, comments, threads, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {}
            for name, data in (("comments", comments), ("threads", threads)):
                paths[name] = os.path.join(tmp, name + ".json")
                with open(paths[name], "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
            summary = os.path.join(tmp, "summary.md")
            cmd = [sys.executable, EVALUATOR, "gate", "--comments", paths["comments"], "--threads", paths["threads"],
                   "--head-sha", B, "--summary-file", summary, *extra]
            res = subprocess.run(cmd, capture_output=True, text=True)
            with open(summary, encoding="utf-8") as fh:
                return res, fh.read()

    def test_exit_codes_and_summary(self):
        ok, summary = self.run_gate([comment(1, T1, report(A, []))], [], "--mode", "sync")
        self.assertEqual(ok.returncode, 0)
        self.assertIn(f"carried forward {A} to {B}", summary)
        bad, _ = self.run_gate([comment(1, T1, report(B, [finding()]))], [], "--mode", "fresh", "--report-id", "1")
        self.assertEqual(bad.returncode, 1)
        unchanged, _ = self.run_gate([comment(1, T1, report(B, []))], [], "--mode", "fresh", "--report-id", "1", "--prior-fingerprint", f"1:{T1}")
        self.assertEqual(unchanged.returncode, 1)

    def test_fingerprint_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([comment(7, T1, report(A, []))], fh)
            res = subprocess.run([sys.executable, EVALUATOR, "fingerprint", "--comments", path], capture_output=True, text=True)
            self.assertEqual(res.stdout.strip(), f"7:{T1}")


if __name__ == "__main__":
    unittest.main()
