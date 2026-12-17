"""Build a separate SQLite evaluation DB from the public Olist ZIP. Never seed the workbench."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlmodel import Session

from datapilot.agent.graph import DataPilotGraph
from datapilot.db import init_db, make_engine
from datapilot.models import AnalysisSession, User
from datapilot.rag.retriever import MetricRetriever
from datapilot.settings import Settings

SOURCE = "https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce"
RAW = ROOT / "data" / "raw"


def load_public_data(engine, archive: Path) -> dict:
    init_db(engine)
    with ZipFile(archive) as z, engine.begin() as conn:
        def rows(name):
            filename = "product_category_name_translation" if name == "translation" else f"olist_{name}_dataset"
            with z.open(filename + ".csv") as fp:
                yield from csv.DictReader(io.TextIOWrapper(fp, encoding="utf-8-sig", newline=""))

        def insert(table, records):
            # Local schema controls all identifiers. Values are bound, never interpolated.
            fields = [row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")]
            sql = f"INSERT INTO {table} VALUES (" + ",".join("?" for _ in fields) + ")"
            conn.connection.driver_connection.executemany(
                sql, (tuple(row[key] for key in fields) for row in records))

        names = {row["product_category_name"]: row["product_category_name_english"] for row in rows("translation")}
        products = list(rows("products"))
        for row in products:
            code = row["product_category_name"] or "unknown"
            row.update(product_category_name=code, product_name="", product_weight_g=row["product_weight_g"] or 0)
            names.setdefault(code, code)
        insert("category_translation", (dict(product_category_name=k, product_category_name_english=v,
                                               product_category_name_zh=v) for k,v in names.items()))
        insert("products", products)
        for table in ("customers", "sellers", "orders", "order_items", "order_payments"):
            insert(table, ({k: v or None for k,v in r.items()} for r in rows(table)))
        # Public review IDs can repeat. Preserve every score but omit all free text.
        insert("order_reviews", (dict(review_id=f"public-{i}", order_id=r["order_id"],
                 review_score=r["review_score"], review_creation_date=r["review_creation_date"] or None,
                 review_comment_title="", review_comment_message="") for i,r in enumerate(rows("order_reviews"))))
        locations = {}
        for row in rows("geolocation"):
            prefix = row["geolocation_zip_code_prefix"]
            row["zip_code_prefix"] = prefix
            locations.setdefault(prefix, row)
        insert("geolocation", locations.values())
        return {t: conn.exec_driver_sql(f"SELECT COUNT(*) FROM {t}").scalar_one() for t in (
            "orders", "order_items", "order_payments", "order_reviews", "customers", "sellers",
            "geolocation", "category_translation", "products")}


async def evaluate(engine) -> list:
    settings = replace(Settings.load(database_url=str(engine.url)), llm_mode="mock", llm_api_key="")
    results = []
    with Session(engine) as db:
        user = db.get(User, "public_eval")
        if not user:
            user = User(id="public_eval", username="public_eval", display_name="本地离线评测",
                        active=False, password_hash="disabled")
            db.add(user)
            db.commit()
        for question in ("各品类 GMV", "价格、延迟与评分", "高运费和取消率"):
            session = AnalysisSession(user_id=user.id)
            db.add(session)
            db.commit()
            graph = DataPilotGraph(engine, settings, MetricRetriever())
            verdicts, tools = {}, []
            async for event in graph.run_stream(db, user, session, question):
                key, data = event["event"], event["data"]
                if key == "tool_result":
                    r = data["result"]
                    tools.append({"tool": data["tool"], "ok": data["ok"], "has_evidence": r.get("has_evidence"),
                                  "sample_n": r.get("n") or sum(r.get(k, {}).get("n", 0) for k in ("group_a","group_b")) or None,
                                  "gmv": r["rows_preview"][0]["gmv"] if r.get("columns") == ["gmv"] else None,
                                  "conclusion": r.get("conclusion") or r.get("error")})
                elif key == "hypothesis":
                    verdicts[data["code"]] = data["verdict"]
                elif key == "done":
                    results.append({"question": question, "status": data["status"], "verdicts": verdicts, "tools": tools})
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", type=Path, default=RAW / "olist-public.zip")
    args = parser.parse_args()
    digest = hashlib.sha256(args.zip.read_bytes()).hexdigest()
    RAW.mkdir(parents=True, exist_ok=True)
    path = RAW / f"olist-{digest[:12]}.db"
    metadata = path.with_suffix(".json")
    engine = make_engine("sqlite:///" + path.as_posix())
    try:
        if not metadata.exists():
            counts = load_public_data(engine, args.zip)
            metadata.write_text(json.dumps(counts), encoding="utf-8")
        else:
            counts = json.loads(metadata.read_text(encoding="utf-8"))
        results = asyncio.run(evaluate(engine))
        report = {"source": SOURCE, "sha256": digest, "rows": counts, "mode": "offline_real_data",
                  "sample": "Order ID ascending, first 5000 per statistical test. GMV and state shares use all eligible orders.",
                  "tasks": results}
        out = ROOT / "data" / "evaluation" / "olist_real_report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(counts, [(r["question"],r["status"]) for r in results])
        if len(results) != 3 or any(r["status"] != "ok" for r in results):
            raise SystemExit("Incomplete analysis. See report for tool errors.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
