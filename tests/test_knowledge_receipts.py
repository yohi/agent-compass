import copy
import hashlib
import json
import unittest

from knowledge_state import (
    authenticate_receipt,
    publish_receipt,
    recover_receipt,
    recover_receipt_with_pointer,
)
from knowledge_types import canonical, revision_digest
from knowledge_pipeline_fixtures import typed_candidate


REPOSITORY = "yohi/agent-compass"
ISSUE_NUMBER = 77
COMMENT_MARKER = "<!-- agent-compass-knowledge-receipt-v1\n"
BOT = {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}
APP = {"id": 15368, "slug": "github-actions"}
TIME = "2026-12-04T12:00:00Z"


def candidate():
    return typed_candidate(curation=1)


def authority():
    return {
        "repository": REPOSITORY,
        "issue_number": ISSUE_NUMBER,
        "workflow_id": 501,
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": "f" * 40,
        "job_name": "curate",
        "owner_login": "yohi",
        "bot_login": BOT["login"],
        "bot_id": BOT["id"],
        "github_app_id": APP["id"],
        "github_app_slug": APP["slug"],
        "control_epoch": 7,
        "master_sha": "e" * 40,
    }


def context_for(value):
    return {
        "evidence_digest": hashlib.sha256(canonical(value["evidence"])).hexdigest(),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "reservation_id": "b" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
    }


def decision_receipt(value, **overrides):
    data = {
        "schema_version": 1,
        "kind": "CURATOR",
        "repository": REPOSITORY,
        "candidate_id": value["candidate_id"],
        "revision_digest": revision_digest(value),
        "evidence_digest": context_for(value)["evidence_digest"],
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "verdict": "ADOPT",
        "semantic_risk": "LOW",
        "risk_reason": "適用範囲が限定され、根拠と一致しています。",
        "reason": "合成 fixture の確認済み判断です。",
        "revision_or_null": None,
        "evidence_requests": [],
        "provider": "groq",
        "model": "openai/gpt-oss-120b",
        "reservation_id": "b" * 64,
        "master_sha": "e" * 40,
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": "f" * 40,
        "run_id": 900,
        "run_attempt": 1,
        "job_id": 901,
        "control_epoch": 7,
    }
    data.update(overrides)
    return data


def maintenance_receipt(value, **overrides):
    data = {
        "schema_version": 1,
        "kind": "MAINTENANCE",
        "repository": REPOSITORY,
        "candidate_id": value["candidate_id"],
        "revision_digest": revision_digest(value),
        "evidence_digest": context_for(value)["evidence_digest"],
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": "f" * 40,
        "run_id": 900,
        "run_attempt": 1,
        "job_id": 901,
        "control_epoch": 7,
        "operation_kind": "REFRESH",
        "observation_id": "9" * 64,
        "fetch_status": "VERIFIED_UNCHANGED",
        "prior_decision_pointer": {
            "issue_number": 77,
            "comment_id": 123,
            "receipt_sha256": "8" * 64,
        },
        "source_sha256": value["source_sha256"],
        "locator_digest": "7" * 64,
        "reason": "同一ハッシュと locator を再検証しました。",
    }
    data.update(overrides)
    return data


