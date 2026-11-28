"""Утренний отчёт: собираем текст на тестовых данных (в Telegram ничего не отправляем)."""
from datetime import date

from telegram_report import alert_text, build_report, money

FBS = "sql/transform/fbs_postings.sql"
PRODUCTS = "sql/transform/products_from_postings.sql"
ACCRUALS = "sql/transform/accruals.sql"


def test_money_format():
    assert money(12345.6) == "12 346 ₸"
    assert money(None) == "0 ₸"


def test_report_on_fixture(load_postings, load_accruals, run_sql, conn):
    # фикстура: 01.11 доставлен (1500), 03.11 отменён, 05.11 ждёт отгрузки (2×800 + 1500)
    load_postings()
    run_sql(FBS, PRODUCTS)
    load_accruals()
    run_sql(ACCRUALS)

    text = build_report(conn, today=date(2026, 11, 6))

    assert "Ozon · 06.11 (пт)" in text
    # ждёт отгрузки одно отправление, срок 06.11 07:00 UTC = 12:00 Актау — уже прошёл
    assert "Отгрузить: 1" in text
    assert "просрочено: 1" in text
    assert "🔴 до 06.11 12:00" in text
    assert "Тестовый зажим ×2" in text and "Тестовый держатель ×1" in text
    # вчера (05.11): 1 заказ, 3 шт, 1600 + 1500
    assert "Вчера 05.11: <b>1</b> зак., 3 шт, 3 100 ₸" in text
    # с 01.11: 3 заказа, 1 отмена; отменённые штуки и деньги не считаем
    assert "С 01.11: <b>3</b> зак. (отмен 1), 4 шт, 4 600 ₸" in text
    assert "Топ недели:" in text
    assert "Начисления Ozon с 01.11" in text


def test_report_empty_db(conn):
    text = build_report(conn, today=date(2026, 11, 6))
    assert "Ждущих отгрузки нет" in text
    assert "Вчера 05.11: <b>0</b> зак., 0 шт, 0 ₸" in text


def test_report_escapes_html(load_postings, run_sql, conn):
    load_postings()
    run_sql(FBS, PRODUCTS)
    with conn.cursor() as cur:
        cur.execute("UPDATE core.products SET name = 'Зажим <для> пакетов & банок' WHERE offer_id = 'TEST_CLIP'")
    conn.commit()
    text = build_report(conn, today=date(2026, 11, 6))
    assert "Зажим &lt;для&gt; пакетов &amp; банок" in text


def test_alert_text_has_run_link(monkeypatch):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "user/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    assert "https://github.com/user/repo/actions/runs/42" in alert_text()
