"""Витрины для дашборда: деньги по неделям, своевременность отгрузки, права читателя."""
import pytest

FBS = "sql/transform/fbs_postings.sql"
PRODUCTS = "sql/transform/products_from_postings.sql"
ACCRUALS = "sql/transform/accruals.sql"


def test_accruals_weekly(load_postings, load_accruals, run_sql, query):
    load_postings()
    run_sql(FBS, PRODUCTS)
    load_accruals()
    run_sql(ACCRUALS)
    rows = dict(query("SELECT accrual_group, amount_kzt::float FROM mart.accruals_weekly"))
    # все начисления фикстуры 10–11.11 попадают в неделю с понедельника 09.11
    assert query("SELECT DISTINCT week::text FROM mart.accruals_weekly") == [("2026-11-09",)]
    assert rows == {"revenue": 1500, "commission": -180, "logistics": -246, "penalty": -330, "returns": -160}


def test_shipping_sla(load_postings, load_accruals, run_sql, query, conn):
    # фикстура: 11111111 доставлен и оштрафован DefectRate (−330), 22222222 отменён,
    # 33333333 ждёт отгрузки со сроком 06.11 (уже в прошлом)
    load_postings()
    run_sql(FBS, PRODUCTS)
    load_accruals()
    run_sql(ACCRUALS)
    rows = {n: (s, float(p)) for n, s, p in query(
        "SELECT posting_number, sla_status, penalty_kzt FROM mart.shipping_sla")}
    assert rows["11111111-0001-1"] == ("late", -330)
    assert rows["22222222-0001-1"] == ("cancelled", 0)
    assert rows["33333333-0001-1"] == ("overdue_open", 0)

    # без штрафа доставленное отправление считается отгруженным вовремя
    with conn.cursor() as cur:
        cur.execute("DELETE FROM core.accruals WHERE accrual_group = 'penalty'")
    conn.commit()
    assert query("SELECT sla_status FROM mart.shipping_sla WHERE posting_number = '11111111-0001-1'") == \
        [("on_time",)]


def test_sales_daily_uses_aqtau_date(load_postings, run_sql, query, conn):
    load_postings()
    run_sql(FBS, PRODUCTS)
    with conn.cursor() as cur:   # 22:30 UTC 09.11 = 03:30 10.11 по Актау
        cur.execute("UPDATE core.postings SET created_at = '2026-11-09 22:30+00' "
                    "WHERE posting_number = '11111111-0001-1'")
    conn.commit()
    assert query("SELECT count(*) FROM mart.sales_daily WHERE order_date = '2026-11-10'") == [(1,)]


@pytest.fixture
def reader(conn):
    with conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS datalens_reader")
        cur.execute("CREATE ROLE datalens_reader")
    conn.commit()
    yield "datalens_reader"
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DROP OWNED BY datalens_reader")
        cur.execute("DROP ROLE datalens_reader")
    conn.commit()


def test_reader_can_select_marts_but_not_write(reader, conn, run_sql, query):
    run_sql("sql/migrations/004_readonly_role.sql")
    with conn.cursor() as cur:
        cur.execute("SET ROLE datalens_reader")
        cur.execute("SELECT count(*) FROM mart.unit_economics")      # витрина с mart.fx() внутри
        cur.execute("SELECT count(*) FROM mart.shipping_sla")
        with pytest.raises(Exception, match="permission denied"):
            cur.execute("DELETE FROM core.postings")
    conn.rollback()