class ReceiptEndpoint:
    def __init__(self):
        self.issues = {
            ISSUE_NUMBER: {
                "number": ISSUE_NUMBER,
                "repository": REPOSITORY,
                "url": f"https://api.github.com/repos/{REPOSITORY}/issues/{ISSUE_NUMBER}",
            }
        }
        self.comments = {}
        self.runs = {}
        self.jobs = {}
        self.step_logs = {}
        self.next_comment_id = 1000
        self.post_count = 0
        self.committed_workflow_blobs = {}
        self.committed_maintenance_bindings = {}
        runtime = getattr(self, "runtime", None)
        if isinstance(runtime, dict):
            master_sha = runtime.get("master_sha")
            path = runtime.get("workflow_path")
            blob = runtime.get("workflow_blob_sha")
            if isinstance(master_sha, str) and isinstance(path, str) \
                    and isinstance(blob, str):
                self.committed_workflow_blobs[master_sha] = {path: blob}
                self.committed_maintenance_bindings[master_sha] = {
                    "control_epoch": runtime.get("control_epoch"),
                    "writer_authority": "pipeline",
                    "pipeline_mode": runtime.get("pipeline_mode", "assisted"),
                    "workflow_blob_sha": blob,
                    "policy_identity": "d" * 64,
                }

    def committed_workflow_blob_sha(self, master_sha, path):
        blob = self.committed_workflow_blobs.get(master_sha, {}).get(path)
        if isinstance(blob, str):
            return blob
        raise ValueError("workflow_blob_unavailable")

    def committed_maintenance_issuer_binding(self, master_sha):
        binding = self.committed_maintenance_bindings.get(master_sha)
        if not isinstance(binding, dict):
            raise ValueError("historical_issuer_unavailable")
        return copy.deepcopy(binding)

    def create_comment(self, issue_number, body):
        self.post_count += 1
        comment_id = self.next_comment_id
        self.next_comment_id += 1
        comment = {
            "id": comment_id,
            "issue_url": self.issues[issue_number]["url"],
            "user": copy.deepcopy(BOT),
            "performed_via_github_app": copy.deepcopy(APP),
            "created_at": TIME,
            "updated_at": TIME,
            "body": body,
        }
        self.comments[(issue_number, comment_id)] = comment
        return copy.deepcopy(comment)

    def get_comment(self, issue_number, comment_id):
        return copy.deepcopy(self.comments[(issue_number, comment_id)])

    def get_issue(self, issue_number):
        return copy.deepcopy(self.issues[issue_number])

    def find_comments(self, issue_number, marker, limit, page=1):
        matches = [
            copy.deepcopy(value) for (number, _), value in self.comments.items()
            if number == issue_number and marker in value.get("body", "")
        ]
        start = (page - 1) * limit
        return matches[start:start + limit]

    def attest(self, receipt, *, step_success=True, marker=True):
        run_id, attempt, job_id = receipt["run_id"], receipt["run_attempt"], receipt["job_id"]
        step_name = ("Maintain and attest evidence" if receipt["kind"] == "MAINTENANCE"
                     else "Curate and attest decision")
        self.runs[run_id] = {
            "id": run_id,
            "repository": {"full_name": REPOSITORY},
            "head_repository": {"full_name": REPOSITORY},
            "head_branch": "master",
            "head_sha": receipt["master_sha"],
            "path": receipt["workflow_path"],
            "workflow_id": 501,
            "event": "schedule",
            "actor": {"login": "yohi"},
            "triggering_actor": {"login": "yohi"},
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": "failure",
        }
        self.jobs[(run_id, attempt)] = {
            "total_count": 1,
            "jobs": [{
                "id": job_id,
                "name": "curate",
                "conclusion": "failure",
                "steps": [{"name": step_name, "conclusion": "success" if step_success else "failure"}],
            }],
        }
        self.step_logs[(run_id, attempt, job_id, step_name)] = (
            attestation_line(receipt, self._comment_id_for_receipt(receipt)) + "\n"
            if marker else "NO_ATTESTATION\n"
        )

    def _comment_id_for_receipt(self, receipt):
        digest = hashlib.sha256(canonical(receipt)).hexdigest()
        for comment in self.comments.values():
            body = comment.get("body", "")
            if not body.startswith(COMMENT_MARKER) or not body.endswith("\n-->"):
                continue
            encoded = body[len(COMMENT_MARKER):-4]
            try:
                published = json.loads(encoded)
            except json.JSONDecodeError:
                continue
            if hashlib.sha256(canonical(published)).hexdigest() == digest:
                return comment["id"]
        return -1

    def get_run(self, run_id):
        return copy.deepcopy(self.runs[run_id])

    def get_attempt_jobs(self, run_id, attempt):
        return copy.deepcopy(self.jobs[(run_id, attempt)])

    def get_step_log(self, run_id, attempt, job_id, step_name):
        return self.step_logs[(run_id, attempt, job_id, step_name)]


