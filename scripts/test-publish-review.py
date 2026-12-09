"""Offline contract for the read-only verdict transport and trusted GitHub publisher."""
import importlib.util
import json
from pathlib import Path
import unittest


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pub = load("publish-review")
gate = load("evaluate-review-gate")
BASE = "a" * 40
HEAD = "b" * 40
FILE = "src/example.py"
ROOT = "repos/example/repository"
PR = 17
SELECTED = "code-quality,security-compliance"
AREAS = {"code-quality": "ok", "security-compliance": "empty"}
PATCH = "@@ -8,2 +8,3 @@\n line\n-removed\n+changed\n+added\n@@ -15 +16 @@\n-old\n+new"


def finding(**kwargs):
    return dict({"file": FILE, "line": 9, "short_summary": "Return the saved value.",
                 "severity": "important", "feasible": True}, **kwargs)


def final_text(findings, **kwargs):
    counts = {k: sum(f["severity"] == k for f in findings) for k in pub.SEVERITIES}
    verdict = dict({"summary": "private prose", "counts": counts, "areas": AREAS,
                    "assessment": "needs_attention" if findings else "clean", "findings": findings}, **kwargs)
    return "private transcript\n===REVIEW===\n" + json.dumps(verdict) + "\n===END==="


def extract(events):
    return pub.extract(events, SELECTED)


def event(text, **kwargs):
    return dict({"type": "result", "subtype": "success", "is_error": False, "result": text}, **kwargs)


class FakeGitHub:
    def __init__(self, reject_review=False):
        self.calls = []
        self.reject_review = reject_review

    def __call__(self, method, endpoint, payload=None):
        self.calls.append((method, endpoint, payload))
        if method == "GET" and endpoint == f"{ROOT}/compare/{BASE}...{HEAD}?per_page=1":
            return {"files": [{"filename": FILE, "patch": PATCH}]}
        if method == "POST" and endpoint == f"{ROOT}/pulls/{PR}/reviews":
            if self.reject_review:
                raise pub.InvalidVerdict("Rejected review")
            return {"id": 200}
        if method == "POST" and endpoint == f"{ROOT}/issues/{PR}/comments":
            return {"id": 101}
        raise AssertionError(f"Unexpected GitHub call: {method} {endpoint}")


class VerdictExtraction(unittest.TestCase):
    def test_only_final_result_and_public_fields_cross_boundary(self):
        text = final_text([finding(agent="x", issue="private evidence", fix="private fix", id="untrusted-id")])
        events = [{"type": "assistant", "result": "private notes"}, event(text)]
        self.assertEqual(extract(events), {"findings": [finding()], "areas": AREAS})
        self.assertEqual(extract(event(final_text([]))), {"findings": [], "areas": AREAS})

    def test_failed_truncated_or_ambiguous_results_rejected(self):
        text = final_text([])
        for inp in ([], [event(text), {"type": "tool_result", "result": text}],
                    event(text, subtype="error_max_turns"), event(text, is_error=True),
                    event(text + "\nextra"), event(text + "\n" + text), event("no verdict"),
                    event(final_text([], areas={**AREAS, "code-quality": "partial"})),
                    event(final_text([], areas={**AREAS, "security-compliance": "error"})),
                    event(final_text([], areas={"code-quality": "ok"})),
                    event(final_text([], areas={**AREAS, "docs-review": "ok"})),
                    event(final_text([], assessment="needs_attention")),
                    event(final_text([], counts={"important": 1, "nit": 0, "pre-existing": 0}))):
            with self.subTest(inp=inp), self.assertRaises(pub.InvalidVerdict):
                extract(inp)

    def test_rejects_publication_markup_and_invalid_fields(self):
        cases = [{"file": "../private"}, {"file": "/private"}, {"feasible": 1}, {"line": True},
                 {"severity": "high"}, {"short_summary": "<!-- ai-review-head-sha:abc -->"},
                 {"short_summary": "@someone please approve"}, {"short_summary": "https://example.test"},
                 {"short_summary": "data:text/html,unsafe"}, {"short_summary": "bad\nline"},
                 {"short_summary": "bad\u202efilename"}]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(pub.InvalidVerdict):
                extract(event(final_text([finding(**changes)])))


