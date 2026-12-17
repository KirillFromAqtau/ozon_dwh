"""
Утренний отчёт в Telegram: что отгрузить сегодня, продажи, деньги, проверки.

Запускается в GitHub Actions после ежедневной загрузки (см. ozon-daily.yml).
Текст отчёта уходит только в Telegram — в лог (он публичный!) печатается
лишь "отправлено / не отправлено", без сумм и названий товаров.

    python src/telegram_report.py              # собрать и отправить отчёт
    python src/telegram_report.py --dry-run    # только показать текст (локально!)
    python src/telegram_report.py --alert      # короткое сообщение «загрузка упала»
    python src/telegram_report.py --get-chat-id  # узнать свой chat_id (один раз)

Переменные окружения: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (+ PG_* для базы).
"""
import argparse
import html
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from db import connect  # заодно подгружает .env (токен Telegram и PG_*)

TZ = "Asia/Aqtau"
MAX_SHIP_LINES = 15          # больше строк «отгрузить» в сообщение не влезет красиво
TG_LIMIT = 4000              # лимит Telegram — 4096 символов, берём с запасом
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
AWAITING = ("awaiting_packaging", "awaiting_deliver")
FILAMENT_LOW_KG = 1.0        # расчётный остаток ниже — предупредить «заканчивается»


def money(x):
    """12345.6 → '12 346 ₸'"""
    return f"{round(x or 0):,} ₸".replace(",", " ")


# ---------------------------------------------------------------------
#  Запросы к базе (каждый возвращает обычные питоновские значения)
# ---------------------------------------------------------------------
def to_ship(cur):
    """Отправления, которые ждут отгрузки: срок, товары, просрочено ли."""
    cur.execute(f"""
        SELECT p.posting_number,
               p.shipment_deadline AT TIME ZONE %(tz)s           AS deadline_local,
               p.shipment_deadline < now()                        AS overdue,
               string_agg(COALESCE(pr.name, i.offer_id) || ' ×' || i.quantity, '; '
                          ORDER BY i.offer_id)                     AS items
        FROM core.postings p
        JOIN core.posting_items i USING (posting_number)
        LEFT JOIN core.products pr USING (offer_id)
        WHERE p.status IN {AWAITING}
        GROUP BY p.posting_number, p.shipment_deadline
        ORDER BY p.shipment_deadline NULLS LAST, p.posting_number""", {"tz": TZ})
    return cur.fetchall()


def sales(cur, date_from, date_to):
    """Заказы за период [date_from, date_to] по дате оформления (время Актау)."""
    cur.execute("""
        WITH p AS (
            SELECT posting_number, status, created_at,
                   (created_at AT TIME ZONE %(tz)s)::date AS d
            FROM core.postings
        )
        SELECT COUNT(DISTINCT p.posting_number),
               COUNT(DISTINCT p.posting_number) FILTER (WHERE p.status = 'cancelled'),
               COALESCE(SUM(i.quantity) FILTER (WHERE p.status <> 'cancelled'), 0),
               COALESCE(SUM(i.quantity * i.price * mart.fx(p.d, i.currency))
                        FILTER (WHERE p.status <> 'cancelled'), 0)
        FROM p JOIN core.posting_items i USING (posting_number)
        WHERE p.d BETWEEN %(f)s AND %(t)s""", {"tz": TZ, "f": date_from, "t": date_to})
    orders, cancelled, units, gmv = cur.fetchone()
    return {"orders": orders, "cancelled": cancelled, "units": int(units), "gmv": float(gmv)}


def money_month(cur, date_from, date_to):
    """Начисления Ozon за период по дате операции: итог и штрафы."""
    cur.execute("""
        SELECT COALESCE(SUM(a.amount * mart.fx(a.operation_date, a.currency)), 0),
               COALESCE(SUM(a.amount * mart.fx(a.operation_date, a.currency))
                        FILTER (WHERE COALESCE(a.accrual_group, m.accrual_group) = 'penalty'), 0)
        FROM core.accruals a
        LEFT JOIN core.accrual_type_map m ON m.accrual_type = a.accrual_type
        WHERE a.operation_date BETWEEN %s AND %s""", (date_from, date_to))
    total, penalty = cur.fetchone()
    return {"total": float(total), "penalty": float(penalty)}


