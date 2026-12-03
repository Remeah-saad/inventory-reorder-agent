"""
Inventory Reorder AI Agent - prototype

Idea:
  1) A database with products (perfumes), suppliers, sales and purchase orders.
  2) A day-by-day sales simulation: stock goes down as products sell.
  3) Every day the agent wakes up and checks the inventory:
       - If a product is running low -> it looks at the sales speed, picks a supplier,
         calculates the quantity and places the order.
       - It follows up on open orders and reminds suppliers who haven't confirmed.
  4) The agent's "brain":
       - If ANTHROPIC_API_KEY is set and the anthropic library is installed
         -> Claude with tool calling (a real agent).
       - Otherwise -> a simple local rule-based brain, so you can test offline.

Run:
  python inventory_agent.py --days 30            # asks you before every order (human approval)
  python inventory_agent.py --days 30 --auto     # places orders on its own
  python inventory_agent.py --get-chat-id        # find your Telegram chat id
"""

import argparse
import json
import math
import os
import random
import smtplib
import sqlite3
from email.message import EmailMessage

DB_PATH = "inventory.db"
MODEL = "claude-sonnet-5-5"

# ---------------------------------------------------------------------------
# Email settings (sending real emails to suppliers)
# ---------------------------------------------------------------------------
# The script reads these from environment variables, so your password is never
# written inside the code:
#   SHOP_EMAIL          your Gmail address, e.g. myshop@gmail.com
#   SHOP_APP_PASSWORD   a Gmail "App password" (16 letters), NOT your normal password
#   TEST_INBOX          (optional) send every order here instead of to the supplier,
#                       e.g. your own email, so you can test safely
# If SHOP_EMAIL / SHOP_APP_PASSWORD are not set, the email is only printed (dry run).
SHOP_NAME = "My Perfume Shop"
SMTP_HOST = "smtp.gmail.com"


def build_order_email(order_id, supplier, product_name, qty, eta_day):
    subject = f"Purchase Order #{order_id} - {qty} x {product_name}"
    body = f"""Dear {supplier['name']},

We would like to place the following order:

  Order number : {order_id}
  Product      : {product_name}
  Quantity     : {qty} units
  Unit price   : {supplier['price_per_unit']:.2f} SAR
  Total        : {qty * supplier['price_per_unit']:.2f} SAR
  Expected delivery: within {supplier['lead_time_days']} day(s)

Please reply to this email to confirm the order and the delivery date.

Best regards,
{SHOP_NAME}
(This order was prepared automatically by our inventory system.)
"""
    return subject, body


# ---------------------------------------------------------------------------
# Telegram settings (easier than email)
# ---------------------------------------------------------------------------
#   TELEGRAM_BOT_TOKEN  the token BotFather gives you
#   TELEGRAM_CHAT_ID    where to send messages (run: python this_file.py --get-chat-id)

def telegram_api(method, params=None):
    import urllib.parse
    import urllib.request
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    with urllib.request.urlopen(url, data=data, timeout=20) as r:
        return json.loads(r.read().decode())


def send_telegram(text):
    try:
        telegram_api("sendMessage", {"chat_id": os.environ["TELEGRAM_CHAT_ID"].strip(),
                                     "text": text})
        print("  [TELEGRAM SENT]")
        return True
    except Exception as e:
        print(f"  [TELEGRAM FAILED] {type(e).__name__}: {e}")
        return False


def get_chat_id():
    """Prints your chat id. First open your bot in Telegram and send it any message."""
    try:
        updates = telegram_api("getUpdates").get("result", [])
    except Exception as e:
        print(f"Could not reach Telegram (check TELEGRAM_BOT_TOKEN): {type(e).__name__}: {e}")
        return
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "")
             for u in updates if "message" in u}
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start, send 'hi', then run again.")
    for cid, name in chats.items():
        print(f"Your chat id: {cid}   ({name})")
        print(f"Now run:  set TELEGRAM_CHAT_ID={cid}")


