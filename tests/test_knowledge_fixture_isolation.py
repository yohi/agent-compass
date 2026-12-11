"""Regression coverage for the offline fixture's registry boundary."""
import copy
import unittest
from pathlib import Path
from unittest.mock import patch

import compass
import generator
from knowledge_pipeline_fixtures import (
    FIXTURE_ROOT, SOURCE_ID, make_candidate, make_context, make_shared_context,
)


class KnowledgeFixtureIsolationTests(unittest.TestCase):
    def test_fixture_contexts_do_not_read_mutable_registry(self):
        original_load = compass.load_registry
        original_generation = generator.load_generation
        original_read_json = compass.read_json
        expected = make_shared_context()
        candidate = make_candidate()
        expected_candidate = make_context(candidate)

        for state in ("ACTIVE", "STALE", "UNAVAILABLE"):
            with self.subTest(state=state):
                # Simulate a different canonical state without touching disk.
                live = copy.deepcopy((
                    expected["sources"], expected["targets"], expected["practices"],
                ))
                live[0][SOURCE_ID]["verification_state"] = state
                live[0][SOURCE_ID]["last_attempt_at"] = "2026-12-09T00:00:00Z"

                def load_registry(root=compass.ROOT):
                    if Path(root) == FIXTURE_ROOT:
                        return original_load(root)
                    return copy.deepcopy(live)

                def load_generation(targets, practices, root=compass.ROOT):
                    self.assertEqual(Path(root), FIXTURE_ROOT)
                    return original_generation(targets, practices, root=root)

                def read_json(path):
                    self.assertTrue(Path(path).is_relative_to(FIXTURE_ROOT), path)
                    return original_read_json(path)

                with patch.object(compass, "load_registry", side_effect=load_registry), \
                        patch.object(generator, "load_generation", side_effect=load_generation), \
                        patch.object(compass, "read_json", side_effect=read_json):
                    self.assertEqual(make_shared_context(), expected)
                    self.assertEqual(make_context(candidate), expected_candidate)

    def test_contexts_are_independent_copies(self):
        first = make_shared_context()
        first["sources"][SOURCE_ID]["verification_state"] = "STALE"
        first["selection_registry"]["sources"].clear()
        self.assertNotEqual(first, make_shared_context())
        self.assertNotEqual(
            make_context(make_candidate())["sources"][SOURCE_ID].get("verification_state"),
            "STALE",
        )
