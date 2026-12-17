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


def test_review_spreads_nonbuyout_logistics(conn):
    """2 доставлено по 1000 ₸ (логистика 200 у каждого) + 1 невыкуп (логистика туда-обратно 400)."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core.products (offer_id, name) VALUES ('P', 'Товар')")
        cur.execute("""INSERT INTO core.postings (posting_number, scheme, status, shipped_at, delivered_at) VALUES
            ('d1', 'FBS', 'delivered', now() - interval '5 days', now() - interval '3 days'),
            ('d2', 'FBS', 'delivered', now() - interval '5 days', now() - interval '3 days'),
            ('nb', 'FBS', 'cancelled', now() - interval '5 days', NULL),
            ('c0', 'FBS', 'cancelled', NULL, NULL)""")        # отменён до отгрузки — не считаем
        cur.execute("""INSERT INTO core.posting_items (posting_number, offer_id, quantity)
                       VALUES ('d1','P',1), ('d2','P',1), ('nb','P',1), ('c0','P',1)""")
        cur.execute("""INSERT INTO core.accruals (accrual_id, operation_date, posting_number, accrual_type,
                                                  accrual_group, amount, currency) VALUES
            ('1', current_date, 'd1', 'SaleAmount', 'revenue', 1000, 'KZT'),
            ('2', current_date, 'd1', 'Logistic',   'logistics', -200, 'KZT'),
            ('3', current_date, 'd2', 'SaleAmount', 'revenue', 1000, 'KZT'),
            ('4', current_date, 'd2', 'Logistic',   'logistics', -200, 'KZT'),
            ('5', current_date, 'nb', 'Logistic',   'logistics', -400, 'KZT'),
            ('6', current_date, 'c0', 'Logistic',   'logistics', -999, 'KZT')""")
    conn.commit()
    (r,) = review(conn, days=90)
    assert r["units"] == 2
    assert r["nb_pct"] == pytest.approx(1 / 3)
    assert r["fixed"] == pytest.approx((200 + 200 + 400) / 2)   # 400 ₸ на проданную штуку, а не 200
