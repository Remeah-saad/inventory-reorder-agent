"""
Inventory Reorder AI Agent - prototype

Idea:
  1) A database with products (perfumes), suppliers, sales and purchase orders.
  2) A day-by-day sales simulation: stock goes down as products sell.
  3) Every day the agent wakes up and checks the inventory:
       - If a product is running low -> it looks at the sales speed, picks a supplier,
         calculates the quantity and (after your approval) sends the order.
       - Each supplier gets the order on Telegram with Confirm / Reject buttons.
       - If a supplier rejects, the agent picks another supplier.
       - If a supplier doesn't answer, the agent sends a reminder.
  4) The agent's "brain":
       - If ANTHROPIC_API_KEY is set and the anthropic library is installed
         -> Claude with tool calling (a real agent).
       - Otherwise -> a simple local rule-based brain, so you can test offline.

Setup (once):
  setx TELEGRAM_BOT_TOKEN "token from BotFather"
  setx TELEGRAM_CHAT_ID   "your own chat id"        (python inventory_agent.py --get-chat-id)

Link suppliers (once per supplier):
  python inventory_agent.py --links      # prints a personal link for each supplier
  -> send each supplier their link; they open it and press Start
  python inventory_agent.py --sync       # saves who pressed Start

Run:
  python inventory_agent.py --days 15            # asks you before every order
  python inventory_agent.py --days 15 --auto     # places orders on its own
"""

import argparse
import json
import math
import os
import random
import sqlite3
import time
import urllib.parse
import urllib.request

DB_PATH = "inventory.db"
CONTACTS_FILE = "supplier_contacts.json"   # supplier id -> Telegram chat id (kept between runs)
MODEL = "claude-sonnet-5-5"
SHOP_NAME = "My Perfume Shop"


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

def telegram_ready():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())


def owner_chat_id():
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip() or None


def tg(method, params=None, timeout=20):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    with urllib.request.urlopen(url, data=data, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg_send(chat_id, text, buttons=None):
    """Send a message. buttons = [(label, callback_data), ...] shown in one row."""
    params = {"chat_id": chat_id, "text": text}
    if buttons:
        params["reply_markup"] = json.dumps(
            {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]})
    try:
        return tg("sendMessage", params)["result"]["message_id"]
    except Exception as e:
        print(f"  [TELEGRAM FAILED] {type(e).__name__}: {e}")
        return None


def load_contacts():
    try:
        with open(CONTACTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("suppliers", {})
    data.setdefault("offset", 0)
    return data


def save_contacts(data):
    with open(CONTACTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def link_supplier_from_message(msg, contacts, supplier_names):
    """A supplier opened their link: Telegram sends '/start sup<ID>'."""
    text = msg.get("text", "")
    if not text.startswith("/start sup"):
        return
    sid = text.split("sup", 1)[1].strip()
    if sid not in supplier_names:
        return
    chat_id = msg["chat"]["id"]
    contacts["suppliers"][sid] = chat_id
    print(f"  [LINKED] {supplier_names[sid]} -> Telegram chat {chat_id}")
    tg_send(chat_id, f"Hello {supplier_names[sid]} 👋\nYou are now linked to {SHOP_NAME}. "
                     f"Purchase orders will arrive here with Confirm / Reject buttons.")


def show_links(supplier_names):
    try:
        bot = tg("getMe")["result"]["username"]
    except Exception as e:
        print(f"Could not reach Telegram (check TELEGRAM_BOT_TOKEN): {e}")
        return
    print("Send each supplier their own link. They open it and press Start:\n")
    for sid, name in supplier_names.items():
        print(f"  {name:<22} https://t.me/{bot}?start=sup{sid}")
    print("\nThen run:  python inventory_agent.py --sync")


def sync_suppliers(supplier_names):
    contacts = load_contacts()
    try:
        updates = tg("getUpdates", {"offset": contacts["offset"]})["result"]
    except Exception as e:
        print(f"Could not reach Telegram (check TELEGRAM_BOT_TOKEN): {e}")
        return
    for u in updates:
        contacts["offset"] = u["update_id"] + 1
        if "message" in u:
            link_supplier_from_message(u["message"], contacts, supplier_names)
    save_contacts(contacts)
    print("\nLinked suppliers:")
    for sid, name in supplier_names.items():
        cid = contacts["suppliers"].get(sid)
        print(f"  {name:<22} {'chat ' + str(cid) if cid else 'not linked (orders go to you)'}")


def get_chat_id():
    try:
        updates = tg("getUpdates")["result"]
    except Exception as e:
        print(f"Could not reach Telegram (check TELEGRAM_BOT_TOKEN): {e}")
        return
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "")
             for u in updates if "message" in u}
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start, send 'hi', then run again.")
    for cid, name in chats.items():
        print(f"Chat id: {cid}   ({name})")
        print(f"Save it with:  setx TELEGRAM_CHAT_ID \"{cid}\"")


