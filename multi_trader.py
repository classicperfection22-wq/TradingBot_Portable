# -*- coding: utf-8 -*-
"""
Multi-token trader for Base chain
Supports USDC <-> any token via Uniswap V3
Gets prices directly from chain (no slow API)
"""
from web3 import Web3
import os, json, logging, time

logger = logging.getLogger(__name__)

# Multiple RPCs - rotate on 429 errors
BASE_RPCS = [
    os.getenv("BASE_RPC_URL", "https://base-mainnet.g.alchemy.com/v2/mysmV1hjGSBd5inDTSIzP"),
    "https://mainnet.base.org",
    "https://base-mainnet.public.blastapi.io",
    "https://1rpc.io/base",
]
BASE_RPC = BASE_RPCS[0]
_rpc_index = 0
CHAIN_ID = 8453

def get_w3():
    """Get Web3 instance, rotating RPC on failures"""
    global _rpc_index
    rpc = BASE_RPCS[_rpc_index % len(BASE_RPCS)]
    return Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 15}))

def rotate_rpc():
    """Switch to next RPC after a 429"""
    global _rpc_index
    _rpc_index += 1
    rpc = BASE_RPCS[_rpc_index % len(BASE_RPCS)]
    logger.info(f"Switched to RPC: {rpc}")
    return rpc

# Token registry on Base - top 4 by liquidity+volatility
# Kept small to avoid RPC rate limits on free tier
TOKENS = {
    "WETH": {
        "address": "0x4200000000000000000000000000000000000006",
        "decimals": 18,
        "fee": 500,        # 0.05% pool - $62M liquidity
        "name": "Wrapped ETH"
    },
    "AERO": {
        "address": "0x940181a94A35A4569E4529A3CDfB74e38FD98631",
        "decimals": 18,
        "fee": 3000,       # 0.3% pool
        "name": "Aerodrome"
    },
    "cbBTC": {
        "address": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf",
        "decimals": 8,
        "fee": 500,        # 0.05% pool - $10M liquidity, Bitcoin
        "name": "Bitcoin"
    },
    "BRETT": {
        "address": "0x532f27101965dd16442E59d40670FaF5eBB142E4",
        "decimals": 18,
        "fee": 3000,       # 0.3% pool - Base meme coin, high volatility
        "name": "Brett"
    },
}

USDC_ADDR = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
SWAP_ROUTER = "0x2626664c2603336E57B271c5C0b26F421741e481"

# Uniswap V3 Quoter V2 - gets exact prices without executing
QUOTER_V2 = "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a"

QUOTER_ABI = json.loads('''[{
    "inputs": [{"components": [
        {"name": "tokenIn", "type": "address"},
        {"name": "tokenOut", "type": "address"},
        {"name": "amountIn", "type": "uint256"},
        {"name": "fee", "type": "uint24"},
        {"name": "sqrtPriceLimitX96", "type": "uint160"}
    ], "name": "params", "type": "tuple"}],
    "name": "quoteExactInputSingle",
    "outputs": [
        {"name": "amountOut", "type": "uint256"},
        {"name": "sqrtPriceX96After", "type": "uint160"},
        {"name": "initializedTicksCrossed", "type": "uint32"},
        {"name": "gasEstimate", "type": "uint256"}
    ],
    "stateMutability": "nonpayable",
    "type": "function"
}]''')


def get_onchain_price(token_symbol, w3=None):
    """Get REAL price from Uniswap V3 - retries with different RPCs on 429"""
    token = TOKENS.get(token_symbol)
    if not token:
        return None

    for attempt in range(3):
        try:
            if w3 is None or attempt > 0:
                w3 = get_w3()

            quoter = w3.eth.contract(
                address=Web3.to_checksum_address(QUOTER_V2),
                abi=QUOTER_ABI
            )

            usdc = Web3.to_checksum_address(USDC_ADDR)
            token_addr = Web3.to_checksum_address(token["address"])

            amount_in = 1 * (10 ** 6)  # 1 USDC
            params = (usdc, token_addr, amount_in, token["fee"], 0)
            result = quoter.functions.quoteExactInputSingle(params).call()
            amount_out = result[0] / (10 ** token["decimals"])
            price = 1.0 / amount_out if amount_out > 0 else None
            return price
        except Exception as e:
            err = str(e)
            if "429" in err or "Too Many" in err:
                rotate_rpc()
                w3 = None
                import time as _t; _t.sleep(1)
                continue
            logger.warning(f"Quote failed for {token_symbol}: {e}")
            return None
    return None


def get_all_prices(w3=None):
    """Get prices for all tracked tokens"""
    if w3 is None:
        w3 = Web3(Web3.HTTPProvider(BASE_RPC, request_kwargs={"timeout": 15}))
    prices = {}
    for symbol in TOKENS:
        p = get_onchain_price(symbol, w3)
        if p:
            prices[symbol] = p
    return prices


def scan_market(w3=None):
    """Scan all tokens for best dip opportunities.
    Small delay between quotes to avoid RPC rate limits."""
    import time as _time
    if w3 is None:
        w3 = Web3(Web3.HTTPProvider(BASE_RPC, request_kwargs={"timeout": 15}))

    results = []
    for symbol, token in TOKENS.items():
        try:
            price = get_onchain_price(symbol, w3)
            if price and price > 0:
                results.append({
                    "symbol": symbol,
                    "price": price,
                    "fee_pct": token["fee"] / 1000000,
                    "name": token["name"],
                    "address": token["address"],
                    "decimals": token["decimals"],
                    "fee": token["fee"],
                })
            _time.sleep(2)  # avoid 429s on free RPC
        except Exception as e:
            logger.warning(f"Scan failed for {symbol}: {e}")

    return results
