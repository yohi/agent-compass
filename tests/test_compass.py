import gzip
import json
from email.message import Message
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import compass
import discovery
import evaluation
from evaluation_test_helpers import reseal_with_unavailable_commit


class FetchResponse:
    def __init__(self, body, *, content_encoding=None, charset="utf-8"):
        self.body = body
        self.read_limits = []
        self.headers = Message()
        self.headers["Content-Type"] = f"text/html; charset={charset}"
        if content_encoding is not None:
            self.headers["Content-Encoding"] = content_encoding

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size=-1):
        self.read_limits.append(size)
        return self.body[:size] if size >= 0 else self.body

    def geturl(self):
        return "https://example.org/docs"


class FetchOpener:
    def __init__(self, response):
        self.response = response
        self.timeout = None

    def open(self, request, timeout):
        self.timeout = timeout
        return self.response


class RegistryTests(unittest.TestCase):
    @staticmethod
    def historical_evidence():
        commit = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"
        raw = evaluation.read_case_blob(compass.ROOT, commit, "AGENTS.md")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(raw)
            return evaluation.run_case(
                "bp-001-root-agent-command-contract",
                root,
                commit=commit,
                environment=evaluation.current_environment(),
                git_root=compass.ROOT,
            )

    def test_registry_and_generated_doc(self):
        sources, targets, practices = compass.load_registry()
        self.assertGreaterEqual(len(sources), 20)
        self.assertEqual(compass.render(sources, targets, practices),
                         (compass.ROOT / "docs/BEST_PRACTICES.md").read_text(encoding="utf-8"))
        cursor = sources["cursor-rules"]
        self.assertEqual(
            {key: cursor[key] for key in
             ("id", "publisher", "url", "target", "kind", "checked", "format")},
            {
                "id": "cursor-rules",
                "publisher": "Cursor",
                "url": "https://prod.cursor.com/docs/rules",
                "target": "cursor",
                "kind": "official-docs",
                "checked": "2026-11-27",
                "format": "html",
            },
        )
        self.assertEqual(practices["BP-012"]["evidence"], ["cursor-rules"])

    def test_duplicate_id(self):
        with self.assertRaises(ValueError):
            compass.index([{"id": "a"}, {"id": "a"}])

    def test_model_unknown(self):
        with self.assertRaises(ValueError):
            compass.main(["show", "--target", "unknown"])

    def copied_registry(self, directory):
        target = Path(directory) / "registry"
        shutil.copytree(compass.ROOT / "registry", target)
        return target

    def test_registry_rejects_invalid_evaluation_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            path = registry / "evaluation-cases.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["cases"][0]["unknown"] = "must be rejected"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "case fields"):
                compass.load_registry(Path(tmp))

    def test_registry_rejects_synthetic_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            evidence = self.historical_evidence()
            evidence["provenance"] = "synthetic_fixture"
            path = registry / "evaluation-evidence.json"
            path.write_text(
                json.dumps({"schema_version": 1, "evaluations": [evidence]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "synthetic"):
                compass.load_registry(Path(tmp))

    def test_registry_rejects_self_consistent_evidence_for_missing_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            evidence = self.historical_evidence()
            reseal_with_unavailable_commit(evidence)
            (registry / "evaluation-evidence.json").write_text(
                json.dumps({"schema_version": 1, "evaluations": [evidence]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "target commit is unavailable"):
                compass.load_registry(Path(tmp), git_root=compass.ROOT)

    def test_legacy_registry_without_both_evaluation_files_remains_loadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            (registry / "evaluation-cases.json").unlink()
            (registry / "evaluation-evidence.json").unlink()
            loaded = compass.load_registry(Path(tmp))
        self.assertEqual(len(loaded[2]), 76)

    def test_registry_rejects_only_one_evaluation_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            (registry / "evaluation-evidence.json").unlink()
            with self.assertRaisesRegex(ValueError, "evaluation registry files"):
                compass.load_registry(Path(tmp))

    def test_registry_rejects_unknown_source_monitoring_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.copied_registry(tmp)
            path = registry / "sources.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            source = next(row for row in data if row["id"] == "cursor-rules")
            source["monitoring"] = {
                "status": "paused",
                "reason": "unknown state",
                "approval": "owner",
            }
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid source monitoring"):
                compass.load_registry(Path(tmp), git_root=compass.ROOT)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.sources = {"s": {"url": "https://example.org/docs"}}
        self.fp = compass.fingerprint("original content\n" * 10)

    def test_first_baseline_then_unchanged(self):
        state, events = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        self.assertEqual(events, [{"id": "s", "event": "baseline"}])
        after, events = compass.monitor(self.sources, state, lambda s, h: self.fp)
        self.assertEqual(after, state)
        self.assertEqual(events, [])

    def test_change(self):
        before, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        after, events = compass.monitor(self.sources, before,
                                        lambda s, h: compass.fingerprint("new content\n" * 10))
        self.assertEqual(events[0]["event"], "changed")
        self.assertNotEqual(before, after)

    def test_error_preserves_baseline_and_recovers(self):
        before, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)

        def failure(s, h):
            raise OSError("untrusted content must not be persisted")
        state, events = compass.monitor(self.sources, before, failure)
        self.assertEqual(state["s"]["fingerprint"], self.fp)
        self.assertEqual(events[0]["event"], "fetch_error")
        self.assertNotIn("untrusted", json.dumps(state))
        _, repeated = compass.monitor(self.sources, state, failure)
        self.assertEqual(repeated, [])
        _, recovered = compass.monitor(self.sources, state, lambda s, h: self.fp)
        self.assertEqual(recovered[0]["event"], "recovered")

    def test_changed_url_resets_baseline(self):
        before, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        new = {"s": {"url": "https://example.org/other"}}
        _, events = compass.monitor(new, before, lambda s, h: self.fp)
        self.assertEqual(events[0]["event"], "baseline")

    def test_removed(self):
        before, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        _, events = compass.monitor({}, before)
        self.assertEqual(events, [{"id": "s", "event": "removed"}])

    def test_issue_state_roundtrip(self):
        state, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        body = "report\n" + compass.MARKER + json.dumps(state) + "\n-->"
        self.assertEqual(compass.issue_state(body), state)
        with self.assertRaises(ValueError):
            compass.issue_state("missing")

    def test_suspended_github_monitor_is_not_a_failure(self):
        sources = {
            "cursor-rules": {
                "url": "https://prod.cursor.com/docs/rules",
                "monitoring": {
                    "status": "suspended",
                    "reason": "cross-host redirect outside the approved source boundary",
                    "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
                },
            },
        }
        state, _ = compass.monitor(sources, {}, lambda *_: self.fail("unexpected fetch"))
        issue = {
            "title": compass.ISSUE_TITLE,
            "user": {"login": "github-actions[bot]"},
            "number": 1,
            "body": compass.MARKER + json.dumps(state) + "\n-->",
        }
        with patch.object(compass, "gh", return_value=[[issue]]) as gh, \
                patch.object(compass, "monitor", return_value=(state, [])):
            self.assertEqual(compass.github_monitor("owner/repo", sources), 0)
            self.assertEqual(gh.call_count, 1)

    def test_unchanged_github_does_not_write(self):
        state, _ = compass.monitor(self.sources, {}, lambda s, h: self.fp)
        issue = {"title": compass.ISSUE_TITLE, "user": {"login": "github-actions[bot]"},
                 "number": 1, "body": compass.MARKER + json.dumps(state) + "\n-->"}
        with patch.object(compass, "gh", return_value=[[issue]]) as gh, \
                patch.object(compass, "monitor", return_value=(state, [])):
            self.assertEqual(compass.github_monitor("owner/repo", self.sources), 0)
            self.assertEqual(gh.call_count, 1)

    def test_failed_github_first_fetch_reports_error(self):
        state = {"s": {"url": self.sources["s"]["url"], "status": "error",
                       "fingerprint": None, "error": "OSError"}}
        with patch.object(compass, "gh", side_effect=[[[]], {}]) as gh, \
                patch.object(compass, "monitor", return_value=(state, [])):
            self.assertEqual(compass.github_monitor("owner/repo", self.sources), 1)
            self.assertEqual(gh.call_count, 2)

    def test_suspended_source_is_not_fetched_or_counted_as_success(self):
        reason = "cross-host redirect outside the approved source boundary"
        sources = {
            "cursor-rules": {
                "url": "https://prod.cursor.com/docs/rules",
                "monitoring": {
                    "status": "suspended",
                    "reason": reason,
                    "approval": "owner",
                },
            },
        }
        fingerprint = compass.fingerprint("last successful content\n" * 10)
        previous = {
            "cursor-rules": {
                "url": sources["cursor-rules"]["url"],
                "status": "error",
                "fingerprint": fingerprint,
                "error": "ValueError",
            },
        }

        def unexpected_fetch(*_):
            self.fail("suspended source must not be fetched")

        state, events = compass.monitor(sources, previous, unexpected_fetch)
        self.assertEqual(state["cursor-rules"]["status"], "suspended")
        self.assertEqual(state["cursor-rules"]["fingerprint"], fingerprint)
        self.assertEqual(events, [{
            "id": "cursor-rules",
            "event": "suspended",
            "reason": reason,
        }])
        report = compass.summary(sources, state, events)
        self.assertIn("Registered sources: 1", report)
        self.assertIn("Monitored sources: 0", report)
        self.assertIn("Successful sources: 0", report)
        self.assertIn("Suspended sources: 1", report)
        self.assertIn(reason, report)

    def test_active_sources_still_fetch_when_another_source_is_suspended(self):
        sources = {
            "active": {"url": "https://example.org/active"},
            "cursor-rules": {
                "url": "https://prod.cursor.com/docs/rules",
                "monitoring": {
                    "status": "suspended",
                    "reason": "cross-host redirect outside the approved source boundary",
                    "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
                },
            },
        }
        fetched = []
        state, _ = compass.monitor(
            sources, {},
            lambda source, hosts: fetched.append(source["url"]) or self.fp,
        )
        self.assertEqual(fetched, ["https://example.org/active"])
        self.assertEqual(state["active"]["status"], "ok")
        self.assertEqual(state["cursor-rules"]["status"], "suspended")


class FetchDocumentTests(unittest.TestCase):
    source = {"url": "https://example.org/docs", "format": "html"}

    def fetch(self, response):
        opener = FetchOpener(response)
        with patch.object(compass, "build_opener", return_value=opener):
            result = compass.fetch_document(self.source, {"example.org"})
        return result, opener

    def test_plain_and_gzip_responses_normalize_to_identical_text(self):
        body = b"<html><body><main>" + b"Useful guidance. " * 10 + b"</main></body></html>"
        plain, plain_opener = self.fetch(FetchResponse(body))
        compressed, gzip_opener = self.fetch(
            FetchResponse(gzip.compress(body), content_encoding="gzip")
        )

        self.assertEqual(compass.normalize(plain[0], plain[1]), compass.normalize(
            compressed[0], compressed[1]
        ))
        self.assertEqual(plain_opener.timeout, 20)
        self.assertEqual(gzip_opener.timeout, 20)

    def test_response_without_content_encoding_remains_supported(self):
        body = b"<html><body>" + b"Plain response. " * 10 + b"</body></html>"
        (text, fmt, url), opener = self.fetch(FetchResponse(body))

        self.assertEqual(text.encode("utf-8"), body)
        self.assertEqual(fmt, "html")
        self.assertEqual(url, self.source["url"])
        self.assertEqual(opener.response.read_limits, [compass.MAX_BYTES + 1])

    def test_identity_content_encoding_remains_supported(self):
        body = b"<html><body>" + b"Identity response. " * 10 + b"</body></html>"

        (text, fmt, _), _ = self.fetch(FetchResponse(body, content_encoding="IDENTITY"))

        self.assertEqual(text.encode("utf-8"), body)
        self.assertEqual(fmt, "html")

    def test_multiple_content_encoding_fields_match_combined_rejection(self):
        body = gzip.compress(b"<html><body>" + b"Encoded response. " * 10 + b"</body></html>")
        repeated_fields = FetchResponse(body, content_encoding="gzip")
        repeated_fields.headers.add_header("Content-Encoding", "identity")

        for response in (
            repeated_fields,
            FetchResponse(body, content_encoding="gzip, identity"),
        ):
            with self.subTest(content_encoding=response.headers.get_all("Content-Encoding")):
                with self.assertRaisesRegex(ValueError, "unsupported content encoding"):
                    self.fetch(response)

    def test_gzip_uses_declared_charset_with_strict_decoding(self):
        text = "<html><body>" + "Café guidance. " * 10 + "</body></html>"
        response = FetchResponse(
            gzip.compress(text.encode("iso-8859-1")),
            content_encoding="gzip",
            charset="iso-8859-1",
        )

        result, _ = self.fetch(response)

        self.assertEqual(result[0], text)

    def test_invalid_and_truncated_gzip_are_rejected(self):
        valid = gzip.compress(b"valid body")
        for body in (b"not a gzip stream", valid[:-4]):
            with self.subTest(body=body[:16]), self.assertRaises(ValueError):
                self.fetch(FetchResponse(body, content_encoding="gzip"))

    def test_gzip_expansion_over_limit_is_rejected_boundedly(self):
        response = FetchResponse(
            gzip.compress(b"x" * (compass.MAX_BYTES + 1)),
            content_encoding="gzip",
        )

        with self.assertRaisesRegex(ValueError, "source exceeds size limit"):
            self.fetch(response)

        self.assertEqual(response.read_limits, [compass.MAX_BYTES + 1])

    def test_compressed_response_over_limit_is_rejected(self):
        response = FetchResponse(b"x" * (compass.MAX_BYTES + 1), content_encoding="gzip")

        with self.assertRaisesRegex(ValueError, "source exceeds size limit"):
            self.fetch(response)

        self.assertEqual(response.read_limits, [compass.MAX_BYTES + 1])

    def test_unsupported_content_encoding_is_rejected(self):
        response = FetchResponse(b"body", content_encoding="br")

        with self.assertRaisesRegex(ValueError, "unsupported content encoding"):
            self.fetch(response)

    def test_invalid_utf8_remains_a_strict_decode_error(self):
        response = FetchResponse(b"<html><body>" + b"valid " * 20 + b"\xff</body></html>")

        with self.assertRaises(UnicodeDecodeError):
            self.fetch(response)

    def test_monitor_isolates_a_corrupt_gzip_source(self):
        bad = {"url": "https://example.org/bad", "format": "html"}
        good = {"url": "https://example.org/good", "format": "html"}
        responses = {
            bad["url"]: FetchResponse(b"truncated", content_encoding="gzip"),
            good["url"]: FetchResponse(
                b"<html><body><main>" + b"Healthy guidance. " * 10 + b"</main></body></html>"
            ),
        }

        def fetcher(source, hosts):
            with patch.object(
                compass, "build_opener", return_value=FetchOpener(responses[source["url"]])
            ):
                text, fmt, _ = compass.fetch_document(source, hosts)
            return compass.fingerprint(compass.normalize(text, fmt))

        state, _ = compass.monitor({"bad": bad, "good": good}, {}, fetcher)

        self.assertEqual(state["bad"]["status"], "error")
        self.assertEqual(state["bad"]["reason"], "invalid_response")
        self.assertEqual(state["good"]["status"], "ok")

        indexes = {
            key: {
                **source,
                "id": key,
                "target": "test",
                "publisher": "Test",
                "prefixes": ["/"],
                "model_prefixes": [],
            }
            for key, source in {"bad": bad, "good": good}.items()
        }
        discovery_responses = {
            bad["url"]: FetchResponse(b"truncated", content_encoding="gzip"),
            good["url"]: FetchResponse(
                b"<html><body><main>" + b"Healthy guidance. " * 10 + b"</main></body></html>"
            ),
        }

        def discovery_fetcher(source, hosts):
            with patch.object(
                compass,
                "build_opener",
                return_value=FetchOpener(discovery_responses[source["url"]]),
            ):
                return compass.fetch_document(source, hosts)

        discovery_state, _ = discovery.scan(indexes, {}, set(), discovery_fetcher)

        self.assertEqual(discovery_state["bad"]["status"], "error")
        self.assertEqual(discovery_state["bad"]["reason"], "invalid_response")
        self.assertEqual(discovery_state["good"]["status"], "ok")


class SafetyTests(unittest.TestCase):
    def test_normalization_ignores_nav_script(self):
        content = "A useful instruction. " * 10
        html = f"<html><body><nav>noise</nav><main><p>{content}</p><script>secret</script></main></body></html>"
        result = compass.normalize(html, "html")
        self.assertNotIn("noise", result)
        self.assertNotIn("secret", result)
        self.assertEqual(result, content.strip())

    def test_empty_source(self):
        with self.assertRaises(ValueError):
            compass.normalize("<html><body>404</body></html>", "html")

    def test_unsafe_redirect(self):
        for url in ("http://example.org/", "https://evil.test/", "https://user@example.org/",
                    "https://example.org:444/", "https://127.0.0.1/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                compass.safe_url(url, {"example.org"})

    def test_bounded_fingerprint(self):
        fp = compass.fingerprint("\n".join(str(i) for i in range(10000)))
        self.assertEqual(len(fp["chunks"]), 24)
        self.assertNotIn("9999", json.dumps(fp))


if __name__ == "__main__":
    unittest.main()