# ---------------------------------------------------------------------------
# 1) Database
# ---------------------------------------------------------------------------

SUPPLIERS = [
    (1, "Royal Oud Co.", 3, 95.0, 0.95),
    (2, "Atyab Distribution", 7, 80.0, 0.85),
    (3, "Fast Musk Warehouse", 1, 110.0, 0.98),
]
SUPPLIER_NAMES = {str(s[0]): s[1] for s in SUPPLIERS}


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
        id INTEGER PRIMARY KEY, name TEXT,
        lead_time_days INTEGER,       -- delivery time in days
        price_per_unit REAL,
        reliability REAL              -- used by the offline simulation only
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
        status TEXT,                  -- sent / confirmed / rejected / delivered
        created_day INTEGER, eta_day INTEGER, note TEXT
    );
    """)
    db.executemany("INSERT INTO suppliers VALUES (?,?,?,?,?)", SUPPLIERS)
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
# 2) Supplier channel: sends orders and reads Confirm / Reject answers
# ---------------------------------------------------------------------------

class SupplierChannel:
    def __init__(self, db):
        self.db = db
        self.live = telegram_ready()
        self.contacts = load_contacts() if self.live else {"suppliers": {}, "offset": 0}
        self.run_id = str(int(time.time()))[-6:]   # so old buttons from earlier runs are ignored
        self.messages = {}                          # order id -> (chat id, message id, text)
        if self.live:
            self.drain_old_updates()

    def drain_old_updates(self):
        """Skip button presses left over from earlier runs, but keep supplier links."""
        try:
            for u in tg("getUpdates", {"offset": self.contacts["offset"]})["result"]:
                self.contacts["offset"] = u["update_id"] + 1
                if "message" in u:
                    link_supplier_from_message(u["message"], self.contacts, SUPPLIER_NAMES)
            save_contacts(self.contacts)
        except Exception as e:
            print(f"  [TELEGRAM FAILED] {e}")
            self.live = False

    def chat_for(self, supplier_id):
        return self.contacts["suppliers"].get(str(supplier_id)) or owner_chat_id()

    def send_order(self, order_id, supplier, product_name, qty, reminder=False):
        title = ("🔔 Reminder: " if reminder else "") + f"Purchase Order #{order_id}"
        text = (f"{title}\n\nDear {supplier['name']},\n\n"
                f"Product: {product_name}\nQuantity: {qty} units\n"
                f"Unit price: {supplier['price_per_unit']:.2f} SAR\n"
                f"Total: {qty * supplier['price_per_unit']:.2f} SAR\n"
                f"Expected delivery: within {supplier['lead_time_days']} day(s)\n\n"
                f"Please confirm the order using the buttons below.\n— {SHOP_NAME}")
        if not self.live:
            print("  [DRY RUN - Telegram not set up] " + text.replace("\n", "\n          | "))
            return False
        chat = self.chat_for(supplier["id"])
        if not chat:
            print("  [TELEGRAM] No chat to send to. Set TELEGRAM_CHAT_ID or link the supplier.")
            return False
        linked = str(supplier["id"]) in self.contacts["suppliers"]
        msg_id = tg_send(chat, text, [("✅ Confirm", f"ok:{self.run_id}:{order_id}"),
                                      ("❌ Reject", f"no:{self.run_id}:{order_id}")])
        if msg_id:
            self.messages[order_id] = (chat, msg_id, text)
            who = supplier["name"] if linked else "you (supplier not linked yet)"
            print(f"  [TELEGRAM SENT] to {who}")
        return bool(msg_id)

    def check_answers(self, today, wait_seconds=0, wait_for_order=None):
        """Read supplier button presses. Optionally wait for one order's answer."""
        if not self.live:
            return
        deadline = time.time() + wait_seconds
        while True:
            left = max(0, int(deadline - time.time()))
            try:
                updates = tg("getUpdates", {"offset": self.contacts["offset"],
                                            "timeout": min(left, 10)}, timeout=30)["result"]
            except Exception as e:
                print(f"  [TELEGRAM FAILED] {e}")
                return
            for u in updates:
                self.contacts["offset"] = u["update_id"] + 1
                if "message" in u:
                    link_supplier_from_message(u["message"], self.contacts, SUPPLIER_NAMES)
                elif "callback_query" in u:
                    self.handle_button(u["callback_query"], today)
            save_contacts(self.contacts)
            answered = wait_for_order is None or self.db.execute(
                "SELECT status FROM orders WHERE id=?", (wait_for_order,)).fetchone()[0] != "sent"
            if answered or time.time() >= deadline:
                if not answered:
                    print("          (no answer yet - the agent will follow up later)")
                return

    def handle_button(self, cb, today):
        try:
            action, run_id, order_id = cb.get("data", "").split(":")
            order_id = int(order_id)
        except ValueError:
            return
        if run_id != self.run_id:
            tg("answerCallbackQuery", {"callback_query_id": cb["id"],
                                       "text": "This order is from an old session."})
            return
        o = self.db.execute("""SELECT o.status, o.qty, p.name AS product, s.name AS supplier
                               FROM orders o JOIN products p ON p.id=o.product_id
                               JOIN suppliers s ON s.id=o.supplier_id WHERE o.id=?""",
                            (order_id,)).fetchone()
        if not o or o["status"] != "sent":
            tg("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Already answered."})
            return
        new_status = "confirmed" if action == "ok" else "rejected"
        self.db.execute("UPDATE orders SET status=? WHERE id=?", (new_status, order_id))
        self.db.commit()
        label = "✅ Confirmed" if new_status == "confirmed" else "❌ Rejected"
        tg("answerCallbackQuery", {"callback_query_id": cb["id"], "text": label})
        # Update the supplier's message and remove the buttons
        if order_id in self.messages:
            chat, msg_id, text = self.messages[order_id]
            try:
                tg("editMessageText", {"chat_id": chat, "message_id": msg_id,
                                       "text": f"{text}\n\n{label} by supplier"})
            except Exception:
                pass
        print(f"  [SUPPLIER] {o['supplier']} {new_status} order #{order_id} "
              f"({o['qty']} x {o['product']})")
        # Tell the shop owner too (if the supplier is someone else)
        owner = owner_chat_id()
        if owner and str(cb["message"]["chat"]["id"]) != str(owner):
            extra = "" if new_status == "confirmed" else "\nThe agent will choose another supplier."
            tg_send(owner, f"{label}: {o['supplier']} - order #{order_id}, "
                           f"{o['qty']} x {o['product']}{extra}")


