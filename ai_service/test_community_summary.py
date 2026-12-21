"""Subtask 2: evidence-only, structured community summarisation."""

import json
import unittest

from community_summary import (
    SUMMARY_JSON_SCHEMA,
    SUMMARY_SYSTEM_PROMPT,
    build_community_contexts,
    build_summary_prompt,
    deterministic_summary,
    parse_summary_response,
    summarize_communities,
)


def sample_context():
    return {
        "community_id": "1:2:L1:C00",
        "level": 1,
        "parent_id": "1:2:L0:C00",
        "size": 2,
        "entities": [
            {
                "name": "شرکت فناوری آریا",
                "type": "Organization",
                "description": "طرف قرارداد شماره BR-2026-118",
            },
            {
                "name": "سارا احمدی",
                "type": "Person",
                "description": "مسئول اجرای قرارداد",
            },
        ],
        "relationships": [
            {
                "source": "سارا احمدی",
                "target": "شرکت فناوری آریا",
                "type": "RELATED_TO",
                "weight": 0.8,
            },
        ],
        "source_documents": [88, 89],
    }


def llm_answer(community_id="1:2:L1:C00"):
    return json.dumps(
        {
            "summaries": [
                {
                    "community_id": community_id,
                    "title": "قرارداد فناوری آریا",
                    "summary_fa": "سارا احمدی مسئول اجرای قرارداد با شرکت فناوری آریا است (اسناد ۸۸ و ۸۹).",
                    "summary_en": "Sara Ahmadi is responsible for the contract with Aria Technology (documents 88 and 89).",
                    "key_points": ["طرف قرارداد: شرکت فناوری آریا", "مسئول: سارا احمدی"],
                }
            ]
        },
        ensure_ascii=False,
    )


class CommunitySummaryTests(unittest.TestCase):
    def test_schema_demands_both_languages_and_document_provenance_rules(self):
        row = SUMMARY_JSON_SCHEMA["properties"]["summaries"]["items"]
        self.assertEqual(
            set(row["required"]),
            {"community_id", "title", "summary_fa", "summary_en", "key_points"},
        )
        self.assertFalse(row["additionalProperties"])
        self.assertIn("Persian", SUMMARY_SYSTEM_PROMPT)
        self.assertIn("English", SUMMARY_SYSTEM_PROMPT)
        self.assertIn("source document ids", SUMMARY_SYSTEM_PROMPT)

    def test_prompt_carries_descriptions_relations_and_documents(self):
        prompt = build_summary_prompt([sample_context()])

        self.assertIn("1:2:L1:C00", prompt)
        self.assertIn("طرف قرارداد شماره BR-2026-118", prompt)
        self.assertIn("RELATED_TO", prompt)
        self.assertIn("88, 89", prompt)

    def test_parses_plain_and_fenced_json(self):
        for answer in (llm_answer(), f"```json\n{llm_answer()}\n```"):
            parsed = parse_summary_response(answer)
            self.assertEqual(len(parsed), 1)
            self.assertTrue(parsed[0].summary_fa.startswith("سارا احمدی"))
            self.assertEqual(parsed[0].key_points[1], "مسئول: سارا احمدی")

    def test_rejects_bad_types_missing_language_and_duplicate_ids(self):
        payload = json.loads(llm_answer())
        payload["summaries"][0]["summary_en"] = 42

        with self.assertRaises(ValueError):
            parse_summary_response(json.dumps(payload, ensure_ascii=False))

        payload = json.loads(llm_answer())
        payload["summaries"].append(payload["summaries"][0])
        with self.assertRaises(ValueError):
            parse_summary_response(json.dumps(payload, ensure_ascii=False))

        with self.assertRaises(ValueError):
            parse_summary_response("no JSON here")

    def test_one_llm_call_one_embedding_call_and_384_dimension_vectors(self):
        calls = {"llm": 0, "embed": 0}

        def generate(prompt, **kwargs):
            calls["llm"] += 1
            self.assertEqual(kwargs["timeout"], 123)
            self.assertEqual(kwargs["max_tokens"], 321)
            return llm_answer()

        def embed(texts):
            calls["embed"] += 1
            self.assertEqual(len(texts), 1)
            return [[0.1] * 384]

        rows = summarize_communities(
            [sample_context()], generate, embed, timeout=123, max_tokens=321
        )

        self.assertEqual(calls, {"llm": 1, "embed": 1})
        self.assertEqual(rows[0]["community_id"], "1:2:L1:C00")
        self.assertEqual(len(rows[0]["embedding"]), 384)

    def test_mismatched_community_ids_are_rejected_before_any_embedding(self):
        def generate(prompt, **kwargs):
            return llm_answer("9:9:L0:C00")

        def embed(texts):
            self.fail("embedding must not run for an invalid LLM answer")

        with self.assertRaises(ValueError):
            summarize_communities([sample_context()], generate, embed)

    def test_context_builder_keeps_only_internal_edges_and_local_documents(self):
        snapshot = {
            "nodes": [
                {
                    "key": "a",
                    "name": "آریا",
                    "type": "Organization",
                    "description": "شرکت",
                    "document_ids": [88],
                },
                {
                    "key": "b",
                    "name": "سارا",
                    "type": "Person",
                    "description": "مسئول",
                    "document_ids": [88, 89],
                },
                {
                    "key": "c",
                    "name": "دپارتمان مالی",
                    "type": "Department",
                    "description": "جدا",
                    "document_ids": [99],
                },
            ],
            "edges": [
                {"source": "a", "target": "b", "type": "RELATED_TO", "weight": 0.9},
                {"source": "a", "target": "c", "type": "MENTIONS", "weight": 0.7},
            ],
        }
        hierarchy = {
            "levels": [
                [
                    {
                        "community_id": "1:2:L1:C00",
                        "level": 1,
                        "parent_id": "1:2:L0:C00",
                        "members": ["a", "b"],
                        "size": 2,
                    }
                ]
            ]
        }

        contexts = build_community_contexts(snapshot, hierarchy)

        self.assertEqual(len(contexts[0]["entities"]), 2)
        self.assertEqual(len(contexts[0]["relationships"]), 1)
        self.assertEqual(contexts[0]["source_documents"], [88, 89])

    def test_deterministic_fallback_invents_nothing(self):
        summary = deterministic_summary(sample_context())

        self.assertEqual(summary.community_id, "1:2:L1:C00")
        self.assertIn("شرکت فناوری آریا", summary.summary_fa)
        self.assertIn("88, 89", summary.summary_en)
        self.assertTrue(summary.key_points)


if __name__ == "__main__":
    unittest.main()
