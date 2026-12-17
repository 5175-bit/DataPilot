"""生成 240 笔合成演示订单。真实公开数据的独立评测入口见 scripts/eval_olist.py。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlmodel import Session, select

from datapilot.auth import hash_password
from datapilot.db import init_db, make_engine
from datapilot.models import (
    CategoryTranslation,
    Customer,
    Geolocation,
    Order,
    OrderItem,
    OrderPayment,
    OrderReview,
    Product,
    Seller,
    User,
)
from datapilot.settings import Settings

CATEGORIES = [
    ("eletronicos", "electronics", "数码电子"),
    ("eletrodomesticos", "home_appliances", "家用电器"),
    ("fashion_bolsas_e_acessorios", "fashion_bags_accessories", "服饰箱包"),
    ("alimentos_bebidas", "food_drink", "食品生鲜"),
    ("beleza_saude", "health_beauty", "美妆个护"),
    ("esporte_lazer", "sports_leisure", "运动户外"),
    ("cama_mesa_banho", "bed_bath_table", "家居床品"),
    ("informatica_acessorios", "computers_accessories", "电脑办公"),
]

CITIES = [
    ("01310", -23.561, -46.656, "sao paulo", "SP"),
    ("20040", -22.906, -43.172, "rio de janeiro", "RJ"),
    ("40020", -12.971, -38.501, "salvador", "BA"),
    ("30130", -19.919, -43.938, "belo horizonte", "MG"),
    ("80020", -25.429, -49.271, "curitiba", "PR"),
    ("90010", -30.027, -51.228, "porto alegre", "RS"),
    ("70040", -15.794, -47.882, "brasilia", "DF"),
    ("50010", -8.063, -34.871, "recife", "PE"),
]


def seed_olist_analytics(engine, now: datetime | None = None) -> dict:
    init_db(engine)
    ref_now = now or datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
    rng = random.Random(20261124)

    with Session(engine) as db:
        for uid, uname, dname, role in (
            ("usr_analyst", "analyst", "林知远（经营数据分析师）", "analyst"),
            ("usr_manager", "manager", "周正国（数据安全与治理主管）", "manager"),
        ):
            if db.get(User, uid) is None:
                db.add(User(id=uid, username=uname, display_name=dname, password_hash=hash_password("DataPilot123!"), role=role))

        for pt, en, zh in CATEGORIES:
            if db.get(CategoryTranslation, pt) is None:
                db.add(CategoryTranslation(product_category_name=pt, product_category_name_english=en, product_category_name_zh=zh))

        for zc, lat, lng, city, st in CITIES:
            if db.get(Geolocation, zc) is None:
                db.add(Geolocation(zip_code_prefix=zc, geolocation_lat=lat, geolocation_lng=lng, geolocation_city=city, geolocation_state=st))

        sellers = [
            ("SEL-001", "01310", "sao paulo", "SP"),
            ("SEL-002", "20040", "rio de janeiro", "RJ"),
            ("SEL-003", "80020", "curitiba", "PR"),
            ("SEL-004", "40020", "salvador", "BA"),
            ("SEL-005", "30130", "belo horizonte", "MG"),
            ("SEL-006", "90010", "porto alegre", "RS"),
        ]
        for sid, zc, city, st in sellers:
            if db.get(Seller, sid) is None:
                db.add(Seller(seller_id=sid, seller_zip_code_prefix=zc, seller_city=city, seller_state=st))

        products = [
            ("PRD-101", "eletronicos", "无线主动降噪耳机", 260),
            ("PRD-102", "eletrodomesticos", "全自动意式咖啡机", 4200),
            ("PRD-103", "fashion_bolsas_e_acessorios", "通勤真皮托特包", 680),
            ("PRD-104", "alimentos_bebidas", "精品冷萃咖啡液礼盒", 500),
            ("PRD-105", "informatica_acessorios", "无线双模机械键盘", 920),
            ("PRD-106", "cama_mesa_banho", "高支长绒棉四件套", 1850),
            ("PRD-107", "esporte_lazer", "轻量化竞速跑鞋", 540),
            ("PRD-108", "beleza_saude", "修护保湿精华套装", 210),
        ]
        for pid, cat, pname, weight in products:
            if db.get(Product, pid) is None:
                db.add(Product(product_id=pid, product_category_name=cat, product_name=pname, product_weight_g=weight))

        if db.get(Order, "ORD-0001") is None:
            pay_types = ["credit_card", "boleto", "debit_card", "voucher"]
            for i in range(1, 241):
                oid = f"ORD-{i:04d}"
                cid = f"CUST-{i:04d}"
                cuid = f"CU-{(i % 140) + 1:03d}"

                city_idx = rng.choices(range(len(CITIES)), weights=[24, 18, 16, 12, 10, 8, 6, 6])[0]
                zc, _, _, city, st = CITIES[city_idx]
                db.add(Customer(customer_id=cid, customer_unique_id=cuid, customer_zip_code_prefix=zc, customer_city=city, customer_state=st))

                seller = rng.choices(sellers, weights=[22, 20, 16, 22, 10, 10])[0]
                prod = products[rng.randrange(len(products))]

                # 价格独立采样，作为与差评无关的对照变量。
                price = round(rng.uniform(42.0, 680.0), 2)
                high_freight = rng.random() < 0.22
                freight = round(price * rng.uniform(0.28, 0.45), 2) if high_freight else round(rng.uniform(8.0, 26.0), 2)

                p_days = rng.randint(8, 150)
                p_ts = ref_now - timedelta(days=p_days, hours=rng.randint(0, 23))
                est_ts = p_ts + timedelta(days=rng.randint(5, 9))

                # 高运费占比更容易取消
                if high_freight and rng.random() < 0.28:
                    status = "canceled"
                else:
                    status = rng.choices(["delivered", "shipped", "canceled"], weights=[88, 7, 5])[0]

                # 延迟概率集中在 RJ/BA 地区及 SEL-004/SEL-002 卖家
                late_prob = 0.08
                if st in {"RJ", "BA"}:
                    late_prob += 0.42
                if seller[0] in {"SEL-004", "SEL-002"}:
                    late_prob += 0.28
                is_late = rng.random() < min(late_prob, 0.85)

                if status == "delivered":
                    d_ts = est_ts + timedelta(days=rng.randint(2, 9)) if is_late else est_ts - timedelta(days=rng.randint(0, 3))
                else:
                    d_ts = None

                db.add(
                    Order(
                        order_id=oid,
                        customer_id=cid,
                        order_status=status,
                        order_purchase_timestamp=p_ts,
                        order_approved_at=p_ts + timedelta(hours=2),
                        order_delivered_carrier_date=p_ts + timedelta(days=1) if status != "canceled" else None,
                        order_delivered_customer_date=d_ts,
                        order_estimated_delivery_date=est_ts,
                    )
                )
                db.add(
                    OrderItem(
                        order_id=oid,
                        order_item_id=1,
                        product_id=prod[0],
                        seller_id=seller[0],
                        shipping_limit_date=p_ts + timedelta(days=3),
                        price=price,
                        freight_value=freight,
                    )
                )

                total_val = round(price + freight, 2)
                if i % 9 == 0:
                    v_val = round(min(30.0, total_val * 0.2), 2)
                    db.add(OrderPayment(order_id=oid, payment_sequential=1, payment_type="credit_card", payment_installments=2, payment_value=round(total_val - v_val, 2)))
                    db.add(OrderPayment(order_id=oid, payment_sequential=2, payment_type="voucher", payment_installments=1, payment_value=v_val))
                else:
                    db.add(OrderPayment(order_id=oid, payment_sequential=1, payment_type=rng.choice(pay_types[:3]), payment_installments=rng.choice([1, 1, 3, 6]), payment_value=total_val))

                # 合成评价只根据是否延迟选择评分分布。
                if d_ts is not None:
                    if is_late:
                        score = rng.choices([1, 2, 3, 4, 5], weights=[52, 30, 11, 5, 2])[0]
                        title, msg = ("严重超时送达", "比预计晚了好几天才送到，体验非常差。")
                    else:
                        score = rng.choices([1, 2, 3, 4, 5], weights=[2, 4, 10, 32, 52])[0]
                        title, msg = ("配送准时满意", "按时签收，包装完好，符合预期。")
                    db.add(
                        OrderReview(
                            review_id=f"REV-{i:04d}",
                            order_id=oid,
                            review_score=score,
                            review_comment_title=title,
                            review_comment_message=msg,
                            review_creation_date=d_ts + timedelta(days=1),
                        )
                    )

        db.commit()
        return {
            "source": "olist_analytics_seed_v1",
            "users": len(db.exec(select(User)).all()),
            "orders": len(db.exec(select(Order)).all()),
            "order_items": len(db.exec(select(OrderItem)).all()),
            "order_payments": len(db.exec(select(OrderPayment)).all()),
            "order_reviews": len(db.exec(select(OrderReview)).all()),
            "customers": len(db.exec(select(Customer)).all()),
            "sellers": len(db.exec(select(Seller)).all()),
            "products": len(db.exec(select(Product)).all()),
        }


def main():
    parser = argparse.ArgumentParser(description="初始化 DataPilot Olist 9 表分析数据库")
    parser.parse_args()
    settings = Settings.load()
    engine = make_engine(settings.database_url)
    stats = seed_olist_analytics(engine)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