def notify(to_addr, subject, body):
    """Telegram if it's set up, otherwise email (or a dry run if nothing is set up)."""
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        return send_telegram(f"{subject}\nTo: {to_addr}\n\n{body}")
    return send_email(to_addr, subject, body)


def send_email(to_addr, subject, body):
    user = os.environ.get("SHOP_EMAIL")
    password = os.environ.get("SHOP_APP_PASSWORD")
    to_addr = os.environ.get("TEST_INBOX") or to_addr

    if not user or not password:
        print(f"  [EMAIL - DRY RUN, not really sent] To: {to_addr}\n"
              f"          Subject: {subject}\n"
              + "\n".join("          | " + line for line in body.splitlines()))
        return False

    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, to_addr, subject
    msg.set_content(body)
    password = password.replace(" ", "")
    errors = []
    # Try port 465 (SSL) first, then port 587 (STARTTLS) - some networks block one of them
    for port in (465, 587):
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(SMTP_HOST, port, timeout=20)
            else:
                server = smtplib.SMTP(SMTP_HOST, port, timeout=20)
                server.ehlo()
                server.starttls()
                server.ehlo()
            with server:
                server.login(user, password)
                server.send_message(msg)
            print(f"  [EMAIL SENT] (port {port}) To: {to_addr} | {subject}")
            return True
        except smtplib.SMTPAuthenticationError as e:
            print(f"  [EMAIL FAILED] Gmail rejected the email/app password: {e}")
            return False
        except Exception as e:
            errors.append(f"port {port}: {type(e).__name__}: {e}")
    print("  [EMAIL FAILED] Could not connect to Gmail.\n          " + "\n          ".join(errors))
    return False

# ---------------------------------------------------------------------------
# 1) Database
# ---------------------------------------------------------------------------

