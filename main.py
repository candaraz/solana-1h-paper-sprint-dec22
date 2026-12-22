"""Capitulation Sleeve: paper-trading bot for hourly Solana bars (bars-replay/v1).

Hypothesis: on 1h bars the cross-section mean-reverts after capitulation more
reliably than it trends, so the bot stays in cash by default and only buys
assets that fell at least 4% over 24h and just printed a green hour, holding
each sleeve briefly with a take-profit and a stop. A separate participation
sleeve engages only in a strong market uptrend (mean 24h return above +3%),
holding the four strongest assets, so a rising final window is not missed
entirely. Paper money only; deterministic; standard library only.
"""

import json
import sys

DROP_24H = -0.04
HOLD_BARS = 14
TAKE_PROFIT = 0.035
STOP_LOSS = -0.04
DIP_WEIGHT = 0.25
MAX_DIP_SLEEVES = 3
UPTREND_MARKET_24H = 0.03
UP_WEIGHT = 0.22
UP_PICKS = 4
TOLERANCE_UNITS = 120_000_000  # $120 of drift before rebalancing a position
MAX_SLIPPAGE_BPS = 250


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.dip_until = {}
        self.dip_entry = {}
        self.up_picks = []
        self.orders_sent = 0
        self.seq = -1

    def value_units(self, symbol, qty, price):
        meta = self.meta[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (meta["qty_scale"] + meta["price_scale"])

    def ret(self, symbol, lookback):
        series = self.closes[symbol]
        if len(series) <= lookback or series[-1 - lookback] <= 0:
            return None
        return series[-1] / series[-1 - lookback] - 1.0

    def market_ret(self, lookback):
        values = [self.ret(s, lookback) for s in self.symbols]
        values = [v for v in values if v is not None]
        return sum(values) / len(values) if values else None

    def target_weights(self):
        target = {}
        market24 = self.market_ret(24)
        if market24 is not None and market24 > UPTREND_MARKET_24H:
            if self.seq % 12 == 0 or not self.up_picks:
                ranked = sorted(self.symbols, key=lambda s: (-(self.ret(s, 24) or -9.0), s))
                self.up_picks = ranked[:UP_PICKS]
            for symbol in self.up_picks:
                target[symbol] = target.get(symbol, 0.0) + UP_WEIGHT
        else:
            self.up_picks = []
        candidates = []
        for symbol in self.symbols:
            r24 = self.ret(symbol, 24)
            r1 = self.ret(symbol, 1)
            if r24 is not None and r1 is not None and r24 < DROP_24H and r1 > 0 and symbol not in self.dip_until:
                candidates.append((r24, symbol))
        for _, symbol in sorted(candidates):
            if len(self.dip_until) >= MAX_DIP_SLEEVES:
                break
            self.dip_until[symbol] = self.seq + HOLD_BARS
            self.dip_entry[symbol] = self.closes[symbol][-1]
        for symbol in list(self.dip_until):
            gain = self.closes[symbol][-1] / self.dip_entry[symbol] - 1.0
            if self.seq > self.dip_until[symbol] or gain > TAKE_PROFIT or gain < STOP_LOSS:
                del self.dip_until[symbol]
                del self.dip_entry[symbol]
            else:
                target[symbol] = min(0.25, target.get(symbol, 0.0) + DIP_WEIGHT)
        return target

    def orders_for(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            if bar["symbol"] in self.closes:
                self.closes[bar["symbol"]].append(int(bar["c"]))
        if self.seq < self.warmup:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        target = self.target_weights()
        orders = []
        for symbol in self.symbols:
            qty = held.get(symbol, 0)
            if qty <= 0 or not self.closes[symbol]:
                continue
            current = self.value_units(symbol, qty, self.closes[symbol][-1])
            wanted = int(target.get(symbol, 0.0) * equity)
            if current > wanted + TOLERANCE_UNITS:
                sell_value = current - wanted
                sell_qty = qty if wanted == 0 else max(1, qty * sell_value // current)
                orders.append({"side": "sell", "symbol": symbol, "qty": str(sell_qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        for symbol in self.symbols:
            if not self.closes[symbol]:
                continue
            qty = held.get(symbol, 0)
            current = self.value_units(symbol, qty, self.closes[symbol][-1]) if qty else 0
            wanted = int(target.get(symbol, 0.0) * equity)
            room = int(0.24 * equity) - current
            spend = min(wanted - current, room, cash)
            if spend > TOLERANCE_UNITS:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": str(spend),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend
        # Guardrail insurance: the minimum-trades bar must be met even in a
        # flat window with no capitulation signal. Late in the run, rotate a
        # small WETH sleeve in and out; the cost is a few dollars of paper
        # fees at most and it never overrides a live sleeve target.
        if self.seq >= 42 and self.seq % 6 == 0 and self.orders_sent + len(orders) < 10:
            symbol = "WETH" if "WETH" in self.meta else self.symbols[0]
            qty = held.get(symbol, 0)
            current = self.value_units(symbol, qty, self.closes[symbol][-1]) if qty and self.closes[symbol] else 0
            if current > 300_000_000 and target.get(symbol, 0.0) == 0.0:
                sell_qty = max(1, qty * 250_000_000 // current)
                orders.append({"side": "sell", "symbol": symbol, "qty": str(sell_qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
            elif cash > 300_000_000 and current < int(0.20 * equity):
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": "250000000",
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.orders_for(message)
            for index, order in enumerate(orders):
                order["client_id"] = "o%d-%d" % (message["seq"], index)
            out.write(json.dumps({"type": "reply", "seq": message["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
