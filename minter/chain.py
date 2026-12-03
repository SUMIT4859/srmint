"""High-performance async EVM RPC client for multi-wallet operations."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from eth_utils.address import to_checksum_address


@dataclass
class GasFees:
    base_fee_per_gas: int
    max_priority_fee_per_gas: int
    max_fee_per_gas: int


@dataclass
class TransactionReceipt:
    transaction_hash: str
    status: int  # 1 for success, 0 for revert
    block_number: int
    gas_used: int
    effective_gas_price: int
    logs: list[dict[str, Any]] = field(default_factory=list)


class ChainClient:
    def __init__(
        self,
        rpc_url: str,
        fallback_rpc_url: str = "",
        sequencer_url: str = "",
        timeout_seconds: float = 8.0,
        extra_rpcs: list[str] | None = None,
    ) -> None:
        self.rpc_url = rpc_url
        self.fallback_rpc_url = fallback_rpc_url
        self.sequencer_url = sequencer_url
        self.timeout_seconds = timeout_seconds
        self.extra_rpcs = [r for r in (extra_rpcs or []) if r]
        self._client: httpx.AsyncClient | None = None
        self._chain_id: int | None = None
        self._eth_price_cache: tuple[float, float] = (0.0, 0.0)  # (price_usd, cached_at_timestamp)

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # HTTP/1.1 parallel connection pool avoids single-socket head-of-line blocking across 15-20 wallets
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                limits=httpx.Limits(max_connections=150, max_keepalive_connections=150, keepalive_expiry=60.0),
                http2=False,
            )
        return self._client

    def get_all_rpc_endpoints(self) -> list[str]:
        endpoints: list[str] = []
        for u in [self.rpc_url, self.fallback_rpc_url] + self.extra_rpcs:
            if u and u not in endpoints:
                endpoints.append(u)
        return endpoints

    async def warmup_all_rpcs(self) -> None:
        """Pre-warm TLS/TCP sockets on Primary, Fallback, and all Extra RPCs concurrently."""
        endpoints = self.get_all_rpc_endpoints()
        client = await self.get_client()

        async def _ping(u: str) -> None:
            try:
                await client.post(
                    u,
                    json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
                    headers={"Content-Type": "application/json"},
                )
            except Exception:
                pass

        await asyncio.gather(*[_ping(u) for u in endpoints], return_exceptions=True)

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self) -> ChainClient:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    @staticmethod
    def _extract_host(url: str) -> str:
        return url.split("//", 1)[-1].split("/", 1)[0]

    @classmethod
    def _check_http_status(cls, resp: Any, url: str, prefix: str = "HTTP") -> None:
        status_code = getattr(resp, "status_code", 200)
        if isinstance(status_code, int):
            if status_code >= 400:
                raise RuntimeError(f"{prefix} {status_code} [{cls._extract_host(url)}]")
        else:
            resp.raise_for_status()

    async def rpc_request(self, method: str, params: list[Any], use_fallback: bool = False) -> Any:
        url = self.fallback_rpc_url if (use_fallback and self.fallback_rpc_url) else self.rpc_url
        payload = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000) % 1000000,
            "method": method,
            "params": params,
        }
        client = await self.get_client()
        try:
            resp = await client.post(url, json=payload, headers={"Content-Type": "application/json"})
            self._check_http_status(resp, url, prefix="RPC HTTP")
            data = resp.json()
            if "error" in data:
                err = data["error"]
                if isinstance(err, dict):
                    msg = err.get("message", str(err))
                    err_data = err.get("data")
                    if err_data:
                        msg = f"{msg} (data: {err_data})"
                else:
                    msg = str(err)
                raise RuntimeError(f"RPC Error [{method}]: {msg}")
            return data.get("result")
        except Exception as e:
            # Try fallback once if distinct fallback endpoint is configured
            if not use_fallback and self.fallback_rpc_url and self.fallback_rpc_url != self.rpc_url:
                return await self.rpc_request(method, params, use_fallback=True)
            raise e

    async def get_chain_id(self) -> int:
        if self._chain_id is not None:
            return self._chain_id
        res = await self.rpc_request("eth_chainId", [])
        self._chain_id = int(res, 16)
        return self._chain_id

    async def get_block_number(self) -> int:
        res = await self.rpc_request("eth_blockNumber", [])
        return int(res, 16)

    async def get_block_timestamp(self) -> int:
        res = await self.rpc_request("eth_getBlockByNumber", ["latest", False])
        if res and "timestamp" in res:
            return int(res["timestamp"], 16)
        return int(time.time())

    async def get_balance(self, address: str) -> int:
        res = await self.rpc_request("eth_getBalance", [to_checksum_address(address), "latest"])
        return int(res, 16)

    async def get_balances_batch(self, addresses: list[str]) -> dict[str, int]:
        tasks = [self.get_balance(addr) for addr in addresses]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        res_dict = {}
        for addr, r in zip(addresses, results):
            if isinstance(r, int):
                res_dict[addr] = r
            else:
                res_dict[addr] = 0
        return res_dict

    async def get_nonce(self, address: str) -> int:
        res = await self.rpc_request("eth_getTransactionCount", [to_checksum_address(address), "pending"])
        return int(res, 16)

    async def get_nonces_batch(self, addresses: list[str]) -> dict[str, int]:
        tasks = [self.get_nonce(addr) for addr in addresses]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        res_dict = {}
        for addr, r in zip(addresses, results):
            if isinstance(r, int):
                res_dict[addr] = r
            else:
                raise RuntimeError(f"Failed to fetch nonce for {addr}: {r}")
        return res_dict

    async def get_eth_price_usd(self) -> float:
        """Fetch live ETH/USD spot price with 60s memory cache and safe offline fallback."""
        now = time.time()
        cached_price, cached_time = self._eth_price_cache
        if cached_price > 0 and (now - cached_time) < 60.0:
            return cached_price

        # Fast public spot price from Coinbase (~30ms)
        try:
            client = await self.get_client()
            resp = await client.get("https://api.coinbase.com/v2/prices/ETH-USD/spot", timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                price = float(data.get("data", {}).get("amount", 0))
                if price > 0:
                    self._eth_price_cache = (price, now)
                    return price
        except Exception:
            pass

        # Fallback to Binance
        try:
            client = await self.get_client()
            resp = await client.get("https://api.binance.com/api/v3/ticker/price?symbol=ETHUSDT", timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                price = float(data.get("price", 0))
                if price > 0:
                    self._eth_price_cache = (price, now)
                    return price
        except Exception:
            pass

        # Safe fallback so gas calculation NEVER breaks or delays
        return 2600.0

    async def get_gas_fees(
        self,
        fee_multiplier: float = 1.25,
        priority_fee_gwei: float = 0.002,
        fast_mode: bool = False,
        custom_gas_usd: float = 0.0,
    ) -> GasFees:
        # Query latest block and fee history
        block_task = self.rpc_request("eth_getBlockByNumber", ["latest", False])
        priority_task = self.rpc_request("eth_maxPriorityFeePerGas", [])

        block, priority_res = await asyncio.gather(block_task, priority_task, return_exceptions=True)

        base_fee = 20_000_000  # 0.02 Gwei fallback (standard Robinhood Chain base fee)
        if isinstance(block, dict) and "baseFeePerGas" in block and block["baseFeePerGas"]:
            base_fee = int(block["baseFeePerGas"], 16)

        rpc_priority = 0
        if isinstance(priority_res, str):
            try:
                rpc_priority = int(priority_res, 16)
            except ValueError:
                rpc_priority = 0

        priority_fee_wei = int(priority_fee_gwei * 1e9)
        chain_id = await self.get_chain_id()

        # Custom Dollar Gas War Mode ($): Calculate aggressive priority fee within user's exact $ budget
        if custom_gas_usd > 0:
            eth_price = await self.get_eth_price_usd()
            est_gas = 150_000
            total_budget_wei = int((custom_gas_usd / eth_price) * 1e18)
            target_max_fee = max(total_budget_wei // est_gas, int(base_fee * 1.25))

            if chain_id == 1:
                headroom = int(base_fee * 1.5)
                if target_max_fee > headroom:
                    max_priority = max(500_000_000, target_max_fee - headroom)
                else:
                    max_priority = max(500_000_000, rpc_priority)
                    target_max_fee = headroom + max_priority
            else:
                headroom = int(base_fee * 2.0)
                if target_max_fee > headroom:
                    max_priority = target_max_fee - headroom
                else:
                    max_priority = max(100_000, int(base_fee * 0.1))
                    target_max_fee = headroom + max_priority

            return GasFees(
                base_fee_per_gas=base_fee,
                max_priority_fee_per_gas=max_priority,
                max_fee_per_gas=target_max_fee,
            )

        effective_mult = fee_multiplier
        if fast_mode:
            if chain_id == 1:
                effective_mult = max(fee_multiplier, 2.5)
                max_priority = max(2_000_000_000, rpc_priority * 3, priority_fee_wei)
            else:
                effective_mult = max(fee_multiplier, 3.0)
                raw_fast_tip = max(100_000_000, int(base_fee * 5), rpc_priority * 5)
                max_priority = min(raw_fast_tip, 2_000_000_000)
        elif chain_id == 1:
            # Ethereum Mainnet (L1): miner tip must not be sub-satoshi to prevent mempool stalling.
            min_eth_tip = 500_000_000  # 0.5 Gwei minimum tip
            if rpc_priority > 0:
                min_eth_tip = max(min_eth_tip, rpc_priority)
            max_priority = max(min_eth_tip, priority_fee_wei)
        else:
            # On L2 chains (Robinhood Chain, Ink), base fee is only ~0.001-0.02 Gwei.
            # If user has an old Ethereum-scale priority fee (> base_fee), clamp it so it doesn't inflate fees by 75x!
            if priority_fee_wei > base_fee:
                max_priority = max(100_000, int(base_fee * 0.1))
            else:
                max_priority = max(100_000, priority_fee_wei)

            if 0 < rpc_priority <= base_fee:
                max_priority = max(max_priority, rpc_priority)

        adjusted_base_fee = int(base_fee * effective_mult)
        max_fee = adjusted_base_fee + max_priority

        return GasFees(
            base_fee_per_gas=base_fee,
            max_priority_fee_per_gas=max_priority,
            max_fee_per_gas=max_fee,
        )

    async def call(
        self,
        to: str,
        data: str,
        from_address: str | None = None,
        value_wei: int = 0,
    ) -> str:
        tx: dict[str, Any] = {"to": to_checksum_address(to), "data": data}
        if from_address:
            tx["from"] = to_checksum_address(from_address)
        if value_wei > 0:
            tx["value"] = hex(value_wei)
        res = await self.rpc_request("eth_call", [tx, "latest"])
        return res

    async def estimate_gas(
        self,
        to: str,
        data: str,
        from_address: str,
        value_wei: int = 0,
        default_gas: int = 120_000,
    ) -> int:
        """Estimate gas with 25% safety headroom, returning `default_gas` if RPC estimate fails."""
        tx: dict[str, Any] = {
            "from": to_checksum_address(from_address),
            "to": to_checksum_address(to),
            "data": data,
        }
        if value_wei > 0:
            tx["value"] = hex(value_wei)
        try:
            est_hex = await self.rpc_request("eth_estimateGas", [tx])
            if isinstance(est_hex, str) and est_hex:
                est = int(est_hex, 16)
                return max(85_000, int(est * 1.25))
        except Exception:
            pass
        return default_gas

    async def broadcast_raw_transaction(self, raw_tx: bytes) -> str:
        hex_data = f"0x{raw_tx.hex()}"

        # Race primary RPC, fallback RPC, and any configured extra RPCs in parallel (Multi-RPC Shotgun Broadcast).
        endpoints = self.get_all_rpc_endpoints()

        if len(endpoints) > 1:
            async def send_to(endpoint_url: str) -> str:
                host = self._extract_host(endpoint_url)
                payload = {
                    "jsonrpc": "2.0",
                    "id": int(time.time() * 1000) % 1000000,
                    "method": "eth_sendRawTransaction",
                    "params": [hex_data],
                }
                client = await self.get_client()
                resp = await client.post(endpoint_url, json=payload, headers={"Content-Type": "application/json"})
                self._check_http_status(resp, endpoint_url, prefix="HTTP")
                data = resp.json()
                if "error" in data:
                    err = data["error"]
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    err_str = msg.lower()
                    if any(k in err_str for k in (
                        "already known", "known transaction", "nonce too low",
                        "transaction already imported", "tx already in pool",
                        "already imported", "replacement transaction underpriced",
                    )):
                        return f"broadcasted ({msg})"
                    raise RuntimeError(f"{msg} [{host}]")
                res = data.get("result")
                if not res:
                    raise RuntimeError(f"Empty result [{host}]")
                return res

            tasks = [asyncio.create_task(send_to(u)) for u in endpoints]
            for t in tasks:
                t.add_done_callback(lambda t_done: t_done.exception() if not t_done.cancelled() else None)

            errors: list[Exception] = []
            for fut in asyncio.as_completed(tasks):
                try:
                    res = await fut
                    if res:
                        # Cancel slower endpoint immediately to keep HTTP sockets clean
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        return res
                except Exception as ex:
                    errors.append(ex)

            # Check if any response was benign (already in mempool)
            for err in errors:
                err_str = str(err).lower()
                if any(k in err_str for k in (
                    "already known", "known transaction", "nonce too low",
                    "transaction already imported", "tx already in pool",
                    "already imported", "replacement transaction underpriced",
                )):
                    return f"broadcasted ({err})"

            if errors:
                # Prefer concrete EVM/balance/gas rejection over generic 429/network timeouts
                for err in errors:
                    el = str(err).lower()
                    if not any(t in el for t in ("http 429", "429", "timeout", "connect")):
                        raise err
                raise errors[0]
            raise RuntimeError("Broadcast failed on all endpoints")

        # Single RPC endpoint fallback
        try:
            res = await self.rpc_request("eth_sendRawTransaction", [hex_data])
            return res
        except Exception as e:
            err_str = str(e).lower()
            if "already known" in err_str or "nonce too low" in err_str:
                # Still consider sent
                return f"broadcasted ({e})"
            raise e

    async def broadcast_batch(self, raw_txs: list[bytes]) -> list[str]:
        """Broadcast transactions from multiple wallets concurrently in parallel!"""
        tasks = [self.broadcast_raw_transaction(raw) for raw in raw_txs]
        return await asyncio.gather(*tasks)

    async def wait_for_receipt(
        self,
        tx_hash: str,
        timeout_seconds: float = 30.0,
        poll_interval: float = 0.15,
    ) -> TransactionReceipt | None:
        start_time = time.time()
        while time.time() - start_time < timeout_seconds:
            try:
                res = await self.rpc_request("eth_getTransactionReceipt", [tx_hash])
                if res and isinstance(res, dict) and res.get("blockNumber") is not None:
                    return TransactionReceipt(
                        transaction_hash=tx_hash,
                        status=int(res.get("status", "0x0"), 16),
                        block_number=int(res.get("blockNumber", "0x0"), 16),
                        gas_used=int(res.get("gasUsed", "0x0"), 16),
                        effective_gas_price=int(res.get("effectiveGasPrice", "0x0"), 16),
                        logs=res.get("logs") or [],
                    )
            except Exception:
                pass
            await asyncio.sleep(poll_interval)
        return None

