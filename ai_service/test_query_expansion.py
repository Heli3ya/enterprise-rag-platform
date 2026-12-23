"""Subtask 2 — Domain Glossary query expansion and prompt injection."""

import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import query_expansion as qe


MAIN = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")


class FakeRedis:
    def __init__(self, version=0):
        self.store = {}
        self.version = version

    def get(self, key):
        if key.startswith("glossary:version:"):
            return str(self.version) if self.version else None
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value

    def incr(self, key):
        self.version += 1
        self.store[key] = str(self.version)
        return self.version


class QueryExpansionTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.entries = [
            {
                "term": "مدیریت پروژه",
                "synonyms": ["PMC", "PM"],
                "definition": "فرآیند برنامه‌ریزی و کنترل پروژه‌های سازمان",
                "department_id": None,
            },
            {
                "term": "قرارداد منابع انسانی",
                "synonyms": ["HRC"],
                "definition": "قرارداد کاری کارکنان",
                "department_id": 2,
            },
        ]

    def test_abbreviation_expands_to_the_canonical_full_phrase(self):
        result = qe._compute_expansion(
            "PMC چیست؟", 1, 2, self.entries
        )

        self.assertTrue(result["applied"])
        self.assertIn("PMC", result["expanded_query"])
        self.assertIn("مدیریت پروژه", result["expanded_query"])
        self.assertIn("مدیریت پروژه", result["expansion_terms"])
        self.assertEqual(result["matched_terms"][0]["matched_synonym"], "PMC")
        self.assertIn(
            "مدیریت پروژه: فرآیند برنامه‌ریزی",
            result["definitions"][0],
        )

    def test_canonical_term_also_expands_to_known_abbreviations(self):
        result = qe._compute_expansion(
            "درباره مدیریت پروژه توضیح دهید", 1, 2, self.entries
        )

        self.assertIn("PMC", result["expansion_terms"])
        self.assertIn("PM", result["expansion_terms"])

    def test_persian_normalization_matches_zwnj_and_arabic_variants(self):
        entry = [
            {
                "term": "سازماندهی پروژه",
                "synonyms": ["مديريت پروژه"],
                "definition": "توضیح",
                "department_id": None,
            }
        ]

        result = qe._compute_expansion("مديريت_پروژه چیست", 1, 2, entry)

        self.assertTrue(result["applied"])
        self.assertIn("سازماندهی پروژه", result["expanded_query"])

    def test_unrelated_query_is_untouched(self):
        result = qe._compute_expansion(
            "ساعات کاری چقدر است؟", 1, 2, self.entries
        )

        self.assertFalse(result["applied"])
        self.assertEqual(result["expanded_query"], "ساعات کاری چقدر است؟")
        self.assertEqual(result["definitions"], [])

    def test_expansion_is_cached_and_respects_the_tenant_version(self):
        connection = MagicMock()
        cursor = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchall.return_value = [
            ("مدیریت پروژه", ["PMC"], "تعریف PMC", None),
        ]

        with (
            patch.object(qe, "get_redis_client", return_value=self.redis),
            patch.object(qe, "get_db_connection", return_value=connection),
            patch.object(qe, "release_db_connection"),
        ):
            first = qe.expand_query("PMC چیست؟", 1, 2)
            second = qe.expand_query("PMC چیست؟", 1, 2)
            self.assertEqual(first, second)
            self.assertEqual(cursor.execute.call_count, 1)

            # A single invalidating write bumps the tenant's generation and
            # makes every previously cached expansion obsolete.
            qe.invalidate_tenant_glossary(1)
            third = qe.expand_query("PMC چیست؟", 1, 2)
            self.assertEqual(third, first)
            self.assertEqual(cursor.execute.call_count, 2)

    def test_load_glossary_entries_is_always_tenant_scoped(self):
        connection = MagicMock()
        cursor = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchall.return_value = []

        with (
            patch.object(qe, "get_redis_client", return_value=self.redis),
            patch.object(qe, "get_db_connection", return_value=connection),
            patch.object(qe, "release_db_connection"),
        ):
            qe.load_glossary_entries(7, 3)

        sql, params = cursor.execute.call_args.args
        self.assertIn("WHERE tenant_id = %s", sql)
        self.assertIn("department_id IS NULL OR department_id = %s", sql)
        self.assertEqual(params, (7, 3))

    def test_inject_definitions_into_prompt_only_when_present(self):
        prompt = "You are an assistant.\n\nUser question:\nPMC چیست؟\n\nDocument context:\n[1]"

        unchanged = qe.inject_glossary_into_prompt(prompt, [])
        self.assertEqual(unchanged, prompt)

        injected = qe.inject_glossary_into_prompt(
            prompt, ["مدیریت پروژه: فرآیند کنترل پروژه"]
        )
        self.assertIn("Organization domain glossary", injected)
        self.assertIn("مدیریت پروژه: فرآیند کنترل پروژه", injected)
        self.assertLess(
            injected.index("Organization domain glossary"),
            injected.index("User question:"),
        )
        self.assertIn("Document context:", injected)

    def test_inject_definitions_bounds_the_prompt_block(self):
        huge = ["x" * 10_000 for _ in range(20)]
        injected = qe.inject_glossary_into_prompt("User question:\nHi", huge)

        self.assertLessEqual(len(injected), qe.MAX_PROMPT_GLOSSARY_CHARS + 200)

    def test_endpoint_contracts_in_main(self):
        self.assertIn('@app.post("/api/glossary/expand/")', MAIN)
        self.assertIn('@app.post("/api/glossary/invalidate/")', MAIN)
        self.assertIn("Depends(require_internal_token)", MAIN)
        self.assertIn("inject_glossary_into_prompt(request.prompt, request.definitions)", MAIN)
        self.assertIn("definitions: list[str]", MAIN)


if __name__ == "__main__":
    unittest.main()
