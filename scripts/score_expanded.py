"""Score a complete live run offline; never regenerate predictions or infer success from missing events."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import re
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data/evaluation"


def numbers(text):
    text = re.sub(r"(?<=\d),(?=\d{3}(?:[^\d]|$))", "", text)
    return Counter(float(n) for n in re.findall(r"(?<![A-Za-z0-9_.])[-+]?\d+(?:\.\d+)?(?![A-Za-z0-9_])", text))


def matches_test(case, card, ev):
    expected = case["expected"]
    if not (ev.get("ok") and ev.get("evidence_id") and ev["evidence_id"] == card.get("evidence_id")):
        return False
    if not math.isclose(ev.get("p_value", -1), expected["p_value"], rel_tol=1e-6):
        return False
    direction = card["direction"]
    if case["kind"] == "P":
        return (ev.get("n") == expected["n"] and ev.get("r") == expected["r"]
                and direction == case["direction"])
    if not all(k in ev for k in ["group_a", "group_b"]):
        return False
    pairs = [[ev[key]["n"], ev[key]["mean"]] for key in ("group_a", "group_b")]
    if pairs == expected["groups"][::-1]:
        direction = {"higher": "lower", "lower": "higher"}.get(direction)
        pairs.reverse()
    return pairs == expected["groups"] and direction == case["direction"]


def agent_checks(case, record):
    events = record["events"]

    def values(name):
        return [e["data"] for e in events if e["event"] == name]

    expected = case["expected"]
    done = values("done")
    cards = {c["code"]: c for c in values("hypothesis")}
    citations = {c["id"] for block in values("citation") for c in block["citations"]}
    checks = {"status": len(done) == 1 and done[0]["status"] == expected.get("expect_status", "ok")}
    if case["kind"] == "legacy":
        checks.update(verdicts=all(cards.get(k, {}).get("verdict") == v
                                   for k, v in expected["expect_verdicts"].items()),
                      citations=bool(citations.intersection(expected["expect_citations_any"])))
        return checks
    checks["answer"] = bool(record["answer"].strip())
    tools = values("tool_result")
    if case["kind"] == "N":
        need = Counter(expected["values"])
        cells = Counter(v for t in tools if t["tool"] == "run_governed_sql" and t["result"].get("ok")
                        for row in t["result"]["rows_preview"] for v in row.values()
                        if type(v) in (float, int))
        checks.update(tool_values=not (need - cells), answer_values=not (need - numbers(record["answer"])))
    else:
        card = cards.get("H1", {})
        checks.update(verdict=card.get("verdict") == expected["verdict"], citation="MET-008" in citations,
                      evidence=any(matches_test(case, card, t["result"]) for t in tools))
    return checks


def score(folder):
    manifest = json.loads((folder / "cases.json").read_text(encoding="utf-8"))
    suite = manifest["cases"]
    digest = hashlib.sha256(json.dumps(suite, sort_keys=True).encode()).hexdigest()
    if digest != manifest["sha256"] or len({c["id"] for c in suite}) != len(suite):
        raise ValueError("题集摘要不匹配或存在重复编号")
    results = []
    for case in suite:
        path = folder / (case["id"] + ".json")
        r = json.loads(path.read_text(encoding="utf-8"))
        if r["id"] != case["id"] or r["sha256"] != digest:
            raise ValueError(path)
        if folder.name == "agent":
            checks = agent_checks(case, r)
            category = case["kind"]
        else:
            checks = {"executed": r["executed"], "exact": r["rows"] == case["expected"]["rows"]}
            category = case["difficulty"]
            if r["passed"] != all(checks.values()):
                raise ValueError(path)
        results.append(dict(id=r["id"], split="legacy" if case["kind"] == "legacy" else "added",
                            category=category, passed=all(checks.values()), checks=checks,
                            tokens=r["trace"]["total_tokens"], latency_ms=r["trace"]["latency_ms"],
                            estimated_cost_usd=r["trace"]["estimated_cost_usd"],
                            status=r.get("status", "executed" if r.get("executed") else "blocked_or_error")))
    def summary(rows):
        passed = sum(r["passed"] for r in rows)
        return dict(total=len(rows), passed=passed, rate=round(passed/len(rows), 6),
                    tokens=sum(r["tokens"] for r in rows),
                    estimated_cost_usd=round(sum(r["estimated_cost_usd"] for r in rows), 6),
                    statuses=dict(Counter(r["status"] for r in rows)),
                    failed=[r["id"] for r in rows if not r["passed"]])

    groups = {split: summary([r for r in results if r["split"] == split]) for split in ["legacy", "added"]}
    categories = sorted({r["category"] for r in results if r["split"] == "added"})
    added = {k: summary([r for r in results if r["category"] == k and r["split"] == "added"]) for k in categories}
    return dict(model=manifest["model"], sha256=digest, total=summary(results), splits=groups,
                added_by_category=added, results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default="expanded")
    folder = DATA / parser.parse_args().run
    report = {g: score(folder / g) for g in ("sql", "agent")}
    for g, block in report.items():
        print(g, block["total"], block["added_by_category"])
        for r in block["results"]:
            if not r["passed"]:
                print(r["id"], r["checks"])
    (folder / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
