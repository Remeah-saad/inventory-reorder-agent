# Inventory Reorder AI Agent

An AI agent that monitors a shop's inventory, predicts when products will run out based on sales speed, picks the best supplier, and sends purchase orders to suppliers on Telegram after the owner approves. Suppliers confirm or reject with one tap.

Tested on simulated sales data (a small perfume shop with 4 products and 3 suppliers). In a real shop, it would read sales from the POS system or online store.

## How it works

Every day the agent:

1. **Checks stock**: flags products that hit the reorder point or won't last a week at their real sales speed.
2. **Analyzes**: looks at recent sales and compares suppliers on price, delivery time and reliability.
3. **Decides**: orders enough to cover the delivery time plus 14 days of sales.
4. **Asks the owner**: shows the proposed order and waits for `y/n` (human-in-the-loop).
5. **Sends**: the supplier gets the order on Telegram with **✅ Confirm / ❌ Reject** buttons.
6. **Follows up**: if the supplier rejects, the agent picks another supplier. If they don't answer, it sends a reminder.

The agent's "brain" can be:
- **Local rules**: works offline, no API key needed.
- **Claude (LLM with tool calling)**: used automatically if `ANTHROPIC_API_KEY` is set and the `anthropic` package is installed.

## Tech

Python, SQLite, Telegram Bot API, Claude API (optional). No extra packages needed for the default mode.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Open your bot, press **Start** and send it any message.
3. Save the token and your chat id (Windows CMD), then reopen the terminal:

```
setx TELEGRAM_BOT_TOKEN "your-bot-token"
python inventory_agent.py --get-chat-id
setx TELEGRAM_CHAT_ID "your-chat-id"
```

4. Link your suppliers:

```
python inventory_agent.py --links    # prints a personal link for each supplier
python inventory_agent.py --sync     # after they open the link and press Start
```

Orders to suppliers who aren't linked yet are sent to you instead. Credentials are read from environment variables and are never stored in the code.

## Usage

```
python inventory_agent.py --days 15                       # asks before every order
python inventory_agent.py --days 15 --auto                # orders automatically
python inventory_agent.py --days 15 --confirm-timeout 0   # don't wait for supplier answers
```

## Result

In a 30-day run, a fixed "reorder at 10 units" rule ran out of stock 4 times. With the agent's sales-speed check it ran out 0 times.
