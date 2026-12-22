"""Subtask 1: the lightweight Query Router contract."""

import time
import unittest

from query_router import ROUTE_GLOBAL, ROUTE_HYBRID, ROUTE_LOCAL, query_terms, route_query


class QueryRouterTests(unittest.TestCase):
    def test_factual_question_stays_on_hybrid(self):
        result = route_query("آیا مرخصی سالانه چند روز است؟")
        self.assertEqual(result["route"], ROUTE_HYBRID)
        self.assertEqual(result["signals"], [])

    def test_persian_multi_hop_question_routes_local(self):
        result = route_query(
            "چه ارتباطی بین قرارداد شرکت آریا و پروژه الف وجود دارد؟"
        )
        self.assertEqual(result["route"], ROUTE_LOCAL)
        self.assertGreater(result["confidence"], 0.7)

    def test_english_relation_question_routes_local(self):
        result = route_query(
            "Who is responsible for project A and how is it related to the contract?"
        )
        self.assertEqual(result["route"], ROUTE_LOCAL)

    def test_analytical_question_routes_global(self):
        result = route_query("خلاصه کلی تمام اسناد دپارتمان چیست؟")
        self.assertEqual(result["route"], ROUTE_GLOBAL)
        self.assertGreaterEqual(len(result["signals"]), 1)

    def test_global_wins_over_local_when_both_signals_exist(self):
        result = route_query("تحلیل کنید چه ارتباطی بین تمام اسناد وجود دارد")
        self.assertEqual(result["route"], ROUTE_GLOBAL)

    def test_query_terms_are_normalised_and_bounded(self):
        terms = query_terms(
            "ی和教育 projects случае with العربی and the of و یا"
        )
        self.assertLessEqual(len(terms), 10)
        self.assertNotIn("the", terms)
        self.assertNotIn("و", terms)
        self.assertTrue(all(len(term) >= 3 for term in terms))

    def test_router_is_fast_enough_for_every_request(self):
        query = "چه ارتباطی بین قرارداد و پروژه وجود دارد؟"
        started = time.perf_counter()

        for _ in range(200):
            route_query(query)

        elapsed = time.perf_counter() - started
        # 200 classifications must fit comfortably in one second. An LLM
        # based router would be orders of magnitude slower.
        self.assertLess(elapsed, 1.0)


if __name__ == "__main__":
    unittest.main()
