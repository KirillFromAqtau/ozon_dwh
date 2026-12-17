"""
Внести закупку пластика: в базу (core.material_purchases) и в sql/seed/my_setup.sql.

    python src/add_purchase.py                                   # спросит всё сам
    python src/add_purchase.py --color Белый --kg 10 --cost 10500 # одной строкой
    python src/add_purchase.py --color Белый --kg 10 --cost 10500 --date 2026-12-05

Зачем писать и в файл: my_setup.sql — «источник правды» для закупок
(при запуске он очищает таблицу и заливает список заново). Если закупка
попадёт только в базу, следующий запуск my_setup.sql её сотрёт.

Скрипт локальный: печатает суммы, поэтому в GitHub Actions не запускается.
"""
import argparse
import os
import sys
from datetime import date

from db import ROOT, connect

SEED = ROOT / "sql/seed/my_setup.sql"
VALUES_END = ") AS v(color, d, kg, cost)"     # строка, перед которой дописываем закупку
MATERIAL = "PETG"


def num(text):
    """'10,5' / '10 500' → 10.5 / 10500.0"""
    return float(text.replace(" ", "").replace(",", "."))


def known_colors(cur):
    cur.execute("SELECT color FROM core.materials WHERE name = %s ORDER BY material_id", (MATERIAL,))
    return [c for (c,) in cur.fetchall()]


def find_color(colors, typed):
    """Сравниваем без учёта регистра и е/ё: «черный» найдёт «Чёрный»."""
    def norm(s):
        return s.strip().lower().replace("ё", "е")
    for c in colors:
        if norm(c) == norm(typed):
            return c
    return None


def insert_purchase(cur, color, purchase_date, weight_kg, total_cost):
    """Одна закупка в базу. Возвращает цену за кг."""
    cur.execute("""
        INSERT INTO core.material_purchases (material_id, purchase_date, weight_kg, total_cost)
        SELECT material_id, %s, %s, %s FROM core.materials
        WHERE name = %s AND color = %s
        RETURNING price_per_kg""", (purchase_date, weight_kg, total_cost, MATERIAL, color))
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"Материала {MATERIAL} «{color}» нет в core.materials")
    return float(row[0])


def seed_line(color, purchase_date, weight_kg, total_cost):
    def n(x):
        return f"{x:g}"
    return f"    ('{color}', '{purchase_date.isoformat()}', {n(weight_kg)}, {n(total_cost)}),"


def add_to_seed(text, line):
    """Вставить строку закупки в конец списка VALUES в my_setup.sql.
    У последней строки списка нет запятой — поэтому ставим её у предыдущей,
    а у новой убираем."""
    end = text.find(VALUES_END)
    if end == -1:
        raise ValueError(f"в my_setup.sql не найдено «{VALUES_END}»")
    head = text[:end].rstrip()
    if not head.endswith(","):
        head += ","
    return head + "\n" + line.rstrip(",") + "\n" + text[end:]


def ask(prompt, convert=str, default=None):
    while True:
        raw = input(prompt).strip()
        if not raw and default is not None:
            return default
        try:
            return convert(raw)
        except ValueError:
            print("  не понял, попробуй ещё раз")


def main():
    if os.getenv("GITHUB_ACTIONS"):
        print("add_purchase.py — только для локального запуска")
        return 1

    ap = argparse.ArgumentParser(description="Внести закупку пластика")
    ap.add_argument("--color")
    ap.add_argument("--kg", type=num)
    ap.add_argument("--cost", type=num, help="итог с доставкой, ₸")
    ap.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")
    args = ap.parse_args()

    conn = connect()
    try:
        with conn.cursor() as cur:
            colors = known_colors(cur)
            typed = args.color or ask(f"Цвет ({' / '.join(colors)}): ")
            color = find_color(colors, typed)
            if color is None:
                print(f"Цвета «{typed}» нет в базе. Есть: {', '.join(colors)}")
                print("Новый цвет добавь в блок «1. Материалы» в my_setup.sql и запусти его.")
                return 1
            weight = args.kg or ask("Сколько кг: ", num)
            cost = args.cost if args.cost is not None else ask("Сумма с доставкой, ₸: ", num)
            when = args.date or ask("Дата (ГГГГ-ММ-ДД, Enter = сегодня): ", date.fromisoformat, date.today())
            if weight <= 0 or cost < 0:
                print("Вес должен быть больше 0, сумма — не меньше 0")
                return 1

            per_kg = insert_purchase(cur, color, when, weight, cost)
        conn.commit()
    finally:
        conn.close()

    price = f"{per_kg:,.0f}".replace(",", " ")
    print(f"✓ В базе: {color}, {weight:g} кг, {when:%d.%m.%Y}, {price} ₸/кг")

    line = seed_line(color, when, weight, cost)
    if SEED.exists():
        SEED.write_text(add_to_seed(SEED.read_text(encoding="utf-8"), line), encoding="utf-8")
        print("✓ В my_setup.sql дописана строка:", line.strip().rstrip(","))
    else:
        print("my_setup.sql не найден. Добавь в него вручную:\n" + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