def setup_db(path=DB_PATH):
    # Reset by dropping the tables instead of deleting the file
    # (on Windows, deleting fails if another program still has the file open).
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    DROP TABLE IF EXISTS suppliers;
    DROP TABLE IF EXISTS products;
    DROP TABLE IF EXISTS product_suppliers;
    DROP TABLE IF EXISTS sales;
    DROP TABLE IF EXISTS orders;
    CREATE TABLE suppliers (
        id INTEGER PRIMARY KEY, name TEXT, email TEXT,
        lead_time_days INTEGER,       -- delivery time in days
        price_per_unit REAL,
        reliability REAL              -- how often they confirm/deliver on time, 0..1
    );
    CREATE TABLE products (
        id INTEGER PRIMARY KEY, name TEXT,
        stock INTEGER,                -- units currently on the shelf
        reorder_point INTEGER,        -- reorder when stock reaches this
        avg_daily_demand REAL         -- used by the simulation only (the agent can't see it)
    );
    CREATE TABLE product_suppliers (product_id INTEGER, supplier_id INTEGER);
    CREATE TABLE sales (product_id INTEGER, day INTEGER, qty INTEGER);
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER, supplier_id INTEGER, qty INTEGER,
        status TEXT,                  -- sent / confirmed / delivered
        created_day INTEGER, eta_day INTEGER, note TEXT
    );
    """)
    db.executemany("INSERT INTO suppliers VALUES (?,?,?,?,?,?)", [
        (1, "Royal Oud Co.", "orders@royal-oud.example", 3, 95.0, 0.95),
        (2, "Atyab Distribution", "sales@atyab.example", 7, 80.0, 0.85),
        (3, "Fast Musk Warehouse", "fast@musk.example", 1, 110.0, 0.98),
    ])
    db.executemany("INSERT INTO products VALUES (?,?,?,?,?)", [
        (1, "Cambodian Oud", 100, 10, 6.0),
        (2, "White Musk", 100, 10, 9.0),
        (3, "Taifi Rose", 100, 10, 3.0),
        (4, "Amber", 100, 10, 4.5),
    ])
    db.executemany("INSERT INTO product_suppliers VALUES (?,?)", [
        (1, 1), (1, 2), (2, 2), (2, 3), (3, 1), (3, 3), (4, 1), (4, 2), (4, 3),
    ])
    db.commit()
    return db


# ---------------------------------------------------------------------------
# 2) Tools - the actions the agent is allowed to call
# ---------------------------------------------------------------------------

class Tools:
    def __init__(self, db, today, auto_approve):
        self.db = db
        self.today = today
        self.auto_approve = auto_approve

    def get_low_stock_products(self):
        """Products that need an order:
        - fixed rule: stock <= reorder point (10)
        - smart alert: stock won't last a week at the actual sales speed
        Skips products that already have an open order (so it never orders twice)."""
        result = []
        for r in self.db.execute("SELECT id, name, stock, reorder_point FROM products"):
            open_qty = self.db.execute(
                "SELECT COALESCE(SUM(qty),0) FROM orders WHERE product_id=? AND status!='delivered'",
                (r["id"],)).fetchone()[0]
            if open_qty:
                continue
            rate = self.get_sales_history(r["id"], 7)["avg_per_day"]
            days_left = r["stock"] / rate if rate else 999
            if r["stock"] <= r["reorder_point"] or days_left <= 7:
                why = ("hit reorder point" if r["stock"] <= r["reorder_point"]
                       else "less than a week left")
                result.append({**dict(r), "avg_per_day": rate,
                               "days_left": round(days_left, 1), "trigger": why,
                               "already_on_order": 0})
        return result

    def get_sales_history(self, product_id, days=14):
        rows = self.db.execute(
            "SELECT day, qty FROM sales WHERE product_id=? AND day>? ORDER BY day",
            (product_id, self.today - days)).fetchall()
        total = sum(r["qty"] for r in rows)
        n = min(days, self.today) or 1
        return {"product_id": product_id, "days": n, "total_sold": total,
                "avg_per_day": round(total / n, 2), "daily": [dict(r) for r in rows]}

    def get_suppliers(self, product_id):
        rows = self.db.execute("""
            SELECT s.* FROM suppliers s JOIN product_suppliers ps ON ps.supplier_id=s.id
            WHERE ps.product_id=?""", (product_id,)).fetchall()
        return [dict(r) for r in rows]

    def create_purchase_order(self, product_id, supplier_id, qty, reason=""):
        qty = int(qty)
        p = self.db.execute("SELECT name FROM products WHERE id=?", (product_id,)).fetchone()
        s = self.db.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if not p or not s or qty <= 0:
            return {"ok": False, "error": "invalid product, supplier or quantity"}

        # Human-in-the-loop approval
        if not self.auto_approve:
            print(f"\n  [AGENT] Proposed order: {qty} x {p['name']} from {s['name']}"
                  f" ({qty * s['price_per_unit']:.0f} SAR)\n          Reason: {reason}")
            if input("          Approve? (y/n): ").strip().lower() != "y":
                return {"ok": False, "error": "user rejected the order"}

        eta = self.today + s["lead_time_days"]
        cur = self.db.execute(
            "INSERT INTO orders (product_id, supplier_id, qty, status, created_day, eta_day, note)"
            " VALUES (?,?,?,?,?,?,?)",
            (product_id, supplier_id, qty, "sent", self.today, eta, reason))
        self.db.commit()
        print(f"  [ORDER] Order #{cur.lastrowid}: {qty} x {p['name']} from {s['name']}"
              f"\n          Reason: {reason}")
        subject, body = build_order_email(cur.lastrowid, s, p["name"], qty, eta)
        emailed = notify(s["email"], subject, body)
        return {"ok": True, "order_id": cur.lastrowid, "eta_day": eta, "emailed": emailed}

    def check_open_orders(self):
        rows = self.db.execute("""
            SELECT o.id, p.name AS product, s.name AS supplier, o.qty, o.status,
                   o.created_day, o.eta_day
            FROM orders o JOIN products p ON p.id=o.product_id JOIN suppliers s ON s.id=o.supplier_id
            WHERE o.status != 'delivered'""").fetchall()
        return [dict(r) for r in rows]

    def send_reminder(self, order_id):
        o = self.db.execute("""SELECT o.qty, o.created_day, p.name AS product, s.name, s.email
                               FROM orders o JOIN products p ON p.id=o.product_id
                               JOIN suppliers s ON s.id=o.supplier_id WHERE o.id=?""",
                            (order_id,)).fetchone()
        if not o:
            return {"ok": False, "error": "order not found"}
        subject = f"Reminder: Purchase Order #{order_id} - {o['qty']} x {o['product']}"
        body = (f"Dear {o['name']},\n\nWe sent you purchase order #{order_id} "
                f"({o['qty']} x {o['product']}) {self.today - o['created_day']} days ago "
                f"and haven't received a confirmation yet.\n"
                f"Could you please confirm the order and the delivery date?\n\n"
                f"Best regards,\n{SHOP_NAME}\n")
        print(f"  [REMINDER] Order #{order_id}")
        return {"ok": True, "emailed": notify(o["email"], subject, body)}

    def call(self, name, args):
        return getattr(self, name)(**args)


TOOL_SCHEMAS = [
    {"name": "get_low_stock_products",
     "description": "Returns products that need reordering (hit the reorder point or have "
                    "less than a week of stock left) and have no open order, with sales speed "
                    "and days of stock left.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_sales_history",
     "description": "Sales history of a product over the last N days and its average daily sales.",
     "input_schema": {"type": "object", "properties": {
         "product_id": {"type": "integer"}, "days": {"type": "integer"}},
         "required": ["product_id"]}},
    {"name": "get_suppliers",
     "description": "Suppliers available for a product: lead time, price and reliability.",
     "input_schema": {"type": "object", "properties": {"product_id": {"type": "integer"}},
                      "required": ["product_id"]}},
    {"name": "create_purchase_order",
     "description": "Creates and sends a purchase order to a supplier. Include a short reason.",
     "input_schema": {"type": "object", "properties": {
         "product_id": {"type": "integer"}, "supplier_id": {"type": "integer"},
         "qty": {"type": "integer"}, "reason": {"type": "string"}},
         "required": ["product_id", "supplier_id", "qty", "reason"]}},
    {"name": "check_open_orders",
     "description": "Open orders and their status: sent (not confirmed yet) or confirmed.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_reminder",
     "description": "Sends the supplier a reminder about an order that hasn't been confirmed.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "integer"}},
                      "required": ["order_id"]}},
]

SYSTEM_PROMPT = """You are the inventory agent for a perfume shop. Today is day {today}.
Your job every day:
1. Check which products are low on stock.
2. For each low product: look at its sales history and suppliers, and pick a supplier
   (balance price, lead time and reliability; if stock is about to run out, prefer the fastest).