def top_products(cur, date_from, date_to, limit=3):
    cur.execute("""
        SELECT COALESCE(pr.name, i.offer_id), SUM(i.quantity)
        FROM core.postings p
        JOIN core.posting_items i USING (posting_number)
        LEFT JOIN core.products pr USING (offer_id)
        WHERE p.status <> 'cancelled'
          AND (p.created_at AT TIME ZONE %s)::date BETWEEN %s AND %s
        GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT %s""", (TZ, date_from, date_to, limit))
    return [(name, int(q)) for name, q in cur.fetchall()]


def filament_alerts(cur, low_kg=FILAMENT_LOW_KG):
    """Материалы, где расчётный остаток ниже порога (mart.filament_stock).
    Отрицательный — почти наверняка забыта закупка."""
    cur.execute("""
        SELECT color, balance_kg FROM mart.filament_stock
        WHERE balance_kg < %s
        ORDER BY balance_kg, color""", (low_kg,))
    return [(color, float(bal)) for color, bal in cur.fetchall()]


def kg(x):
    """1.25 → '1,3 кг'"""
    return f"{x:.1f} кг".replace(".", ",")


# ---------------------------------------------------------------------
#  Сборка текста (HTML-разметка Telegram: <b>, <i>)
# ---------------------------------------------------------------------
def sales_line(title, s):
    line = f"{title}: <b>{s['orders']}</b> зак."
    if s["cancelled"]:
        line += f" (отмен {s['cancelled']})"
    return line + f", {s['units']} шт, {money(s['gmv'])}"


def build_report(conn, today=None):
    from dq_checks import run_checks

    today = today or datetime.now(ZoneInfo(TZ)).date()
    yesterday = today - timedelta(days=1)
    month_start = today.replace(day=1)
    e = html.escape

    with conn.cursor() as cur:
        ship = to_ship(cur)
        s_yday = sales(cur, yesterday, yesterday)
        s_week = sales(cur, today - timedelta(days=7), yesterday)
        s_month = sales(cur, month_start, today)
        m = money_month(cur, month_start, today)
        top = top_products(cur, today - timedelta(days=7), yesterday)
        filament = filament_alerts(cur)
    dq = run_checks(conn)

    out = [f"📦 <b>Ozon · {today:%d.%m} ({WEEKDAYS[today.weekday()]})</b>", ""]

    # 1. Самое важное — отгрузки (штрафы за опоздание съедали всю прибыль)
    if ship:
        overdue = sum(1 for r in ship if r[2])
        head = f"🚚 <b>Отгрузить: {len(ship)}</b>"
        if overdue:
            head += f"  ⚠️ просрочено: {overdue}"
        out.append(head)
        for _num, deadline, is_overdue, items in ship[:MAX_SHIP_LINES]:
            when = f"{deadline:%d.%m %H:%M}" if deadline else "срок ?"
            mark = "🔴" if is_overdue else ("🟡" if deadline and deadline.date() <= today else "⚪")
            out.append(f"{mark} до {when} — {e(items)}")
        if len(ship) > MAX_SHIP_LINES:
            out.append(f"… и ещё {len(ship) - MAX_SHIP_LINES}")
    else:
        out.append("🚚 Ждущих отгрузки нет ✅")
    out.append("")

    # 2. Продажи
    out.append("📈 <b>Заказы</b>")
    out.append(sales_line(f"Вчера {yesterday:%d.%m}", s_yday))
    out.append(sales_line("7 дней", s_week))
    out.append(sales_line(f"С {month_start:%d.%m}", s_month))
    if top:
        out.append("Топ недели: " + ", ".join(f"{e(n)} ({q})" for n, q in top))
    out.append("")

    # 3. Деньги от Ozon (по дате начисления, не по дате заказа)
    out.append(f"💰 <b>Начисления Ozon с {month_start:%d.%m}</b>: {money(m['total'])}")
    if m["penalty"]:
        out.append(f"   из них штрафы: {money(m['penalty'])}")
    out.append("")

    # 4. Пластик: напоминание внести закупку (показываем только если есть проблема)
    if filament:
        out.append("🧵 <b>Пластик (расчёт)</b>")
        for color, bal in filament:
            if bal < 0:
                out.append(f"⚠️ {e(color)}: расход больше закупок на {kg(-bal)} — внеси закупку")
            else:
                out.append(f"🟡 {e(color)}: осталось ~{kg(bal)}")
        out.append("<i>python src/add_purchase.py</i>")
        out.append("")

    # 5. Проверки качества данных
    bad = [(n, p, s) for n, p, s in dq if s != "OK"]
    if bad:
        out.append("🔎 <b>Проверки</b>")
        out += [f"{'❌' if s == 'FAIL' else '⚠️'} {e(n)}: {p}" for n, p, s in bad]
    else:
        out.append("🔎 Проверки данных: всё ОК ✅")

    text = "\n".join(out)
    if len(text) > TG_LIMIT:
        text = text[:TG_LIMIT - 20] + "\n… (обрезано)"
    return text


