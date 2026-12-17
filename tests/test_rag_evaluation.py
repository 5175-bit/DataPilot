import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from datapilot.rag.retriever import MetricRetriever
from scripts.eval_rag import eval_method, run_suite
from scripts.eval_rag_cloud import grade, messages, summary
from scripts.rag_cases import TYPES, embedding_metadata, load_cases


class RagEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.retriever = MetricRetriever()
        cls.ids = {doc.id for doc in cls.retriever.chunks}
        cls.suites = load_cases(cls.ids)

    def test_frozen_splits(self):
        self.assertEqual([len(self.suites[s]) for s in ("golden", "dev", "unseen")], [18, 48, 72])
        self.assertEqual({d["id"] for d in self.suites["dev"] if d["id"].startswith("U")},
                         {f"U{i:02d}" for i in range(1, 9)})
        for kind in TYPES:
            rows = [d for d in self.suites["unseen"] if d["question_type"] == kind]
            self.assertCountEqual([d["expected"][0] for d in rows], self.ids)
            self.assertTrue(all("answer" in d for d in rows))

    def test_reject_duplicate_or_partial_coverage(self):
        cases = self.suites["unseen"]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "rag_unseen.json"
            for rows in (cases[:-1], cases + [dict(cases[0], id="extra", query=cases[0]["query"] + "!")],
                         [dict(cases[0], expected=["invalid"]), *cases[1:]]):
                path.write_text(json.dumps(rows), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_cases(self.ids, "unseen", path.parent)

    def test_first_relevant_rank_and_group_denominators(self):
        class Stub:
            def search(self, query, **kwargs):
                return [{"id": x} for x in query.split()]

        cases = [dict(id=str(i), query=q, expected=["A", "B"], question_type=t)
                 for i, (q, t) in enumerate([("C B A", TYPES[0]), ("D C", TYPES[0]), ("A B", TYPES[1])])]
        result = eval_method(Stub(), cases, "bm25")
        self.assertEqual(result["hit_rate@3"], 0.6667)
        self.assertEqual(result["mrr@3"], 0.5)
        self.assertEqual(result["by_type"][TYPES[0]]["mrr@3"], 0.25)
        self.assertEqual(result["missed_ids"], ["1"])

    def test_no_embedding_is_not_a_failed_model(self):
        results = run_suite(self.retriever, self.suites["dev"][:1], "无向量模型")
        self.assertEqual(set(results), {"bm25", "hybrid", "rerank"})
        self.assertIsNone(embedding_metadata(self.retriever))
        with self.assertRaises(SystemExit):
            embedding_metadata(self.retriever, require_dense=True)

    def test_incorrect_embedding_checksum_stops_evaluation(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "config.json").write_text("{}")
            (folder / "model.safetensors").write_bytes(b"truncated")
            (folder / "datapilot_model.json").write_text('{"model":"demo","sha256":"incorrect"}')
            with self.assertRaisesRegex(ValueError, "模型权重"):
                embedding_metadata(MetricRetriever(embedding_model_path=folder))

    def test_prompt_never_uses_answer_keys(self):
        for case in self.suites["unseen"]:
            fake = dict(case, id="hidden", expected=["secret"], answer="secret", question_type="secret")
            self.assertEqual(messages(case, []), messages(fake, []))
            self.assertNotIn("secret", json.dumps(messages(fake, [])))

    def test_answer_and_source_are_independent(self):
        case = dict(answer=0, unit="%", expected=["MET-001"])
        correct = '{"answer":"0%","source":"MET-001"}'
        ok = grade(case, ["MET-001"], correct)
        ungrounded = grade(case, ["MET-002"], correct)
        wrong = grade(case, ["MET-001"], '{"answer":4,"source":"MET-001"}')
        invalid = grade(case, ["MET-001"], "bad JSON")
        legacy = grade({"expected": ["MET-001"]}, ["MET-001"], correct)
        self.assertTrue(ok["correct_with_source"])
        self.assertTrue(ungrounded["correct"])
        self.assertFalse(ungrounded["source_hit"])
        self.assertFalse(wrong["correct"])
        self.assertTrue(wrong["source_hit"])
        self.assertFalse(invalid["correct"])
        rows = [dict(r, total_tokens=1) for r in (ok, ungrounded, wrong, invalid, legacy)]
        self.assertEqual(summary(rows)["accuracy"], 0.5)
        self.assertEqual(summary(rows)["accuracy_with_source"], 0.25)
        self.assertIsNone(summary(rows[-1:])["accuracy"])


if __name__ == "__main__":
    unittest.main()