3. Order enough to cover the lead time + 14 days of sales, minus current stock.
4. Create the order with a short reason.
5. Check open orders: send a reminder for any order still 'sent' after more than 2 days.
Finish with a very short summary in English."""


# ---------------------------------------------------------------------------
# 3) The agent's brain
# ---------------------------------------------------------------------------

def run_claude_agent(tools, today):
    """Real agent: Claude decides which tool to call, we run it and send back the result,
    until it's done."""
    import anthropic
    client = anthropic.Anthropic()
    messages = [{"role": "user", "content": "Start today's inventory check."}]
    for _ in range(15):  # step limit so it can't loop forever
        resp = client.messages.create(
            model=MODEL, max_tokens=1500, tools=TOOL_SCHEMAS,
            system=SYSTEM_PROMPT.format(today=today), messages=messages)
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if b.type == "text")
            print(f"  [CLAUDE] {text}")
            return
        results = []
        for block in resp.content:
            if block.type == "tool_use":
                print(f"  [TOOL] {block.name}({json.dumps(block.input)})")
                out = tools.call(block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": json.dumps(out)})
        messages.append({"role": "user", "content": results})


def run_local_agent(tools, today):
    """Offline brain: same steps, fixed rules (for testing without an API key)."""
    for p in tools.get_low_stock_products():
        hist = tools.get_sales_history(p["id"])
        rate = max(hist["avg_per_day"], 0.5)
        suppliers = tools.get_suppliers(p["id"])
        days_left = p["stock"] / rate

        # If stock runs out before the supplier delivers -> big penalty for slow suppliers
        def score(s):
            stockout_penalty = max(0, s["lead_time_days"] - days_left) * rate * 50
            return s["price_per_unit"] / s["reliability"] + stockout_penalty

        best = min(suppliers, key=score)
        need = math.ceil(rate * (best["lead_time_days"] + 14)) - p["stock"] - p["already_on_order"]
        if need <= 0:
            continue
        tools.create_purchase_order(
            p["id"], best["id"], need,
            reason=f"{p['trigger']}: sells {rate:.1f}/day, {days_left:.1f} days left, "
                   f"delivery takes {best['lead_time_days']} days")
    for o in tools.check_open_orders():
        if o["status"] == "sent" and today - o["created_day"] > 2:
            tools.send_reminder(o["id"])


# ---------------------------------------------------------------------------
# 4) World simulation: sales + suppliers confirming and delivering
# ---------------------------------------------------------------------------

def simulate_day(db, day, rng):
    # Sales
    for p in db.execute("SELECT * FROM products").fetchall():
        qty = min(p["stock"], max(0, round(rng.gauss(p["avg_daily_demand"], 2))))
        if qty:
            db.execute("UPDATE products SET stock=stock-? WHERE id=?", (qty, p["id"]))
            db.execute("INSERT INTO sales VALUES (?,?,?)", (p["id"], day, qty))
    # Suppliers
    for o in db.execute("""SELECT o.*, s.reliability FROM orders o
                           JOIN suppliers s ON s.id=o.supplier_id
                           WHERE status!='delivered'""").fetchall():
        if o["status"] == "sent" and rng.random() < o["reliability"]:
            db.execute("UPDATE orders SET status='confirmed' WHERE id=?", (o["id"],))
        elif o["status"] == "confirmed" and day >= o["eta_day"]:
            db.execute("UPDATE orders SET status='delivered' WHERE id=?", (o["id"],))
            db.execute("UPDATE products SET stock=stock+? WHERE id=?", (o["qty"], o["product_id"]))
            print(f"  [DELIVERED] Order #{o['id']} arrived: +{o['qty']} units")
    db.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--auto", action="store_true", help="place orders without asking")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--get-chat-id", action="store_true", help="show your Telegram chat id")
    args = ap.parse_args()
    if args.get_chat_id:
        get_chat_id()
        return

    use_claude = bool(os.environ.get("ANTHROPIC_API_KEY"))
    if use_claude:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            use_claude = False
    print("Brain:", "Claude (real agent)" if use_claude else "local rules (offline)")

    db = setup_db()
    rng = random.Random(args.seed)
    stockouts = 0
    for day in range(1, args.days + 1):
        simulate_day(db, day, rng)
        stock = {r["name"]: r["stock"] for r in db.execute("SELECT name, stock FROM products")}
        stockouts += sum(1 for v in stock.values() if v == 0)
        print(f"\n--- Day {day} --- " + " | ".join(f"{k}: {v}" for k, v in stock.items()))
        tools = Tools(db, day, args.auto)
        (run_claude_agent if use_claude else run_local_agent)(tools, day)

    n = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    print(f"\nDone: {n} orders placed, out-of-stock days: {stockouts}")
    db.close()  # release the file so the next run can reuse it


if __name__ == "__main__":
    main()