# ---------------------------------------------------------------------------
# 3) Tools - the actions the agent is allowed to call
# ---------------------------------------------------------------------------

class Tools:
    def __init__(self, db, today, auto_approve, channel, confirm_timeout):
        self.db = db
        self.today = today
        self.auto_approve = auto_approve
        self.channel = channel
        self.confirm_timeout = confirm_timeout

    def open_order_qty(self, product_id):
        return self.db.execute(
            "SELECT COALESCE(SUM(qty),0) FROM orders WHERE product_id=? "
            "AND status IN ('sent','confirmed')", (product_id,)).fetchone()[0]

    def get_low_stock_products(self):
        """Products that need an order:
        - fixed rule: stock <= reorder point (10)
        - smart alert: stock won't last a week at the actual sales speed
        Skips products that already have an open order (so it never orders twice)."""
        result = []
        for r in self.db.execute("SELECT id, name, stock, reorder_point FROM products"):
            if self.open_order_qty(r["id"]):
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
            SELECT s.id, s.name, s.lead_time_days, s.price_per_unit, s.reliability,
                   EXISTS(SELECT 1 FROM orders o WHERE o.supplier_id=s.id
                          AND o.product_id=ps.product_id AND o.status='rejected')
                   AS rejected_this_product
            FROM suppliers s JOIN product_suppliers ps ON ps.supplier_id=s.id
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
        order_id = cur.lastrowid
        print(f"  [ORDER] Order #{order_id}: {qty} x {p['name']} from {s['name']}"
              f"\n          Reason: {reason}")
        sent = self.channel.send_order(order_id, dict(s), p["name"], qty)
        if sent and self.confirm_timeout:
            print(f"          Waiting for the supplier to answer (up to {self.confirm_timeout}s)...")
            self.channel.check_answers(self.today, self.confirm_timeout, wait_for_order=order_id)
        status = self.db.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()[0]
        return {"ok": True, "order_id": order_id, "eta_day": eta, "status": status}

    def check_open_orders(self):
        rows = self.db.execute("""
            SELECT o.id, p.name AS product, s.name AS supplier, o.qty, o.status,
                   o.created_day, o.eta_day
            FROM orders o JOIN products p ON p.id=o.product_id JOIN suppliers s ON s.id=o.supplier_id
            WHERE o.status IN ('sent','confirmed')""").fetchall()
        return [dict(r) for r in rows]

    def send_reminder(self, order_id):
        o = self.db.execute("""SELECT o.qty, p.name AS product, s.* FROM orders o
                               JOIN products p ON p.id=o.product_id
                               JOIN suppliers s ON s.id=o.supplier_id WHERE o.id=?""",
                            (order_id,)).fetchone()
        if not o:
            return {"ok": False, "error": "order not found"}
        print(f"  [REMINDER] Order #{order_id} to {o['name']}")
        return {"ok": True,
                "sent": self.channel.send_order(order_id, dict(o), o["product"], o["qty"],
                                                reminder=True)}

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
     "description": "Suppliers for a product: lead time, price, reliability, and whether they "
                    "already rejected an order for this product (avoid those).",
     "input_schema": {"type": "object", "properties": {"product_id": {"type": "integer"}},
                      "required": ["product_id"]}},
    {"name": "create_purchase_order",
     "description": "Creates a purchase order and sends it to the supplier on Telegram. "
                    "Include a short reason.",
     "input_schema": {"type": "object", "properties": {
         "product_id": {"type": "integer"}, "supplier_id": {"type": "integer"},
         "qty": {"type": "integer"}, "reason": {"type": "string"}},
         "required": ["product_id", "supplier_id", "qty", "reason"]}},
    {"name": "check_open_orders",
     "description": "Open orders: 'sent' (supplier hasn't answered) or 'confirmed'.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_reminder",
     "description": "Sends the supplier a reminder about an order they haven't answered.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "integer"}},
                      "required": ["order_id"]}},
]

