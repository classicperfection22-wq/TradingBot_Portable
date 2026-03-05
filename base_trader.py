# -*- coding: utf-8 -*-
"""
REAL Uniswap V3 Trading on Base Chain
Swaps USDC <-> WETH via Uniswap SwapRouter
"""
from web3 import Web3
from eth_account import Account
import os, time, json, logging
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# Base chain config - multiple RPCs for reliability
BASE_RPCS = [
    os.getenv("BASE_RPC_URL", "https://base-mainnet.g.alchemy.com/v2/mysmV1hjGSBd5inDTSIzP"),
    "https://mainnet.base.org",
    "https://base-mainnet.public.blastapi.io",
    "https://1rpc.io/base",
]
BASE_RPC = BASE_RPCS[0]
CHAIN_ID = 8453
WALLET = os.getenv("WALLET_ADDRESS")
PRIVATE_KEY = os.getenv("WALLET_PRIVATE_KEY")

# Token addresses on Base
USDC = Web3.to_checksum_address("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")

# Uniswap V3 SwapRouter02 on Base
SWAP_ROUTER = Web3.to_checksum_address("0x2626664c2603336E57B271c5C0b26F421741e481")

# ABIs (minimal)
ERC20_ABI = json.loads('[{"constant":true,"inputs":[{"name":"","type":"address"}],'
    '"name":"balanceOf","outputs":[{"name":"","type":"uint256"}],"type":"function"},'
    '{"constant":true,"inputs":[],"name":"decimals","outputs":[{"name":"","type":"uint8"}],"type":"function"},'
    '{"constant":false,"inputs":[{"name":"spender","type":"address"},{"name":"amount","type":"uint256"}],'
    '"name":"approve","outputs":[{"name":"","type":"bool"}],"type":"function"},'
    '{"constant":true,"inputs":[{"name":"owner","type":"address"},{"name":"spender","type":"address"}],'
    '"name":"allowance","outputs":[{"name":"","type":"uint256"}],"type":"function"}]')

# Uniswap V3 SwapRouter exactInputSingle ABI
SWAP_ABI = json.loads('''[{
    "inputs": [{"components": [
        {"name": "tokenIn", "type": "address"},
        {"name": "tokenOut", "type": "address"},
        {"name": "fee", "type": "uint24"},
        {"name": "recipient", "type": "address"},
        {"name": "amountIn", "type": "uint256"},
        {"name": "amountOutMinimum", "type": "uint256"},
        {"name": "sqrtPriceLimitX96", "type": "uint160"}
    ], "name": "params", "type": "tuple"}],
    "name": "exactInputSingle",
    "outputs": [{"name": "amountOut", "type": "uint256"}],
    "stateMutability": "payable",
    "type": "function"
}]''')


