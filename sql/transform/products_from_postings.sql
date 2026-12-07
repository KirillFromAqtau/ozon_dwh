-- Справочник товаров из проданного: offer_id, sku и название берём из отправлений.
-- Себестоимостные поля (filament_g, print_time_min...) НЕ трогаем — их заполняешь ты.
--
-- Смена артикула в Ozon: у товара новый offer_id, а sku тот же.
-- ozon_sku в core.products уникален, поэтому новому артикулу sku НЕ присваиваем,
-- если он уже записан за другим offer_id (иначе UniqueViolation).
-- Себестоимость при этом копируем со старого артикула (шаг 2 ниже).

-- 1) вставка / обновление
WITH src AS (
    SELECT DISTINCT ON (pr->>'offer_id')
           pr->>'offer_id'        AS offer_id,
           (pr->>'sku')::bigint   AS sku,
           pr->>'name'            AS name
    FROM raw.ozon_postings_fbs r
    CROSS JOIN LATERAL jsonb_array_elements(r.payload->'products') pr
    ORDER BY pr->>'offer_id', r.loaded_at DESC
), ranked AS (
    -- один sku в одном пакете может прийти под двумя offer_id — оставим его первому
    SELECT s.*, row_number() OVER (PARTITION BY s.sku ORDER BY s.offer_id) AS rn
    FROM src s
)
INSERT INTO core.products (offer_id, ozon_sku, name)
SELECT r.offer_id,
       CASE WHEN r.rn = 1 AND NOT EXISTS (
                SELECT 1 FROM core.products p
                WHERE p.ozon_sku = r.sku AND p.offer_id <> r.offer_id)
            THEN r.sku END,
       r.name
FROM ranked r
ON CONFLICT (offer_id) DO UPDATE SET
    name     = EXCLUDED.name,
    ozon_sku = COALESCE(core.products.ozon_sku, EXCLUDED.ozon_sku);

-- 2) новый артикул того же товара (тот же sku) без себестоимости — берём её со старого
UPDATE core.products n
SET filament_g     = o.filament_g,
    print_time_min = o.print_time_min,
    material_id    = o.material_id
FROM (
    SELECT DISTINCT pr->>'offer_id' AS offer_id, (pr->>'sku')::bigint AS sku
    FROM raw.ozon_postings_fbs r
    CROSS JOIN LATERAL jsonb_array_elements(r.payload->'products') pr
) s
JOIN core.products o ON o.ozon_sku = s.sku AND o.offer_id <> s.offer_id
WHERE n.offer_id = s.offer_id
  AND n.filament_g IS NULL
  AND o.filament_g IS NOT NULL;