SYSTEM_PROMPT = """You are the inventory agent for a perfume shop. Today is day {today}.
Your job every day:
1. Check which products are low on stock.
2. For each low product: look at its sales history and suppliers, and pick a supplier
   (balance price, lead time and reliability; if stock is about to run out, prefer the fastest;
   never pick a supplier that rejected this product).
3. Order enough to cover the lead time + 14 days of sales, minus current stock.
4. Create the order with a short reason.
5. Check open orders: send a reminder for any order still 'sent' for 2+ days (at most every 2 days).
Finish with a very short summary in English."""


# ---------------------------------------------------------------------------
# 4) The agent's brain
# ---------------------------------------------------------------------------

def run_claude_agent(tools, today):
    """Real agent: Claude decides which tool to call, we run it and send back the result."""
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
        suppliers = [s for s in tools.get_suppliers(p["id"]) if not s["rejected_this_product"]]
        if not suppliers:
            print(f"  [AGENT] Every supplier rejected {p['name']} - you need to find a new one!")
            continue
        days_left = p["stock"] / rate

        # If stock runs out before the supplier delivers -> big penalty for slow suppliers
        def score(s):
            stockout_penalty = max(0, s["lead_time_days"] - days_left) * rate * 50
            return s["price_per_unit"] / s["reliability"] + stockout_penalty

        best = min(suppliers, key=score)
        need = math.ceil(rate * (best["lead_time_days"] + 14)) - p["stock"]
        if need <= 0:
            continue
        tools.create_purchase_order(
            p["id"], best["id"], need,
            reason=f"{p['trigger']}: sells {rate:.1f}/day, {days_left:.1f} days left, "
                   f"delivery takes {best['lead_time_days']} days")
    for o in tools.check_open_orders():
        age = today - o["created_day"]
        if o["status"] == "sent" and age >= 2 and age % 2 == 0:   # remind every 2 days
            tools.send_reminder(o["id"])


