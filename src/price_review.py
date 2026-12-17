"""
Ревизия цен: по каждому проданному товару — сколько реально остаётся
после Ozon и себестоимости, и до какой цены поднять, если мало.

    python src/price_review.py              # все товары, продажи за 90 дней
    python src/price_review.py --days 180
    python src/price_review.py --target 30  # целевая маржа 30% вместо 25%

Как считается (всё в тенге, на 1 штуку, только доставленные заказы):
    цена        — выручка Ozon / штуки
    выплата     — выручка минус все удержания Ozon, КРОМЕ штрафов
                  (штрафы за опоздания зависят от тебя, а не от цены товара).
                  Логистика невыкупов (отгрузили, покупатель не забрал) делится
                  на проданные штуки: при невыкупе 10% каждая продажа «платит» и за него.
    невык       — доля невыкупов: невыкупленные штуки / (проданные + невыкупленные)
    себест      — mart.product_unit_cost (пластик по свежей цене, свет, износ, упаковка)
    прибыль     — выплата − себест;  маржа — прибыль / цена

Рекомендуемая цена: комиссия и эквайринг растут вместе с ценой (процент),
логистика и прочее — почти фиксированные на штуку. Отсюда
    цена = (себест + фикс. расходы) / (1 − %Ozon − целевая маржа)
Это оценка: при другой цене Ozon может поменять тариф логистики.

Скрипт локальный: печатает суммы и названия, в GitHub Actions не запускается.
"""
import argparse
import math
import os
import sys

from db import connect

QUERY = """
WITH sold AS (
    -- доставленные заказы + невыкупы (отгрузили, но покупатель не забрал):
    -- у невыкупа нет выручки, но логистику Ozon списывает — её делим на проданные штуки
    SELECT i.offer_id, i.posting_number, i.quantity,
           p.status = 'delivered' AS is_sale,
           i.quantity::numeric / SUM(i.quantity) OVER (PARTITION BY i.posting_number) AS share
    FROM core.posting_items i
    JOIN core.postings p USING (posting_number)
    WHERE (p.status = 'delivered' AND p.delivered_at >= now() - make_interval(days => %(days)s))
       OR (p.status = 'cancelled' AND p.shipped_at IS NOT NULL
           AND p.shipped_at >= now() - make_interval(days => %(days)s))
),
money AS (       -- деньги по отправлению, разложенные по группам (kzt = сумма в тенге)
    SELECT a.posting_number,
           SUM(kzt) FILTER (WHERE g = 'revenue')                                     AS revenue,
           SUM(kzt) FILTER (WHERE g IN ('commission', 'acquiring'))                  AS pct_fees,
           SUM(kzt) FILTER (WHERE g NOT IN ('revenue', 'commission', 'acquiring', 'penalty')) AS fixed_fees
    FROM core.accruals a
    LEFT JOIN core.accrual_type_map m ON m.accrual_type = a.accrual_type
    CROSS JOIN LATERAL (SELECT COALESCE(a.accrual_group, m.accrual_group, 'other') AS g,
                               a.amount * mart.fx(a.operation_date, a.currency)    AS kzt) x
    WHERE a.posting_number IS NOT NULL
    GROUP BY a.posting_number
)
SELECT s.offer_id,
       pr.name,
       SUM(s.quantity) FILTER (WHERE s.is_sale)                        AS units,
       COALESCE(SUM(s.quantity) FILTER (WHERE NOT s.is_sale), 0)       AS nonbuyouts,
       SUM(COALESCE(mo.revenue, 0)  * s.share) FILTER (WHERE s.is_sale) AS revenue,
       SUM(COALESCE(mo.pct_fees, 0) * s.share) FILTER (WHERE s.is_sale) AS pct_fees,
       SUM(COALESCE(mo.fixed_fees, 0) * s.share)                       AS fixed_fees,   -- вместе с невыкупами
       uc.unit_cost_kzt
FROM sold s
LEFT JOIN money mo USING (posting_number)
JOIN core.products pr USING (offer_id)
LEFT JOIN mart.product_unit_cost uc USING (offer_id)
GROUP BY s.offer_id, pr.name, uc.unit_cost_kzt
HAVING SUM(COALESCE(mo.revenue, 0)) FILTER (WHERE s.is_sale) > 0
"""


