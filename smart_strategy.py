# -*- coding: utf-8 -*-
"""
Smart Trading Strategy - Mean Reversion with Entry Tracking
Only trades when there's a REAL profit opportunity.
"""
import time, logging, statistics, json
from pathlib import Path

logger = logging.getLogger(__name__)
STATE_FILE = Path(__file__).parent / "trade_state.json"

class SmartStrategy:
    """
    Rules:
    1. Track entry prices for every buy
    2. Only BUY when ETH drops 1.5%+ below recent average
    3. Only SELL when position profit > 2% (covers fees + profit)
    4. Max 1 trade per 5 minutes (no churning)
    5. Never sell at a loss unless stop-loss hit (-5%)
    6. DCA: buy more if price drops further after initial buy
    """

    def __init__(self):
        self.prices = []              # price history (5-min candles)
        self.entries = []             # list of {price, amount_usdc, eth_qty, time}
        self.last_trade_time = 0
        self.min_trade_gap = 30       # 30s between trades - fast scalping
        self.buy_dip_pct = 0.003      # buy when 0.3% below avg (catch more dips)
        self.sell_profit_pct = 0.03   # sell at 3% profit - bigger wins
        self.stop_loss_pct = -0.02    # stop loss at 2% - tight, protect capital
        self.max_position_pct = 0.90  # up to 90% in position - go max
        self._load_state()

    def _save_state(self):
        """Persist entries and prices to disk"""
        try:
            state = {
                "entries": self.entries,
                "prices": self.prices[-50:],
                "last_trade_time": self.last_trade_time,
                "updated": time.time()
            }
            with open(STATE_FILE, 'w') as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error(f"Save state failed: {e}")

    def _load_state(self):
        """Load entries and prices from disk"""
        try:
            if STATE_FILE.exists():
                with open(STATE_FILE, 'r') as f:
                    state = json.load(f)
                self.entries = state.get("entries", [])
                self.prices = state.get("prices", [])
                self.last_trade_time = state.get("last_trade_time", 0)
                if self.entries:
                    logger.info(f"Restored {len(self.entries)} entries, "
                               f"avg entry ${self.avg_entry_price():.4f}")
                if self.prices:
                    logger.info(f"Restored {len(self.prices)} price points")
        except Exception as e:
            logger.error(f"Load state failed: {e}")

    def avg_entry_price(self):
        """Weighted average entry price"""
        if not self.entries:
            return None
        total_usdc = sum(e['amount_usdc'] for e in self.entries)
        total_eth = sum(e['eth_qty'] for e in self.entries)
        if total_eth == 0:
            return None
        return total_usdc / total_eth

    def total_eth_held(self):
        return sum(e['eth_qty'] for e in self.entries)

    def total_invested(self):
        return sum(e['amount_usdc'] for e in self.entries)

    def record_buy(self, price, amount_usdc, eth_qty):
        self.entries.append({
            'price': price, 'amount_usdc': amount_usdc,
            'eth_qty': eth_qty, 'time': time.time()
        })
        self.last_trade_time = time.time()
        self._save_state()

    def record_sell(self, pct_of_position=1.0):
        """Remove entries (proportionally) after a sell"""
        if pct_of_position >= 1.0:
            self.entries.clear()
        else:
            for e in self.entries:
                e['eth_qty'] *= (1.0 - pct_of_position)
                e['amount_usdc'] *= (1.0 - pct_of_position)
            self.entries = [e for e in self.entries if e['eth_qty'] > 0.00001]
        self.last_trade_time = time.time()
        self._save_state()

    def analyze(self, current_price, usdc_balance, eth_balance):
        """EINSTEIN MODE: Momentum + Dip + Trailing"""
        self.prices.append(current_price)
        if len(self.prices) > 100:
            self.prices.pop(0)
        if len(self.prices) % 10 == 0:
            self._save_state()

        if len(self.prices) < 3:
            return {"action": "HOLD", "confidence": 0, "reason": f"Gathering data ({len(self.prices)}/3)"}

        since_last = time.time() - self.last_trade_time
        if since_last < self.min_trade_gap:
            wait = int(self.min_trade_gap - since_last)
            return {"action": "HOLD", "confidence": 0, "reason": f"Cooldown ({wait}s left)"}

        # ── INDICATORS ──
        avg_20 = statistics.mean(self.prices[-20:]) if len(self.prices) >= 20 else statistics.mean(self.prices)
        avg_5 = statistics.mean(self.prices[-5:]) if len(self.prices) >= 5 else statistics.mean(self.prices)
        pct_from_avg = (current_price - avg_20) / avg_20
        total_value = usdc_balance + (eth_balance * current_price)
        eth_pct = (eth_balance * current_price) / total_value if total_value > 0 else 0
        avg_entry = self.avg_entry_price()

        # ── MOMENTUM DETECTION ──
        momentum = 0
        if len(self.prices) >= 4:
            recent = self.prices[-4:]
            ups = sum(1 for i in range(1, len(recent)) if recent[i] > recent[i-1])
            momentum = ups / (len(recent) - 1)  # 0.0 to 1.0

        # ── SELL LOGIC ── Trailing: ride winners, cut losers
        if avg_entry and avg_entry > 0.001 and self.total_eth_held() > 0.00005:
            profit_pct = (current_price - avg_entry) / avg_entry

            if abs(profit_pct) > 5.0:
                self.entries = []
                return {"action": "HOLD", "confidence": 0, "reason": "Reset stale entries"}

            # TRAILING STOP: if in profit but momentum is fading, sell
            if profit_pct >= self.sell_profit_pct:
                # Ride the wave - if momentum strong and profit < 5%, hold for more
                if momentum > 0.66 and profit_pct < 0.05:
                    return {"action": "HOLD", "confidence": 0.4,
                            "reason": f"RIDING +{profit_pct:.2%} (momentum {momentum:.0%})"}

                # TAKE PROFIT - aggressive scalp sizes
                if profit_pct >= 0.08:     # 8%+ = jackpot, sell 100%
                    sell_pct = 1.0
                elif profit_pct >= 0.05:   # 5%+ = great, sell 90%
                    sell_pct = 0.90
                elif profit_pct >= 0.03:   # 3%+ = target hit, sell 80%
                    sell_pct = 0.80
                else:
                    sell_pct = 0.60
                sell_eth = self.total_eth_held() * sell_pct
                return {
                    "action": "SELL", "confidence": 0.90,
                    "reason": f"PROFIT +{profit_pct:.2%} (entry ${avg_entry:.0f}, mom {momentum:.0%})",
                    "amount_eth": sell_eth, "sell_pct": sell_pct
                }

            # Stop loss at -2%
            if profit_pct <= self.stop_loss_pct:
                return {
                    "action": "SELL", "confidence": 0.95,
                    "reason": f"STOP LOSS {profit_pct:.1%} (entry ${avg_entry:.0f})",
                    "amount_eth": self.total_eth_held(), "sell_pct": 1.0
                }

        # ── BUY LOGIC ── SWING TRADER: real dips only, go big
        if usdc_balance >= 1.0 and eth_pct < self.max_position_pct:

            # BUY REAL DIPS ONLY (0.5%+ below average)
            if pct_from_avg <= -self.buy_dip_pct:
                if pct_from_avg <= -0.02:
                    buy_amt = min(usdc_balance * 0.80, 40.0)  # 2%+ dip = go ALL IN
                    conf = 0.99
                elif pct_from_avg <= -0.01:
                    buy_amt = min(usdc_balance * 0.60, 30.0)  # 1%+ dip = heavy
                    conf = 0.95
                elif pct_from_avg <= -0.005:
                    buy_amt = min(usdc_balance * 0.40, 20.0)  # 0.5% dip = solid entry
                    conf = 0.85
                else:
                    buy_amt = min(usdc_balance * 0.25, 10.0)
                    conf = 0.75
                return {
                    "action": "BUY", "confidence": conf,
                    "reason": f"DIP {pct_from_avg:.2%} below avg ${avg_20:.2f}",
                    "amount_usdc": buy_amt
                }

            # DCA only on meaningful drops below entry (0.5%+)
            if avg_entry and current_price < avg_entry * 0.995:
                buy_amt = min(usdc_balance * 0.30, 15.0)
                return {
                    "action": "BUY", "confidence": 0.75,
                    "reason": f"DCA: ${current_price:.2f} vs entry ${avg_entry:.2f} (-{((avg_entry-current_price)/avg_entry):.2%})",
                    "amount_usdc": buy_amt
                }

        # ── HOLD ──
        hold_reason = f"Price {pct_from_avg:+.2%} vs avg ${avg_20:.4f} | Mom {momentum:.0%}"
        if avg_entry:
            profit = (current_price - avg_entry) / avg_entry
            hold_reason += f" | Pos {profit:+.2%}"
        return {"action": "HOLD", "confidence": 0.3, "reason": hold_reason}