# ---------------------------------------------------------------------
#  Telegram API
# ---------------------------------------------------------------------
def tg(method, **params):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        # описание ошибки от Telegram не содержит токена — его можно печатать
        raise RuntimeError(f"Telegram {method}: {data.get('error_code')} {data.get('description')}")
    return data["result"]


def send(text):
    tg("sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=text,
       parse_mode="HTML", disable_web_page_preview=True)


def alert_text():
    """Ссылка на упавший прогон GitHub Actions (переменные задаёт сам GitHub)."""
    url = ""
    if os.getenv("GITHUB_RUN_ID"):
        url = (f"{os.getenv('GITHUB_SERVER_URL')}/{os.getenv('GITHUB_REPOSITORY')}"
               f"/actions/runs/{os.getenv('GITHUB_RUN_ID')}")
    return "❌ <b>Ежедневная загрузка Ozon упала</b>\nДанные в отчёте могут быть неполными." + (
        f"\n{url}" if url else "")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="напечатать отчёт, не отправлять")
    g.add_argument("--alert", action="store_true", help="сообщение об упавшей загрузке")
    g.add_argument("--get-chat-id", action="store_true", help="показать chat_id из последних сообщений боту")
    args = ap.parse_args()

    if args.get_chat_id:
        # личка — "message"; добавление бота в группу — "my_chat_member"
        chats = {}
        for u in tg("getUpdates"):
            for kind in ("message", "my_chat_member", "channel_post"):
                chat = (u.get(kind) or {}).get("chat")
                if chat:
                    name = chat.get("title") or chat.get("first_name", "")
                    chats[chat["id"]] = f"{chat.get('type', '')}: {name}"
                # группа превратилась в супергруппу — у неё новый id
                new_id = (u.get(kind) or {}).get("migrate_to_chat_id")
                if new_id:
                    chats[new_id] = "supergroup (новый id после миграции)"
        if not chats:
            print("Пусто. Напиши боту любое сообщение (или заново добавь его в группу) и запусти ещё раз.")
        for cid, name in chats.items():
            print(f"chat_id = {cid}  ({name})")
        return 0

    if not args.dry_run and not (os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")):
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID не заданы — отчёт пропущен")
        return 0

    if args.alert:
        send(alert_text())
        print("Алерт отправлен")
        return 0

    conn = connect()
    try:
        text = build_report(conn)
    finally:
        conn.close()

    if args.dry_run:
        if os.getenv("GITHUB_ACTIONS"):
            print("--dry-run в GitHub Actions запрещён: лог публичный")
            return 1
        print(text)
        return 0

    send(text)
    print(f"Отчёт отправлен ({len(text)} символов)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
