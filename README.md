# Inventory Reorder AI Agent

An AI agent that watches a shop's stock, decides when and how much to reorder, picks the best supplier, and sends the purchase order on Telegram after you approve it.

Built as a prototype for a small perfume shop (4 products, 3 suppliers) with a day-by-day sales simulation.

## How it works

Every simulated day the agent:

1. **Checks stock**: flags products that hit the reorder point or won't last a week at their real sales speed.
2. **Analyzes**: looks at recent sales and compares suppliers on price, delivery time and reliability.
3. **Decides**: orders enough to cover the delivery time plus 14 days of sales.
4. **Asks you**: shows the proposed order and waits for `y/n` (human-in-the-loop).
5. **Sends**: delivers the purchase order through a Telegram bot and follows up on unconfirmed orders.

The agent's "brain" can be:
- **Local rules**: works offline, no API key needed.
- **Claude (LLM with tool calling)**: used automatically if `ANTHROPIC_API_KEY` is set and the `anthropic` package is installed.

## Tech

Python, SQLite, Telegram Bot API, Claude API (optional). No extra packages needed for the default mode.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) on Telegram and copy its token.
2. Open your bot, press **Start** and send it any message.
3. Save the token and get your chat id (Windows CMD):

```
setx TELEGRAM_BOT_TOKEN "your-bot-token"
python inventory_agent.py --get-chat-id
setx TELEGRAM_CHAT_ID "your-chat-id"
```

Reopen the terminal after `setx`. Credentials are read from environment variables and are never stored in the code.

## Usage

```
python inventory_agent.py --days 30          # asks before every order
python inventory_agent.py --days 30 --auto   # orders automatically
```

Without Telegram set up, the order messages are just printed (dry run).

## Example

```
--- Day 4 --- Cambodian Oud: 80 | White Musk: 61 | Taifi Rose: 84 | Amber: 81
  [AGENT] Proposed order: 86 x White Musk from Fast Musk Warehouse (9460 SAR)
          Reason: less than a week left: sells 9.8/day, 6.3 days left, delivery takes 1 days
          Approve? (y/n): y
  [TELEGRAM SENT]
```

In a 30-day run, a fixed "reorder at 10 units" rule ran out of stock 4 times. With the agent's sales-speed check it ran out 0 times.