def evaluate(units, revenue, pct_fees, fixed_fees, unit_cost, target=0.25):
    """Посчитать экономику одной позиции. Удержания Ozon приходят со знаком минус."""
    price = revenue / units
    pct = -pct_fees / revenue                      # доля Ozon от цены (комиссия + эквайринг)
    fixed = -fixed_fees / units                    # логистика и прочее на 1 шт
    payout = price * (1 - pct) - fixed
    profit = payout - unit_cost
    margin = profit / price
    denom = 1 - pct - target
    rec = math.ceil((unit_cost + fixed) / denom / 10) * 10 if denom > 0 else None
    if profit < 0:
        verdict = "убыток"
    elif margin < target - 0.10:
        verdict = "поднять"
    elif margin < target:
        verdict = "чуть поднять"
    else:
        verdict = "ок"
    return {"price": price, "pct": pct, "fixed": fixed, "payout": payout, "cost": unit_cost,
            "profit": profit, "margin": margin, "rec": rec, "verdict": verdict}


def review(conn, days=90, target=0.25):
    with conn.cursor() as cur:
        cur.execute(QUERY, {"days": days})
        rows = cur.fetchall()
    out = []
    for offer_id, name, units, nonbuyouts, revenue, pct_fees, fixed_fees, cost in rows:
        if cost is None:
            continue
        r = evaluate(float(units), float(revenue), float(pct_fees), float(fixed_fees), float(cost), target)
        nb_pct = nonbuyouts / (units + nonbuyouts)
        out.append({"offer_id": offer_id, "name": name, "units": int(units), "nb_pct": float(nb_pct), **r})
    order = {"убыток": 0, "поднять": 1, "чуть поднять": 2, "ок": 3}
    return sorted(out, key=lambda r: (order[r["verdict"]], r["margin"]))


def main():
    if os.getenv("GITHUB_ACTIONS"):
        print("price_review.py — только для локального запуска (лог публичный)")
        return 1
    ap = argparse.ArgumentParser(description="Ревизия цен товаров")
    ap.add_argument("--days", type=int, default=90, help="за сколько дней брать продажи (по дате доставки)")
    ap.add_argument("--target", type=float, default=25, help="целевая маржа, %%")
    args = ap.parse_args()
    target = args.target / 100

    conn = connect()
    try:
        rows = review(conn, args.days, target)
    finally:
        conn.close()

    if not rows:
        print("Нет доставленных заказов за этот период")
        return 0

    icon = {"убыток": "❌", "поднять": "⚠️ ", "чуть поднять": "🟡", "ок": "✅"}
    print(f"Продажи за {args.days} дн., целевая маржа {args.target:g}%. Суммы в ₸ на 1 шт, без штрафов.")
    print("Логистика невыкупов разложена на проданные штуки (колонка «логист»).\n")
    head = f"{'':3}{'товар':<42}{'шт':>4}{'невык':>6}{'цена':>7}{'Ozon%':>6}{'логист':>7}{'выплата':>8}" \
           f"{'себест':>7}{'прибыль':>8}{'маржа':>6}{'→ цена':>8}"
    print(head)
    print("-" * len(head))
    for r in rows:
        rec = "" if r["verdict"] == "ок" or r["rec"] is None else f"{r['rec']:>8}"
        print(f"{icon[r['verdict']]:3}{r['name'][:41]:<42}{r['units']:>4}{r['nb_pct'] * 100:>5.0f}%"
              f"{r['price']:>7.0f}{r['pct'] * 100:>5.0f}%"
              f"{r['fixed']:>7.0f}{r['payout']:>8.0f}{r['cost']:>7.0f}{r['profit']:>8.0f}"
              f"{r['margin'] * 100:>5.0f}%{rec}")

    bad = [r for r in rows if r["verdict"] == "убыток"]
    print(f"\nВсего позиций: {len(rows)}; убыточных: {len(bad)}; "
          f"ниже цели: {sum(r['verdict'] in ('поднять', 'чуть поднять') for r in rows)}")
    print("«→ цена» — оценка цены для целевой маржи. Если она сильно выше рынка — товар лучше снять "
          "или продавать набором.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
