"""Subtask 3: Persian normalisation and embedding-based entity resolution."""

import math
import unittest

from entity_resolution import (
    as_payload,
    cosine_similarity,
    entity_key,
    normalize_persian,
    remap_relationships,
    resolve_extraction,
)
from extraction import EntityOut, ExtractionResult, RelationshipOut


class EntityResolutionTests(unittest.TestCase):
    def test_normalization_handles_half_space_arabic_letters_and_digits(self):
        self.assertEqual(normalize_persian("مدیریت منابع انسانی"), "مدیریت منابع انسانی")
        self.assertEqual(normalize_persian("مي‌تواند"), "میتواند")
        self.assertEqual(normalize_persian("قرارداد BR-2026-۱۱۸"), "قرارداد br-2026-118")
        self.assertEqual(normalize_persian("  sera   CAR  "), "sera car")

    def test_entity_key_is_scoped_to_tenant_department_and_type(self):
        first = entity_key("قرارداد الف", "Contract", 1, 2)
        self.assertEqual(first, "1:2:Contract:قرارداد الف")
        self.assertNotEqual(first, entity_key("قرارداد الف", "Contract", 2, 2))
        self.assertNotEqual(first, entity_key("قرارداد الف", "Amendment", 1, 2))

        with self.assertRaises(ValueError):
            entity_key("x", "Contract", 0, 2)

    def test_cosine_similarity_is_bounded_and_handles_empty_vectors(self):
        self.assertAlmostEqual(cosine_similarity([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(cosine_similarity([1, 0], [0, 1]), 0.0)
        self.assertEqual(cosine_similarity([], []), 0.0)

    def test_near_duplicates_are_merged_and_aliases_recorded(self):
        extraction = ExtractionResult(
            entities=[
                EntityOut("قرارداد BR-2026-118", "Contract", "متن اصلی"),
                EntityOut("قرارداد  BR-2026-۱۱۸", "Contract", "توضیح متمم"),
                EntityOut("دپارتمان منابع انسانی", "Department", "طرف قرارداد"),
            ],
            relationships=[],
        )

        def embedder(names):
            return [
                [1.0, 0.0] if "قرارداد" in name else [0.0, 1.0]
                for name in names
            ]

        entities, relations, keys = resolve_extraction(
            extraction,
            embedder,
            tenant_id=1,
            department_id=2,
        )

        self.assertEqual(len(entities), 2)
        self.assertEqual(entities[0].aliases, ["قرارداد  BR-2026-۱۱۸"])
        self.assertIn("توضیح متمم", entities[0].description)
        self.assertEqual(len(keys), 2)
        self.assertIn("1:2:Contract:قرارداد br-2026-118", keys.values())

    def test_threshold_controls_merge_and_relationship_remap(self):
        extraction = ExtractionResult(
            entities=[
                EntityOut("consent form", "LegalClause", "a"),
                EntityOut("consent from", "LegalClause", "b"),
            ],
            relationships=[
                RelationshipOut("consent form", "consent from", "RELATED_TO", 0.8),
                RelationshipOut("consent from", "دپارتمان", "MENTIONS", 0.3),
            ],
        )

        def embedder(_names):
            return [[1.0, 0.0], [0.95, math.sqrt(1 - 0.95**2)]]

        # Call the thresholded core directly to avoid env dependence.
        from entity_resolution import resolve_entities

        entities, aliases, _ = resolve_entities(
            extraction, embedder,
            tenant_id=1, department_id=2, threshold=0.92,
        )
        self.assertEqual(len(entities), 1)
        self.assertEqual(len(aliases), 2)

        mapped = remap_relationships(extraction.relationships, aliases)
        self.assertEqual(len(mapped), 1)
        self.assertEqual(mapped[0].target, "دپارتمان")

    def test_payload_is_json_safe(self):
        extraction = ExtractionResult(
            entities=[EntityOut("قرارداد الف", "Contract", "بند")],
            relationships=[RelationshipOut("قرارداد الف", "دپارتمان", "MENTIONS", 0.7)],
        )

        def embedder(names):
            return [[1.0, 0.0] for _ in names]

        entities, relations, keys = resolve_extraction(
            extraction, embedder, tenant_id=1, department_id=2,
        )
        payload = as_payload(entities, relations, keys)

        self.assertEqual(payload["entities"][0]["node_key"], "1:2:Contract:قرارداد الف")
        self.assertEqual(payload["relationships"][0]["weight"], 0.7)


if __name__ == "__main__":
    unittest.main()