class BaseTrader:
    """Execute real swaps on Uniswap V3 (Base chain)"""

    def __init__(self, private_key=None, label=""):
        self._rpc_idx = 0
        self.w3 = Web3(Web3.HTTPProvider(BASE_RPCS[0], request_kwargs={"timeout": 30}))
        pk = private_key or PRIVATE_KEY
        self.account = Account.from_key(pk)
        self.address = self.account.address
        self.router = self.w3.eth.contract(address=SWAP_ROUTER, abi=SWAP_ABI)
        self.usdc = self.w3.eth.contract(address=USDC, abi=ERC20_ABI)
        self.label = label or self.address[:8]
        logger.info(f"BaseTrader ready | {self.label} | wallet={self.address} | chain=Base")

    def _rotate_rpc(self):
        """Switch to next RPC on 429"""
        self._rpc_idx += 1
        rpc = BASE_RPCS[self._rpc_idx % len(BASE_RPCS)]
        self.w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 30}))
        self.router = self.w3.eth.contract(address=SWAP_ROUTER, abi=SWAP_ABI)
        self.usdc = self.w3.eth.contract(address=USDC, abi=ERC20_ABI)
        logger.info(f"Switched RPC: {rpc}")

    def get_balances(self):
        for _ in range(3):
            try:
                eth = float(self.w3.from_wei(self.w3.eth.get_balance(self.address), 'ether'))
                usdc_raw = self.usdc.functions.balanceOf(self.address).call()
                usdc_bal = usdc_raw / 1e6
                # Also check WETH balance
                weth_addr = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
                weth_c = self.w3.eth.contract(address=weth_addr, abi=ERC20_ABI)
                weth_bal = weth_c.functions.balanceOf(self.address).call() / 1e18
                # AERO balance
                aero_addr = Web3.to_checksum_address("0x940181a94A35A4569E4529A3CDfB74e38FD98631")
                aero_c = self.w3.eth.contract(address=aero_addr, abi=ERC20_ABI)
                aero_bal = aero_c.functions.balanceOf(self.address).call() / 1e18
                return {
                    "ETH": eth,
                    "WETH": weth_bal,
                    "USDC": usdc_bal,
                    "AERO": aero_bal,
                    "total_eth": eth + weth_bal,
                }
            except Exception as e:
                if "429" in str(e):
                    self._rotate_rpc()
                    import time; time.sleep(1)
                else:
                    raise
        return {"ETH": 0, "WETH": 0, "USDC": 0, "AERO": 0, "total_eth": 0}

    def approve_usdc(self, amount_usdc):
        """Approve router to spend USDC (one-time per amount)"""
        allowance = self.usdc.functions.allowance(self.address, SWAP_ROUTER).call()
        amount_raw = int(amount_usdc * 1e6)
        if allowance >= amount_raw:
            return None  # already approved
        tx = self.usdc.functions.approve(SWAP_ROUTER, 2**256 - 1).build_transaction({
            'from': self.address,
            'nonce': self.w3.eth.get_transaction_count(self.address),
            'gas': 100000,
            'gasPrice': self.w3.eth.gas_price,
            'chainId': CHAIN_ID
        })
        signed = self.account.sign_transaction(tx)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
        logger.info(f"USDC approved | tx={tx_hash.hex()}")
        return tx_hash.hex()

    def swap_usdc_to_eth(self, amount_usdc):
        """Swap USDC -> WETH on Uniswap V3"""
        amount_in = int(amount_usdc * 1e6)

        # Approve first
        self.approve_usdc(amount_usdc)
        time.sleep(2)

        # 0.5% slippage (amountOutMinimum = 0 for simplicity, but risky)
        # For small amounts this is acceptable
        params = (
            USDC,                    # tokenIn
            WETH,                    # tokenOut
            500,                     # fee tier (0.05%)
            self.address,            # recipient
            amount_in,               # amountIn
            0,                       # amountOutMinimum (accept any)
            0                        # sqrtPriceLimitX96 (no limit)
        )

        tx = self.router.functions.exactInputSingle(params).build_transaction({
            'from': self.address,
            'nonce': self.w3.eth.get_transaction_count(self.address),
            'gas': 300000,
            'gasPrice': self.w3.eth.gas_price,
            'chainId': CHAIN_ID,
            'value': 0
        })
        signed = self.account.sign_transaction(tx)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

        success = receipt['status'] == 1
        gas_used = receipt['gasUsed'] * receipt.get('effectiveGasPrice', self.w3.eth.gas_price) / 1e18
        logger.info(f"SWAP USDC->ETH | ${amount_usdc} | success={success} | gas={gas_used:.6f} ETH | tx={tx_hash.hex()}")

        return {
            "success": success,
            "tx_hash": tx_hash.hex(),
            "amount_in_usdc": amount_usdc,
            "gas_eth": gas_used,
            "side": "BUY_ETH"
        }

    def swap_eth_to_usdc(self, amount_eth):
        """Swap WETH -> USDC on Uniswap V3 (sell ETH)"""
        amount_in = int(amount_eth * 1e18)

        params = (
            WETH,                    # tokenIn
            USDC,                    # tokenOut
            500,                     # fee tier
            self.address,            # recipient
            amount_in,               # amountIn
            0,                       # amountOutMinimum
            0                        # sqrtPriceLimitX96
        )

        tx = self.router.functions.exactInputSingle(params).build_transaction({
            'from': self.address,
            'nonce': self.w3.eth.get_transaction_count(self.address),
            'gas': 300000,
            'gasPrice': self.w3.eth.gas_price,
            'chainId': CHAIN_ID,
            'value': amount_in       # sending ETH
        })
        signed = self.account.sign_transaction(tx)
        tx_hash = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

        success = receipt['status'] == 1
        gas_used = receipt['gasUsed'] * receipt.get('effectiveGasPrice', self.w3.eth.gas_price) / 1e18
        logger.info(f"SWAP ETH->USDC | {amount_eth} ETH | success={success} | tx={tx_hash.hex()}")

        return {
            "success": success,
            "tx_hash": tx_hash.hex(),
            "amount_in_eth": amount_eth,
            "gas_eth": gas_used,
            "side": "SELL_ETH"
        }

    def _get_write_w3(self):
        """Get a reliable Web3 instance for sending transactions"""
        return Web3(Web3.HTTPProvider(BASE_RPCS[0], request_kwargs={"timeout": 30}))

    def swap_token(self, token_in, token_out, amount, decimals_in, fee=3000):
        """Generic swap with retry on RPC failure"""
        token_in = Web3.to_checksum_address(token_in)
        token_out = Web3.to_checksum_address(token_out)
        amount_raw = int(amount * (10 ** decimals_in))

        for attempt in range(3):
            try:
                w3 = self._get_write_w3() if attempt > 0 else self.w3
                router = w3.eth.contract(address=SWAP_ROUTER, abi=SWAP_ABI)

                # Approve token_in if not native ETH
                if token_in.lower() != WETH.lower():
                    token_contract = w3.eth.contract(address=token_in, abi=ERC20_ABI)
                    allowance = token_contract.functions.allowance(self.address, SWAP_ROUTER).call()
                    if allowance < amount_raw:
                        tx = token_contract.functions.approve(SWAP_ROUTER, 2**256 - 1).build_transaction({
                            'from': self.address,
                            'nonce': w3.eth.get_transaction_count(self.address),
                            'gas': 100000,
                            'gasPrice': w3.eth.gas_price,
                            'chainId': CHAIN_ID
                        })
                        signed = self.account.sign_transaction(tx)
                        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
                        w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
                        logger.info(f"Approved {token_in[:10]}... for router")
                        time.sleep(2)
                else:
                    # WETH is ERC-20 too — needs approval, not native ETH value
                    weth_contract = w3.eth.contract(address=WETH, abi=ERC20_ABI)
                    allowance = weth_contract.functions.allowance(self.address, SWAP_ROUTER).call()
                    if allowance < amount_raw:
                        tx = weth_contract.functions.approve(SWAP_ROUTER, 2**256 - 1).build_transaction({
                            'from': self.address,
                            'nonce': w3.eth.get_transaction_count(self.address),
                            'gas': 100000,
                            'gasPrice': w3.eth.gas_price,
                            'chainId': CHAIN_ID
                        })
                        signed = self.account.sign_transaction(tx)
                        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
                        w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
                        logger.info(f"Approved WETH for router")
                        time.sleep(2)

                params = (token_in, token_out, fee, self.address, amount_raw, 0, 0)
                tx = router.functions.exactInputSingle(params).build_transaction({
                    'from': self.address,
                    'nonce': w3.eth.get_transaction_count(self.address),
                    'gas': 350000,
                    'gasPrice': w3.eth.gas_price,
                    'chainId': CHAIN_ID,
                    'value': 0  # Always 0 - we trade ERC-20 tokens, not native ETH
                })
                signed = self.account.sign_transaction(tx)
                tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
                receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

                success = receipt['status'] == 1
                gas_used = receipt['gasUsed'] * receipt.get('effectiveGasPrice', w3.eth.gas_price) / 1e18
                logger.info(f"SWAP {token_in[:8]}...->{token_out[:8]}... | amt={amount} | ok={success} | tx={tx_hash.hex()}")
                return {"success": success, "tx_hash": tx_hash.hex(), "gas_eth": gas_used}

            except Exception as e:
                logger.warning(f"Swap attempt {attempt+1} failed: {str(e)[:80]}")
                if attempt < 2:
                    self._rotate_rpc()
                    time.sleep(2)
                else:
                    raise