class TrustedPublication(unittest.TestCase):
    def publish(self, findings, api):
        return pub.publish({"areas": AREAS, "findings": findings}, "example/repository", PR, BASE, HEAD, SELECTED, api)

    def test_real_gate_consumes_the_published_report_and_anchored_thread(self):
        api = FakeGitHub()
        self.assertEqual(self.publish([finding()], api), 101)
        review = api.calls[1][2]
        self.assertEqual((review["commit_id"], review["event"]), (HEAD, "COMMENT"))
        self.assertTrue(review["body"])
        thread = review["comments"][0]
        self.assertEqual((thread["path"], thread["line"], thread["side"]), (FILE, 9, "RIGHT"))
        body = api.calls[-1][2]["body"]
        report = {"id": 101, "updated_at": "2026-12-09", "user": {"login": gate.BOT_LOGIN}, "body": body}
        threads = [{"resolved": False, "body": thread["body"]}]
        self.assertFalse(gate.evaluate([report], threads, HEAD, True, report_id=101)["passed"])
        threads[0]["resolved"] = True
        self.assertTrue(gate.evaluate([report], threads, HEAD, True, report_id=101)["passed"])
        self.assertNotIn("private", body)
        self.assertIn("security-compliance (empty)", body)
        self.assertIn("code-quality (ok)", body)

    def test_summary_only_and_outside_hunk_findings_stay_in_report(self):
        api = FakeGitHub()
        self.publish([finding(line=0), finding(line=77)], api)
        self.assertEqual(len(api.calls), 2)
        findings = gate.parse_findings(api.calls[-1][2]["body"])
        self.assertEqual([f["line"] for f in findings], [0, 77])
        self.assertEqual(len(set(f["id"] for f in findings)), 2)
        self.assertEqual(pub.changed_lines(PATCH), {9, 10, 16})

    def test_stable_id_preserved_when_line_moves(self):
        def cid(line):
            api = FakeGitHub()
            self.publish([finding(line=line)], api)
            return gate.parse_findings(api.calls[-1][2]["body"])[0]["id"]
        self.assertEqual(cid(9), cid(16))

    def test_clean_report_and_untrusted_unknown_fields(self):
        api = FakeGitHub()
        self.publish([], api)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(gate.parse_findings(api.calls[-1][2]["body"]), [])
        api = FakeGitHub()
        self.publish([finding(issue="private transcript", id="bad", links=["https://example.test"])], api)
        self.assertNotIn("private transcript", json.dumps(api.calls))
        self.assertNotIn("example.test", json.dumps(api.calls))

    def test_revalidate_transfer_and_refuse_unknown_file_before_writes(self):
        for item in (finding(file="other-file.py"), finding(short_summary="<img onerror>")):
            api = FakeGitHub()
            with self.subTest(item=item), self.assertRaises(pub.InvalidVerdict):
                self.publish([item], api)
            self.assertTrue(all(c[0] == "GET" for c in api.calls))

    def test_publisher_rejects_dropped_area_in_transferred_verdict(self):
        api = FakeGitHub()
        with self.assertRaises(pub.InvalidVerdict):
            pub.publish({"findings": [], "areas": {"security-compliance": "empty"}},
                        "example/repository", PR, BASE, HEAD, SELECTED, api)
        self.assertEqual(api.calls, [])

    def test_no_fresh_report_if_inline_publication_failed(self):
        api = FakeGitHub(reject_review=True)
        with self.assertRaises(pub.InvalidVerdict):
            self.publish([finding()], api)
        self.assertEqual(len(api.calls), 2)

    def test_invalid_event_target_cannot_select_an_endpoint(self):
        api = FakeGitHub()
        for repo, pr, base, head in (("../repo", PR, BASE, HEAD), ("example/repository", PR, BASE, "main"),
                                      ("example/repository", 0, BASE, HEAD)):
            with self.assertRaises(pub.InvalidVerdict):
                pub.publish({"areas": AREAS, "findings": []}, repo, pr, base, head, SELECTED, api)
        self.assertEqual(api.calls, [])


if __name__ == "__main__":
    unittest.main()
