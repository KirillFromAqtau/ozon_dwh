"""
Сводка «здоровья» бизнеса по месяцам — для ручного анализа.
Печатает в терминал (НЕ запускать в GitHub Actions: там публичный лог).

    set -a; source .env.neon; set +a
    python src/business_health.py
"""
import os
import sys

from db import connect

TZ = "Asia/Aqtau"

QUERIES = [
    ("1. Заказы по месяцам (дата оформления)", f"""
        WITH p AS (
            SELECT posting_number, status,
                   date_trunc('month', created_at AT TIME ZONE '{TZ}')::date AS m,
                   (created_at AT TIME ZONE '{TZ}')::date AS d
            FROM core.postings)
        SELECT to_char(p.m, 'YYYY-MM')                                        AS месяц,
               COUNT(DISTINCT p.posting_number)                               AS заказов,
               ROUND(100.0 * COUNT(DISTINCT p.posting_number) FILTER (WHERE p.status = 'cancelled')
                     / NULLIF(COUNT(DISTINCT p.posting_number), 0), 1)        AS "отмен_%",
               SUM(i.quantity) FILTER (WHERE p.status <> 'cancelled')         AS штук,
               ROUND(SUM(i.quantity * i.price * mart.fx(p.d, i.currency))
                     FILTER (WHERE p.status <> 'cancelled'))                  AS "оборот_₸",
               ROUND(SUM(i.quantity * i.price * mart.fx(p.d, i.currency))
                     FILTER (WHERE p.status <> 'cancelled')
                     / NULLIF(COUNT(DISTINCT p.posting_number)
                              FILTER (WHERE p.status <> 'cancelled'), 0))     AS "ср_чек_₸"
        FROM p JOIN core.posting_items i USING (posting_number)
        GROUP BY 1 ORDER BY 1"""),

    ("2. Деньги от Ozon по месяцам (дата начисления), ₸", """
        SELECT to_char(date_trunc('month', week), 'YYYY-MM') AS месяц,
               SUM(amount_kzt) FILTER (WHERE accrual_group = 'revenue')                  AS выручка,
               SUM(amount_kzt) FILTER (WHERE accrual_group = 'commission')               AS комиссия,
               SUM(amount_kzt) FILTER (WHERE accrual_group IN ('logistics','last_mile')) AS логистика,
               SUM(amount_kzt) FILTER (WHERE accrual_group = 'penalty')                  AS штрафы,
               SUM(amount_kzt) FILTER (WHERE accrual_group = 'returns')                  AS возвраты,
               SUM(amount_kzt) FILTER (WHERE accrual_group NOT IN
                   ('revenue','commission','logistics','last_mile','penalty','returns')) AS прочее,
               SUM(amount_kzt)                                                           AS к_выплате
        FROM mart.accruals_weekly
        GROUP BY 1 ORDER BY 1"""),

    ("3. Прибыль по месяцам доставки (выплата Ozon − себестоимость), ₸", """
        WITH first_rev AS (
            SELECT a.posting_number, MIN(a.operation_date) AS d
            FROM core.accruals a
            WHERE a.accrual_group = 'revenue' AND a.posting_number IS NOT NULL
            GROUP BY 1),
        cost AS (
            SELECT i.posting_number, SUM(i.quantity * uc.unit_cost_kzt) AS cost_kzt,
                   bool_or(uc.unit_cost_kzt IS NULL) AS has_gap
            FROM core.posting_items i
            LEFT JOIN mart.product_unit_cost uc USING (offer_id)
            GROUP BY 1)
        SELECT to_char(date_trunc('month', fr.d), 'YYYY-MM')              AS месяц,
               COUNT(*)                                                    AS доставлено,
               ROUND(SUM(f.revenue_kzt))                                   AS выручка,
               ROUND(SUM(f.payout_kzt))                                    AS выплата,
               ROUND(SUM(c.cost_kzt))                                      AS себестоимость,
               ROUND(SUM(f.payout_kzt) - SUM(c.cost_kzt))                  AS прибыль,
               ROUND(100 * (SUM(f.payout_kzt) - SUM(c.cost_kzt))
                     / NULLIF(SUM(f.revenue_kzt), 0), 1)                   AS "маржа_%",
               ROUND((SUM(f.payout_kzt) - SUM(c.cost_kzt)) / COUNT(*))     AS "прибыль_на_заказ",
               COUNT(*) FILTER (WHERE c.has_gap)                           AS без_себест
        FROM first_rev fr
        JOIN mart.posting_finance f USING (posting_number)
        LEFT JOIN cost c USING (posting_number)
        GROUP BY 1 ORDER BY 1"""),

    ("4. Отгрузки FBS по месяцам срока (late = был штраф DefectRate)", """
        SELECT to_char(date_trunc('month', deadline_date), 'YYYY-MM') AS месяц,
               COUNT(*) FILTER (WHERE sla_status <> 'cancelled')       AS отправлений,
               COUNT(*) FILTER (WHERE sla_status = 'late')             AS опоздали,
               ROUND(100.0 * COUNT(*) FILTER (WHERE sla_status = 'late')
                     / NULLIF(COUNT(*) FILTER (WHERE sla_status <> 'cancelled'), 0), 1) AS "опоздали_%",
               ROUND(SUM(penalty_kzt))                                 AS "штрафы_₸"
        FROM mart.shipping_sla
        GROUP BY 1 ORDER BY 1"""),

    ("5. Последние 8 недель: заказы и доля опозданий", f"""
        WITH w AS (SELECT generate_series(date_trunc('week', now() AT TIME ZONE '{TZ}')::date - 49,
                                          date_trunc('week', now() AT TIME ZONE '{TZ}')::date, '7 days')::date AS week)
        SELECT to_char(w.week, 'DD.MM') AS неделя,
               (SELECT COUNT(*) FROM core.postings p
                 WHERE date_trunc('week', p.created_at AT TIME ZONE '{TZ}')::date = w.week) AS заказов,
               (SELECT ROUND(100.0 * COUNT(*) FILTER (WHERE s.sla_status = 'late')
                       / NULLIF(COUNT(*) FILTER (WHERE s.sla_status <> 'cancelled'), 0), 1)
                  FROM mart.shipping_sla s WHERE s.deadline_week = w.week)            AS "опоздали_%"
        FROM w ORDER BY w.week"""),

    ("6. Товары: топ-10 по прибыли", """
        SELECT left(name, 45) AS товар, units_sold AS шт, profit_per_unit_kzt AS "приб/шт",
               total_profit_kzt AS прибыль, margin_pct AS "маржа_%"
        FROM mart.unit_economics ORDER BY total_profit_kzt DESC NULLS LAST LIMIT 10"""),

    ("7. Товары: убыточные", """
        SELECT left(name, 45) AS товар, units_sold AS шт, avg_price_kzt AS цена,
               avg_payout_kzt AS выплата, unit_cost_kzt AS себест,
               profit_per_unit_kzt AS "приб/шт", total_profit_kzt AS прибыль
        FROM mart.unit_economics WHERE total_profit_kzt < 0 ORDER BY total_profit_kzt"""),

    ("8. Итого за всё время", """
        SELECT COUNT(*) AS товаров_с_продажами, SUM(units_sold) AS штук,
               SUM(total_profit_kzt) AS прибыль_всего,
               SUM(total_profit_kzt) FILTER (WHERE total_profit_kzt < 0) AS убыток_от_минусовых,
               COUNT(*) FILTER (WHERE total_profit_kzt < 0) AS минусовых_товаров
        FROM mart.unit_economics"""),
]


def fmt(v):
    if v is None:
        return "—"
    if isinstance(v, float) or hasattr(v, "quantize"):
        v = float(v)
        return f"{v:,.1f}".replace(",", " ") if v != int(v) else f"{int(v):,}".replace(",", " ")
    if isinstance(v, int):
        return f"{v:,}".replace(",", " ")
    return str(v)


def print_table(cols, rows):
    data = [[fmt(v) for v in r] for r in rows]
    widths = [max(len(c), *(len(r[i]) for r in data)) if data else len(c) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    for r in data:
        print("  ".join(v.rjust(w) if i else v.ljust(w) for i, (v, w) in enumerate(zip(r, widths))))


def main():
    if os.getenv("GITHUB_ACTIONS"):
        print("Не запускать в GitHub Actions: лог публичный")
        return 1
    conn = connect()
    try:
        with conn.cursor() as cur:
            for title, sql in QUERIES:
                print(f"\n=== {title} ===")
                cur.execute(sql)
                print_table([d[0] for d in cur.description], cur.fetchall())
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
