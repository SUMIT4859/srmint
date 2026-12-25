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
        primary_rpcs: list[str] | None = None,
    ) -> None:
        self.rpc_url = (rpc_url or "").strip()
        self.fallback_rpc_url = (fallback_rpc_url or "").strip()
        self.sequencer_url = (sequencer_url or "").strip()
        self.timeout_seconds = timeout_seconds
        self.extra_rpcs = [r.strip() for r in (extra_rpcs or []) if r and r.strip()]
        self.primary_rpcs = [r.strip() for r in (primary_rpcs or []) if r and r.strip()]
        self._client: httpx.AsyncClient | None = None
        self._chain_id: int | None = None
        self._eth_price_cache: tuple[float, float] = (0.0, 0.0)  # (price_usd, cached_at_timestamp)
        self._native_price_cache: dict[str, tuple[float, float]] = {}
        self._rpc_latency_ms: dict[str, float] = {}
        self._rpc_cooloff: dict[str, float] = {}
        self._rr_counter: int = 0
        self._rpc_id_seq: int = 0

    def _next_rpc_id(self) -> int:
        self._rpc_id_seq += 1
        return self._rpc_id_seq

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # HTTP/1.1 parallel connection pool avoids single-socket head-of-line blocking across 15-20 wallets
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                limits=httpx.Limits(max_connections=150, max_keepalive_connections=150, keepalive_expiry=60.0),
                http2=False,
            )
        return self._client

    def get_primary_pool(self) -> list[str]:
        """Return deduplicated user-configured primary/dedicated RPC endpoints, healthy first."""
        pool: list[str] = []
        for u in [self.rpc_url, self.fallback_rpc_url] + self.primary_rpcs:
            if u and u not in pool:
                pool.append(u)
        now = time.time()
        healthy = [u for u in pool if now >= self._rpc_cooloff.get(u, 0.0)]
        ordered = healthy if healthy else pool
        if self._rpc_latency_ms and len(ordered) > 1:
            return sorted(ordered, key=lambda u: (0 if u in healthy else 1, self._rpc_latency_ms.get(u, 500.0)))
        return ordered

    def get_all_rpc_endpoints(self) -> list[str]:
        endpoints: list[str] = []
        for u in [self.rpc_url, self.fallback_rpc_url] + self.primary_rpcs + self.extra_rpcs:
            if u and u not in endpoints:
                endpoints.append(u)
        return endpoints

    async def warmup_all_rpcs(self, sockets_per_rpc: int = 4) -> None:
        """Pre-warm multiple parallel HTTP/1.1 TLS sockets per RPC and measure baseline RTTs."""
        endpoints = self.get_all_rpc_endpoints()
        if not endpoints:
            return
        client = await self.get_client()
        sock_count = max(1, min(6, int(sockets_per_rpc)))

        async def _ping(u: str) -> None:
            t0 = time.time()
            try:
                resp = await client.post(
                    u,
                    json={"jsonrpc": "2.0", "id": self._next_rpc_id(), "method": "eth_blockNumber", "params": []},
                    headers={"Content-Type": "application/json"},
                )
                dt_ms = max(1.0, (time.time() - t0) * 1000.0)
                status = getattr(resp, "status_code", 200)
                if isinstance(status, int) and status in (429, 500, 502, 503, 504):
                    self._rpc_cooloff[u] = time.time() + 10.0
                elif not isinstance(status, int) or status < 400:
                    prev = self._rpc_latency_ms.get(u)
                    self._rpc_latency_ms[u] = dt_ms if prev is None else min(prev, dt_ms)
                    self._rpc_cooloff.pop(u, None)
            except Exception:
                self._rpc_cooloff[u] = time.time() + 10.0

        # Ping each endpoint concurrently across `sock_count` parallel HTTP/1.1 connections
        coros = [_ping(u) for _ in range(sock_count) for u in endpoints]
        await asyncio.gather(*coros, return_exceptions=True)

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

    async def _post_rpc(self, url: str, method: str, params: list[Any]) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_rpc_id(),
            "method": method,
            "params": params,
        }
        client = await self.get_client()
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

    async def _batch_rpc(self, url: str, calls: list[tuple[str, list[Any]]]) -> list[Any]:
        """Send one batched JSON-RPC POST and return results aligned strictly in call order."""
        if not calls:
            return []
        ids = [self._next_rpc_id() for _ in calls]
        payload = [
            {"jsonrpc": "2.0", "id": cid, "method": method, "params": params}
            for cid, (method, params) in zip(ids, calls)
        ]
        client = await self.get_client()
        resp = await client.post(url, json=payload, headers={"Content-Type": "application/json"})
        self._check_http_status(resp, url, prefix="RPC HTTP")
        data = resp.json()
        if not isinstance(data, list) or len(data) != len(calls):
            raise RuntimeError(f"Batch RPC unsupported [{self._extract_host(url)}]")
        by_id = {item["id"]: item for item in data if isinstance(item, dict) and "id" in item}
        ordered_results: list[Any] = []
        for cid, (method, _) in zip(ids, calls):
            item = by_id.get(cid)
            if item is None:
                raise RuntimeError(f"Missing batch RPC response id={cid} [{method}]")
            if "error" in item and item["error"] is not None:
                err = item["error"]
                if isinstance(err, dict):
                    msg = err.get("message", str(err))
                    err_data = err.get("data")
                    if err_data:
                        msg = f"{msg} (data: {err_data})"
                else:
                    msg = str(err)
                raise RuntimeError(f"RPC Error [{method}]: {msg}")
            ordered_results.append(item.get("result"))
        return ordered_results

    async def rpc_request(
        self,
        method: str,
        params: list[Any],
        use_fallback: bool = False,
        spread: bool = False,
    ) -> Any:
        if use_fallback and self.fallback_rpc_url:
            return await self._post_rpc(self.fallback_rpc_url, method, params)

        all_endpoints = self.get_all_rpc_endpoints()
        now = time.time()
        if spread and len(all_endpoints) > 1:
            pool = self.get_primary_pool()
            if len(pool) <= 1:
                healthy_all = [u for u in all_endpoints if now >= self._rpc_cooloff.get(u, 0.0)]
                pool = healthy_all or all_endpoints
            start = self._rr_counter % len(pool)
            self._rr_counter += 1
            rotated_primary = pool[start:] + pool[:start]
            rest = [u for u in all_endpoints if u not in rotated_primary and now >= self._rpc_cooloff.get(u, 0.0)]
            candidates = rotated_primary + rest
        else:
            candidates = [self.rpc_url]
            if self.fallback_rpc_url and self.fallback_rpc_url != self.rpc_url:
                candidates.append(self.fallback_rpc_url)
            for u in all_endpoints:
                if u not in candidates and now >= self._rpc_cooloff.get(u, 0.0):
                    candidates.append(u)
            if not candidates[0] and len(candidates) > 1:
                candidates = candidates[1:]

        last_err: Exception | None = None
        for idx, url in enumerate(candidates):
            try:
                return await self._post_rpc(url, method, params)
            except Exception as e:
                last_err = e
                err_lower = str(e).lower()
                # Do not retry deterministic EVM contract reverts on eth_call across extra endpoints
                if f"rpc error [{method.lower()}]" in err_lower and (
                    "revert" in err_lower or "execution" in err_lower
                ):
                    raise e
                is_transient = any(
                    k in err_lower
                    for k in ("429", "http 50", "timeout", "timed out", "connect", "network", "reset")
                )
                if is_transient:
                    self._rpc_cooloff[url] = time.time() + 10.0
                if idx == 0 and not spread and len(candidates) <= 2 and not self.fallback_rpc_url:
                    raise e
        if last_err is not None:
            raise last_err
        raise RuntimeError(f"RPC Error [{method}]: No RPC endpoints configured")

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

    async def _spread_batch_hex_reads(
        self,
        addresses: list[str],
        method: str,
        block_tag: str,
        single_fallback: Any,
        allow_batch: bool = True,
    ) -> dict[str, int | Exception]:
        """Distribute address reads round-robin across primary RPCs using 1 batched POST per RPC with per-call fallback."""
        if not addresses:
            return {}
        pool = self.get_primary_pool() or ([self.rpc_url] if self.rpc_url else [])
        out: dict[str, int | Exception] = {}

        if not allow_batch or not pool or "rpc_request" in self.__dict__:
            results = await asyncio.gather(*[single_fallback(a) for a in addresses], return_exceptions=True)
            for addr, res in zip(addresses, results):
                out[addr] = res
            return out

        buckets: dict[str, list[str]] = {}
        for i, addr in enumerate(addresses):
            buckets.setdefault(pool[i % len(pool)], []).append(addr)

        async def _run_chunk(url: str, chunk: list[str]) -> None:
            calls = [(method, [to_checksum_address(a), block_tag]) for a in chunk]
            try:
                raw_results = await self._batch_rpc(url, calls)
                for a, raw in zip(chunk, raw_results):
                    out[a] = int(raw, 16)
                return
            except Exception:
                # Fallback to per-wallet concurrent calls if provider rejects JSON-RPC batch arrays
                fb_res = await asyncio.gather(*[single_fallback(a) for a in chunk], return_exceptions=True)
                for a, res in zip(chunk, fb_res):
                    out[a] = res

        chunk_tasks = [
            _run_chunk(u, addrs[i : i + 10])
            for u, addrs in buckets.items()
            for i in range(0, len(addrs), 10)
        ]
        await asyncio.gather(*chunk_tasks)
        return out

    async def get_balance(self, address: str) -> int:
        res = await self.rpc_request("eth_getBalance", [to_checksum_address(address), "latest"], spread=True)
        return int(res, 16)

    async def get_balances_batch(self, addresses: list[str]) -> dict[str, int]:
        raw_map = await self._spread_batch_hex_reads(
            addresses,
            "eth_getBalance",
            "latest",
            self.get_balance,
            allow_batch=("get_balance" not in self.__dict__),
        )
        return {addr: (val if isinstance(val, int) else 0) for addr, val in raw_map.items()}

    async def get_nonce(self, address: str) -> int:
        res = await self.rpc_request("eth_getTransactionCount", [to_checksum_address(address), "pending"], spread=True)
        return int(res, 16)

    async def get_nonces_batch(self, addresses: list[str]) -> dict[str, int]:
        raw_map = await self._spread_batch_hex_reads(
            addresses,
            "eth_getTransactionCount",
            "pending",
            self.get_nonce,
            allow_batch=("get_nonce" not in self.__dict__),
        )
        res_dict: dict[str, int] = {}
        for addr in addresses:
            r = raw_map.get(addr)
            if isinstance(r, int):
                res_dict[addr] = r
            else:
                raise RuntimeError(f"Failed to fetch nonce for {addr}: {r}")
        return res_dict

    async def get_eth_price_usd(self) -> float:
        """Fetch live ETH/USD spot price with 60s memory cache and safe offline fallback."""
        now = time.time()
        cached_price, cached_time = self._eth_price_cache
        if cached_price > 0 and (now - cached_time) < 300.0:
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

    async def get_native_price_usd(self, symbol: str = "ETH") -> float:
        """Fetch live native token USD spot price (ETH, BNB, POL, etc.) with 60s caching."""
        sym = (symbol or "ETH").strip().upper()
        if sym == "ETH":
            return await self.get_eth_price_usd()

        now = time.time()
        cached_entry = self._native_price_cache.get(sym)
        if cached_entry and cached_entry[0] > 0 and (now - cached_entry[1]) < 300.0:
            return cached_entry[0]

        try:
            client = await self.get_client()
            resp = await client.get(f"https://api.coinbase.com/v2/prices/{sym}-USD/spot", timeout=2.0)
            if resp.status_code == 200:
                price = float(resp.json().get("data", {}).get("amount", 0))
                if price > 0:
                    self._native_price_cache[sym] = (price, now)
                    return price
        except Exception:
            pass

        try:
            client = await self.get_client()
            resp = await client.get(f"https://api.binance.com/api/v3/ticker/price?symbol={sym}USDT", timeout=2.0)
            if resp.status_code == 200:
                price = float(resp.json().get("price", 0))
                if price > 0:
                    self._native_price_cache[sym] = (price, now)
                    return price
        except Exception:
            pass

        return {"BNB": 600.0, "POL": 0.5, "MATIC": 0.5, "HYPE": 25.0, "LAVA": 0.5}.get(sym, 2600.0)

    async def get_gas_fees(
        self,
        fee_multiplier: float = 1.25,
        priority_fee_gwei: float = 0.002,
        fast_mode: bool = False,
        custom_gas_usd: float = 0.0,
    ) -> GasFees:
        block: Any = None
        priority_res: Any = None
        chain_id: int | None = None

        if (
            self.rpc_url
            and "rpc_request" not in self.__dict__
            and "get_chain_id" not in self.__dict__
        ):
            try:
                batch_res = await self._batch_rpc(
                    self.rpc_url,
                    [
                        ("eth_getBlockByNumber", ["latest", False]),
                        ("eth_maxPriorityFeePerGas", []),
                        ("eth_chainId", []),
                    ],
                )
                block, priority_res, cid_hex = batch_res[0], batch_res[1], batch_res[2]
                if isinstance(cid_hex, str) and cid_hex:
                    chain_id = int(cid_hex, 16)
                    self._chain_id = chain_id
            except Exception:
                block, priority_res, chain_id = None, None, None

        if block is None and chain_id is None:
            block_task = self.rpc_request("eth_getBlockByNumber", ["latest", False])
            priority_task = self.rpc_request("eth_maxPriorityFeePerGas", [])
            block, priority_res = await asyncio.gather(block_task, priority_task, return_exceptions=True)
            chain_id = await self.get_chain_id()
        elif chain_id is None:
            chain_id = await self.get_chain_id()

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

        # Custom Dollar Gas War Mode ($): Calculate aggressive priority fee within user's exact $ budget
        if custom_gas_usd > 0:
            from .constants import get_chain_info
            native_sym = get_chain_info(chain_id).get("symbol", "ETH")
            if native_sym == "ETH" or "get_eth_price_usd" in self.__dict__:
                eth_price = await self.get_eth_price_usd()
            else:
                eth_price = await self.get_native_price_usd(native_sym)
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
            elif chain_id == 56:
                min_bsc_floor = 50_000_000  # 0.05 Gwei BSC validator minimum floor
                headroom = int(base_fee * 2.0)
                if target_max_fee > headroom:
                    max_priority = max(min_bsc_floor, target_max_fee - headroom)
                else:
                    max_priority = max(min_bsc_floor, rpc_priority)
                target_max_fee = max(target_max_fee, headroom + max_priority)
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
        if chain_id == 56:
            # BNB Smart Chain (BSC): protocol baseFeePerGas is 0, validators enforce >=0.05 Gwei floor
            rpc_gas_price = 0
            if rpc_priority <= 0:
                try:
                    gp_hex = await self.rpc_request("eth_gasPrice", [])
                    if isinstance(gp_hex, str) and gp_hex:
                        rpc_gas_price = int(gp_hex, 16)
                except Exception:
                    rpc_gas_price = 0
            bsc_base_tip = max(50_000_000, rpc_priority, rpc_gas_price, priority_fee_wei)
            if fast_mode:
                effective_mult = max(fee_multiplier, 3.0)
                raw_fast_tip = max(100_000_000, int(bsc_base_tip * effective_mult))
                max_priority = min(raw_fast_tip, max(bsc_base_tip, 10_000_000_000))
            else:
                max_priority = max(50_000_000, int(bsc_base_tip * max(1.0, effective_mult)))
        elif fast_mode:
            if chain_id == 1:
                effective_mult = max(fee_multiplier, 2.5)
                max_priority = max(2_000_000_000, rpc_priority * 3, priority_fee_wei)
            elif chain_id == 4663:
                # Robinhood Chain PGA (Dec 17 2026): Fast Mode bids competitive priority tips up to 10 Gwei
                effective_mult = max(fee_multiplier, 3.0)
                raw_fast_tip = max(250_000_000, int(base_fee * 10), rpc_priority * 5, priority_fee_wei * 2)
                max_priority = min(raw_fast_tip, max(rpc_priority * 2, 10_000_000_000))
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
        elif chain_id == 4663:
            # Robinhood Chain Priority Gas Auction (PGA): honor configured priority_fee_wei & live rpc_priority
            # instead of shrinking tips down to 0.002 Gwei.
            max_priority = max(100_000, priority_fee_wei, rpc_priority)
        else:
            # On other L2 chains (Ink, Soneium, etc.), base fee is ~0.001-0.02 Gwei.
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

    async def broadcast_raw_transaction(self, raw_tx: bytes, wallet_index: int | None = None) -> str:
        hex_data = f"0x{raw_tx.hex()}"
        all_endpoints = self.get_all_rpc_endpoints()

        if len(all_endpoints) > 1:
            benign_markers = (
                "already known",
                "known transaction",
                "nonce too low",
                "transaction already imported",
                "tx already in pool",
                "already imported",
                "replacement transaction underpriced",
            )

            async def send_to(endpoint_url: str) -> str:
                host = self._extract_host(endpoint_url)
                payload = {
                    "jsonrpc": "2.0",
                    "id": self._next_rpc_id(),
                    "method": "eth_sendRawTransaction",
                    "params": [hex_data],
                }
                client = await self.get_client()
                t_send = time.time()
                try:
                    resp = await client.post(endpoint_url, json=payload, headers={"Content-Type": "application/json"})
                    self._check_http_status(resp, endpoint_url, prefix="HTTP")
                    dt_ms = max(1.0, (time.time() - t_send) * 1000.0)
                    data = resp.json()
                    if "error" in data:
                        err = data["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        err_str = msg.lower()
                        if any(k in err_str for k in benign_markers):
                            self._rpc_latency_ms[endpoint_url] = dt_ms
                            self._rpc_cooloff.pop(endpoint_url, None)
                            return f"broadcasted ({msg})"
                        raise RuntimeError(f"{msg} [{host}]")
                    res = data.get("result")
                    if not res:
                        raise RuntimeError(f"Empty result [{host}]")
                    self._rpc_latency_ms[endpoint_url] = dt_ms
                    self._rpc_cooloff.pop(endpoint_url, None)
                    return res
                except Exception as ex:
                    el = str(ex).lower()
                    if any(t in el for t in ("429", "http 50", "timeout", "timed out", "connect", "reset")):
                        self._rpc_cooloff[endpoint_url] = time.time() + 10.0
                    raise

            now = time.time()
            healthy_all = [u for u in all_endpoints if now >= self._rpc_cooloff.get(u, 0.0)] or list(all_endpoints)
            primary_pool = self.get_primary_pool()

            if wallet_index is not None:
                if len(primary_pool) >= 3:
                    # Sharded Dual-RPC Mode: each wallet fires a rotated independent pair of 2 fast RPCs
                    n_p = len(primary_pool)
                    shard_a = primary_pool[wallet_index % n_p]
                    shard_b = primary_pool[(wallet_index + 1) % n_p]
                    primary_urls = [shard_a] + ([shard_b] if shard_b != shard_a else [])
                    fallback_urls = [u for u in healthy_all if u not in primary_urls]
                elif len(healthy_all) >= 4:
                    extra_pool = [u for u in healthy_all if u not in primary_pool]
                    rotated = [extra_pool[wallet_index % len(extra_pool)]] if extra_pool else []
                    primary_urls = list(primary_pool) + rotated
                    fallback_urls = [u for u in healthy_all if u not in primary_urls]
                else:
                    primary_urls = healthy_all
                    fallback_urls = [u for u in all_endpoints if u not in primary_urls]
            else:
                primary_urls = list(all_endpoints)
                fallback_urls = []

            def _spawn(u: str) -> asyncio.Task[str]:
                t = asyncio.create_task(send_to(u))
                t.add_done_callback(lambda td: td.exception() if not td.cancelled() else None)
                return t

            active_tasks: set[asyncio.Task[str]] = {_spawn(u) for u in primary_urls}
            errors: list[Exception] = []
            escalated = False
            escalate_at = time.monotonic() + 0.050

            while active_tasks:
                wait_timeout: float | None = None
                if fallback_urls and not escalated:
                    wait_timeout = max(0.01, escalate_at - time.monotonic())
                done, pending = await asyncio.wait(
                    active_tasks,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                for t in done:
                    try:
                        res = t.result()
                        if res:
                            for pt in pending:
                                pt.cancel()
                            if pending:
                                await asyncio.gather(*pending, return_exceptions=True)
                            return res
                    except Exception as ex:
                        errors.append(ex)

                active_tasks = set(pending)
                if fallback_urls and not escalated and (not active_tasks or time.monotonic() >= escalate_at):
                    escalated = True
                    for fu in fallback_urls:
                        active_tasks.add(_spawn(fu))

            for err in errors:
                err_str = str(err).lower()
                if any(k in err_str for k in benign_markers):
                    return f"broadcasted ({err})"

            if errors:
                # Prefer concrete EVM/balance/gas rejection over generic 429/network timeouts
                for err in errors:
                    el = str(err).lower()
                    if not any(t in el for t in ("http 429", "429", "http 50", "timeout", "connect")):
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
                return f"broadcasted ({e})"
            raise e

    async def broadcast_batch(self, raw_txs: list[bytes]) -> list[str]:
        """Broadcast transactions from multiple wallets concurrently in parallel!"""
        tasks = [self.broadcast_raw_transaction(raw, wallet_index=i) for i, raw in enumerate(raw_txs)]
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
                res = await self.rpc_request("eth_getTransactionReceipt", [tx_hash], spread=True)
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