def attestation_line(receipt, comment_id):
    if receipt["kind"] == "MAINTENANCE":
        return (
            "KNOWLEDGE_MAINTENANCE_ATTESTED "
            f"{receipt['candidate_id']} {receipt['revision_digest']} {receipt['observation_id']} "
            f"{comment_id} {hashlib.sha256(canonical(receipt)).hexdigest()} "
            f"{receipt['run_id']} {receipt['run_attempt']} {receipt['job_id']}"
        )
    return (
        "KNOWLEDGE_DECISION_ATTESTED "
        f"{receipt['candidate_id']} {receipt['revision_digest']} {receipt['reservation_id']} "
        f"{comment_id} {hashlib.sha256(canonical(receipt)).hexdigest()} "
        f"{receipt['run_id']} {receipt['run_attempt']} {receipt['job_id']}"
    )


def publish_and_attest(receipt, endpoint=None):
    endpoint = endpoint or ReceiptEndpoint()
    pointer = publish_receipt(receipt, endpoint, authority())
    endpoint.attest(receipt)
    return endpoint, pointer


class KnowledgeReceiptTests(unittest.TestCase):
    def setUp(self):
        self.candidate = candidate()
        self.authority = authority()
        self.context = context_for(self.candidate)
        self.receipt = decision_receipt(self.candidate)

    def authenticate(self, *, receipt=None, value=None, context=None, trusted=None, endpoint=None):
        endpoint, pointer = publish_and_attest(receipt or self.receipt, endpoint)
        result = authenticate_receipt(
            pointer, value or self.candidate, context or self.context, endpoint, trusted or self.authority
        )
        return result, endpoint, pointer

    def test_publish_receipt_emits_optional_attestation_after_exact_readback(self):
        endpoint = ReceiptEndpoint()
        calls = []
        endpoint.attest_receipt = lambda receipt, pointer: calls.append(
            (copy.deepcopy(receipt), copy.deepcopy(pointer), endpoint.post_count)
        )

        pointer = publish_receipt(self.receipt, endpoint, self.authority)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], self.receipt)
        self.assertEqual(calls[0][1], pointer)
        self.assertEqual(calls[0][2], 1)

    def test_circleci_scheduler_receipt_requires_exact_run_title_window_and_actor(self):
        endpoint = ReceiptEndpoint()
        pointer = publish_receipt(self.receipt, endpoint, self.authority)
        endpoint.attest(self.receipt)
        run = endpoint.runs[self.receipt["run_id"]]
        run.update({
            "event": "workflow_dispatch",
            "actor": {"login": "agent-compass-scheduler[bot]"},
            "triggering_actor": {"login": "agent-compass-scheduler[bot]"},
            "display_title": "Knowledge pipeline [circleci-20261224-1847z]",
            "created_at": "2026-12-24T18:50:00Z",
        })

        authenticated = authenticate_receipt(
            pointer, self.candidate, self.context, endpoint, self.authority,
        )
        self.assertEqual(authenticated, self.receipt)

        for field, value in (
            ("actor", {"login": "attacker"}),
            ("triggering_actor", {"login": "attacker"}),
            ("display_title", "Knowledge pipeline [circleci-20261223-1847z]"),
            ("created_at", "2026-12-24T19:17:00Z"),
            ("path", ".github/workflows/other.yml"),
            ("run_attempt", self.receipt["run_attempt"] + 1),
        ):
            bad_run = copy.deepcopy(run)
            bad_run[field] = value
            endpoint.runs[self.receipt["run_id"]] = bad_run
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    authenticate_receipt(
                        pointer, self.candidate, self.context, endpoint, self.authority,
                    )

    def test_forged_state_adopt(self):
        endpoint = ReceiptEndpoint()
        forged = {
            "issue_number": ISSUE_NUMBER,
            "comment_id": 9999,
            "receipt_sha256": hashlib.sha256(canonical(self.receipt)).hexdigest(),
        }
        with self.assertRaises(ValueError):
            authenticate_receipt(forged, self.candidate, self.context, endpoint, self.authority)

    def test_pointer_digest_mismatch_alone_rejects_an_attested_receipt(self):
        endpoint, pointer = publish_and_attest(self.receipt)
        stale = {
            "issue_number": pointer["issue_number"],
            "comment_id": pointer["comment_id"],
            "receipt_sha256": "0" * 64,
        }
        with self.assertRaises(ValueError):
            authenticate_receipt(stale, self.candidate, self.context, endpoint, self.authority)

    def test_wrong_bot_app_issue_or_edited(self):
        variants = (
            ("wrong bot id", "user", {**BOT, "id": 1}),
            ("wrong bot login", "user", {**BOT, "login": "other[bot]"}),
            ("wrong app id", "performed_via_github_app", {**APP, "id": 1}),
            ("wrong app slug", "performed_via_github_app", {**APP, "slug": "other"}),
            ("wrong issue", "issue_url", "https://api.github.com/repos/yohi/agent-compass/issues/78"),
            ("edited comment", "updated_at", "2026-12-04T12:01:00Z"),
        )
        for name, field, value in variants:
            endpoint, pointer = publish_and_attest(self.receipt)
            comment = endpoint.comments[(ISSUE_NUMBER, pointer["comment_id"])]
            comment[field] = value
            with self.subTest(name=name), self.assertRaises(ValueError):
                authenticate_receipt(pointer, self.candidate, self.context, endpoint, self.authority)

    def test_wrong_run_attempt_step(self):
        mutations = (
            ("repository", lambda run: run.update(repository={"full_name": "fork/repo"})),
            ("head repository", lambda run: run.update(head_repository={"full_name": "fork/repo"})),
            ("branch", lambda run: run.update(head_branch="pull/7")),
            ("master sha", lambda run: run.update(head_sha="1" * 40)),
            ("workflow path", lambda run: run.update(path=".github/workflows/untrusted.yml")),
            ("workflow id", lambda run: run.update(workflow_id=502)),
            ("event", lambda run: run.update(event="pull_request")),
            ("actor", lambda run: run.update(actor={"login": "attacker"})),
            ("triggering actor", lambda run: run.update(triggering_actor={"login": "attacker"})),
            ("attempt", lambda run: run.update(run_attempt=2)),
        )
        for name, mutate in mutations:
            endpoint, pointer = publish_and_attest(self.receipt)
            mutate(endpoint.runs[self.receipt["run_id"]])
            with self.subTest(name=name), self.assertRaises(ValueError):
                authenticate_receipt(pointer, self.candidate, self.context, endpoint, self.authority)

        for step_success, marker, job_id in ((False, True, 901), (True, False, 901), (True, True, 902)):
            endpoint, pointer = publish_and_attest(self.receipt)
            endpoint.attest(self.receipt, step_success=step_success, marker=marker)
            if job_id != 901:
                endpoint.jobs[(900, 1)]["jobs"][0]["id"] = job_id
            with self.subTest(step_success=step_success, marker=marker, job_id=job_id), \
                    self.assertRaises(ValueError):
                authenticate_receipt(pointer, self.candidate, self.context, endpoint, self.authority)

        endpoint, pointer = publish_and_attest(self.receipt)
        endpoint.step_logs[(900, 1, 901, "Curate and attest decision")] = (
            "test marker KNOWLEDGE_DECISION_ATTESTED " + self.candidate["candidate_id"] + "\n"
        )
        with self.assertRaises(ValueError):
            authenticate_receipt(pointer, self.candidate, self.context, endpoint, self.authority)

    def test_unrelated_attestation_marker_does_not_hide_expected_receipt(self):
        endpoint, pointer = publish_and_attest(self.receipt)
        step = (900, 1, 901, "Curate and attest decision")
        expected = attestation_line(self.receipt, pointer["comment_id"])
        endpoint.step_logs[step] = (
            expected + "\n"
            + "KNOWLEDGE_DECISION_ATTESTED " + "f" * 64 + " unrelated\n"
        )

        authenticated = authenticate_receipt(
            pointer, self.candidate, self.context, endpoint, self.authority,
        )
        self.assertEqual(authenticated, self.receipt)

    def test_duplicate_expected_attestation_marker_is_rejected(self):
        endpoint, pointer = publish_and_attest(self.receipt)
        step = (900, 1, 901, "Curate and attest decision")
        expected = attestation_line(self.receipt, pointer["comment_id"])
        endpoint.step_logs[step] = expected + "\n" + expected + "\n"

        with self.assertRaisesRegex(ValueError, "receipt_attestation"):
            authenticate_receipt(
                pointer, self.candidate, self.context, endpoint, self.authority,
            )

    def test_binding_mismatch(self):
        mismatched_contexts = (
            {**self.context, "evidence_digest": "1" * 64},
            {**self.context, "context_digest": "2" * 64},
            {**self.context, "policy_identity": "3" * 64},
            {**self.context, "reservation_id": "4" * 64},
            {**self.context, "master_sha": "5" * 40},
            {**self.context, "workflow_blob_sha": "6" * 40},
            {**self.context, "control_epoch": 8},
        )
        changed_candidate = copy.deepcopy(self.candidate)
        changed_candidate["proposed"]["en"] = "Changed candidate."
        for context in mismatched_contexts:
            with self.subTest(context=context), self.assertRaises(ValueError):
                self.authenticate(context=context)
        with self.assertRaises(ValueError):
            self.authenticate(value=changed_candidate)

    def test_conflicting_receipts_reject(self):
        endpoint = ReceiptEndpoint()
        first = self.receipt
        second = decision_receipt(
            self.candidate, run_id=902, job_id=903, reason="A conflicting attested decision."
        )
        first_pointer = publish_receipt(first, endpoint, self.authority)
        endpoint.attest(first)
        second_pointer = publish_receipt(second, endpoint, self.authority)
        endpoint.attest(second)
        self.assertNotEqual(first_pointer["receipt_sha256"], second_pointer["receipt_sha256"])
        with self.assertRaises(ValueError):
            recover_receipt(self.candidate, self.context["reservation_id"], self.context,
                            endpoint, self.authority)

    def test_receipt_lookup_paginates_past_one_hundred_unrelated_markers(self):
        endpoint = ReceiptEndpoint()
        for index in range(100):
            endpoint.create_comment(
                ISSUE_NUMBER, f"{COMMENT_MARKER}not-json-{index}\n-->"
            )
        pointer = publish_receipt(self.receipt, endpoint, self.authority)
        endpoint.attest(self.receipt)

        recovered = recover_receipt(
            self.candidate, self.context["reservation_id"], self.context,
            endpoint, self.authority,
        )
        self.assertEqual(recovered, self.receipt)
        self.assertEqual(pointer["comment_id"], 1100)

    def test_paginated_lookup_rejects_duplicate_authenticated_proofs(self):
        endpoint = ReceiptEndpoint()
        for index in range(100):
            endpoint.create_comment(
                ISSUE_NUMBER, f"{COMMENT_MARKER}not-json-{index}\n-->"
            )
        first = self.receipt
        second = decision_receipt(
            self.candidate, run_id=902, job_id=903,
            reason="A second independently attested proof.",
        )
        publish_receipt(first, endpoint, self.authority)
        endpoint.attest(first)
        publish_receipt(second, endpoint, self.authority)
        endpoint.attest(second)

        with self.assertRaisesRegex(ValueError, "duplicate_authenticated_receipts"):
            recover_receipt(
                self.candidate, self.context["reservation_id"], self.context,
                endpoint, self.authority,
            )

    def test_receipt_lookup_reports_unavailable_when_pagination_is_incomplete(self):
        endpoint = ReceiptEndpoint()
        full_page = {
            "id": 1,
            "body": f"{COMMENT_MARKER}not-json\n-->",
        }
        endpoint.find_comments = lambda issue, marker, limit, page=1: [
            {**full_page, "id": page * limit + index}
            for index in range(limit)
        ]

        result = recover_receipt_with_pointer(
            self.candidate, self.context["reservation_id"], self.context,
            endpoint, self.authority,
        )
        self.assertEqual(result, {"status": "UNAVAILABLE"})

    def test_crash_after_successful_attestation_recovers_even_if_later_job_failed(self):
        endpoint, pointer = publish_and_attest(self.receipt)
        before = endpoint.post_count
        result = recover_receipt(
            self.candidate, self.context["reservation_id"], self.context, endpoint, self.authority
        )
        self.assertEqual(result, self.receipt)
        self.assertEqual(endpoint.post_count, before)

    def test_crash_before_attestation_is_unusable(self):
        endpoint = ReceiptEndpoint()
        publish_receipt(self.receipt, endpoint, self.authority)
        endpoint.attest(self.receipt, step_success=False, marker=False)
        self.assertIsNone(recover_receipt(
            self.candidate, self.context["reservation_id"], self.context, endpoint, self.authority
        ))

    def test_legacy_comment_history_only(self):
        endpoint = ReceiptEndpoint()
        endpoint.create_comment(ISSUE_NUMBER, "<!-- agent-compass-advisory-result-v1:abc -->\nADOPT")
        self.assertIsNone(recover_receipt(
            self.candidate, self.context["reservation_id"], self.context, endpoint, self.authority
        ))

    def test_maintenance_kind_separation(self):
        maintenance = maintenance_receipt(self.candidate)
        endpoint = ReceiptEndpoint()
        pointer = publish_receipt(maintenance, endpoint, self.authority)
        endpoint.attest(maintenance)
        maintenance_context = {
            **self.context,
            "observation_id": maintenance["observation_id"],
            "operation_kind": "REFRESH",
            "source_sha256": self.candidate["source_sha256"],
            "locator_digest": maintenance["locator_digest"],
        }
        result = authenticate_receipt(
            pointer,
            self.candidate,
            maintenance_context,
            endpoint,
            self.authority,
        )
        self.assertEqual(result["kind"], "MAINTENANCE")
        self.assertNotIn("verdict", result)
        self.assertNotIn("reservation_id", result)
        wrong_kind = decision_receipt(self.candidate, kind="MAINTENANCE")
        other_endpoint = ReceiptEndpoint()
        with self.assertRaises(ValueError):
            publish_receipt(wrong_kind, other_endpoint, self.authority)

    def test_malformed_receipt_and_authority_shapes_raise_value_error(self):
        malformed = (
            decision_receipt(self.candidate, semantic_risk=[]),
            decision_receipt(self.candidate, evidence_requests=[[]]),
            maintenance_receipt(self.candidate, fetch_status=[]),
            maintenance_receipt(self.candidate, source_sha256=1),
        )
        for receipt in malformed:
            with self.subTest(receipt=receipt), self.assertRaises(ValueError):
                publish_receipt(receipt, ReceiptEndpoint(), self.authority)
        incomplete_authority = dict(self.authority)
        del incomplete_authority["workflow_id"]
        with self.assertRaises(ValueError):
            publish_receipt(self.receipt, ReceiptEndpoint(), incomplete_authority)

    def test_suppression_without_prior_hash_uses_a_null_source_and_locator(self):
        suppressed = copy.deepcopy(self.candidate)
        suppressed.update(type="SELECTION_EVIDENCE_UPDATE", operation_kind="SUPPRESS",
                          source_sha256=None, evidence=[])
        suppressed["provenance"]["source_snapshot"] = {"sha256": None, "chunk": None}
        context = context_for(suppressed)
        context.update(observation_id="9" * 64, operation_kind="SUPPRESS",
                       source_sha256=None, locator_digest=None)
        receipt = maintenance_receipt(
            suppressed, operation_kind="SUPPRESS", fetch_status="SUPPRESSED",
            prior_decision_pointer=None, source_sha256=None, locator_digest=None,
        )
        endpoint = ReceiptEndpoint()
        pointer = publish_receipt(receipt, endpoint, self.authority)
        endpoint.attest(receipt)
        verified = authenticate_receipt(
            pointer, suppressed, context, endpoint, self.authority
        )
        self.assertEqual(verified["kind"], "MAINTENANCE")
        contradictory = maintenance_receipt(
            suppressed, operation_kind="SUPPRESS", fetch_status="SUPPRESSED",
            source_sha256=None, locator_digest=None,
        )
        with self.assertRaises(ValueError):
            publish_receipt(contradictory, ReceiptEndpoint(), self.authority)


if __name__ == "__main__":
    unittest.main()
