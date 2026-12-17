"""Расчётный остаток пластика, напоминание в отчёте и скрипт add_purchase."""
from datetime import date
from decimal import Decimal

from add_purchase import add_to_seed, find_color, insert_purchase, seed_line
from telegram_report import build_report

FBS = "sql/transform/fbs_postings.sql"
PRODUCTS = "sql/transform/products_from_postings.sql"


def _setup(conn, run_sql, load_postings, white_kg):
    """Фикстура заказов + норматив 500 г белого на каждый товар."""
    load_postings()
    run_sql(FBS, PRODUCTS)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO core.materials (name, color, brand) VALUES
                       ('PETG', 'Белый', 'Generic'), ('PETG', 'Чёрный', 'Generic')""")
        cur.execute("UPDATE core.products SET material_id = 1, filament_g = 500")
        if white_kg:
            cur.execute("""INSERT INTO core.material_purchases (material_id, purchase_date, weight_kg, total_cost)
                           VALUES (1, '2026-10-01', %s, 4000)""", (white_kg,))
    conn.commit()


def test_stock_counts_sales_but_not_unshipped_cancels(conn, run_sql, load_postings, query):
    # фикстура: доставлен 1 шт, отменён до отгрузки, ждёт отгрузки 2+1 шт → расход 4 × 0,5 кг
    _setup(conn, run_sql, load_postings, white_kg=5)
    rows = query("SELECT color, bought_kg, used_kg, balance_kg FROM mart.filament_stock")
    assert [(c, float(b), float(u), float(bal)) for c, b, u, bal in rows] == [("Белый", 5, 2, 3)]


def test_report_warns_when_purchase_missing(conn, run_sql, load_postings):
    _setup(conn, run_sql, load_postings, white_kg=1)          # купили 1 кг, ушло 2 кг
    text = build_report(conn, today=date(2026, 11, 6))
    assert "Пластик (расчёт)" in text
    assert "Белый: расход больше закупок на 1,0 кг" in text


def test_report_quiet_when_enough(conn, run_sql, load_postings):
    _setup(conn, run_sql, load_postings, white_kg=10)
    assert "Пластик" not in build_report(conn, today=date(2026, 11, 6))


def test_insert_purchase(conn, query):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core.materials (name, color, brand) VALUES ('PETG', 'Белый', 'Generic')")
        assert insert_purchase(cur, "Белый", date(2026, 12, 5), 10, 10500) == 1050
    conn.commit()
    assert query("SELECT weight_kg, total_cost FROM core.material_purchases") == [(10, 10500)]


def test_find_color_ignores_case_and_yo():
    colors = ["Чёрный", "Белый"]
    assert find_color(colors, "черный") == "Чёрный"
    assert find_color(colors, " БЕЛЫЙ ") == "Белый"
    assert find_color(colors, "Синий") is None


def test_add_to_seed_keeps_sql_valid():
    seed = ("FROM (VALUES\n"
            "    ('Чёрный', '2026-11-06', 4, 15960),\n"
            "    ('Серый',  '2026-11-06', 2, 8580)\n"
            ") AS v(color, d, kg, cost)\n")
    out = add_to_seed(seed, seed_line("Белый", date(2026, 12, 5), 10, 10500))
    assert out == ("FROM (VALUES\n"
                   "    ('Чёрный', '2026-11-06', 4, 15960),\n"
                   "    ('Серый',  '2026-11-06', 2, 8580),\n"
                   "    ('Белый', '2026-12-05', 10, 10500)\n"
                   ") AS v(color, d, kg, cost)\n")


def test_unit_cost_uses_recent_purchases(conn, query):
    """Цена пластика — по последним ~10 кг, а не по всей истории закупок."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core.materials (name, color, brand) VALUES ('PETG', 'Чёрный', 'Generic')")
        cur.execute("""INSERT INTO core.material_purchases (material_id, purchase_date, weight_kg, total_cost) VALUES
                       (1, '2026-10-01', 30, 120000),   -- старая партия, 4000 ₸/кг
                       (1, '2026-12-01',  4,  12000),   -- 3000 ₸/кг
                       (1, '2026-12-10',  2,   8000),   -- 4000 ₸/кг: срочно докупил дорого
                       (1, '2026-12-12',  6,   6000)""")  # 1000 ₸/кг
        cur.execute("""INSERT INTO core.products (offer_id, name, material_id, filament_g)
                       VALUES ('X', 'Тест', 1, 1000)""")
    conn.commit()
    # окно — свежие закупки, пока не наберётся 10 кг: 6 + 2 + 4 (12 кг, последняя партия берётся целиком)
    # = (6000 + 8000 + 12000) / 12 = 2167 ₸/кг; старые 30 кг по 4000 не участвуют
    assert query("SELECT cost_filament FROM mart.product_unit_cost WHERE offer_id = 'X'") == [(Decimal("2166.67"),)]
