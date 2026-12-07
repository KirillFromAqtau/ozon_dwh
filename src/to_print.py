"""Что печатать: живой список несданных FBS-заказов прямо из Ozon API.

Запуск (локально, с активным .venv):
    python src/to_print.py

Показывает:
  1) СОБРАТЬ / НАПЕЧАТАТЬ — статус awaiting_packaging, сгруппировано по товару
  2) Тот же список по дням отгрузки (что сдать первым)
  3) УЖЕ СОБРАНЫ, ждут сдачи — awaiting_deliver (печатать не надо, только отвезти)

Только чтение, в базу ничего не пишет. В GitHub Actions не запускается:
в публичный лог нельзя выводить названия товаров.
"""
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

import db  # noqa: F401  — подгружает .env (OZON_CLIENT_ID, OZON_API_KEY)

API_URL = "https://api-seller.ozon.ru/v4/posting/fbs/list"  # тот же, что в загрузчике
AQTAU = timezone(timedelta(hours=5))
DAYS = 30  # несданные заказы старше месяца не бывают


def fetch_recent() -> list[dict]:
    """Все FBS-отправления за последние DAYS дней (v4, пагинация курсором)."""
    headers = {
        "Client-Id": os.environ["OZON_CLIENT_ID"],
        "Api-Key": os.environ["OZON_API_KEY"],
        "Content-Type": "application/json",
    }
    now = datetime.now(timezone.utc)
    postings, cursor = [], None
    while True:
        body = {
            "filter": {
                "since": (now - timedelta(days=DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "limit": 100,
        }
        if cursor:
            body["cursor"] = cursor
        r = requests.post(API_URL, headers=headers, json=body, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Ozon API {r.status_code}: {r.text}")
        data = r.json()
        postings += data.get("postings") or data.get("result", {}).get("postings", [])
        cursor = data.get("cursor")
        if not data.get("has_next") or not cursor:
            return postings


def deadline(p: dict) -> str:
    s = p.get("shipment_date")
    if not s:
        return "—"
    dt = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(AQTAU)
    return dt.strftime("%d.%m %H:%M")


def key(p: dict) -> str:
    """Ключ сортировки: ISO-время отгрузки (корректно через смену месяца/года)."""
    return p.get("shipment_date") or "9999"


def main() -> None:
    if os.getenv("GITHUB_ACTIONS"):
        sys.exit("to_print.py только для локального запуска")

    recent = fetch_recent()
    todo = [p for p in recent if p.get("status") == "awaiting_packaging"]
    packed = [p for p in recent if p.get("status") == "awaiting_deliver"]

    # 1) по товару
    by_item = defaultdict(lambda: {"qty": 0, "orders": 0, "first": "9999", "first_txt": "—", "name": ""})
    for p in todo:
        dl = deadline(p)
        for it in p["products"]:
            row = by_item[it["offer_id"]]
            row["qty"] += it["quantity"]
            row["orders"] += 1
            row["name"] = it["name"]
            if key(p) < row["first"]:
                row["first"], row["first_txt"] = key(p), dl

    print(f"\n=== НАПЕЧАТАТЬ / СОБРАТЬ: {len(todo)} заказов ===")
    if not todo:
        print("  ничего — все заказы собраны 🎉")
    for offer, r in sorted(by_item.items(), key=lambda kv: (kv[1]["first"], kv[0])):
        print(f"  {r['qty']:>3} шт  {offer:<24} сдать до {r['first_txt']}  | {r['name'][:45]}")
    print(f"  ИТОГО штук: {sum(r['qty'] for r in by_item.values())}")

    # 2) по дням отгрузки
    by_day = defaultdict(list)
    for p in sorted(todo, key=key):
        by_day[deadline(p)].append(p)
    print("\n=== ПО СРОКУ ОТГРУЗКИ ===")
    for dl in by_day:  # порядок вставки = уже отсортировано
        print(f"  {dl}:")
        for p in by_day[dl]:
            items = ", ".join(f"{it['offer_id']} x{it['quantity']}" for it in p["products"])
            print(f"     {p['posting_number']}  {items}")

    # 3) уже собраны
    print(f"\n=== УЖЕ СОБРАНЫ, ждут сдачи: {len(packed)} ===")
    for p in sorted(packed, key=key):
        items = ", ".join(f"{it['offer_id']} x{it['quantity']}" for it in p["products"])
        print(f"  {deadline(p)}  {p['posting_number']}  {items}")
    print()


if __name__ == "__main__":
    main()
