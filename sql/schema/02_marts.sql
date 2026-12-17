-- =====================================================================
--  MART: витрины для дашбордов (все суммы приводим к тенге)
-- =====================================================================

-- Курс на дату: берём последний известный курс не позже этой даты.
-- (на выходных курса нет — тогда возьмётся пятничный)
CREATE OR REPLACE FUNCTION mart.fx(p_date DATE, p_from CHAR(3), p_to CHAR(3) DEFAULT 'KZT')
RETURNS NUMERIC LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN p_from = p_to THEN 1 ELSE (
        SELECT rate FROM core.fx_rates
        WHERE currency_from = p_from AND currency_to = p_to AND rate_date <= p_date
        ORDER BY rate_date DESC LIMIT 1) END
$$;

-- ---------------------------------------------------------------------
-- 1. Себестоимость одной штуки каждого товара (в тенге)
--    пластик + электричество + амортизация принтера + упаковка
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.product_unit_cost AS
--    Цена пластика — средневзвешенная по ПОСЛЕДНИМ закупкам, покрывающим ~10 кг
--    каждого материала (самая свежая закупка + более старые, пока не наберётся 10 кг).
--    Так цена следует за тем пластиком, который сейчас на принтерах, а не за всей
--    историей: дешёвая оптовая партия сразу снижает себестоимость.
WITH purchases_recent AS (
    SELECT material_id,
           weight_kg,
           total_cost * mart.fx(purchase_date, currency) AS cost_kzt,
           COALESCE(SUM(weight_kg) OVER (
               PARTITION BY material_id
               ORDER BY purchase_date DESC, purchase_id DESC
               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS kg_newer   -- сколько кг куплено позже
    FROM core.material_purchases
),
filament_price AS (
    SELECT material_id,
           SUM(cost_kzt) / SUM(weight_kg) AS kzt_per_kg
    FROM purchases_recent
    WHERE kg_newer < 10
    GROUP BY material_id
),
settings AS (                     -- актуальные (последние) значения настроек
    SELECT DISTINCT ON (setting_key) setting_key, value
    FROM core.cost_settings
    ORDER BY setting_key, valid_from DESC
),
printer_avg AS (                  -- "средний" принтер парка
    SELECT AVG(avg_power_w)                       AS power_w,
           AVG(purchase_price / expected_life_h)  AS kzt_per_hour
    FROM core.printers WHERE is_active
)
SELECT
    p.offer_id,
    p.name,
    p.filament_g,
    p.print_time_min,
    ROUND(p.filament_g / 1000 * fp.kzt_per_kg, 2)                                    AS cost_filament,
    ROUND(p.print_time_min / 60.0 * pa.power_w / 1000
          * COALESCE((SELECT value FROM settings WHERE setting_key='electricity_per_kwh'),0), 2) AS cost_electricity,
    ROUND(p.print_time_min / 60.0 * pa.kzt_per_hour, 2)                              AS cost_depreciation,
    COALESCE((SELECT value FROM settings WHERE setting_key='packaging_per_unit'),0)  AS cost_packaging,
    ROUND(
        COALESCE(p.filament_g / 1000 * fp.kzt_per_kg, 0)
      + COALESCE(p.print_time_min / 60.0 * pa.power_w / 1000
          * (SELECT value FROM settings WHERE setting_key='electricity_per_kwh'), 0)
      + COALESCE(p.print_time_min / 60.0 * pa.kzt_per_hour, 0)
      + COALESCE((SELECT value FROM settings WHERE setting_key='packaging_per_unit'),0)
    , 2)                                                                              AS unit_cost_kzt
FROM core.products p
LEFT JOIN filament_price fp ON fp.material_id = p.material_id
CROSS JOIN printer_avg pa;

-- ---------------------------------------------------------------------
-- 2. Финансы по каждому отправлению: что Ozon начислил и списал
--    (переводим в тенге по курсу на дату операции)
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.posting_finance AS
SELECT
    a.posting_number,
    SUM(a.amount * mart.fx(a.operation_date, a.currency)) FILTER (WHERE COALESCE(a.accrual_group, m.accrual_group) = 'revenue')                    AS revenue_kzt,
    SUM(a.amount * mart.fx(a.operation_date, a.currency)) FILTER (WHERE COALESCE(a.accrual_group, m.accrual_group) = 'commission')                 AS commission_kzt,
    SUM(a.amount * mart.fx(a.operation_date, a.currency)) FILTER (WHERE COALESCE(a.accrual_group, m.accrual_group) IN ('logistics','last_mile'))   AS logistics_kzt,
    SUM(a.amount * mart.fx(a.operation_date, a.currency)) FILTER (WHERE COALESCE(a.accrual_group, m.accrual_group) NOT IN
                                                         ('revenue','commission','logistics','last_mile')
                                                         OR COALESCE(a.accrual_group, m.accrual_group) IS NULL)                                    AS other_kzt,
    SUM(a.amount * mart.fx(a.operation_date, a.currency))                                                                                         AS payout_kzt
FROM core.accruals a
LEFT JOIN core.accrual_type_map m ON m.accrual_type = a.accrual_type
WHERE a.posting_number IS NOT NULL
GROUP BY a.posting_number;

-- ---------------------------------------------------------------------
-- 3. Юнит-экономика по товару: сколько реально зарабатываешь с 1 продажи
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.unit_economics AS
WITH sold AS (
    SELECT i.offer_id,
           i.posting_number,
           i.quantity
    FROM core.posting_items i
    JOIN core.postings p USING (posting_number)
    WHERE p.status = 'delivered'
),
-- если в отправлении несколько товаров, делим деньги пропорционально кол-ву
alloc AS (
    SELECT s.offer_id,
           s.quantity,
           f.payout_kzt  * s.quantity / SUM(s.quantity) OVER (PARTITION BY s.posting_number) AS payout_kzt,
           f.revenue_kzt * s.quantity / SUM(s.quantity) OVER (PARTITION BY s.posting_number) AS revenue_kzt
    FROM sold s
    JOIN mart.posting_finance f USING (posting_number)
)
SELECT
    a.offer_id,
    pr.name,
    SUM(a.quantity)                                        AS units_sold,
    ROUND(SUM(a.revenue_kzt) / SUM(a.quantity), 0)         AS avg_price_kzt,
    ROUND(SUM(a.payout_kzt)  / SUM(a.quantity), 0)         AS avg_payout_kzt,   -- пришло на счёт
    uc.unit_cost_kzt,
    ROUND(SUM(a.payout_kzt) / SUM(a.quantity) - uc.unit_cost_kzt, 0)          AS profit_per_unit_kzt,
    ROUND(SUM(a.payout_kzt) - uc.unit_cost_kzt * SUM(a.quantity), 0)          AS total_profit_kzt,
    ROUND(100 * (SUM(a.payout_kzt) - uc.unit_cost_kzt * SUM(a.quantity))
          / NULLIF(SUM(a.revenue_kzt), 0), 1)                                 AS margin_pct
FROM alloc a
JOIN core.products pr USING (offer_id)
LEFT JOIN mart.product_unit_cost uc USING (offer_id)
GROUP BY a.offer_id, pr.name, uc.unit_cost_kzt;

-- ---------------------------------------------------------------------
-- 4. Продажи по дням (для графика динамики)
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.sales_daily AS
SELECT
    (p.created_at AT TIME ZONE 'Asia/Aqtau')::date                  AS order_date,   -- день по Актау, не по UTC
    COUNT(DISTINCT p.posting_number)                                AS postings,
    COUNT(DISTINCT p.posting_number) FILTER (WHERE p.status = 'cancelled') AS cancelled,
    SUM(i.quantity)                                                 AS units,
    ROUND(SUM(i.quantity * i.price * mart.fx((p.created_at AT TIME ZONE 'Asia/Aqtau')::date, i.currency)), 0) AS gmv_kzt
FROM core.postings p
JOIN core.posting_items i USING (posting_number)
GROUP BY 1;

-- ---------------------------------------------------------------------
-- 5. Производство: брак и загрузка принтеров
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.production_stats AS
SELECT
    date_trunc('week', b.print_date)::date          AS week,
    pr.nickname                                     AS printer,
    SUM(b.qty_ok)                                   AS qty_ok,
    SUM(b.qty_defect)                               AS qty_defect,
    ROUND(100.0 * SUM(b.qty_defect) / NULLIF(SUM(b.qty_ok + b.qty_defect),0), 1) AS defect_pct,
    ROUND(SUM(b.print_time_min) / 60.0, 1)          AS print_hours,
    ROUND(SUM(b.filament_g) / 1000, 2)              AS filament_kg
FROM core.production_batches b
JOIN core.printers pr USING (printer_id)
GROUP BY 1, 2;

-- ---------------------------------------------------------------------
-- 6. Деньги от Ozon по неделям и группам (для графика «куда уходят деньги»)
--    Длинный формат: неделя × группа → сумма. DataLens сам разложит
--    группы по цветам столбцов.
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.accruals_weekly AS
SELECT
    date_trunc('week', a.operation_date)::date                         AS week,
    COALESCE(a.accrual_group, m.accrual_group, 'other')               AS accrual_group,
    ROUND(SUM(a.amount * mart.fx(a.operation_date, a.currency)), 0)   AS amount_kzt
FROM core.accruals a
LEFT JOIN core.accrual_type_map m ON m.accrual_type = a.accrual_type
GROUP BY 1, 2;

-- ---------------------------------------------------------------------
-- 7. Своевременность отгрузки FBS: одна строка = одно отправление.
--    Момента сдачи посылки в API нет, а даты Ozon задним числом
--    переписывает, поэтому «опоздал» = за отправление начислен штраф
--    DefectRate (группа penalty). Это мнение самого Ozon, по нему и платим.
--    Штраф приходит через несколько дней после отгрузки: свежие on_time
--    ещё могут стать late.
--    sla_status: on_time / late / open (ждёт отгрузки, срок не прошёл) /
--                overdue_open (ждёт отгрузки, срок прошёл) / cancelled
--    hours_late — ориентир: часы от срока до передачи Ozon в доставку
--    (delivering_date), это НЕ момент сдачи посылки продавцом.
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.shipping_sla AS
WITH penalty AS (
    SELECT a.posting_number,
           SUM(a.amount * mart.fx(a.operation_date, a.currency)) AS penalty_kzt
    FROM core.accruals a
    LEFT JOIN core.accrual_type_map m ON m.accrual_type = a.accrual_type
    WHERE COALESCE(a.accrual_group, m.accrual_group) = 'penalty'
      AND a.posting_number IS NOT NULL
    GROUP BY 1
)
SELECT
    p.posting_number,
    p.status,
    (p.shipment_deadline AT TIME ZONE 'Asia/Aqtau')::date                       AS deadline_date,
    date_trunc('week', p.shipment_deadline AT TIME ZONE 'Asia/Aqtau')::date    AS deadline_week,
    p.shipment_deadline,
    p.shipped_at,
    CASE
        WHEN pen.posting_number IS NOT NULL                                     THEN 'late'
        WHEN p.status = 'cancelled'                                             THEN 'cancelled'
        WHEN p.status IN ('awaiting_packaging', 'awaiting_deliver')
             AND p.shipment_deadline < now()                                    THEN 'overdue_open'
        WHEN p.status IN ('awaiting_packaging', 'awaiting_deliver')             THEN 'open'
        ELSE 'on_time'
    END                                                                         AS sla_status,
    CASE WHEN p.shipped_at > p.shipment_deadline
         THEN ROUND(EXTRACT(epoch FROM p.shipped_at - p.shipment_deadline) / 3600.0, 1)
    END                                                                         AS hours_late,
    ROUND(COALESCE(pen.penalty_kzt, 0), 0)                                      AS penalty_kzt
FROM core.postings p
LEFT JOIN penalty pen USING (posting_number)
WHERE p.scheme = 'FBS' AND p.shipment_deadline IS NOT NULL;

-- ---------------------------------------------------------------------
-- 8. Расчётный остаток пластика по материалам (кг)
--    куплено (core.material_purchases) − израсходовано по продажам
--    (штуки × норматив filament_g из core.products).
--    Брак, тестовая печать и запас на полке сюда не попадают, поэтому
--    реальный остаток МЕНЬШЕ расчётного. Отрицательный остаток почти
--    наверняка значит: купил пластик, но не внёс закупку.
--    Не считаем заказы, отменённые до отгрузки (их, скорее всего, не печатали).
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.filament_stock AS
WITH bought AS (
    SELECT material_id,
           SUM(weight_kg)       AS bought_kg,
           MAX(purchase_date)   AS last_purchase
    FROM core.material_purchases
    GROUP BY material_id
),
used AS (
    SELECT pr.material_id,
           SUM(i.quantity * pr.filament_g) / 1000.0 AS used_kg
    FROM core.postings p
    JOIN core.posting_items i USING (posting_number)
    JOIN core.products pr USING (offer_id)
    WHERE pr.material_id IS NOT NULL
      AND pr.filament_g IS NOT NULL
      AND NOT (p.status = 'cancelled' AND p.shipped_at IS NULL)
    GROUP BY pr.material_id
)
SELECT
    m.material_id,
    m.name,
    m.color,
    COALESCE(b.bought_kg, 0)                                  AS bought_kg,
    ROUND(COALESCE(u.used_kg, 0), 2)                          AS used_kg,
    ROUND(COALESCE(b.bought_kg, 0) - COALESCE(u.used_kg, 0), 2) AS balance_kg,
    b.last_purchase
FROM core.materials m
LEFT JOIN bought b USING (material_id)
LEFT JOIN used   u USING (material_id)
WHERE b.material_id IS NOT NULL OR u.material_id IS NOT NULL;
