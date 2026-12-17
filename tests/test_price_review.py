"""Ревизия цен: расчёт рекомендуемой цены и сборка по базе."""
import pytest

from price_review import evaluate, review

FBS = "sql/transform/fbs_postings.sql"
PRODUCTS = "sql/transform/products_from_postings.sql"
ACCRUALS = "sql/transform/accruals.sql"


def test_evaluate_loss_and_recommended_price():
    # цена 743, Ozon берёт 15%, логистика 490 на штуку, себестоимость 300
    r = evaluate(units=1, revenue=743, pct_fees=-111.45, fixed_fees=-490, unit_cost=300, target=0.25)
    assert r["verdict"] == "убыток"
    assert r["payout"] == pytest.approx(141.55)
    # (300 + 490) / (1 − 0,15 − 0,25) = 1316,7 → вверх до десятков
    assert r["rec"] == 1320


def test_evaluate_ok():
    r = evaluate(units=2, revenue=4000, pct_fees=-480, fixed_fees=-500, unit_cost=500)
    assert r["verdict"] == "ок"
    assert r["margin"] == pytest.approx((2000 - 240 - 250 - 500) / 2000)


def test_review_ignores_penalties(load_postings, load_accruals, run_sql, conn):
    load_postings()
    run_sql(FBS, PRODUCTS)
    load_accruals()
    run_sql(ACCRUALS)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO core.cost_settings (setting_key, valid_from, value)
                       VALUES ('packaging_per_unit', '2026-01-01', 100)""")
    conn.commit()
    rows = review(conn, days=100000)
    (r,) = [x for x in rows if x["offer_id"] == "TEST_HOLDER"]
    # фикстура: 1500 выручка, −180 комиссия, −246 логистика, −330 штраф DefectRate (не считаем)
    assert r["price"] == 1500
    assert r["fixed"] == pytest.approx(246)
    assert r["payout"] == pytest.approx(1500 - 180 - 246)
    assert r["cost"] == 100