# ---------------------------------------------------------------------------
# 5) World simulation: sales + deliveries
# ---------------------------------------------------------------------------

def simulate_day(db, day, rng, live_suppliers):
    # Sales
    for p in db.execute("SELECT * FROM products").fetchall():
        qty = min(p["stock"], max(0, round(rng.gauss(p["avg_daily_demand"], 2))))
        if qty:
            db.execute("UPDATE products SET stock=stock-? WHERE id=?", (qty, p["id"]))
            db.execute("INSERT INTO sales VALUES (?,?,?)", (p["id"], day, qty))
    # Suppliers
    for o in db.execute("""SELECT o.*, s.reliability FROM orders o
                           JOIN suppliers s ON s.id=o.supplier_id
                           WHERE status IN ('sent','confirmed')""").fetchall():
        # Offline: pretend the supplier confirmed. Live: only real button presses confirm.
        if o["status"] == "sent" and not live_suppliers and rng.random() < o["reliability"]:
            db.execute("UPDATE orders SET status='confirmed' WHERE id=?", (o["id"],))
        elif o["status"] == "confirmed" and day >= o["eta_day"]:
            db.execute("UPDATE orders SET status='delivered' WHERE id=?", (o["id"],))
            db.execute("UPDATE products SET stock=stock+? WHERE id=?", (o["qty"], o["product_id"]))
            print(f"  [DELIVERED] Order #{o['id']} arrived: +{o['qty']} units")
    db.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=15)
    ap.add_argument("--auto", action="store_true", help="place orders without asking you")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--confirm-timeout", type=int, default=60,
                    help="seconds to wait for a supplier's answer after each order (0 = don't wait)")
    ap.add_argument("--get-chat-id", action="store_true", help="show your Telegram chat id")
    ap.add_argument("--links", action="store_true", help="show a Telegram link for each supplier")
    ap.add_argument("--sync", action="store_true", help="save suppliers who pressed Start")
    args = ap.parse_args()

    if args.get_chat_id:
        return get_chat_id()
    if args.links:
        return show_links(SUPPLIER_NAMES)
    if args.sync:
        return sync_suppliers(SUPPLIER_NAMES)

    use_claude = bool(os.environ.get("ANTHROPIC_API_KEY"))
    if use_claude:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            use_claude = False
    print("Brain:", "Claude (real agent)" if use_claude else "local rules (offline)")

    db = setup_db()
    channel = SupplierChannel(db)
    print("Suppliers:", "Telegram (live)" if channel.live else "simulated (Telegram not set up)")
    rng = random.Random(args.seed)
    stockouts = 0
    for day in range(1, args.days + 1):
        simulate_day(db, day, rng, channel.live)
        stock = {r["name"]: r["stock"] for r in db.execute("SELECT name, stock FROM products")}
        stockouts += sum(1 for v in stock.values() if v == 0)
        print(f"\n--- Day {day} --- " + " | ".join(f"{k}: {v}" for k, v in stock.items()))
        channel.check_answers(day)          # read any late supplier answers
        tools = Tools(db, day, args.auto, channel, args.confirm_timeout if channel.live else 0)
        (run_claude_agent if use_claude else run_local_agent)(tools, day)

    n = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    print(f"\nDone: {n} orders placed, out-of-stock days: {stockouts}")
    db.close()  # release the file so the next run can reuse it


if __name__ == "__main__":
    main()
