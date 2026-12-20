"""Subtask 1: structured extraction prompt and strict JSON validation."""

import json
import unittest

from extraction import (
    ENTITY_TYPES,
    EXTRACTION_JSON_SCHEMA,
    EXTRACTION_SYSTEM_PROMPT,
    RELATIONSHIP_TYPES,
    build_extraction_prompt,
    extract_batch,
    parse_extraction_response,
)


class ExtractionPromptTests(unittest.TestCase):
    def test_schema_requires_names_types_descriptions_and_weight(self):
        entity = EXTRACTION_JSON_SCHEMA["properties"]["entities"]["items"]
        relation = EXTRACTION_JSON_SCHEMA["properties"]["relationships"]["items"]

        self.assertEqual(set(entity["required"]), {"name", "type", "description"})
        self.assertEqual(set(relation["required"]), {"source", "target", "type", "weight"})
        self.assertEqual(set(entity["properties"]["type"]["enum"]), set(ENTITY_TYPES))
        self.assertEqual(
            set(relation["properties"]["type"]["enum"]),
            {"MENTIONS", "RELATED_TO", "BELONGS_TO"},
        )
        self.assertEqual(relation["properties"]["weight"]["maximum"], 1)

    def test_system_prompt_is_json_only_and_mentions_persian_rules(self):
        self.assertIn("JSON Schema", EXTRACTION_SYSTEM_PROMPT)
        self.assertIn("Persian", EXTRACTION_SYSTEM_PROMPT)
        self.assertIn("No prose", EXTRACTION_SYSTEM_PROMPT)
        self.assertIn("must be a name that appears in `entities`", EXTRACTION_SYSTEM_PROMPT)

    def test_batch_prompt_carries_chunk_and_document_provenance(self):
        prompt = build_extraction_prompt([
            {"chunk_id": 12, "document_id": 4, "text": "قرارداد BR-2026-118"},
            {"chunk_id": 13, "document_id": 9, "text": "متمم همان قرارداد"},
        ])

        self.assertIn("chunk_id=12 document_id=4", prompt)
        self.assertIn("chunk_id=13 document_id=9", prompt)
        self.assertIn("قرارداد BR-2026-118", prompt)
        self.assertIn("متمم همان قرارداد", prompt)

    def test_parses_plain_and_fenced_json(self):
        payload = {
            "entities": [
                {"name": "قرارداد الف", "type": "Contract", "description": "بند ۱"},
                {"name": "دپارتمان منابع انسانی", "type": "Department", "description": "طرف قرارداد"},
            ],
            "relationships": [{
                "source": "قرارداد الف",
                "target": "دپارتمان منابع انسانی",
                "type": "MENTIONS",
                "weight": 0.9,
            }],
        }

        self.assertEqual(parse_extraction_response(json.dumps(payload)).entities[0].name, "قرارداد الف")
        self.assertEqual(
            parse_extraction_response("```json\n" + json.dumps(payload) + "\n```").relationships[0].weight,
            0.9,
        )

    def test_rejects_unknown_types_and_out_of_range_weights(self):
        bad_type = {"entities": [{"name": "x", "type": "Alien", "description": ""}], "relationships": []}
        bad_weight = {
            "entities": [],
            "relationships": [{"source": "a", "target": "b", "type": RELATIONSHIP_TYPES[0], "weight": 2}],
        }

        with self.assertRaises(ValueError):
            parse_extraction_response(json.dumps(bad_type))
        with self.assertRaises(ValueError):
            parse_extraction_response(json.dumps(bad_weight))
        with self.assertRaises(ValueError):
            parse_extraction_response("no json here")

    def test_extract_batch_uses_one_llm_call_and_handles_empty_batches(self):
        calls = []

        def fake_generate(prompt, **kwargs):
            calls.append((prompt, kwargs))
            return json.dumps({"entities": [], "relationships": []})

        result = extract_batch(
            [{"chunk_id": 1, "document_id": 1, "text": "متن"}],
            fake_generate,
            timeout=15,
        )

        self.assertEqual(result.entities, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["temperature"], 0)
        self.assertEqual(calls[0][1]["timeout"], 15)

        self.assertEqual(extract_batch([], fake_generate).entities, [])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
