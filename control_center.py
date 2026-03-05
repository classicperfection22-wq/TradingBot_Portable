# -*- coding: utf-8 -*-
"""
Unified Control Center with LIVE Trading Engine
Auto-cleans up on exit. No zombie servers.
"""
import sys
sys.stdout.reconfigure(encoding='utf-8') if hasattr(sys.stdout, 'reconfigure') else None

from flask import Flask, render_template, jsonify, request
try:
    from flask_cors import CORS
except ImportError:
    CORS = None
import os, json, signal, atexit, subprocess, random
from pathlib import Path
import logging, threading, time

app = Flask(__name__)
if CORS:
    CORS(app)
logging.basicConfig(level=logging.INFO)

WALLET_ADDRESS = os.getenv("WALLET_ADDRESS", "0x64E4c45656857aE5FFCaCE16a6Cb203203aa3c52")
PID_FILE = Path(__file__).parent / '.server.pid'

# ── Cleanup ──────────────────────────────────────────────
def kill_old_servers():
    try:
        r = subprocess.run(['netstat','-ano'], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            if ':5000' in line and 'LISTENING' in line:
                pid = line.strip().split()[-1]
                if pid != str(os.getpid()):
                    subprocess.run(['taskkill','/F','/PID',pid], capture_output=True, timeout=5)
    except Exception:
        pass

def cleanup():
    PID_FILE.unlink(missing_ok=True)

atexit.register(cleanup)
signal.signal(signal.SIGINT, lambda s,f: sys.exit(0))
signal.signal(signal.SIGTERM, lambda s,f: sys.exit(0))

# ── Global State ─────────────────────────────────────────
wallet = None
trade_logs = []
agent_state = {
    "uptime": 0.0,
    "goodwill": 0,
    "trades": 0,
    "wins": 0,
    "losses": 0,
    "total_pnl": 0.0,
    "status": "idle",
    "mode": "paper",
    "trading_active": False,
    "cycle": 0,
    "last_signal": None,
    "last_trade": None,
    "paper_balance": {"USDT": 1000.0, "ETH": 0.0},
    "positions": []
}
last_ping = time.time()
trading_thread = None
wallet_cache = {"data": None, "time": 0}

# ── P&L Tracking ─────────────────────────────────────────
trade_history = []        # list of {time, type, token, amount, price, usdc, tx, wallet}
pnl_snapshots = []        # list of {time, total_usd, usdc, weth_usd, aero_usd, eth_usd}
STARTING_VALUE = 32.50    # baseline to measure P&L against

def record_trade(trade_type, token, amount, price, usdc_amount, wallet="W1", tx=""):
    trade_history.append({
        "time": time.time(),
        "type": trade_type,
        "token": token,
        "amount": round(amount, 6),
        "price": round(price, 4),
        "usdc": round(usdc_amount, 2),
        "wallet": wallet,
        "tx": tx[:16] if tx else ""
    })
    if len(trade_history) > 500:
        trade_history.pop(0)

def take_pnl_snapshot():
    try:
        trader = get_real_trader()
        if not trader:
            return
        bals = trader.get_balances()
        from multi_trader import get_onchain_price, get_w3
        w3 = get_w3()
        weth_price = get_onchain_price("WETH", w3) or 0
        aero_price = get_onchain_price("AERO", w3) or 0

        usdc = bals.get("USDC", 0)
        weth_usd = bals.get("WETH", 0) * weth_price
        aero_usd = bals.get("AERO", 0) * aero_price
        eth_usd = bals.get("ETH", 0) * weth_price
        total = usdc + weth_usd + aero_usd + eth_usd

        pnl_snapshots.append({
            "time": time.time(),
            "total_usd": round(total, 2),
            "usdc": round(usdc, 2),
            "weth_usd": round(weth_usd, 2),
            "aero_usd": round(aero_usd, 2),
            "eth_usd": round(eth_usd, 2),
            "pnl": round(total - STARTING_VALUE, 2)
        })
        if len(pnl_snapshots) > 1000:
            pnl_snapshots.pop(0)
    except Exception:
        pass

def add_log(msg):
    trade_logs.append({"time": time.time(), "message": msg})
    if len(trade_logs) > 200:
        trade_logs.pop(0)

def refresh_wallet_cache():
    """Fetch wallet data from Base RPC (max once per 15 seconds)"""
    now = time.time()
    if wallet_cache["data"] and (now - wallet_cache["time"]) < 15:
        return wallet_cache["data"]
    try:
        trader = get_real_trader()
        if trader:
            bals = trader.get_balances()
            wallet_cache["data"] = {
                'address': WALLET_ADDRESS, 'chain': 'Base',
                'balances': {
                    'USDC': bals['USDC'],
                    'ETH': bals['ETH'],
                    'WETH': bals.get('WETH', 0),
                    'AERO': bals.get('AERO', 0),
                },
                'connected': True,
                'gas_trades_left': int(bals['ETH'] / 0.000001)
            }
        wallet_cache["time"] = now
    except Exception as e:
        if wallet_cache["data"]:
            return wallet_cache["data"]
        wallet_cache["data"] = {
            'address': WALLET_ADDRESS, 'chain': 'Base',
            'balances': {'USDC': 0, 'ETH': 0, 'WETH': 0, 'AERO': 0},
            'connected': False, 'error': str(e), 'gas_trades_left': 0
        }
    return wallet_cache["data"]

# ── Trading Engine (runs in background thread) ───────────
real_trader = None
real_trader2 = None

def get_real_trader():
    global real_trader
    if real_trader is None:
        try:
            from base_trader import BaseTrader
            real_trader = BaseTrader(label="W1")
            add_log("Wallet 1 (0x64E4) connected!")
        except Exception as e:
            add_log(f"Could not init trader 1: {e}")
    return real_trader

def get_real_trader2():
    global real_trader2
    if real_trader2 is None:
        try:
            from base_trader import BaseTrader
            pk2 = os.getenv("WALLET2_PRIVATE_KEY")
            if pk2:
                real_trader2 = BaseTrader(private_key=pk2, label="W2")
                add_log("Wallet 2 (0x83cc) connected!")
        except Exception as e:
            add_log(f"Could not init trader 2: {e}")
    return real_trader2

def trading_loop():
    """Smart trading engine - scans market, picks best token"""
    from smart_strategy import SmartStrategy
    from multi_trader import get_onchain_price, scan_market, TOKENS
    from trade_state import save_state, load_state
    from web3 import Web3

    w3 = Web3(Web3.HTTPProvider("https://mainnet.base.org", request_kwargs={"timeout": 15}))
    USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    ERC20_BAL = [{"constant":True,"inputs":[{"name":"","type":"address"}],
                  "name":"balanceOf","outputs":[{"name":"","type":"uint256"}],"type":"function"}]

    # One strategy per token
    strategies = {}
    active_token = None  # which token we're currently trading

    add_log("🧠 SWING TRADER v6 - REAL DOLLAR PROFITS")
    add_log("WETH ONLY | Buy dips >0.5% | Sell +1.5% = ~$0.60/trade")
    add_log("Patient. Fewer trades. Bigger wins. No more penny scalping.")
    agent_state["status"] = "running"

    trader = get_real_trader()
    if trader:
        bals = trader.get_balances()
        add_log(f"Wallet: ${bals['USDC']:.2f} USDC | {bals['ETH']:.6f} ETH")
        agent_state["paper_balance"]["USDT"] = bals["USDC"]
        agent_state["paper_balance"]["ETH"] = bals["ETH"]

    # Load saved state
    saved = load_state()
    if saved and saved.get("updated", 0) > 0:
        add_log("📂 Loaded saved trade state")
        active_token = saved.get("active_token")
        agent_data = saved.get("agent", {})
        agent_state["trades"] = agent_data.get("trades", 0)
        agent_state["wins"] = agent_data.get("wins", 0)
        agent_state["losses"] = agent_data.get("losses", 0)
        agent_state["uptime"] = agent_data.get("uptime", 0)
        if active_token and saved.get("entries"):
            s = SmartStrategy()
            s.entries = saved["entries"]
            s.prices = saved.get("prices", [])
            strategies[active_token] = s
            add_log(f"Resumed {active_token} position")

    def get_token_balance(symbol):
        if not trader:
            return 0.0
        try:
            t = TOKENS[symbol]
            addr = Web3.to_checksum_address(t["address"])
            c = w3.eth.contract(address=addr, abi=ERC20_BAL)
            raw = c.functions.balanceOf(Web3.to_checksum_address(trader.address)).call()
            return raw / (10 ** t["decimals"])
        except:
            return 0.0

    # Check what tokens we already hold
    for sym in ["WETH", "BRETT", "AERO", "cbBTC"]:
        bal = get_token_balance(sym)
        if bal > 0.001:
            add_log(f"{sym}: {bal:.4f} tokens on hand")
            if not active_token:
                active_token = sym

    # ONE-TIME: Sell any remaining AERO to USDC
    if trader:
        aero_bal = get_token_balance("AERO")
        if aero_bal > 1:
            add_log(f"🔄 FINAL AERO DUMP: Selling {aero_bal:.1f} AERO -> USDC")
            try:
                result = trader.swap_token(
                    TOKENS["AERO"]["address"], USDC_ADDR,
                    aero_bal, TOKENS["AERO"]["decimals"], TOKENS["AERO"]["fee"])
                if result["success"]:
                    new_bals = trader.get_balances()
                    add_log(f"✅ Done. ${new_bals['USDC']:.2f} USDC ready")
            except Exception as e:
                add_log(f"❌ AERO dump failed: {str(e)[:60]}")

    # LOCKED TO WETH ONLY - no more scanner rotation
    active_token = "WETH"
    token_sym = "WETH"
    token_info = TOKENS["WETH"]
    strat = SmartStrategy()
    strat.sell_profit_pct = 0.0015  # 0.15% sell target (net +0.05% after 0.05% fee)
    strategies["WETH"] = strat
    add_log("🎯 WETH-ONLY MODE: Low fees (0.05%), fast scalps, maximum profit")

    while agent_state["trading_active"]:
        agent_state["cycle"] += 1
        cycle = agent_state["cycle"]
        agent_state["uptime"] += 1

        # Scan all tokens every 10 cycles to find best opportunity
        if cycle % 10 == 1:
            market = scan_market(w3)
            if market:
                scan_msg = ", ".join(f"{m['symbol']}:${m['price']:.4f}" for m in market)
                add_log(f"🔍 Scan: {scan_msg}")

                # Build price history for scanner display only
                for m in market:
                    sym = m["symbol"]
                    scanner_prices[sym] = m["price"]

                # WETH ONLY - no rotation
                active_token = "WETH"
        
        # Get price for active token (or rotate through all)
        token_sym = active_token or "AERO"
        token_info = TOKENS.get(token_sym, TOKENS["AERO"])
        price = get_onchain_price(token_sym, w3)
        if price is None:
            time.sleep(30)
            continue

        # Ensure strategy exists for this token
        if token_sym not in strategies:
            strategies[token_sym] = SmartStrategy()

        strat = strategies[token_sym]
        token_bal = get_token_balance(token_sym)
        usdc = agent_state["paper_balance"]["USDT"]
        token_value = token_bal * price

        # Sync to globals for API
        scanner_strategies.update(strategies)
        scanner_active_token = token_sym if token_bal > 0.001 else active_token
        scanner_prices[token_sym] = price
        scanner_balances[token_sym] = token_bal
        total = usdc + token_value + (agent_state["paper_balance"]["ETH"] * 2700)

        # ── GAS GUARDIAN: keep ETH topped up for gas ──
        if trader and cycle % 10 == 0:
            try:
                bals = trader.get_balances()
                native_eth = bals["ETH"]
                weth_bal = bals.get("WETH", 0)

                if native_eth < 0.0005:  # < ~$1 gas left
                    if weth_bal > 0.0005:
                        # Unwrap WETH -> ETH (WETH contract withdraw)
                        unwrap_amt = min(weth_bal * 0.5, 0.001)
                        add_log(f"⛽ GAS LOW ({native_eth:.6f} ETH) - unwrapping {unwrap_amt:.6f} WETH")
                        try:
                            weth_addr = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
                            weth_abi = [{"constant":False,"inputs":[{"name":"wad","type":"uint256"}],
                                         "name":"withdraw","outputs":[],"type":"function"}]
                            weth_c = w3.eth.contract(address=weth_addr, abi=weth_abi)
                            amt_raw = int(unwrap_amt * 1e18)
                            tx = weth_c.functions.withdraw(amt_raw).build_transaction({
                                'from': trader.address,
                                'nonce': w3.eth.get_transaction_count(trader.address),
                                'gas': 50000,
                                'gasPrice': w3.eth.gas_price,
                                'chainId': 8453
                            })
                            signed = trader.account.sign_transaction(tx)
                            txh = w3.eth.send_raw_transaction(signed.raw_transaction)
                            w3.eth.wait_for_transaction_receipt(txh, timeout=30)
                            new_eth = float(w3.from_wei(w3.eth.get_balance(trader.address), 'ether'))
                            agent_state["paper_balance"]["ETH"] = new_eth
                            add_log(f"⛽ Unwrapped! Now {new_eth:.6f} ETH for gas")
                        except Exception as e:
                            add_log(f"⛽ Unwrap failed: {str(e)[:60]}")
                    elif usdc > 2.0:
                        # Buy tiny ETH with USDC as last resort
                        add_log(f"⛽ GAS LOW - buying $0.50 ETH with USDC")
                        try:
                            result = trader.swap_token(
                                USDC_ADDR, TOKENS["WETH"]["address"],
                                0.50, 6, 500)
                            if result["success"]:
                                add_log(f"⛽ Bought ETH for gas")
                        except Exception as e:
                            add_log(f"⛽ Gas buy failed: {str(e)[:60]}")
            except Exception:
                pass

        # ── SURVIVAL MODE: sell holdings to refill USDC ──
        if usdc < 3.0 and trader and cycle % 5 == 0:
            # Check all held tokens and sell the biggest position
            for sell_sym in ["WETH", "BRETT", "AERO"]:
                sell_bal = get_token_balance(sell_sym)
                sell_info = TOKENS.get(sell_sym)
                if sell_bal > 0.001 and sell_info:
                    sell_price = get_onchain_price(sell_sym, w3)
                    if sell_price and sell_bal * sell_price > 1.0:
                        # Sell 25% of position to refill
                        sell_amt = sell_bal * 0.25
                        sell_value = sell_amt * sell_price
                        add_log(f"🆘 SURVIVAL: Low USDC (${usdc:.2f}) - selling {sell_amt:.4f} {sell_sym} (~${sell_value:.2f})")
                        try:
                            result = trader.swap_token(
                                sell_info["address"], USDC_ADDR,
                                sell_amt, sell_info["decimals"], sell_info["fee"])
                            if result["success"]:
                                bals = trader.get_balances()
                                new_usdc = bals["USDC"]
                                gained = new_usdc - usdc
                                agent_state["paper_balance"]["USDT"] = new_usdc
                                agent_state["paper_balance"]["ETH"] = bals["ETH"]
                                usdc = new_usdc
                                add_log(f"✅ SURVIVAL SELL: +${gained:.2f} USDC (now ${new_usdc:.2f})")
                                break  # one sell per cycle
                        except Exception as e:
                            add_log(f"❌ Survival sell failed: {str(e)[:60]}")

        # Aggressive scalp targets: sell at 3%+ profit, compound fast
        FEE_SELL_TARGETS = {
            "WETH": 0.03,      # 3% target - bigger wins, compound faster
            "cbBTC": 0.03,
            "BRETT": 0.05,     # 5% target on meme coin - high volatility
            "AERO": 0.03,
        }
        strat.sell_profit_pct = FEE_SELL_TARGETS.get(token_sym, 0.003)

        signal = strat.analyze(price, usdc, token_bal)
        agent_state["last_signal"] = signal
        agent_state["last_signal"]["token"] = token_sym
        agent_state["total_pnl"] = total - 26.0

        if signal["action"] == "HOLD":
            if cycle % 5 == 0:
                add_log(f"C{cycle} {token_sym}:${price:.4f} | {signal['reason']}")
        else:
            add_log(f"⚡ C{cycle} {token_sym}:${price:.4f} | {signal['action']} | {signal['reason']}")

            if signal["confidence"] >= 0.60 and trader:
                try:
                    if signal["action"] == "BUY":
                        amt = signal.get("amount_usdc", 3.0)
                        add_log(f">>> BUY ${amt:.2f} USDC -> {token_sym}")
                        result = trader.swap_token(
                            USDC_ADDR, token_info["address"],
                            amt, 6, token_info["fee"])
                        if result["success"]:
                            new_bal = get_token_balance(token_sym)
                            bought = new_bal - token_bal
                            strat.record_buy(price, amt, max(bought, amt / price))
                            bals = trader.get_balances()
                            agent_state["paper_balance"]["USDT"] = bals["USDC"]
                            agent_state["paper_balance"]["ETH"] = bals["ETH"]
                            active_token = token_sym
                            agent_state["trades"] += 1
                            agent_state["uptime"] += 1
                            add_log(f"✅ BOUGHT ~{bought:.4f} {token_sym} @ ${price:.4f}")
                            record_trade("BUY", token_sym, bought, price, amt, "W1", result.get("tx_hash",""))
                            take_pnl_snapshot()
                            save_state(strat, agent_state, active_token)

                    elif signal["action"] == "SELL" and token_bal > 0.001:
                        sell_pct = signal.get("sell_pct", 0.5)
                        sell_amt = token_bal * sell_pct
                        sell_value = sell_amt * price
                        # Don't waste gas on tiny sells
                        if sell_value < 0.50:
                            pass  # skip dust
                        else:
                            add_log(f">>> SELL {sell_amt:.4f} {token_sym} -> USDC")
                        result = trader.swap_token(
                            token_info["address"], USDC_ADDR,
                            sell_amt, token_info["decimals"], token_info["fee"])
                        if result["success"]:
                            bals = trader.get_balances()
                            gained = bals["USDC"] - agent_state["paper_balance"]["USDT"]
                            strat.record_sell(sell_pct)
                            agent_state["paper_balance"]["USDT"] = bals["USDC"]
                            agent_state["paper_balance"]["ETH"] = bals["ETH"]
                            agent_state["trades"] += 1
                            agent_state["wins"] += 1
                            agent_state["uptime"] += 1
                            add_log(f"✅ SOLD for +${gained:.2f} USDC")
                            record_trade("SELL", token_sym, sell_amt, price, gained, "W1", result.get("tx_hash",""))
                            take_pnl_snapshot()
                            new_bal = get_token_balance(token_sym)
                            if new_bal < 0.001:
                                active_token = None  # free to pick new token
                            save_state(strat, agent_state, active_token)
                except Exception as e:
                    add_log(f"❌ Trade error: {str(e)[:80]}")
                    # Don't count RPC failures as losses
                    time.sleep(5)  # back off after error

        # Save state every 20 cycles
        if cycle % 20 == 0 and active_token and active_token in strategies:
            save_state(strategies[active_token], agent_state, active_token)

        # P&L snapshot every 5 cycles
        if cycle % 5 == 0:
            take_pnl_snapshot()

        # Check manual trade queue
        while manual_queue:
            cmd = manual_queue.pop(0)
            msym = cmd["symbol"]
            minfo = TOKENS.get(msym)
            if not minfo or not trader:
                add_log(f"❌ Manual trade failed: unknown token {msym}")
                continue
            mprice = get_onchain_price(msym, w3)
            if not mprice:
                add_log(f"❌ Manual trade failed: no price for {msym}")
                continue
            try:
                if cmd["action"] == "BUY":
                    amt = min(usdc * 0.20, 5.0)
                    add_log(f"🖐️ MANUAL BUY ${amt:.2f} -> {msym} @ ${mprice:.4f}")
                    result = trader.swap_token(
                        USDC_ADDR, minfo["address"], amt, 6, minfo["fee"])
                    if result["success"]:
                        if msym not in strategies:
                            strategies[msym] = SmartStrategy()
                        new_bal = get_token_balance(msym)
                        bought = max(new_bal - scanner_balances.get(msym, 0), amt / mprice)
                        strategies[msym].record_buy(mprice, amt, bought)
                        active_token = msym
                        bals = trader.get_balances()
                        agent_state["paper_balance"]["USDT"] = bals["USDC"]
                        agent_state["paper_balance"]["ETH"] = bals["ETH"]
                        agent_state["trades"] += 1
                        add_log(f"✅ MANUAL BOUGHT {bought:.4f} {msym}")
                elif cmd["action"] == "SELL":
                    mbal = get_token_balance(msym)
                    if mbal < 0.001:
                        add_log(f"❌ No {msym} to sell")
                        continue
                    add_log(f"🖐️ MANUAL SELL {mbal:.4f} {msym} @ ${mprice:.4f}")
                    result = trader.swap_token(
                        minfo["address"], USDC_ADDR, mbal, minfo["decimals"], minfo["fee"])
                    if result["success"]:
                        if msym in strategies:
                            strategies[msym].record_sell(1.0)
                        bals = trader.get_balances()
                        gained = bals["USDC"] - agent_state["paper_balance"]["USDT"]
                        agent_state["paper_balance"]["USDT"] = bals["USDC"]
                        agent_state["paper_balance"]["ETH"] = bals["ETH"]
                        agent_state["trades"] += 1
                        agent_state["wins"] += 1
                        if msym == active_token:
                            active_token = None
                        add_log(f"✅ MANUAL SOLD for +${gained:.2f} USDC")
            except Exception as e:
                add_log(f"❌ Manual trade error: {str(e)[:60]}")

        time.sleep(20)  # 20s cycles - aggressive scalper

    agent_state["status"] = "stopped"
    add_log("Trading engine stopped")


def get_live_eth_price():
    """Get real ETH price"""
    try:
        import requests
        r = requests.get(
            "https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=usd",
            timeout=10
        )
        if r.status_code == 200:
            return r.json()["ethereum"]["usd"]
    except Exception:
        pass
    try:
        import requests
        r = requests.get("https://min-api.cryptocompare.com/data/price?fsym=ETH&tsyms=USD", timeout=10)
        if r.status_code == 200:
            return r.json()["USD"]
    except Exception:
        pass
    return None

# Keep a small price history for analysis
price_history = []

def analyze_market(price, cycle):
    """Simple momentum + mean-reversion strategy"""
    price_history.append(price)
    if len(price_history) > 50:
        price_history.pop(0)

    if len(price_history) < 3:
        return {"action": "HOLD", "confidence": 0.0, "reason": "Gathering data"}

    avg = sum(price_history) / len(price_history)
    recent = price_history[-1]
    prev = price_history[-2]
    momentum = (recent - prev) / prev

    # Buy when price dips below average (mean reversion)
    if recent < avg * 0.998 and momentum < -0.001:
        conf = min(0.90, 0.55 + abs(momentum) * 20)
        return {"action": "BUY", "confidence": conf, "reason": f"Price below avg (${avg:.0f})"}

    # Sell when price rises above average
    if recent > avg * 1.002 and momentum > 0.001:
        conf = min(0.85, 0.50 + momentum * 15)
        return {"action": "SELL", "confidence": conf, "reason": f"Price above avg (${avg:.0f})"}

    return {"action": "HOLD", "confidence": 0.3, "reason": "No clear signal"}


def execute_paper_trade(signal, price):
    """Execute a simulated trade and update balances"""
    bal = agent_state["paper_balance"]
    side = signal["action"]

    if side == "BUY":
        available = bal["USDT"]
        trade_usd = min(available * 0.25, 250)  # 25% of balance, max $250
        if trade_usd < 5:
            add_log("Not enough USDT to buy")
            return
        qty = trade_usd / price
        bal["USDT"] -= trade_usd
        bal["ETH"] += qty
        agent_state["positions"].append({"side": "BUY", "price": price, "qty": qty, "time": time.time()})
        agent_state["uptime"] += 1
        agent_state["goodwill"] += 1
        agent_state["trades"] += 1
        agent_state["last_trade"] = {"side": "BUY", "price": price, "qty": qty, "symbol": "ETH/USDT"}
        add_log(f"*** BUY {qty:.6f} ETH @ ${price:.2f} (${trade_usd:.2f}) ***")

    elif side == "SELL" and bal["ETH"] > 0.0001:
        qty = bal["ETH"]
        revenue = qty * price
        bal["ETH"] = 0.0
        bal["USDT"] += revenue
        agent_state["uptime"] += 1
        agent_state["goodwill"] += 1
        agent_state["trades"] += 1
        agent_state["last_trade"] = {"side": "SELL", "price": price, "qty": qty, "symbol": "ETH/USDT"}

        # Calculate PnL from positions
        if agent_state["positions"]:
            buy_price = agent_state["positions"][-1]["price"]
            pnl = (price - buy_price) * qty
            agent_state["total_pnl"] += pnl
            if pnl > 0:
                agent_state["wins"] += 1
                agent_state["uptime"] += 1
                add_log(f"*** SELL {qty:.6f} ETH @ ${price:.2f} | PROFIT +${pnl:.2f} ***")
            else:
                agent_state["losses"] += 1
                add_log(f"*** SELL {qty:.6f} ETH @ ${price:.2f} | LOSS ${pnl:.2f} ***")
            agent_state["positions"] = []


def check_positions(current_price):
    """Check if any open position should be closed"""
    for pos in agent_state["positions"]:
        pnl_pct = (current_price - pos["price"]) / pos["price"]
        if pnl_pct > 0.02:  # +2% take profit
            add_log(f"Position up {pnl_pct:.1%} - will sell next cycle")
        elif pnl_pct < -0.05:  # -5% stop loss
            add_log(f"STOP LOSS triggered ({pnl_pct:.1%}) - selling")
            execute_paper_trade({"action": "SELL", "confidence": 1.0}, current_price)

# ── Wallet 2 State ───────────────────────────────────────
w2_state = {"trades": 0, "wins": 0, "usdc": 0, "active": False}

def wallet2_loop():
    """Mirror trading for Wallet 2 - follows same signals as Wallet 1"""
    from smart_strategy import SmartStrategy
    from multi_trader import get_onchain_price, TOKENS, get_w3
    from web3 import Web3
    USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

    trader2 = get_real_trader2()
    if not trader2:
        add_log("[W2] No Wallet 2 configured")
        return

    w2_state["active"] = True
    strat = SmartStrategy()
    bals = trader2.get_balances()
    w2_state["usdc"] = bals["USDC"]
    add_log(f"[W2] Wallet 2 ready: ${bals['USDC']:.2f} USDC | {bals['ETH']:.4f} ETH")

    cycle = 0
    while agent_state["trading_active"]:
        cycle += 1
        try:
            w3 = get_w3()
            price = get_onchain_price("WETH", w3)
            if not price:
                time.sleep(30)
                continue

            bals = trader2.get_balances()
            w2_state["usdc"] = bals["USDC"]
            usdc = bals["USDC"]
            weth = bals.get("WETH", 0)

            signal = strat.analyze(price, usdc, weth)

            if signal["action"] == "BUY" and signal["confidence"] >= 0.60 and usdc >= 1.0:
                amt = min(signal.get("amount_usdc", 1.0), 2.0)
                add_log(f"[W2] BUY ${amt:.2f} -> WETH @ ${price:.2f}")
                try:
                    result = trader2.swap_token(
                        USDC_ADDR, TOKENS["WETH"]["address"],
                        amt, 6, TOKENS["WETH"]["fee"])
                    if result["success"]:
                        new_bals = trader2.get_balances()
                        bought = new_bals.get("WETH", 0) - weth
                        strat.record_buy(price, amt, max(bought, amt / price))
                        w2_state["usdc"] = new_bals["USDC"]
                        w2_state["trades"] += 1
                        add_log(f"[W2] BOUGHT {bought:.6f} WETH")
                except Exception as e:
                    add_log(f"[W2] Buy error: {str(e)[:60]}")

            elif signal["action"] == "SELL" and signal["confidence"] >= 0.60 and weth > 0.0001:
                sell_pct = signal.get("sell_pct", 0.5)
                sell_amt = weth * sell_pct
                add_log(f"[W2] SELL {sell_amt:.6f} WETH @ ${price:.2f}")
                try:
                    result = trader2.swap_token(
                        TOKENS["WETH"]["address"], USDC_ADDR,
                        sell_amt, 18, TOKENS["WETH"]["fee"])
                    if result["success"]:
                        new_bals = trader2.get_balances()
                        gained = new_bals["USDC"] - usdc
                        w2_state["usdc"] = new_bals["USDC"]
                        w2_state["trades"] += 1
                        w2_state["wins"] += 1
                        add_log(f"[W2] SOLD +${gained:.2f} USDC")
                except Exception as e:
                    add_log(f"[W2] Sell error: {str(e)[:60]}")

            elif cycle % 5 == 0:
                add_log(f"[W2] C{cycle} WETH:${price:.2f} | {signal['reason']}")

            # W2 Gas guardian
            if cycle % 10 == 0:
                try:
                    if bals["ETH"] < 0.0005 and bals.get("WETH", 0) > 0.0005:
                        unwrap = min(bals["WETH"] * 0.5, 0.001)
                        add_log(f"[W2] ⛽ GAS LOW - unwrapping {unwrap:.6f} WETH")
                        weth_addr = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
                        weth_abi = [{"constant":False,"inputs":[{"name":"wad","type":"uint256"}],
                                     "name":"withdraw","outputs":[],"type":"function"}]
                        w3_2 = trader2.w3
                        weth_c = w3_2.eth.contract(address=weth_addr, abi=weth_abi)
                        tx = weth_c.functions.withdraw(int(unwrap * 1e18)).build_transaction({
                            'from': trader2.address,
                            'nonce': w3_2.eth.get_transaction_count(trader2.address),
                            'gas': 50000, 'gasPrice': w3_2.eth.gas_price, 'chainId': 8453
                        })
                        signed = trader2.account.sign_transaction(tx)
                        txh = w3_2.eth.send_raw_transaction(signed.raw_transaction)
                        w3_2.eth.wait_for_transaction_receipt(txh, timeout=30)
                        add_log(f"[W2] ⛽ Unwrapped! Gas refilled")
                except Exception:
                    pass

        except Exception as e:
            add_log(f"[W2] Error: {str(e)[:60]}")

        time.sleep(20)  # W2: 20s cycles, offset from W1's 15s

# ── Flask Routes ─────────────────────────────────────────
@app.route('/')
def index():
    return render_template('control_center.html')

@app.route('/manifest.json')
def manifest():
    return jsonify({
        "name": "Trading Bot",
        "short_name": "TradingBot",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0a0e1a",
        "theme_color": "#0a0e1a",
        "orientation": "portrait",
    })

@app.route('/api/pnl')
def pnl_data():
    """Full P&L data for the P&L windows"""
    wins = [t for t in trade_history if t["type"] == "SELL" and t["usdc"] > 0]
    losses = [t for t in trade_history if t["type"] == "SELL" and t["usdc"] <= 0]
    buys = [t for t in trade_history if t["type"] == "BUY"]
    total_profit = sum(t["usdc"] for t in wins)
    total_loss = sum(t["usdc"] for t in losses)
    return jsonify({
        "trades": trade_history[-100:],
        "snapshots": pnl_snapshots[-200:],
        "wins": len(wins),
        "losses": len(losses),
        "total_profit": round(total_profit, 2),
        "total_loss": round(total_loss, 2),
        "net_pnl": round(total_profit + total_loss, 2),
        "total_buys": len(buys),
        "starting_value": STARTING_VALUE,
    })

@app.route('/profits')
def profits_page():
    return render_template('profits.html')

@app.route('/losses')
def losses_page():
    return render_template('losses.html')

@app.route('/api/ping')
def ping():
    global last_ping
    last_ping = time.time()
    return jsonify({'alive': True})

@app.route('/api/wallet2')
def wallet2_info():
    trader2 = get_real_trader2()
    if not trader2:
        return jsonify({"active": False})
    try:
        bals = trader2.get_balances()
        return jsonify({
            "active": True,
            "address": trader2.address,
            "balances": bals,
            "trades": w2_state["trades"],
            "wins": w2_state["wins"],
        })
    except:
        return jsonify({"active": w2_state["active"], "trades": w2_state["trades"]})

@app.route('/api/wallet')
def wallet_info():
    global last_ping
    last_ping = time.time()
    return jsonify(refresh_wallet_cache())

@app.route('/api/agent')
def agent_info():
    return jsonify(agent_state)

@app.route('/api/config', methods=['POST'])
def save_config():
    try:
        config = request.json
        agent_state['mode'] = config.get('mode', 'paper')
        add_log(f"Config saved: {config.get('mode')} mode, limit ${config.get('spendingLimit', 10)}")
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/trading/start', methods=['POST'])
def start_trading():
    global trading_thread
    if agent_state['trading_active']:
        return jsonify({'success': False, 'error': 'Already running'})
    agent_state['trading_active'] = True
    trading_thread = threading.Thread(target=trading_loop, daemon=True)
    trading_thread.start()
    return jsonify({'success': True})

@app.route('/api/trading/stop', methods=['POST'])
def stop_trading():
    agent_state['trading_active'] = False
    add_log("Stop requested")
    return jsonify({'success': True})

@app.route('/api/shutdown', methods=['POST'])
def shutdown():
    # DISABLED: bot must survive browser refreshes
    add_log("Shutdown blocked - bot stays alive")
    return jsonify({'success': False, 'reason': 'Bot is immortal'})

@app.route('/api/logs')
def get_logs():
    return jsonify({'logs': trade_logs})

@app.route('/api/scanner')
def scanner_info():
    """Live token scanner data for UI"""
    from multi_trader import TOKENS
    tokens = []
    for sym in ["WETH", "BRETT", "AERO", "cbBTC"]:
        info = TOKENS.get(sym, {})
        strat = scanner_strategies.get(sym)
        price = scanner_prices.get(sym, 0)
        avg = 0
        pct = 0
        if strat and len(strat.prices) >= 3:
            avg = sum(strat.prices[-20:]) / len(strat.prices[-20:])
            pct = (price - avg) / avg if avg else 0
        tokens.append({
            "symbol": sym,
            "name": info.get("name", sym),
            "price": price,
            "avg": avg,
            "pct_from_avg": pct,
            "trigger_pct": -0.003,
            "fee_pct": info.get("fee", 0) / 1000000,
            "active": sym == scanner_active_token,
            "held": scanner_balances.get(sym, 0),
        })
    return jsonify({"tokens": tokens})

@app.route('/api/manual_trade', methods=['POST'])
def manual_trade():
    """Manual buy/sell triggered by user"""
    data = request.json
    action = data.get("action")
    symbol = data.get("symbol")
    add_log(f"🖐️ MANUAL {action} {symbol} requested")
    manual_queue.append({"action": action, "symbol": symbol, "time": time.time()})
    return jsonify({"success": True})

# Global scanner state (shared between trading loop and API)
scanner_strategies = {}
scanner_prices = {}
scanner_active_token = None
scanner_balances = {}
manual_queue = []

@app.route('/chart')
def chart_page():
    """Pop-out chart window for dual screen"""
    return render_template('chart.html')

# ── Watchdog ─────────────────────────────────────────────
def watchdog():
    # DISABLED: bot runs forever, doesn't need browser babysitting
    while True:
        time.sleep(3600)  # just sleep, never kill

# ── Main ─────────────────────────────────────────────────
if __name__ == '__main__':
    kill_old_servers()
    PID_FILE.write_text(str(os.getpid()))
    threading.Thread(target=watchdog, daemon=True).start()

    # Auto-start trading on launch
    agent_state['trading_active'] = True
    trading_thread = threading.Thread(target=trading_loop, daemon=True)
    trading_thread.start()

    # Start Wallet 2 mirror trading
    trading_thread2 = threading.Thread(target=wallet2_loop, daemon=True)
    trading_thread2.start()

    print("\n" + "="*60)
    print("       AI TRADING AGENT - CONTROL CENTER")
    print("="*60)
    print(f"PID: {os.getpid()}")
    print("URL: http://localhost:5000")
    print("Phone: http://192.168.1.227:5000")
    print("Trading: AUTO-STARTED")
    print("="*60 + "\n")

    # 0.0.0.0 = accessible from phone/other devices on same WiFi
    app.run(debug=False, host='0.0.0.0', port=5000, use_reloader=False)
