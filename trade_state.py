# -*- coding: utf-8 -*-
"""
Trade State Persistence - Survives restarts
Saves positions, entries, price history to JSON
"""
import json, os, time, logging
from pathlib import Path

logger = logging.getLogger(__name__)
STATE_FILE = Path(__file__).parent / "trade_state.json"

DEFAULT_STATE = {
    "entries": [],
    "prices": {},           # {symbol: [prices]}
    "positions": [],
    "total_pnl": 0.0,
    "trades": 0,
    "wins": 0,
    "losses": 0,
    "last_trade_time": 0,
    "updated": 0
}

def save_state(strategy=None, agent=None, active_token=None):
    """Save trade state to disk"""
    try:
        state = {
            "entries": strategy.entries if strategy else [],
            "prices": strategy.prices[-50:] if strategy else [],
            "agent": {
                "trades": agent.get("trades", 0) if agent else 0,
                "wins": agent.get("wins", 0) if agent else 0,
                "losses": agent.get("losses", 0) if agent else 0,
                "uptime": agent.get("uptime", 0) if agent else 0,
            },
            "active_token": active_token,
            "updated": time.time()
        }
        with open(STATE_FILE, 'w') as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        logger.error(f"Failed to save state: {e}")

def load_state() -> dict:
    """Load trade state from disk"""
    try:
        if STATE_FILE.exists():
            with open(STATE_FILE, 'r') as f:
                state = json.load(f)
            age = time.time() - state.get("updated", 0)
            logger.info(f"Loaded state: {state['trades']} trades, "
                       f"{len(state.get('entries',[]))} entries, "
                       f"age={age/3600:.1f}h")
            return state
    except Exception as e:
        logger.error(f"Failed to load state: {e}")
    return DEFAULT_STATE.copy()
