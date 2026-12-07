"""Смена артикула в Ozon: тот же sku приходит под новым offer_id."""

PRODUCTS = "sql/transform/products_from_postings.sql"


def posting(num, offer_id, sku, name="Держатель"):
    return {"posting_number": num, "status": "delivered",
            "products": [{"offer_id": offer_id, "sku": sku, "name": name, "quantity": 1}]}


def test_renamed_offer_id_does_not_crash_and_inherits_cost(conn, load_postings, run_sql, query):
    load_postings([posting("1-1", "OLD_ART", 555)])
    run_sql(PRODUCTS)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core.materials (name, color, brand) VALUES ('PETG','Белый','X')")
        cur.execute("UPDATE core.products SET filament_g=40, print_time_min=60, material_id=1 "
                    "WHERE offer_id='OLD_ART'")
    conn.commit()

    load_postings([posting("1-2", "NEW_ART", 555)])
    run_sql(PRODUCTS)          # раньше: UniqueViolation products_ozon_sku_key
    run_sql(PRODUCTS)          # повторный запуск тоже безопасен

    rows = dict((r[0], r[1:]) for r in query(
        "SELECT offer_id, ozon_sku, filament_g, print_time_min, material_id FROM core.products"))
    assert rows["OLD_ART"][0] == 555
    assert rows["NEW_ART"][0] is None                     # sku остаётся за старым
    assert float(rows["NEW_ART"][1]) == 40.0               # себестоимость унаследована
    assert rows["NEW_ART"][2:] == (60, 1)


def test_same_sku_two_new_offers_in_one_batch(conn, load_postings, run_sql, query):
    load_postings([posting("2-1", "A_ART", 777), posting("2-2", "B_ART", 777)])
    run_sql(PRODUCTS)
    skus = dict(query("SELECT offer_id, ozon_sku FROM core.products"))
    assert sorted(skus) == ["A_ART", "B_ART"]
    assert sorted(v for v in skus.values() if v) == [777]


def test_own_cost_not_overwritten(conn, load_postings, run_sql, query):
    load_postings([posting("3-1", "OLD", 888), posting("3-2", "NEW", 888)])
    run_sql(PRODUCTS)
    with conn.cursor() as cur:
        cur.execute("UPDATE core.products SET filament_g = CASE offer_id WHEN 'OLD' THEN 10 ELSE 99 END")
    conn.commit()
    run_sql(PRODUCTS)
    assert dict(query("SELECT offer_id, filament_g::int FROM core.products")) == {"OLD": 10, "NEW": 99}
