import copy
import hashlib
import json
import unittest
from functools import partial
from unittest.mock import patch

import compass
import discovery
import knowledge_batch
import knowledge_domains
import knowledge_github
import knowledge_types
import registration
from knowledge_policy import assess
from knowledge_types import canonical
from knowledge_pipeline_fixtures import FIXTURE_ROOT, make_curator_result, make_shared_context


INDEX_ID = "google-models"
MODEL = "gemini-fixture-999"
LINK = "https://aistudio.google.com/docs/models/gemini-fixture-999"
GUIDE_LINK = "https://aistudio.google.com/docs/guides/fixture-guide"
TEXT = (
    f"{MODEL} is listed in model documentation at {LINK}. "
    f"An unrelated synthetic guide is linked at {GUIDE_LINK}. "
    "This is synthetic official-index evidence for offline registration tests."
)
TEXT_SHA = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
QUOTE = f"{MODEL} is listed in preview documentation"


def index_observation(index, *, text=TEXT, final_url=None, sha256=None):
    return {
        "id": index["id"],
        "event": "discovered",
        "candidates": [
            ("link", GUIDE_LINK),
            ("link", LINK),
            ("model-mention", MODEL),
        ],
        "final_url": final_url or index["url"],
        "complete": True,
        "sha256": sha256 or hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "normalized_content": text,
        "checked_at": "2026-12-04T00:00:00Z",
    }


def registry_context():
    sources, targets, practices = compass.load_registry(FIXTURE_ROOT)
    return {
        "sources": copy.deepcopy(sources),
        "targets": copy.deepcopy(targets),
        "practices": copy.deepcopy(practices),
    }


def registration_context(candidate, index, observed, registry=None):
    text = observed["normalized_content"]
    registry = copy.deepcopy(registry or registry_context())
    sources = registry["sources"]
    source = {
        "id": index["id"],
        "publisher": index["publisher"],
        "url": index["url"],
        "target": index["target"],
        "kind": "official-index",
        "checked": "2026-12-04",
        "format": index["format"],
    }
    sources[index["id"]] = source
    return {
        "verified_evidence": copy.deepcopy(candidate["evidence"]),
        "evidence_digest": hashlib.sha256(canonical(candidate["evidence"])).hexdigest(),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "sources": sources,
        "targets": registry["targets"],
        "practices": registry["practices"],
        "source_snapshots": {
            index["id"]: {
                "sha256": observed["sha256"],
                "normalized_content": text,
                "complete": True,
                "final_url": index["url"],
            },
        },
        "discovery_indexes": {index["id"]: index},
        "registration_snapshots": {
            candidate["proposed"]["source_url"]: {
                "final_url": candidate["proposed"]["source_url"],
                "normalized_content": text,
                "complete": True,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "format": index["format"],
            },
        },
        "observed_candidates": {
            index["id"]: {
                discovery.identity(kind, value): (kind, value)
                for kind, value in observed["candidates"]
            },
        },
        "today_utc": "2026-12-04",
    }


def registration_plan_context(
    candidates, index, observed, registry=None, *, linked_evidence=True,
):
    candidate_contexts = {}
    receipts = {}
    for candidate in candidates:
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        current = registration_context(candidate, index, observed, registry)
        candidate_contexts[candidate["candidate_id"]] = current
        receipts[candidate["candidate_id"]] = make_curator_result(candidate, current)
    base = copy.deepcopy(registry or registry_context())
    base["sources"][index["id"]] = candidate_contexts[
        candidates[0]["candidate_id"]
    ]["sources"][index["id"]]
    context = {
        **make_shared_context(
            sources=base["sources"],
            targets=base["targets"],
            practices=base["practices"],
            source_snapshots={
                index["id"]: {
                    "sha256": observed["sha256"],
                    "normalized_content": observed["normalized_content"],
                    "complete": observed["complete"],
                    "final_url": observed["final_url"],
                },
            },
            today_utc="2026-12-04",
        ),
        "registration_group": copy.deepcopy(candidates),
        "candidate_contexts": candidate_contexts,
        "receipts": receipts,
    }
    if linked_evidence:
        content = observed["normalized_content"]
        source_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        for candidate in candidates:
            source_id = candidate["proposed"]["source_id"]
            snapshot = {
                "final_url": candidate["proposed"]["source_url"],
                "normalized_content": content,
                "complete": True,
                "sha256": source_hash,
                "format": index["format"],
            }
            candidate["evidence"].append({
                "source_id": source_id,
                "source_sha256": source_hash,
                "locator": {
                    "unit": "unicode-codepoint",
                    "start": 0,
                    "end": len(content),
                    "excerpt_sha256": source_hash,
                },
            })
            candidate_context = candidate_contexts[candidate["candidate_id"]]
            candidate_context["verified_evidence"] = copy.deepcopy(
                candidate["evidence"],
            )
            candidate_context["evidence_digest"] = hashlib.sha256(
                canonical(candidate["evidence"]),
            ).hexdigest()
            candidate_context["source_snapshots"][source_id] = copy.deepcopy(
                snapshot,
            )
            candidate_context["registration_snapshots"][
                candidate["proposed"]["source_url"]
            ] = copy.deepcopy(snapshot)
            candidate_context["sources"].setdefault(source_id, {
                "id": source_id,
                "publisher": index["publisher"],
                "url": candidate["proposed"]["source_url"],
                "target": candidate["target"],
                "kind": "official-docs",
                "format": index["format"],
            })
            receipts[candidate["candidate_id"]] = make_curator_result(
                candidate, candidate_context,
            )
        context["registration_group"] = copy.deepcopy(candidates)
    return context


class KnowledgeRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.canonical = registry_context()
        # Internal domain/policy calls must validate against the same frozen
        # indexes, using the real loader rather than accepting arbitrary rows.
        patcher = patch.object(
            discovery, "load_indexes",
            partial(discovery.load_indexes, root=FIXTURE_ROOT),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.indexes = discovery.load_indexes(self.canonical["targets"], root=FIXTURE_ROOT)
        self.index = self.indexes[INDEX_ID]
        self.indexes = {INDEX_ID: self.index}

    def test_discovery_rejects_non_string_observation_index_id(self):
        observed = index_observation(self.index)
        observed["id"] = []

        with self.assertRaisesRegex(ValueError, "registration_observation_index"):
            knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )

    def test_discovery_builds_stable_untrusted_source_and_model_candidates(self):
        observed = [index_observation(self.index)]

        first = knowledge_domains.discover_candidates(
            self.indexes, observed, self.canonical,
        )
        repeated = knowledge_domains.discover_candidates(
            self.indexes, observed, self.canonical,
        )

        self.assertEqual(
            {item["type"] for item in first},
            {"SOURCE_REGISTER", "MODEL_REGISTER"},
        )
        self.assertEqual(
            {item["candidate_id"] for item in first},
            {item["candidate_id"] for item in repeated},
        )
        self.assertTrue(all(item["state"] == "DISCOVERED" for item in first))
        self.assertTrue(all(item["source_id"] == INDEX_ID for item in first))
        self.assertTrue(all(item["source_sha256"] == TEXT_SHA for item in first))
        self.assertTrue(all(
            item["evidence"][0]["source_id"] == INDEX_ID
            and item["evidence"][0]["source_sha256"] == TEXT_SHA
            for item in first
        ))
        source = next(
            item for item in first
            if item["type"] == "SOURCE_REGISTER"
            and item["proposed"]["candidate_value"] == LINK
        )
        model = next(item for item in first if item["type"] == "MODEL_REGISTER")
        self.assertEqual(source["proposed"]["candidate_value"], LINK)
        self.assertEqual(model["proposed"]["candidate_value"], MODEL)
        self.assertEqual(model["proposed"]["source_url"], LINK)
        self.assertEqual(model["proposed"]["lifecycle"], "unknown")
        self.assertIn(source["candidate_id"], model["dependencies"])

    def test_discovery_extract_excludes_document_filenames_but_keeps_model_ids(self):
        text = (
            "gemini-3-8-flash-tts-developer-guide.md "
            "gemini-fixture-999 gemini-fixture-2.5-flash claude-fixture-5-5"
        )
        index = {
            **self.index,
            "model_prefixes": ["gemini-", "claude-"],
        }

        pairs = set(discovery.extract(text, "text", index["url"], index, set()).values())

        self.assertNotIn(
            ("model-mention", "gemini-3-8-flash-tts-developer-guide.md"),
            pairs,
        )
        self.assertTrue({
            ("model-mention", "gemini-fixture-999"),
            ("model-mention", "gemini-fixture-2.5-flash"),
            ("model-mention", "claude-fixture-5-5"),
        } <= pairs)

    def test_shared_model_identity_contract_is_part_of_policy_identity(self):
        self.assertTrue(
            callable(getattr(knowledge_types, "valid_model_mention", None)),
        )
        self.assertIn("knowledge_types.py", knowledge_github._POLICY_PATHS)
        self.assertNotIn("discovery.py", knowledge_github._POLICY_PATHS)

    def test_discovery_does_not_register_document_filename_as_model(self):
        document_name = "gemini-3-8-flash-tts-developer-guide.md"
        text = f"{document_name} describes a synthetic guide at {GUIDE_LINK}."
        observed = index_observation(self.index, text=text)
        observed["candidates"] = [
            ("link", GUIDE_LINK),
            ("model-mention", document_name),
        ]

        candidates = knowledge_domains.discover_candidates(
            self.indexes, [observed], self.canonical,
        )

        self.assertIn(
            ("SOURCE_REGISTER", GUIDE_LINK),
            {
                (item["type"], item["proposed"]["candidate_value"])
                for item in candidates
            },
        )
        self.assertFalse(
            any(item["type"] == "MODEL_REGISTER" for item in candidates),
        )

    def test_saved_document_filename_model_candidate_is_not_registration_eligible(self):
        document_name = "gemini-3-8-flash-tts-developer-guide.md"
        observed = index_observation(self.index)
        candidate = next(
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
        )
        candidate["proposed"]["candidate_value"] = document_name
        candidate["proposed"]["target_id"] = document_name

        with self.assertRaisesRegex(ValueError, "model_identity"):
            registration.scope_request(
                candidate["proposed"],
                self.index,
                self.canonical["targets"],
                {
                    discovery.identity("model-mention", document_name):
                        ("model-mention", document_name),
                },
            )

    def test_saved_document_filename_candidate_with_adopt_receipt_cannot_be_ready_or_materialized(self):
        document_name = "gemini-3-8-flash-tts-developer-guide.md"
        text = (
            f"{document_name} and {MODEL} are listed alongside {LINK}. "
            "This is synthetic official-index evidence for offline tests."
        )
        observed = index_observation(self.index, text=text)
        observed["candidates"] = [
            ("link", LINK),
            ("model-mention", document_name),
            ("model-mention", MODEL),
        ]
        # Seed the saved candidate as if it had been produced before the
        # identifier contract existed; all subsequent checks use production code.
        with patch.object(knowledge_types, "valid_model_mention", return_value=True):
            discovered = knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
        invalid = next(
            item for item in discovered
            if item["type"] == "MODEL_REGISTER"
            and item["proposed"]["candidate_value"] == document_name
        )
        valid = next(
            item for item in discovered
            if item["type"] == "MODEL_REGISTER"
            and item["proposed"]["candidate_value"] == MODEL
        )
        context = registration_plan_context([invalid], self.index, observed)
        receipt = context["receipts"][invalid["candidate_id"]]
        assessment = assess(
            invalid, receipt, context["candidate_contexts"][invalid["candidate_id"]],
        )

        self.assertNotEqual(assessment["disposition"], "READY")
        with self.assertRaisesRegex(ValueError, "registration_candidate_not_ready"):
            knowledge_domains.plan_registration(invalid, context)
        self.assertEqual(valid["proposed"]["candidate_value"], MODEL)

        # An unrelated valid candidate remains independently eligible.
        valid_context = registration_plan_context([valid], self.index, observed)
        valid_assessment = assess(
            valid,
            valid_context["receipts"][valid["candidate_id"]],
            valid_context["candidate_contexts"][valid["candidate_id"]],
        )
        self.assertEqual(valid_assessment["disposition"], "READY")

    def test_json_list_candidates_match_tuple_observations(self):
        observed = index_observation(self.index)
        json_observed = copy.deepcopy(observed)
        json_observed["candidates"] = [
            list(item) for item in json_observed["candidates"]
        ]

        tuple_candidates = knowledge_domains.discover_candidates(
            self.indexes, [observed], self.canonical,
        )
        json_candidates = knowledge_domains.discover_candidates(
            self.indexes, [json_observed], self.canonical,
        )

        self.assertEqual(json_candidates, tuple_candidates)

    def test_trusted_official_link_and_model_mention_need_authenticated_adopt(self):
        observed = index_observation(self.index)
        fixture_index_path = FIXTURE_ROOT / "registry/discovery.json"
        with patch.object(compass, "read_json", wraps=compass.read_json) as read_json:
            candidates = knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            read_json.assert_any_call(fixture_index_path)
            self.assertFalse(any(
                args[0] == compass.ROOT / "registry/discovery.json"
                for args, _ in read_json.call_args_list
            ))
        self.assertTrue(candidates)

        for candidate in candidates:
            with self.subTest(candidate_type=candidate["type"]):
                candidate["state"] = "CURATED"
                candidate["attempts"]["curation"] = 1
                context = registration_context(candidate, self.index, observed)
                receipt = make_curator_result(candidate, context)

                with patch.object(compass, "read_json", wraps=compass.read_json) as read_json:
                    result = assess(candidate, receipt, context)
                    read_json.assert_any_call(fixture_index_path)
                    self.assertFalse(any(
                        args[0] == compass.ROOT / "registry/discovery.json"
                        for args, _ in read_json.call_args_list
                    ))

                self.assertEqual(result["disposition"], "READY")
                self.assertEqual(result["reason"], "authenticated_adopt")

    def test_related_conflict_holds_registration_but_unrelated_conflict_does_not(self):
        observed = index_observation(self.index)
        candidate = next(
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        context = registration_context(candidate, self.index, observed)
        context["conflicts"] = [{
            "source_id": INDEX_ID,
            "reason": "Contradictory trusted source.",
        }]
        receipt = make_curator_result(candidate, context)

        conflicted = assess(candidate, receipt, context)

        self.assertEqual(conflicted["disposition"], "OWNER_REQUIRED")
        self.assertEqual(conflicted["reason"], "unresolved_conflict")

        context["conflicts"] = [{"source_id": "unrelated-index"}]
        receipt = make_curator_result(candidate, context)
        unrelated = assess(candidate, receipt, context)

        self.assertEqual(unrelated["disposition"], "READY")

    def test_redirected_registration_source_is_not_admissible(self):
        observed = index_observation(self.index)
        candidate = next(
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        context = registration_context(candidate, self.index, observed)
        context["registration_snapshots"][LINK]["final_url"] = (
            "https://aistudio.google.com/docs/models/redirected-model"
        )
        receipt = make_curator_result(candidate, context)

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_linked_source_snapshot_requires_its_own_verified_format(self):
        observed = index_observation(self.index)
        candidate = next(
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        context = registration_context(candidate, self.index, observed)
        context["registration_snapshots"][LINK].pop("format")
        receipt = make_curator_result(candidate, context)

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_evidence_excerpt_binds_to_index_snapshot_and_not_a_linked_page_copy(self):
        observed = index_observation(self.index)
        candidate = next(
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        context = registration_context(candidate, self.index, observed)
        receipt = make_curator_result(candidate, context)

        pristine = assess(candidate, receipt, context)

        self.assertEqual(pristine["disposition"], "READY")
        self.assertEqual(pristine["reason"], "authenticated_adopt")

        # The linked page body is not a required second copy of the excerpt:
        # registration only requires the linked snapshot to be self-consistent,
        # while the excerpt is authenticated against the cited index snapshot.
        linked_page = context["registration_snapshots"][LINK]
        linked_text = "Deliberately divergent live page body for fixture tests."
        linked_page["normalized_content"] = linked_text
        linked_page["sha256"] = hashlib.sha256(
            linked_text.encode("utf-8")
        ).hexdigest()
        diverged = assess(candidate, receipt, context)

        self.assertEqual(diverged["disposition"], "READY", diverged)
        self.assertEqual(diverged["reason"], "authenticated_adopt")

        # Flipping the cited index snapshot hash invalidates the excerpt.
        context["source_snapshots"][INDEX_ID]["sha256"] = "0" * 64
        flipped = assess(candidate, receipt, context)

        self.assertEqual(flipped["disposition"], "RECOVERABLE", flipped)
        self.assertEqual(flipped["reason"], "evidence_snapshot_changed")

    def test_related_source_and_model_materialize_together_as_allowlisted_bytes(self):
        observed = index_observation(self.index)
        candidates = [
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
            or (
                item["type"] == "SOURCE_REGISTER"
                and item["proposed"]["candidate_value"] == LINK
            )
        ]
        context = registration_plan_context(candidates, self.index, observed)
        before = copy.deepcopy((context["sources"], context["targets"]))

        files = knowledge_domains.plan_registration(
            next(item for item in candidates if item["type"] == "MODEL_REGISTER"),
            context,
        )

        self.assertEqual(set(files), {
            "registry/sources.json",
            "registry/targets.json",
            "docs/BEST_PRACTICES.md",
        })
        self.assertTrue(all(isinstance(value, bytes) for value in files.values()))
        sources = compass.index(json.loads(files["registry/sources.json"]))
        targets = compass.index(json.loads(files["registry/targets.json"]))
        source_id = next(
            item["proposed"]["source_id"] for item in candidates
            if item["type"] == "MODEL_REGISTER"
        )
        self.assertEqual(sources[source_id]["publisher"], self.index["publisher"])
        self.assertEqual(sources[source_id]["url"], LINK)
        self.assertEqual(targets[MODEL]["kind"], "model")
        self.assertEqual(targets[MODEL]["lifecycle"]["status"], "unknown")
        self.assertEqual((context["sources"], context["targets"]), before)

    def test_batch_plans_authenticated_registration_component(self):
        observed = index_observation(self.index)
        candidates = [
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
            or (
                item["type"] == "SOURCE_REGISTER"
                and item["proposed"]["candidate_value"] == LINK
            )
        ]
        context = registration_plan_context(candidates, self.index, observed)
        context.update({
            "master_sha": "e" * 40,
            "policy_identity": "d" * 64,
            "control_epoch": 7,
        })

        plan = knowledge_batch.plan_batch(candidates, context)

        self.assertIsInstance(plan.get("batch_id"), str)
        self.assertEqual(
            set(plan["files"]) - {f"adoptions/{plan['batch_id']}.json"},
            {
                "registry/sources.json",
                "registry/targets.json",
                "docs/BEST_PRACTICES.md",
            },
        )
        sources = compass.index(json.loads(plan["files"]["registry/sources.json"]))
        targets = compass.index(json.loads(plan["files"]["registry/targets.json"]))
        self.assertIn(
            next(item["proposed"]["source_id"] for item in candidates
                 if item["type"] == "MODEL_REGISTER"),
            sources,
        )
        self.assertIn(MODEL, targets)

        changed = copy.deepcopy(context)
        model = next(item for item in candidates if item["type"] == "MODEL_REGISTER")
        changed_snapshot = changed["candidate_contexts"][model["candidate_id"]][
            "registration_snapshots"
        ][LINK]
        changed_text = (
            f"Changed target snapshot still names {MODEL} but is not the "
            "snapshot authenticated by Candidate evidence."
        )
        changed_snapshot["normalized_content"] = changed_text
        changed_snapshot["sha256"] = hashlib.sha256(
            changed_text.encode("utf-8"),
        ).hexdigest()
        rejected = knowledge_batch.plan_batch(candidates, changed)
        self.assertEqual(
            rejected["omission_reasons"][0]["reason"],
            "registration_target_evidence_mismatch",
        )

    def test_registration_materializes_from_target_evidence_when_index_excerpt_differs(self):
        observed = index_observation(self.index)
        candidates = [
            item for item in knowledge_domains.discover_candidates(
                self.indexes, [observed], self.canonical,
            )
            if item["type"] == "MODEL_REGISTER"
            or (
                item["type"] == "SOURCE_REGISTER"
                and item["proposed"]["candidate_value"] == LINK
            )
        ]
        context = registration_plan_context(
            candidates, self.index, observed, linked_evidence=False,
        )
        target_text = (
            f"Target-specific documentation for {MODEL} describes a separate "
            "integration flow and uses wording absent from the official index."
        )
        target_sha = hashlib.sha256(target_text.encode("utf-8")).hexdigest()
        target_snapshot = {
            "final_url": LINK,
            "normalized_content": target_text,
            "complete": True,
            "sha256": target_sha,
            "format": self.index["format"],
        }
        for candidate in candidates:
            target_source_id = candidate["proposed"]["source_id"]
            locator = {
                "unit": "unicode-codepoint",
                "start": 0,
                "end": len(target_text),
                "excerpt_sha256": target_sha,
            }
            candidate["evidence"].append({
                "source_id": target_source_id,
                "source_sha256": target_sha,
                "locator": locator,
            })
            candidate_context = context["candidate_contexts"][
                candidate["candidate_id"]
            ]
            candidate_context["verified_evidence"] = copy.deepcopy(
                candidate["evidence"],
            )
            candidate_context["evidence_digest"] = hashlib.sha256(
                canonical(candidate["evidence"]),
            ).hexdigest()
            candidate_context["source_snapshots"][target_source_id] = (
                copy.deepcopy(target_snapshot)
            )
            candidate_context["sources"][target_source_id] = {
                "id": target_source_id,
                "publisher": self.index["publisher"],
                "url": LINK,
                "target": candidate["target"],
                "kind": "official-docs",
                "format": self.index["format"],
            }
            candidate_context["registration_snapshots"][LINK] = (
                copy.deepcopy(target_snapshot)
            )
            context["receipts"][candidate["candidate_id"]] = (
                make_curator_result(candidate, candidate_context)
            )
            assessment = assess(
                candidate, context["receipts"][candidate["candidate_id"]],
                candidate_context,
            )
            self.assertEqual(
                (assessment["disposition"], assessment["reason"]),
                ("READY", "authenticated_adopt"),
            )
        context["registration_group"] = copy.deepcopy(candidates)

        files = knowledge_domains.plan_registration(
            next(item for item in candidates if item["type"] == "MODEL_REGISTER"),
            context,
        )

        targets = compass.index(json.loads(files["registry/targets.json"]))
        self.assertIn(MODEL, targets)
        for broken_binding in ("source_url", "snapshot_digest"):
            with self.subTest(broken_binding=broken_binding):
                bad = copy.deepcopy(context)
                selected = next(
                    item for item in bad["registration_group"]
                    if item["type"] == "MODEL_REGISTER"
                )
                scoped = bad["candidate_contexts"][selected["candidate_id"]]
                if broken_binding == "source_url":
                    scoped["registration_snapshots"][LINK]["final_url"] = (
                        "https://evil.example.test/other"
                    )
                else:
                    scoped["source_snapshots"][
                        selected["proposed"]["source_id"]
                    ]["sha256"] = "0" * 64
                with self.assertRaises(ValueError):
                    knowledge_domains.plan_registration(selected, bad)

    def test_failed_related_registration_is_atomic_while_unrelated_source_progresses(self):
        observed = index_observation(self.index)
        candidates = knowledge_domains.discover_candidates(
            self.indexes, [observed], self.canonical,
        )
        model = next(item for item in candidates if item["type"] == "MODEL_REGISTER")
        model["proposed"]["source_url"] = "https://evil.example.test/model"
        context = registration_plan_context(candidates, self.index, observed)
        before = copy.deepcopy((context["sources"], context["targets"]))

        with self.assertRaises(ValueError):
            knowledge_domains.plan_registration(model, context)

        self.assertEqual((context["sources"], context["targets"]), before)
        source = next(
            item for item in candidates
            if item["type"] == "SOURCE_REGISTER"
            and item["proposed"]["candidate_value"] == GUIDE_LINK
        )
        files = knowledge_domains.plan_registration(source, context)
        self.assertIn("registry/sources.json", files)
        self.assertNotIn(
            MODEL, compass.index(json.loads(files["registry/targets.json"])),
        )

    def test_stale_redirected_or_unlisted_index_observations_are_held(self):
        stale = index_observation(self.index, sha256="0" * 64)
        redirected = index_observation(
            self.index, final_url="https://evil.example.test/llms.txt",
        )
        other_index = {**self.index, "url": "https://evil.example.test/llms.txt"}

        for indexes, observation in (
            (self.indexes, stale),
            (self.indexes, redirected),
            ({INDEX_ID: other_index}, index_observation(self.index)),
        ):
            with self.subTest(observation=observation, indexes=indexes):
                with self.assertRaises(ValueError):
                    knowledge_domains.discover_candidates(
                        indexes, [observation], self.canonical,
                    )

    def test_discovery_rejects_out_of_scope_and_cross_publisher_links(self):
        escaped_url = "https://aistudio.google.com/account/settings"
        escaped = index_observation(
            self.index, text=f"An escaped path is linked here: {escaped_url}",
        )
        escaped["candidates"] = [
            ("link", escaped_url),
        ]
        cross_publisher_url = "https://evil.example.test/docs/models/gemini-fixture-999"
        cross_publisher = index_observation(
            self.index, text=f"A cross-publisher link appears here: {cross_publisher_url}",
        )
        cross_publisher["candidates"] = [
            ("link", cross_publisher_url),
        ]

        for observation in (escaped, cross_publisher):
            with self.subTest(observation=observation):
                result = knowledge_domains.discover_candidates(
                    self.indexes, [observation], self.canonical,
                )
                self.assertEqual(result, [])

        in_scope = index_observation(
            self.index, text=f"The official model page is linked here: {LINK}",
        )
        in_scope["candidates"] = [("link", LINK)]
        candidates = knowledge_domains.discover_candidates(
            self.indexes, [in_scope], self.canonical,
        )
        self.assertEqual(
            [item["proposed"]["source_url"] for item in candidates
             if item["type"] == "SOURCE_REGISTER"],
            [LINK],
        )

    def test_verified_href_survives_when_normalized_text_omits_url(self):
        text = (
            f"{MODEL} appears in the official model catalog. "
            "Its documentation page is linked from this verified index."
        )
        observed = index_observation(self.index, text=text)
        observed["candidates"] = [("link", LINK)]

        candidates = knowledge_domains.discover_candidates(
            self.indexes, [observed], self.canonical,
        )

        source = next(
            item for item in candidates if item["type"] == "SOURCE_REGISTER"
        )
        self.assertEqual(source["proposed"]["source_url"], LINK)
        locator = source["evidence"][0]["locator"]
        excerpt = text[locator["start"]:locator["end"]]
        self.assertTrue(excerpt)
        self.assertNotIn(LINK, excerpt)

    def test_dotted_model_id_keeps_its_explicit_lifecycle(self):
        model_id = "gemini-2.5-pro"
        self.canonical["targets"][model_id] = {
            "id": model_id,
            "kind": "model",
            "name": "Gemini 2.5 Pro",
        }
        indexes = discovery.load_indexes(self.canonical["targets"], root=FIXTURE_ROOT)
        text = f"{model_id} is generally available in this official catalog."
        observed = index_observation(indexes[INDEX_ID], text=text)
        observed["candidates"] = [("model-mention", model_id)]

        candidates = knowledge_domains.discover_candidates(
            {INDEX_ID: indexes[INDEX_ID]}, [observed], self.canonical,
        )

        lifecycle = next(
            item for item in candidates
            if item["type"] == "MODEL_LIFECYCLE_UPDATE"
        )
        self.assertEqual(lifecycle["proposed"]["lifecycle"], "generally-available")

    def test_explicit_scoped_lifecycle_becomes_candidate_only_for_known_model(self):
        self.canonical["targets"][MODEL] = {
            "id": MODEL,
            "kind": "model",
            "name": "Gemini Fixture 999",
        }
        indexes = discovery.load_indexes(self.canonical["targets"], root=FIXTURE_ROOT)
        lifecycle_text = TEXT.replace(
            "is listed in model documentation", "is currently in preview",
        )
        observation = index_observation(indexes[INDEX_ID], text=lifecycle_text)

        candidates = knowledge_domains.discover_candidates(
            {INDEX_ID: indexes[INDEX_ID]}, [observation], self.canonical,
        )

        self.assertEqual(
            {item["type"] for item in candidates},
            {"SOURCE_REGISTER", "MODEL_LIFECYCLE_UPDATE"},
        )
        lifecycle = next(
            item for item in candidates if item["type"] == "MODEL_LIFECYCLE_UPDATE"
        )
        self.assertEqual(lifecycle["proposed"]["target_id"], MODEL)
        self.assertEqual(lifecycle["proposed"]["lifecycle"], "preview")
        self.assertEqual(
            lifecycle["expected_record_digest"],
            hashlib.sha256(canonical(self.canonical["targets"][MODEL])).hexdigest(),
        )

    def test_registration_rejects_target_evidence_with_conflicting_lifecycle(self):
        self.canonical["targets"][MODEL] = {
            "id": MODEL,
            "kind": "model",
            "name": "Gemini Fixture 999",
        }
        indexes = discovery.load_indexes(self.canonical["targets"], root=FIXTURE_ROOT)
        index_text = TEXT.replace(
            "is listed in model documentation", "is currently in preview",
        )
        observed = index_observation(indexes[INDEX_ID], text=index_text)
        candidates = knowledge_domains.discover_candidates(
            {INDEX_ID: indexes[INDEX_ID]}, [observed], self.canonical,
        )
        model = next(
            item for item in candidates if item["type"] == "MODEL_LIFECYCLE_UPDATE"
        )
        context = registration_plan_context(candidates, indexes[INDEX_ID], observed, self.canonical)
        target_id = model["proposed"]["source_id"]
        target_evidence = next(
            item for item in model["evidence"] if item["source_id"] == target_id
        )
        item_context = context["candidate_contexts"][model["candidate_id"]]

        def bind_target_text(target_text):
            target_hash = hashlib.sha256(target_text.encode("utf-8")).hexdigest()
            target_evidence["source_sha256"] = target_hash
            target_evidence["locator"] = {
                "unit": "unicode-codepoint",
                "start": 0,
                "end": len(target_text),
                "excerpt_sha256": target_hash,
            }
            target_snapshot = {
                "final_url": model["proposed"]["source_url"],
                "normalized_content": target_text,
                "complete": True,
                "sha256": target_hash,
                "format": indexes[INDEX_ID]["format"],
            }
            item_context["verified_evidence"] = copy.deepcopy(model["evidence"])
            item_context["evidence_digest"] = hashlib.sha256(
                canonical(model["evidence"]),
            ).hexdigest()
            item_context["source_snapshots"][target_id] = copy.deepcopy(target_snapshot)
            item_context["registration_snapshots"][
                model["proposed"]["source_url"]
            ] = copy.deepcopy(target_snapshot)
            context["receipts"][model["candidate_id"]] = make_curator_result(
                model, item_context,
            )
            context["registration_group"] = copy.deepcopy(candidates)

        bind_target_text(f"{MODEL} is currently in preview in the target source.")
        files = knowledge_domains.plan_registration(model, context)
        targets = compass.index(json.loads(files["registry/targets.json"]))
        self.assertEqual(targets[MODEL]["lifecycle"]["status"], "preview")

        bind_target_text(f"{MODEL} is generally available in the target source.")
        with self.assertRaisesRegex(
            ValueError, "registration_lifecycle_evidence_mismatch",
        ):
            knowledge_domains.plan_registration(model, context)
        for target_text in (
            f"{MODEL} is not in preview.",
            f"{MODEL} is in preview and is generally available.",
            "gemini-other-123 is in preview.",
            f"{MODEL} " + "documentary context " * 18 + "is in preview.",
            f"{MODEL} model documentation only.",
        ):
            with self.subTest(target_text=target_text):
                bind_target_text(target_text)
                with self.assertRaises(ValueError):
                    knowledge_domains.plan_registration(model, context)

    def test_explicit_ga_deprecated_and_retired_language_is_typed_not_guessed(self):
        for wording, expected in (
            ("is generally available", "generally-available"),
            ("is deprecated", "deprecated"),
            ("is retired", "retired"),
        ):
            with self.subTest(wording=wording):
                text = TEXT.replace("is listed in model documentation", wording)
                observation = index_observation(self.index, text=text)
                candidates = knowledge_domains.discover_candidates(
                    self.indexes, [observation], self.canonical,
                )
                model = next(
                    item for item in candidates if item["type"] == "MODEL_REGISTER"
                )
                self.assertEqual(model["proposed"]["lifecycle"], expected)

    def test_duplicate_url_and_target_are_not_registered_twice(self):
        existing_id = "fixture-existing-guide"
        self.canonical["sources"][existing_id] = {
            "id": existing_id,
            "publisher": self.index["publisher"],
            "url": GUIDE_LINK,
            "target": self.index["target"],
            "kind": "official-guide",
            "checked": "2026-11-20",
            "format": "html",
        }
        observation = index_observation(self.index)
        observation["candidates"] = [("link", GUIDE_LINK)]

        candidates = knowledge_domains.discover_candidates(
            self.indexes, [observation], self.canonical,
        )

        self.assertEqual(candidates, [])

    def test_conflicting_index_observations_for_same_snapshot_are_rejected(self):
        first = index_observation(self.index)
        conflict = copy.deepcopy(first)
        conflict["candidates"] = [("link", GUIDE_LINK)]

        with self.assertRaisesRegex(ValueError, "registration_observation_conflict"):
            knowledge_domains.discover_candidates(
                self.indexes, [first, conflict], self.canonical,
            )

    def test_unknown_lifecycle_update_preserves_existing_verified_lifecycle(self):
        registry = registry_context()
        source_id = "fixture-existing-model-card"
        source = {
            "id": source_id,
            "publisher": "Google",
            "url": "https://aistudio.google.com/docs/models/gemini-fixture-999",
            "target": MODEL,
            "kind": "official-docs",
            "checked": "2026-11-20",
            "format": "text",
        }
        old_lifecycle = {
            "status": "preview",
            "checked": "2026-11-20",
            "source_id": source_id,
            "source_sha256": "1" * 64,
            "quote_sha256": "2" * 64,
            "quote_length": 12,
            "char_offset": 0,
            "normalized_line": 1,
        }
        registry["sources"][source_id] = source
        registry["targets"][MODEL] = {
            "id": MODEL,
            "kind": "model",
            "name": "Gemini Fixture 999",
            "lifecycle": old_lifecycle,
        }
        indexes = discovery.load_indexes(registry["targets"], root=FIXTURE_ROOT)
        lifecycle_text = TEXT.replace(
            "is listed in model documentation", "is generally available",
        )
        observed = index_observation(indexes[INDEX_ID], text=lifecycle_text)
        candidates = knowledge_domains.discover_candidates(
            {INDEX_ID: indexes[INDEX_ID]}, [observed], registry,
        )
        lifecycle = next(
            item for item in candidates if item["type"] == "MODEL_LIFECYCLE_UPDATE"
        )
        lifecycle["proposed"]["lifecycle"] = "unknown"
        context = registration_plan_context(
            candidates, indexes[INDEX_ID], observed, registry,
        )
        assessment = assess(
            lifecycle,
            context["receipts"][lifecycle["candidate_id"]],
            context["candidate_contexts"][lifecycle["candidate_id"]],
        )
        self.assertEqual(assessment["disposition"], "READY", assessment)

        files = knowledge_domains.plan_registration(lifecycle, context)

        updated_targets = compass.index(json.loads(files["registry/targets.json"]))
        self.assertEqual(updated_targets[MODEL]["lifecycle"], old_lifecycle)


if __name__ == "__main__":
    unittest.main()
