"""High-speed multi-wallet minting engine with pre-signing and parallel broadcast."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from eth_utils.address import is_address, to_checksum_address

from .chain import ChainClient, GasFees
from .client import CollectionInfo, DropStage, MintAction, OpenSeaClient
from .config import AppConfig
from .constants import (
    GET_PUBLIC_DROP_SELECTOR,
    GRAPHQL_URL,
    OPENSEA_SEADROP_ADDRESS,
    decode_seadrop_error,
    get_chain_info,
    get_fee_recipient,
    get_tx_explorer_url,
)
from .seadrop import (
    MintedTokenTransfer,
    decode_get_public_drop,
    encode_erc721_transfer_from,
    encode_erc1155_safe_transfer_from,
    encode_get_public_drop,
    encode_public_mint,
    extract_minted_tokens_from_logs,
)
from .seaport import (
    decode_bool_result,
    encode_is_approved_for_all,
    encode_set_approval_for_all,
    resolve_conduit_operator,
)
from .wallet import WalletAccount


@dataclass
class WalletMintResult:
    wallet: WalletAccount
    quantity: int
    tx_hash: str = ""
    status: str = "PENDING"  # SUCCESS, REVERTED, PENDING, FAILED, CANCELLED_PRICE_CHANGED
    error_message: str = ""
    gas_used: int = 0
    explorer_url: str = ""
    broadcast_time_ms: int = 0
    calldata_time_ms: int = 0
    confirm_time_seconds: float = 0.0
    total_time_seconds: float = 0.0
    transfer_to: str = ""
    transfer_status: str = ""  # SENT, NOT_ABLE_TO_SEND, SKIPPED_SAME_WALLET
    transfer_tx_hashes: list[str] = field(default_factory=list)
    transfer_error: str = ""
    minted_tokens: list[Any] = field(default_factory=list)
    os_attempts: int = 0
    os_last_status: str = ""
    os_ip: str = ""
    os_429s: int = 0
    os_timeouts: int = 0
    os_not_started: int = 0
    os_hedged: bool = False
    os_cached: bool = False
    prefetched_at_offset_s: float | None = None
    os_ttfb_ms: int = 0
    os_queue_ms: int = 0
    sell_records: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class AutoSellItem:
    wallet_address: str
    wallet_label: str
    contract: str
    standard: str
    token_id: int
    status: str  # "SOLD", "SKIPPED", "FAILED"
    price_unit: float = 0.0
    currency: str = "WETH"
    usd_price: float = 0.0
    tx_hash: str = ""
    explorer_url: str = ""
    error: str = ""


@dataclass
class AutoSellSummary:
    requested_count: int  # -1 means ALL
    target_count: int
    total_minted_units: int
    sold_count: int = 0
    kept_count: int = 0
    mode: str = "multi_wallet"  # "consolidated_1_wallet" or "multi_wallet"
    seller_address: str = ""
    totals_by_currency: dict[str, float] = field(default_factory=dict)
    total_usd: float = 0.0
    stop_reason: str = ""
    items: list[AutoSellItem] = field(default_factory=list)


@dataclass
class _SellUnit:
    wallet: WalletAccount
    contract: str
    standard: str
    token_id: int
    mint_result: WalletMintResult | None
    orig_index: int


class NonceTracker:
    """Thread/coroutine-safe nonce reservation to prevent collisions across concurrent drops."""

    _lock = asyncio.Lock()
    _reserved: dict[tuple[int, str], int] = {}
    _active_counts: dict[tuple[int, str], int] = {}

    @classmethod
    async def get_and_reserve_nonces(
        cls,
        chain_client: ChainClient,
        chain_id: int,
        addresses: list[str],
    ) -> dict[str, int]:
        async with cls._lock:
            on_chain_nonces = await chain_client.get_nonces_batch(addresses)
            assigned_nonces: dict[str, int] = {}
            for addr in addresses:
                key = (chain_id, addr.lower())
                base_on_chain = on_chain_nonces.get(addr, 0)
                current_reserved = cls._reserved.get(key, base_on_chain)
                assigned_nonce = max(base_on_chain, current_reserved)
                assigned_nonces[addr] = assigned_nonce
                cls._reserved[key] = assigned_nonce + 1
                cls._active_counts[key] = cls._active_counts.get(key, 0) + 1
            return assigned_nonces

    @classmethod
    async def release_nonces(
        cls,
        chain_id: int,
        addresses: list[str],
        broadcasted: bool = True,
    ) -> None:
        async with cls._lock:
            for addr in addresses:
                key = (chain_id, addr.lower())
                if key in cls._active_counts:
                    cls._active_counts[key] -= 1
                    if cls._active_counts[key] <= 0:
                        cls._active_counts.pop(key, None)
                        cls._reserved.pop(key, None)
                    elif not broadcasted:
                        if key in cls._reserved:
                            cls._reserved[key] = max(0, cls._reserved[key] - 1)

    @classmethod
    def reset(cls) -> None:
        cls._reserved.clear()
        cls._active_counts.clear()


class MintEngine:
    def __init__(self, config: AppConfig, chain: ChainClient, opensea: OpenSeaClient) -> None:
        self.config = config
        self.chain = chain
        self.opensea = opensea
        if self.opensea and not getattr(self.opensea, "api_key", "") and getattr(config, "opensea_api_key", ""):
            self.opensea.api_key = config.opensea_api_key
        self._cancel_requested = False
        self.last_sell_summary: AutoSellSummary | None = None

    @staticmethod
    async def _send_raw_sharded(chain: Any, raw_tx: bytes, wallet_index: int) -> str:
        """Call broadcast_raw_transaction with wallet_index when supported, else 1-arg fallback."""
        try:
            return await chain.broadcast_raw_transaction(raw_tx, wallet_index=wallet_index)
        except TypeError as te:
            if "wallet_index" not in str(te):
                raise
            return await chain.broadcast_raw_transaction(raw_tx)

    def cancel(self) -> None:
        self._cancel_requested = True

    async def get_onchain_seadrop_price(self, chain: ChainClient, contract_address: str) -> int | None:
        """Query SeaDrop smart contract on-chain to read the official public mint price."""
        from eth_abi import decode
        try:
            checksummed = to_checksum_address(contract_address)
            addr_padded = bytes.fromhex(checksummed[2:].lower()).rjust(32, b"\x00")
            call_data = "0x" + (GET_PUBLIC_DROP_SELECTOR + addr_padded).hex()
            res = await chain.call(OPENSEA_SEADROP_ADDRESS, call_data)
            if res and res != "0x":
                raw_bytes = bytes.fromhex(res[2:])
                decoded = decode(["uint80", "uint48", "uint48", "uint16", "uint16", "bool"], raw_bytes)
                return int(decoded[0])
        except Exception:
            pass
        return None

    async def execute_mint(
        self,
        collection: CollectionInfo,
        stage: DropStage,
        wallets: list[WalletAccount],
        quantity_per_wallet: int = 1,
        wallet_quantities: dict[str, int] | None = None,
        expected_price_wei: int | None = None,
        fast_mode: bool = False,
        custom_gas_usd: float = 0.0,
        transfer_to: str = "",
        sell_count: int = 0,
        sell_min_price: float = 0.0,
        sell_min_currency: str = "NATIVE",
        available_wallets: list[WalletAccount] | None = None,
        on_progress: Callable[[str], asyncio.Future[Any] | Any] | None = None,
    ) -> list[WalletMintResult]:
        self._cancel_requested = False
        self.last_sell_summary = None
        nonces_reserved = False
        broadcast_started = False
        if wallet_quantities is None:
            wallet_quantities = {w.address: quantity_per_wallet for w in wallets}
        else:
            for w in wallets:
                if w.address not in wallet_quantities:
                    wallet_quantities[w.address] = quantity_per_wallet

        results = [
            WalletMintResult(wallet=w, quantity=wallet_quantities.get(w.address, quantity_per_wallet))
            for w in wallets
        ]
        if isinstance(self.opensea, OpenSeaClient):
            active_slots_cnt = len(self.opensea._active_ip_slots())
            max_mint_hedges = max(2, active_slots_cnt)
            self.opensea.reset_mint_state(max_hedges=max_mint_hedges)

        async def notify(msg: str) -> None:
            if on_progress:
                res = on_progress(msg)
                if asyncio.iscoroutine(res):
                    await res

        active_chain = self.chain
        should_close_active_chain = False
        try:
            configured_chain_id = await self.chain.get_chain_id()
        except Exception:
            configured_chain_id = 0

        chain_id = collection.chain_id
        chain_primary_rpcs = (
            self.config.get_primary_rpcs_for_chain(chain_id)
            if hasattr(self.config, "get_primary_rpcs_for_chain")
            else []
        )
        chain_extra_rpcs = (
            self.config.get_extra_rpcs_for_chain(chain_id)
            if hasattr(self.config, "get_extra_rpcs_for_chain")
            else list(getattr(self.config, "extra_broadcast_rpcs", []))
        )
        if configured_chain_id != chain_id:
            chain_info = get_chain_info(chain_id)
            target_rpc, target_fallback = self.config.get_rpc_for_chain(chain_id)
            if not target_rpc:
                target_rpc = chain_info.get("default_rpc", "")
            if target_rpc:
                await notify(
                    f"🔄 Auto-routing to <b>{chain_info['name']}</b> (Chain ID: {chain_id})\n"
                    f"RPC: <code>{target_rpc}</code>"
                )
                active_chain = ChainClient(
                    target_rpc,
                    fallback_rpc_url=target_fallback,
                    sequencer_url=self.chain.sequencer_url,
                    timeout_seconds=self.chain.timeout_seconds,
                    extra_rpcs=chain_extra_rpcs,
                    primary_rpcs=chain_primary_rpcs,
                )
                should_close_active_chain = True
        elif isinstance(active_chain, ChainClient):
            for p_u in chain_primary_rpcs:
                if p_u and p_u not in active_chain.primary_rpcs:
                    active_chain.primary_rpcs.append(p_u)
            for extra_u in chain_extra_rpcs:
                if extra_u and extra_u not in active_chain.extra_rpcs:
                    active_chain.extra_rpcs.append(extra_u)

        is_public = stage.is_public
        now = int(time.time())
        is_scheduled = stage.start_timestamp > now

        if custom_gas_usd > 0:
            gas_badge = f" | Gas: 🔥 WAR (${custom_gas_usd:.2f})"
        elif fast_mode:
            gas_badge = " | Gas: ⚡ FAST"
        else:
            gas_badge = ""
        await notify(
            f"⚡ Initializing {'Public' if is_public else 'Allowlist'} Mint for {len(wallets)} wallet(s)...\n"
            f"Collection: <b>{collection.name}</b>\n"
            f"Stage: <b>{stage.label}</b> | Price: <b>{stage.price_unit} {stage.price_symbol}</b>{gas_badge}"
        )

        # 1. OpenSea session warmup & authentication (for private stages)
        if not is_public:
            await notify("🔐 Authenticating wallets on OpenSea SIWE...")
            await self.opensea.authenticate_all_wallets(wallets, chain_id, collection.slug)

        # Start background heartbeat if scheduled wait is required
        if is_scheduled:
            hb_interval = min(20, max(5, int(getattr(self.config, "session_heartbeat_interval_seconds", 20) or 20)))
            self.opensea.start_heartbeat(
                collection.slug,
                wallets,
                interval_seconds=hb_interval,
            )

        try:
            # 2. Check wallet balances and gas fees concurrently
            await notify("💰 Checking balances across all wallets...")
            addresses = [w.address for w in wallets]
            step2_tasks: list[Any] = [
                active_chain.get_balances_batch(addresses),
                active_chain.get_gas_fees(
                    fee_multiplier=self.config.fee_multiplier,
                    priority_fee_gwei=self.config.max_priority_fee_gwei,
                    fast_mode=fast_mode,
                    custom_gas_usd=custom_gas_usd,
                ),
            ]
            if not is_scheduled and isinstance(active_chain, ChainClient):
                step2_tasks.append(
                    active_chain.warmup_all_rpcs(sockets_per_rpc=min(6, max(2, len(wallets) // 2)))
                )
            step2_res = await asyncio.gather(*step2_tasks, return_exceptions=True)
            bal_res, gas_res = step2_res[0], step2_res[1]
            if isinstance(bal_res, Exception):
                raise bal_res
            balances = bal_res
            if isinstance(gas_res, Exception):
                max_fee = int(self.config.max_priority_fee_gwei * 1e9) + 500_000_000
            else:
                max_fee = gas_res.max_fee_per_gas

            native_sym = get_chain_info(chain_id).get("symbol", "ETH")
            if custom_gas_usd > 0:
                if hasattr(active_chain, "get_native_price_usd"):
                    try:
                        native_usd = await active_chain.get_native_price_usd(native_sym)
                    except Exception:
                        native_usd = 2500.0
                else:
                    native_usd = 2500.0
                estimated_gas_cost = min(
                    self.config.gas_limit * max_fee,
                    max(int(0.0005 * 1e18), int((custom_gas_usd / max(1.0, native_usd)) * 1e18)),
                )
            else:
                estimated_gas_cost = min(self.config.gas_limit * max_fee, int(0.0005 * 1e18))

            for res in results:
                w_qty = wallet_quantities.get(res.wallet.address, quantity_per_wallet)
                mint_cost = stage.price_wei * w_qty
                total_required = mint_cost + estimated_gas_cost
                bal = balances.get(res.wallet.address, 0)
                # For free mints, only notify if the wallet has strictly 0 balance (cannot pay any gas)
                if mint_cost == 0:
                    if bal == 0:
                        await notify(
                            f"💡 Note: {res.wallet.short_address} has 0.0000 {native_sym}.\n"
                            f"A few cents (~$0.02) of native token is needed for network transaction gas."
                        )
                elif bal < total_required:
                    bal_eth = bal / 1e18
                    cost_eth = total_required / 1e18
                    await notify(
                        f"⚠️ Notice: {res.wallet.short_address} balance is {bal_eth:.5f} {native_sym} "
                        f"(mint total ~{cost_eth:.5f} {native_sym} for {w_qty} NFT(s))."
                    )

            # 3. Scheduled countdown wait with live updates
            target_start_ts = stage.start_timestamp
            now = int(time.time())

            if target_start_ts > now:
                wait_seconds = target_start_ts - now
                await notify(f"⏳ Mint opens at {stage.start_time}.\nStarting countdown ({wait_seconds}s remaining)...")
                announced_milestones: set[int] = set()
                price_rewarmed = False

                while True:
                    if self._cancel_requested:
                        await notify("❌ Minting was cancelled by user.")
                        for r in results:
                            r.status = "CANCELLED_BY_USER"
                            r.error_message = "Mint was cancelled by user"
                        return results

                    now_ts = time.time()
                    rem_sec = target_start_ts - now_ts
                    if rem_sec <= 10.0:  # T-10 seconds: begin pre-signing!
                        break

                    if (
                        not price_rewarmed
                        and rem_sec <= 20.0
                        and custom_gas_usd > 0
                        and hasattr(active_chain, "get_native_price_usd")
                    ):
                        price_rewarmed = True
                        asyncio.create_task(active_chain.get_native_price_usd(native_sym))

                    # Emit each milestone at most once even when multiple 0.5s ticks fall in the same integer second
                    rem_int = int(rem_sec)
                    if rem_int > 10 and rem_int not in announced_milestones and (rem_int % 30 == 0 or rem_int in (20, 15)):
                        announced_milestones.add(rem_int)
                        await notify(f"⏳ T-{rem_int}s until mint starts...")
                    await asyncio.sleep(min(0.5, rem_sec - 10.0))

            if self._cancel_requested:
                await notify("❌ Minting cancelled.")
                for r in results:
                    r.status = "CANCELLED_BY_USER"
                    r.error_message = "Mint was cancelled by user"
                return results

            # 4. T-10 Preparation & Pre-Signing Phase
            await notify("🚀 T-10s: Pre-fetching nonces & pre-signing transactions for all wallets...")

            # Concurrently fetch nonces and gas fees with collision protection
            fee_mult = (
                self.config.scheduled_fee_multiplier if is_scheduled else self.config.fee_multiplier
            )
            nonces_res, gas_res = await asyncio.gather(
                NonceTracker.get_and_reserve_nonces(active_chain, chain_id, addresses),
                active_chain.get_gas_fees(
                    fee_multiplier=fee_mult,
                    priority_fee_gwei=self.config.max_priority_fee_gwei,
                    fast_mode=fast_mode,
                    custom_gas_usd=custom_gas_usd,
                ),
                return_exceptions=True,
            )
            if isinstance(nonces_res, Exception):
                raise nonces_res
            nonces = nonces_res
            nonces_reserved = True
            if isinstance(gas_res, Exception):
                raise gas_res
            gas_fees = gas_res

            # Prepare transactions
            prepared_tx_map: dict[str, bytes] = {}
            prepared_tx_meta: dict[str, tuple[str, int, bytes]] = {}
            prefetched_actions: dict[str, MintAction] = {}
            prefetched_cache: dict[str, tuple[MintAction, float]] = {}
            pf_telemetry: dict[str, dict[str, Any]] = {}
            wallets_needing_t0: list[WalletAccount] = []

            async def _cache_and_presign_action(
                w: WalletAccount,
                act_res: MintAction,
                fetched_ts: float,
            ) -> bool:
                """Validate price guard, pre-sign, and cache calldata for instant zero-OS T-0 broadcast."""
                r = next(res for res in results if res.wallet.address == w.address)
                actual_q = act_res.quantity
                r.quantity = actual_q
                wallet_quantities[w.address] = actual_q

                if expected_price_wei == 0 and act_res.value > 0:
                    r.status = "CANCELLED_PAID_ON_FREE"
                    r.error_message = f"Calldata required {act_res.value / 1e18:.6f} ETH on Free stage"
                    return False
                if expected_price_wei is not None and act_res.value > (expected_price_wei * actual_q):
                    r.status = "CANCELLED_PRICE_EXCEEDED"
                    r.error_message = f"Calldata value ({act_res.value}) exceeded expected ({expected_price_wei * actual_q})"
                    return False

                nonce = nonces[w.address]
                tx_dict = {
                    "type": 2,
                    "chainId": chain_id,
                    "nonce": nonce,
                    "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                    "maxFeePerGas": gas_fees.max_fee_per_gas,
                    "gas": self.config.gas_limit,
                    "to": to_checksum_address(act_res.target),
                    "value": act_res.value,
                    "data": act_res.calldata,
                }
                raw_bytes, tx_hash = await asyncio.to_thread(w.sign_transaction, tx_dict)
                prepared_tx_map[w.address] = raw_bytes
                prepared_tx_meta[w.address] = (
                    to_checksum_address(act_res.target),
                    act_res.value,
                    act_res.calldata,
                )
                r.tx_hash = tx_hash
                r.explorer_url = get_tx_explorer_url(chain_id, tx_hash)
                r.os_cached = True
                r.prefetched_at_offset_s = (
                    round(max(0.0, target_start_ts - fetched_ts), 2) if target_start_ts > 0 else 0.0
                )
                r.calldata_time_ms = 0
                prev_pf = pf_telemetry.get(w.address, {})
                r.os_attempts = prev_pf.get("tries", 0) + getattr(act_res, "attempts", 1)
                r.os_429s = prev_pf.get("c429", 0) + getattr(act_res, "count_429", 0)
                r.os_timeouts = prev_pf.get("cto", 0) + getattr(act_res, "count_timeouts", 0)
                r.os_not_started = prev_pf.get("cns", 0) + getattr(act_res, "count_not_started", 0)
                r.os_last_status = "ok"
                r.os_ip = getattr(act_res, "ip_label", prev_pf.get("ip_label", "Direct"))
                prefetched_actions[w.address] = act_res
                prefetched_cache[w.address] = (act_res, fetched_ts)
                return True

            if is_public:
                # Verify ERC-721 SeaDrop V1 compatibility & exact on-chain price at T-10s (zero T-0 impact);
                # automatically fall back to OpenSea T-0 calldata if contract uses SeaDrop V2 / ERC-1155 / custom feeRecipient.
                use_direct_seadrop = True
                effective_public_price = stage.price_wei
                fee_recipient = get_fee_recipient(chain_id)

                # On live ChainClient, verify ERC-721 SeaDrop V1 compatibility & exact on-chain price
                # before firing; mock chains in legacy unit tests bypass RPC probing.
                if collection.contract_address and isinstance(active_chain, ChainClient):
                    try:
                        probe_cdata = encode_get_public_drop(collection.contract_address)
                        raw_drop_res = await active_chain.call(OPENSEA_SEADROP_ADDRESS, probe_cdata)
                        if isinstance(raw_drop_res, str) and raw_drop_res.startswith("0x") and len(raw_drop_res) >= 130:
                            onchain_pub = decode_get_public_drop(raw_drop_res)
                            if onchain_pub.end_time == 0:
                                use_direct_seadrop = False
                            else:
                                effective_public_price = onchain_pub.mint_price
                                if expected_price_wei == 0 and effective_public_price > 0:
                                    for res in results:
                                        res.status = "CANCELLED_PAID_ON_FREE"
                                        res.error_message = f"On-chain public price is {effective_public_price / 1e18:.6f} {native_sym} on Free stage"
                                    await notify(f"🚨 <b>PRICE GUARD ABORT:</b> {results[0].error_message}")
                                    return results
                                if expected_price_wei is not None and effective_public_price > (expected_price_wei + 1000):
                                    for res in results:
                                        res.status = "CANCELLED_PRICE_EXCEEDED"
                                        res.error_message = f"On-chain price ({effective_public_price}) exceeded expected ({expected_price_wei})"
                                    await notify(f"🚨 <b>PRICE GUARD ABORT:</b> {results[0].error_message}")
                                    return results
                                if is_scheduled and onchain_pub.start_time > int(time.time()) and abs(onchain_pub.start_time - target_start_ts) <= 300:
                                    target_start_ts = max(target_start_ts, onchain_pub.start_time)

                                if wallets:
                                    test_w = wallets[0]
                                    test_qty = wallet_quantities.get(test_w.address, quantity_per_wallet)
                                    test_cdata = encode_public_mint(
                                        nft_contract=collection.contract_address,
                                        minter_recipient=test_w.address,
                                        quantity=test_qty,
                                        fee_recipient=fee_recipient,
                                    )
                                    try:
                                        await active_chain.call(
                                            OPENSEA_SEADROP_ADDRESS,
                                            "0x" + test_cdata.hex(),
                                            from_address=test_w.address,
                                            value_wei=effective_public_price * test_qty,
                                        )
                                    except Exception as sim_pub_ex:
                                        sim_l = str(sim_pub_ex).lower()
                                        if any(sel in sim_l for sel in ("0xf477d26f", "0x8ba509a6", "0xe651581a", "feerecipient", "creatorpayment")):
                                            use_direct_seadrop = False
                    except Exception:
                        pass

                if use_direct_seadrop:
                    # Direct on-chain SeaDrop mintPublic: collect specs and sign all wallets in parallel
                    tx_specs: list[tuple[WalletAccount, int, int, bytes, dict[str, Any]]] = []
                    for w in wallets:
                        w_qty = wallet_quantities.get(w.address, quantity_per_wallet)
                        cdata = encode_public_mint(
                            nft_contract=collection.contract_address,
                            minter_recipient=w.address,
                            quantity=w_qty,
                            fee_recipient=fee_recipient,
                        )
                        nonce = nonces[w.address]
                        val = effective_public_price * w_qty
                        tx_dict = {
                            "type": 2,
                            "chainId": chain_id,
                            "nonce": nonce,
                            "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                            "maxFeePerGas": gas_fees.max_fee_per_gas,
                            "gas": self.config.gas_limit,
                            "to": OPENSEA_SEADROP_ADDRESS,
                            "value": val,
                            "data": cdata,
                        }
                        tx_specs.append((w, w_qty, val, cdata, tx_dict))

                    signed_results = await asyncio.gather(
                        *(asyncio.to_thread(spec[0].sign_transaction, spec[4]) for spec in tx_specs)
                    )
                    for (w, w_qty, val, cdata, _), (raw_bytes, tx_hash) in zip(tx_specs, signed_results):
                        prepared_tx_map[w.address] = raw_bytes
                        prepared_tx_meta[w.address] = (OPENSEA_SEADROP_ADDRESS, val, cdata)
                        for r in results:
                            if r.wallet.address == w.address:
                                r.quantity = w_qty
                                r.tx_hash = tx_hash
                                r.explorer_url = get_tx_explorer_url(chain_id, tx_hash)
                else:
                    await notify("ℹ️ Custom public contract detected — authenticating for T-0 OpenSea calldata...")
                    try:
                        await self.opensea.authenticate_all_wallets(wallets, chain_id, collection.slug)
                    except Exception:
                        pass
                    wallets_needing_t0.extend(wallets)

            else:
                # Private/Allowlist: zero-spam advance calldata probe
                await notify("📡 T-10s: Checking for advance allowlist calldata (single attempt)...")
                prefetch_sem = asyncio.Semaphore(20)
                slot_info_pf = (
                    self.opensea.get_wallet_slot_indices(wallets, preserve_existing=True)
                    if isinstance(self.opensea, OpenSeaClient)
                    else {w.address: (i, len(wallets)) for i, w in enumerate(wallets)}
                )

                async def prefetch_check(w: WalletAccount):
                    w_qty = wallet_quantities.get(w.address, quantity_per_wallet)
                    s_idx, s_total = slot_info_pf.get(w.address, (0, 1))
                    if s_total > 4 and s_idx >= 5:
                        await asyncio.sleep(0.06 * (s_idx // 5))
                    pf_ip_sem = (
                        self.opensea.get_ip_slot_semaphore(w.address, limit=4)
                        if isinstance(self.opensea, OpenSeaClient)
                        else None
                    )
                    async with prefetch_sem:
                        extra_kw = {"skip_rest": True} if isinstance(self.opensea, OpenSeaClient) else {}
                        if pf_ip_sem is not None:
                            async with pf_ip_sem:
                                return await self.opensea.get_mint_action_hot(
                                    collection,
                                    w,
                                    w_qty,
                                    stage,
                                    max_attempts=1,
                                    single_attempt=True,
                                    **extra_kw,
                                )
                        return await self.opensea.get_mint_action_hot(
                            collection,
                            w,
                            w_qty,
                            stage,
                            max_attempts=1,
                            single_attempt=True,
                            **extra_kw,
                        )

                prefetch_results: list[Any] = []
                if target_start_ts > time.time() and len(wallets) > 1:
                    # Scheduled future drop: probe ONLY Wallet #1 first so T-10s never wastes multi-wallet quota!
                    try:
                        probe_res = await prefetch_check(wallets[0])
                    except Exception as probe_ex:
                        probe_res = probe_ex

                    if isinstance(probe_res, MintAction):
                        rem_results = await asyncio.gather(
                            *[prefetch_check(w) for w in wallets[1:]],
                            return_exceptions=True,
                        )
                        prefetch_results = [probe_res] + list(rem_results)
                    else:
                        prefetch_results = [probe_res] + [
                            RuntimeError("Waiting for T-0 stage activation") for _ in wallets[1:]
                        ]
                else:
                    prefetch_tasks = [prefetch_check(w) for w in wallets]
                    prefetch_results = await asyncio.gather(*prefetch_tasks, return_exceptions=True)

                prefetched_actions: dict[str, MintAction] = {}
                for w, act_res in zip(wallets, prefetch_results):
                    r = next(res for res in results if res.wallet.address == w.address)
                    if isinstance(act_res, MintAction):
                        await _cache_and_presign_action(w, act_res, time.time())

                    elif isinstance(act_res, Exception):
                        err_msg = str(act_res)
                        now_check = time.time()
                        if target_start_ts > now_check:
                            # Stage has not started yet! Any calldata lock/error at T-10s before start is expected (calldata will unlock at T-0)
                            wallets_needing_t0.append(w)
                        elif "not on the allowlist" in err_msg.lower() or "not eligible" in err_msg.lower():
                            r.status = "FAILED"
                            r.error_message = err_msg
                        else:
                            # Rate limited or temporary network error: queue for T-0 pipeline
                            wallets_needing_t0.append(w)

                # Check if price guard cancelled any pre-signed wallet
                if any(r.status.startswith("CANCELLED") for r in results):
                    first_canc = next(r for r in results if r.status.startswith("CANCELLED"))
                    await notify(f"🚨 <b>PRICE GUARD ABORT:</b> {first_canc.error_message}")
                    return results

                # Price Uniformity Guard on pre-fetched actions (Checks per-unit price so differing quantities don't trigger false cancel!)
                if len(prefetched_actions) > 1:
                    distinct_unit_prices = set()
                    for w_addr, act in prefetched_actions.items():
                        w_q = wallet_quantities.get(w_addr, 1)
                        distinct_unit_prices.add(act.value // max(1, w_q))

                    if len(distinct_unit_prices) > 1:
                        alert_msg = (
                            "🚨 <b>PRICE GUARD: MISMATCHED UNIT PRICES IN CALLEDATA!</b>\n"
                            "Differing unit prices returned across wallets in pre-fetched allowlist calldata. Mint aborted!"
                        )
                        await notify(alert_msg)
                        for r in results:
                            r.status = "CANCELLED_PRICE_MISMATCH"
                            r.error_message = "Differing unit prices returned across wallets in allowlist calldata"
                        return results

                ready_count = len(prepared_tx_map)
                if ready_count == len(wallets):
                    await notify(f"⚡ All {ready_count} wallet(s) 100% pre-signed & ready for instant T-0 firing!")
                elif ready_count > 0:
                    await notify(f"⚡ {ready_count} wallet(s) pre-signed! {len(wallets_needing_t0)} queued for pipelined T-0 fetch.")
                else:
                    await notify(f"⏳ Calldata will unlock at T-0. Pipelined workers ready for {len(wallets_needing_t0)} wallet(s).")

            # 5. High-Precision Countdown to T-0 with T-2.5s Single-Shot Warmup/Opportunistic Prefetch & Smart Lead Offset
            needs_os_at_t0 = len(wallets_needing_t0) > 0
            if target_start_ts > time.time():
                cfg_lead = max(0.0, self.config.broadcast_lead_ms / 1000.0)
                if needs_os_at_t0:
                    # OpenSea unlocks allowlist/signed calldata at T-0; 5ms lead avoids premature NotActive errors
                    lead_seconds = min(cfg_lead, 0.005)
                elif chain_id == 1:
                    # Ethereum L1 (12s blocks): small 30ms lead beats T-0 in mempool without landing in a T-1s block
                    lead_seconds = min(cfg_lead, 0.030)
                else:
                    # Fast L2s & BSC (Robinhood, Ink, Soneium, Elysium, BNB Chain):
                    # Firing 30ms early lands in T-1 block and reverts with NotActive (0x13da22f2).
                    lead_seconds = 0.0
                target_broadcast_time = target_start_ts - lead_seconds

                is_os_cl_step5 = isinstance(self.opensea, OpenSeaClient)
                pf_fatal: set[str] = set()

                async def _fetch_t25_remaining_once(w: WalletAccount) -> None:
                    if self._cancel_requested or any(r.status.startswith("CANCELLED") for r in results):
                        return
                    if is_os_cl_step5 and self.opensea._mint_429_tripped:
                        return
                    ip_sem = self.opensea.get_ip_slot_semaphore(w.address, limit=4) if is_os_cl_step5 else None
                    w_qty = wallet_quantities.get(w.address, quantity_per_wallet)
                    skip_kw = {"skip_rest": True} if is_os_cl_step5 else {}
                    for _ in range(2):
                        if time.time() >= target_broadcast_time - 0.05:
                            return
                        try:
                            if ip_sem is not None:
                                async with ip_sem:
                                    act = await self.opensea.get_mint_action_hot(
                                        collection, w, w_qty, stage, max_attempts=1, single_attempt=True, **skip_kw
                                    )
                            else:
                                act = await self.opensea.get_mint_action_hot(
                                    collection, w, w_qty, stage, max_attempts=1, single_attempt=True, **skip_kw
                                )
                            t_ok = time.time()
                            ok_guard = await _cache_and_presign_action(w, act, t_ok)
                            if ok_guard:
                                r_pf = next(res for res in results if res.wallet.address == w.address)
                                print(
                                    f"[T-2.5s] {w.label}: Early-unlocked calldata cached at "
                                    f"T-{r_pf.prefetched_at_offset_s:.2f}s"
                                )
                            return
                        except Exception as pf_ex:
                            ex_l = str(pf_ex).lower()
                            if "429" in ex_l or "rate limit" in ex_l or getattr(pf_ex, "count_429", 0) > 0:
                                if is_os_cl_step5:
                                    self.opensea.trip_429_circuit_breaker()
                                return
                            if getattr(pf_ex, "last_status", "").lower() == "quantityexceeded" and w_qty > 1:
                                wallet_quantities[w.address] -= 1
                                w_qty -= 1
                                continue
                            if any(k in ex_l for k in ("not on the allowlist", "not eligible", "cannot perform trading", "can not perform trading")):
                                pf_fatal.add(w.address)
                                r_pf = next(res for res in results if res.wallet.address == w.address)
                                r_pf.status = "FAILED"
                                r_pf.error_message = str(pf_ex)
                            return

                async def _run_t25_warmup_once() -> None:
                    rem_to_bcast = target_broadcast_time - time.time()
                    if rem_to_bcast <= 0.35:
                        return
                    run_mint_probe = rem_to_bcast > 2.6
                    rem_warm = rem_to_bcast - 2.5
                    if rem_warm > 0:
                        await asyncio.sleep(rem_warm)
                    if self._cancel_requested:
                        return
                    try:
                        os_cl = await self.opensea.get_client()
                        if is_os_cl_step5 and len(self.opensea._active_ip_slots()) > 1:
                            try:
                                await self.opensea.warmup_hedge_clients(collection.slug)
                            except Exception:
                                pass
                        if is_os_cl_step5 and wallets_needing_t0 and self.opensea.proxies:
                            try:
                                if not all(
                                    s in self.opensea._slot_latency_ms or s in self.opensea._slot_failed
                                    for s in self.opensea._active_ip_slots()
                                ):
                                    await self.opensea.benchmark_slot_latencies(force=False)
                            except Exception:
                                pass
                            dropped_slow = self.opensea.rebalance_slow_slots_for_t0(
                                wallets_needing_t0, max_warm_ms=90.0, max_per_ip=4
                            )
                            ranking_str = self.opensea.format_ip_ranking(dropped_slow)
                            if ranking_str:
                                print(f"[T-2.5] IP ranking: {ranking_str}")
                            if dropped_slow:
                                print(f"[T-2.5] Dropped slow (>90ms) IP slot(s) for T-0: {', '.join(dropped_slow)}")
                        gen_hdrs = (
                            self.opensea._get_headers(slug=collection.slug, include_api_key=False)
                            if is_os_cl_step5
                            else self.opensea._get_headers(slug=collection.slug)
                        )
                        warm_coros = [
                            os_cl.post(
                                GRAPHQL_URL,
                                json={"query": "query KeepWarm { __typename }", "variables": {}},
                                headers=gen_hdrs,
                            ),
                        ]
                        if isinstance(active_chain, ChainClient):
                            warm_coros.append(
                                active_chain.warmup_all_rpcs(sockets_per_rpc=min(6, max(2, len(wallets) // 2)))
                            )
                        else:
                            warm_coros.append(active_chain.rpc_request("eth_blockNumber", []))
                            if active_chain.fallback_rpc_url and active_chain.fallback_rpc_url != active_chain.rpc_url:
                                warm_coros.append(active_chain.rpc_request("eth_blockNumber", [], use_fallback=True))
                        if is_os_cl_step5 and self.opensea.api_key and len(wallets_needing_t0) <= 2:
                            warm_coros.append(self.opensea.warmup_rest())
                        seen_warm_clients: set[int] = set()
                        for w in wallets:
                            mock_cl = (
                                self.opensea._wallet_clients.get(w.address.lower())
                                if is_os_cl_step5
                                else None
                            )
                            if is_os_cl_step5:
                                w_cl = mock_cl if (mock_cl is not None and not getattr(mock_cl, "is_closed", False)) else await self.opensea.get_ip_client(self.opensea.get_wallet_proxy(w.address))
                            else:
                                w_cl = await self.opensea.get_wallet_client(w.address)
                            if is_os_cl_step5 and mock_cl is None:
                                if id(w_cl) in seen_warm_clients:
                                    continue
                                seen_warm_clients.add(id(w_cl))
                            w_hdrs = (
                                self.opensea._get_headers(w.address, slug=collection.slug, include_api_key=False)
                                if is_os_cl_step5
                                else self.opensea._get_headers(w.address, slug=collection.slug)
                            )
                            warm_coros.append(w_cl.post(
                                GRAPHQL_URL,
                                json={"query": "query KeepWarm { __typename }", "variables": {}},
                                headers=w_hdrs,
                            ))

                        # Pulse 1 real MintAction warmup on Wallet #1 at T-2.5s (>2.6s ahead); if already unlocked, fan out once!
                        probe_coro = None
                        w0_warm = wallets_needing_t0[0] if (run_mint_probe and needs_os_at_t0 and wallets_needing_t0) else None
                        if w0_warm is not None:
                            probe_coro = self.opensea.get_mint_action_hot(
                                collection,
                                w0_warm,
                                wallet_quantities.get(w0_warm.address, quantity_per_wallet),
                                stage,
                                max_attempts=1,
                                single_attempt=True,
                                **({"skip_rest": True} if is_os_cl_step5 else {}),
                            )

                        coros_to_gather = [c for c in warm_coros if inspect.isawaitable(c)]
                        if probe_coro is not None:
                            coros_to_gather.append(probe_coro)
                        warm_results = await asyncio.gather(*coros_to_gather, return_exceptions=True)

                        if w0_warm is not None and probe_coro is not None and warm_results:
                            probe_res = warm_results[-1]
                            if isinstance(probe_res, MintAction):
                                t_ok0 = time.time()
                                ok0 = await _cache_and_presign_action(w0_warm, probe_res, t_ok0)
                                if ok0:
                                    r_pf0 = next(res for res in results if res.wallet.address == w0_warm.address)
                                    print(
                                        f"[T-2.5s] {w0_warm.label}: Early-unlocked calldata cached at "
                                        f"T-{r_pf0.prefetched_at_offset_s:.2f}s"
                                    )
                                rem_w = [rw for rw in wallets_needing_t0[1:] if rw.address not in pf_fatal]
                                if rem_w and not (is_os_cl_step5 and self.opensea._mint_429_tripped):
                                    await asyncio.gather(*[_fetch_t25_remaining_once(rw) for rw in rem_w])
                    except Exception:
                        pass

                await _run_t25_warmup_once()

                if any(r.status.startswith("CANCELLED") for r in results):
                    first_canc = next(r for r in results if r.status.startswith("CANCELLED"))
                    await notify(f"🚨 <b>PRICE GUARD ABORT:</b> {first_canc.error_message}")
                    return results

                if prefetched_cache or pf_fatal:
                    wallets_needing_t0[:] = [
                        w for w in wallets_needing_t0
                        if w.address not in prefetched_cache and w.address not in pf_fatal
                    ]
                    if len(prefetched_actions) > 1:
                        distinct_unit_prices = {
                            act.value // max(1, wallet_quantities.get(w_addr, 1))
                            for w_addr, act in prefetched_actions.items()
                        }
                        if len(distinct_unit_prices) > 1:
                            await notify(
                                "🚨 <b>PRICE GUARD: MISMATCHED UNIT PRICES IN PREFETCHED CALLDATA!</b>\n"
                                "Differing unit prices returned across wallets. Mint aborted!"
                            )
                            for r in results:
                                r.status = "CANCELLED_PRICE_MISMATCH"
                                r.error_message = "Differing unit prices returned across wallets in allowlist calldata"
                            return results

                needs_os_at_t0 = len(wallets_needing_t0) > 0
                if not needs_os_at_t0:
                    target_broadcast_time = target_start_ts - (min(cfg_lead, 0.030) if chain_id == 1 else 0.0)

                while True:
                    if self._cancel_requested:
                        await notify("❌ Minting was cancelled by user before broadcast.")
                        for r in results:
                            r.status = "CANCELLED_BY_USER"
                            r.error_message = "Mint was cancelled by user"
                        return results
                    rem_final = target_broadcast_time - time.time()
                    if rem_final <= 0:
                        break
                    await asyncio.sleep(min(0.005, max(0.001, rem_final - 0.002)))
            else:
                target_broadcast_time = time.time()

            if self._cancel_requested:
                await notify("❌ Minting was cancelled by user before broadcast.")
                for r in results:
                    r.status = "CANCELLED_BY_USER"
                    r.error_message = "Mint was cancelled by user"
                return results

            # 6. INSTANT PIPELINED BROADCAST (Zero synchronous network delay at T-0)
            asyncio.create_task(notify("⚡ T-0: FIRING TRANSACTIONS TO RPC! 🚀"))
            broadcast_started = True
            broadcast_start = time.time()

            gas_bump_lock = asyncio.Lock()
            bumped_gas_cache: dict[str, GasFees | None] = {"fees": None}
            wallet_idx_map = {w.address: i for i, w in enumerate(wallets)}

            async def _broadcast_with_recovery(
                r: WalletMintResult,
                raw_bytes: bytes,
                w: WalletAccount,
                nonce: int,
                wallet_index: int = 0,
                os_tries: int = 1,
                is_presigned: bool = False,
            ) -> None:
                t0 = time.time()
                cur_raw = raw_bytes
                last_err: Exception | None = None
                cached_fallback_used = False

                for b_attempt in range(3):
                    try:
                        await self._send_raw_sharded(active_chain, cur_raw, wallet_index)
                        r.broadcast_time_ms = int((time.time() - t0) * 1000)
                        hedged_str = "yes" if r.os_hedged else "no"
                        if is_presigned and not r.os_cached and r.os_attempts == 0 and r.calldata_time_ms == 0:
                            print(
                                f"[T-0] {w.label}: OS=0ms (tries=0, hedged=no, ip=Direct, ttfb=0ms, queue=0ms) | "
                                f"RPC={r.broadcast_time_ms}ms"
                            )
                        else:
                            tries_val = r.os_attempts or os_tries
                            ip_lbl = r.os_ip or "Direct"
                            os_ms_disp = 0 if r.os_cached else r.calldata_time_ms
                            print(
                                f"[T-0] {w.label}: OS={os_ms_disp}ms (tries={tries_val}, hedged={hedged_str}, "
                                f"ip={ip_lbl}, ttfb={r.os_ttfb_ms}ms, queue={r.os_queue_ms}ms) | "
                                f"RPC={r.broadcast_time_ms}ms"
                            )
                        return
                    except Exception as ex:
                        last_err = ex
                        err_lower = str(ex).lower()
                        is_sig_or_cached_revert = (
                            r.os_cached
                            and (not cached_fallback_used)
                            and any(
                                k in err_lower
                                for k in (
                                    "signature",
                                    "0xd855c4f4",
                                    "0x900bb2c9",
                                    "0xf2611aac",
                                    "invalid signed",
                                    "execution reverted",
                                )
                            )
                        )
                        is_transient = any(
                            k in err_lower
                            for k in ("429", "timeout", "timed out", "http 50", "connect", "reset", "temporarily")
                        )
                        is_gas_err = any(
                            k in err_lower
                            for k in (
                                "base fee",
                                "fee cap",
                                "max fee per gas less than",
                                "transaction underpriced",
                                "replacement transaction underpriced",
                            )
                        )

                        if is_sig_or_cached_revert:
                            cached_fallback_used = True
                            try:
                                t_fb0 = time.time()
                                fb_act = await self.opensea.get_mint_action_hot(
                                    collection,
                                    w,
                                    r.quantity,
                                    stage,
                                    max_attempts=3,
                                    retry_interval_ms=10,
                                )
                                if (expected_price_wei == 0 and fb_act.value > 0) or (
                                    expected_price_wei is not None
                                    and fb_act.value > (expected_price_wei * fb_act.quantity)
                                ):
                                    r.status = "CANCELLED_PRICE_EXCEEDED"
                                    r.error_message = "Fallback OpenSea calldata exceeded expected price"
                                    return
                                fb_tx = {
                                    "type": 2,
                                    "chainId": chain_id,
                                    "nonce": nonce,
                                    "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                                    "maxFeePerGas": gas_fees.max_fee_per_gas,
                                    "gas": self.config.gas_limit,
                                    "to": to_checksum_address(fb_act.target),
                                    "value": fb_act.value,
                                    "data": fb_act.calldata,
                                }
                                cur_raw, fb_hash = await asyncio.to_thread(w.sign_transaction, fb_tx)
                                prepared_tx_meta[w.address] = (
                                    to_checksum_address(fb_act.target),
                                    fb_act.value,
                                    fb_act.calldata,
                                )
                                r.tx_hash = fb_hash
                                r.explorer_url = get_tx_explorer_url(chain_id, fb_hash)
                                r.os_cached = False
                                r.calldata_time_ms += int((time.time() - t_fb0) * 1000)
                                r.os_attempts += getattr(fb_act, "attempts", 1)
                                r.os_last_status = getattr(fb_act, "last_status", "refreshed")
                                print(f"[T-0] {w.label}: Cached calldata rejected; refreshed 1 fresh OpenSea signature")
                                continue
                            except Exception as fb_ex:
                                last_err = fb_ex
                                break

                        if is_sig_or_cached_revert:
                            pass
                        if b_attempt == 0 and is_gas_err and custom_gas_usd == 0:
                            meta = prepared_tx_meta.get(w.address)
                            if meta:
                                try:
                                    async with gas_bump_lock:
                                        cached_bump = bumped_gas_cache["fees"]
                                        if cached_bump is None:
                                            fresh_fees = await active_chain.get_gas_fees(
                                                fee_multiplier=max(self.config.scheduled_fee_multiplier, 3.0),
                                                priority_fee_gwei=self.config.max_priority_fee_gwei,
                                                fast_mode=True,
                                            )
                                            floor_mult = 2 if chain_id == 1 else 3
                                            min_bumped_max = max(
                                                fresh_fees.max_fee_per_gas,
                                                gas_fees.max_fee_per_gas * floor_mult,
                                            )
                                            min_bumped_prio = max(
                                                fresh_fees.max_priority_fee_per_gas,
                                                gas_fees.max_priority_fee_per_gas * (2 if chain_id == 4663 else 1),
                                            )
                                            cached_bump = GasFees(
                                                base_fee_per_gas=fresh_fees.base_fee_per_gas,
                                                max_priority_fee_per_gas=min_bumped_prio,
                                                max_fee_per_gas=max(
                                                    min_bumped_max,
                                                    fresh_fees.base_fee_per_gas + min_bumped_prio,
                                                ),
                                            )
                                            bumped_gas_cache["fees"] = cached_bump
                                    to_addr, val_wei, cdata_bytes = meta
                                    bump_tx = {
                                        "type": 2,
                                        "chainId": chain_id,
                                        "nonce": nonce,
                                        "maxPriorityFeePerGas": cached_bump.max_priority_fee_per_gas,
                                        "maxFeePerGas": cached_bump.max_fee_per_gas,
                                        "gas": self.config.gas_limit,
                                        "to": to_addr,
                                        "value": val_wei,
                                        "data": cdata_bytes,
                                    }
                                    cur_raw, new_hash = w.sign_transaction(bump_tx)
                                    r.tx_hash = new_hash
                                    r.explorer_url = get_tx_explorer_url(chain_id, new_hash)
                                    print(
                                        f"[T-0] {w.label}: Gas spike recovery bump -> "
                                        f"maxFee={cached_bump.max_fee_per_gas / 1e9:.4f} Gwei"
                                    )
                                    continue
                                except Exception:
                                    pass

                        if b_attempt == 0 and is_transient:
                            await asyncio.sleep(0.025)
                            continue
                        break

                r.status = "FAILED"
                r.error_message = f"Broadcast failed: {last_err}"

            async def broadcast_presigned(w_addr: str, raw_bytes: bytes) -> None:
                if target_start_ts > 0 and time.time() < target_broadcast_time:
                    await asyncio.sleep(max(0.0, target_broadcast_time - time.time()))
                r = next(res for res in results if res.wallet.address == w_addr)
                await _broadcast_with_recovery(
                    r,
                    raw_bytes,
                    r.wallet,
                    nonces[w_addr],
                    wallet_index=wallet_idx_map.get(w_addr, 0),
                    is_presigned=True,
                )

            pipeline_sem = asyncio.Semaphore(25)
            is_os_client_t0 = isinstance(self.opensea, OpenSeaClient)
            has_multi_proxies_t0 = bool(getattr(self.opensea, "proxies", []))
            t0_slot_info = (
                self.opensea.get_wallet_slot_indices(wallets_needing_t0, preserve_existing=True)
                if is_os_client_t0 and wallets_needing_t0
                else {w.address: (i, len(wallets_needing_t0)) for i, w in enumerate(wallets_needing_t0)}
            )

            async def pipeline_wallet(idx: int, w: WalletAccount) -> None:
                r = next(res for res in results if res.wallet.address == w.address)
                w_qty = wallet_quantities.get(w.address, quantity_per_wallet)

                s_idx, s_total = t0_slot_info.get(w.address, (0, 1))
                # Zero stagger for <=4 wallets/IP (full parallel T-0 burst); wave pace only when >4 share one IP
                if s_total > 4 and s_idx >= 5:
                    wave_num = s_idx // 5
                    await asyncio.sleep(0.06 * wave_num)

                t_call_start = time.time()
                ip_sem = (
                    self.opensea.get_ip_slot_semaphore(w.address, limit=4)
                    if is_os_client_t0
                    else None
                )

                async def _fetch_action() -> MintAction:
                    wallet_hedge = bool(has_multi_proxies_t0) and (
                        not getattr(self.opensea, "_mint_429_tripped", False)
                    )
                    # Unified fast path across every stage: 350ms hedge, 0.75s aggressive timeout (first 2.0s),
                    # patient retry up to 15.0s / max 6 tries, immediate fatal stop on exhausted/ineligible.
                    os_extra = (
                        {
                            "allow_hedging": wallet_hedge,
                            "skip_rest": (len(wallets_needing_t0) > 2),
                            "max_budget_seconds": 15.0,
                            "hedge_after_ms": 350,
                        }
                        if is_os_client_t0
                        else {}
                    )
                    return await self.opensea.get_mint_action_hot(
                        collection,
                        w,
                        w_qty,
                        stage,
                        max_attempts=6,
                        retry_interval_ms=10,
                        **os_extra,
                    )

                async with pipeline_sem:
                    try:
                        t_q0 = time.time()
                        if ip_sem is not None:
                            async with ip_sem:
                                r.os_queue_ms = int((time.time() - t_q0) * 1000)
                                act = await _fetch_action()
                        else:
                            r.os_queue_ms = int((time.time() - t_q0) * 1000)
                            act = await _fetch_action()
                        pf_rec = pf_telemetry.get(w.address, {})
                        r.calldata_time_ms = int((time.time() - t_call_start) * 1000)
                        r.os_attempts = getattr(act, "attempts", 1) + pf_rec.get("tries", 0)
                        r.os_last_status = getattr(act, "last_status", "ok")
                        r.os_ip = getattr(act, "ip_label", pf_rec.get("ip_label", "Direct"))
                        r.os_hedged = bool(getattr(act, "hedged", False))
                        r.os_ttfb_ms = int(getattr(act, "ttfb_ms", 0) or 0)
                        r.os_429s = getattr(act, "count_429", 0) + pf_rec.get("c429", 0)
                        r.os_timeouts = getattr(act, "count_timeouts", 0) + pf_rec.get("cto", 0)
                        r.os_not_started = getattr(act, "count_not_started", 0) + pf_rec.get("cns", 0)
                        actual_qty = act.quantity
                        r.quantity = actual_qty
                        wallet_quantities[w.address] = actual_qty
                    except Exception as ex:
                        pf_rec = pf_telemetry.get(w.address, {})
                        r.calldata_time_ms = int((time.time() - t_call_start) * 1000)
                        r.os_attempts = getattr(ex, "attempts", 1) + pf_rec.get("tries", 0)
                        r.os_last_status = getattr(ex, "last_status", "err")
                        r.os_ip = getattr(ex, "ip_label", pf_rec.get("ip_label", "Direct"))
                        r.os_ttfb_ms = int(getattr(ex, "ttfb_ms", 0) or 0)
                        r.os_429s = getattr(ex, "count_429", 0) + pf_rec.get("c429", 0)
                        r.os_timeouts = getattr(ex, "count_timeouts", 0) + pf_rec.get("cto", 0)
                        r.os_not_started = getattr(ex, "count_not_started", 0) + pf_rec.get("cns", 0)
                        r.status = "FAILED"
                        r.error_message = str(ex)
                        print(
                            f"[T-0] {w.label}: OS FAILED ({r.calldata_time_ms}ms, "
                            f"tries={r.os_attempts}, last={r.os_last_status}, ip={r.os_ip}, "
                            f"ttfb={r.os_ttfb_ms}ms, queue={r.os_queue_ms}ms) -> {ex}"
                        )
                        if getattr(ex, "attempt_log", None):
                            print(f"  [attempts] {w.label}: {ex.attempt_log}")
                        return

                # Safety Net: Price Guard checks per-wallet
                if expected_price_wei == 0 and act.value > 0:
                    r.status = "CANCELLED_PAID_ON_FREE"
                    r.error_message = f"Calldata required {act.value / 1e18:.6f} {native_sym} on Free stage"
                    return
                if expected_price_wei is not None and act.value > (expected_price_wei * actual_qty):
                    r.status = "CANCELLED_PRICE_EXCEEDED"
                    r.error_message = f"Calldata value ({act.value}) exceeded expected ({expected_price_wei * actual_qty})"
                    return

                # Sign locally
                nonce = nonces[w.address]
                tx_dict = {
                    "type": 2,
                    "chainId": chain_id,
                    "nonce": nonce,
                    "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                    "maxFeePerGas": gas_fees.max_fee_per_gas,
                    "gas": self.config.gas_limit,
                    "to": to_checksum_address(act.target),
                    "value": act.value,
                    "data": act.calldata,
                }
                raw_bytes, tx_hash = await asyncio.to_thread(w.sign_transaction, tx_dict)
                prepared_tx_meta[w.address] = (
                    to_checksum_address(act.target),
                    act.value,
                    act.calldata,
                )
                r.tx_hash = tx_hash
                r.explorer_url = get_tx_explorer_url(chain_id, tx_hash)

                # IMMEDIATELY BROADCAST this wallet's transaction!
                await _broadcast_with_recovery(
                    r,
                    raw_bytes,
                    w,
                    nonce,
                    wallet_index=wallet_idx_map.get(w.address, idx),
                    os_tries=getattr(act, "attempts", 1),
                )

            # Dispatch presigned + T-0 pipeline tasks concurrently without any upfront stage-gate hold
            dispatch_tasks = []
            for w_addr, raw_bytes in prepared_tx_map.items():
                dispatch_tasks.append(broadcast_presigned(w_addr, raw_bytes))
            for idx, w in enumerate(wallets_needing_t0):
                dispatch_tasks.append(pipeline_wallet(idx, w))

            if dispatch_tasks:
                await asyncio.gather(*dispatch_tasks)

            # Check if any price guard cancellation occurred
            if any(r.status.startswith("CANCELLED") for r in results):
                first_canc = next(r for r in results if r.status.startswith("CANCELLED"))
                await notify(f"🚨 <b>PRICE GUARD ABORT:</b> {first_canc.error_message}")
                return results

            broadcasted = [r for r in results if r.tx_hash and not r.status.startswith("CANCELLED") and r.status != "FAILED"]
            if broadcasted:
                bcast_times = [r.broadcast_time_ms for r in broadcasted if r.broadcast_time_ms >= 0]
                calldata_times = [r.calldata_time_ms for r in broadcasted if r.calldata_time_ms > 0]
                max_bcast_ms = max(bcast_times, default=0)
                avg_bcast_ms = int(sum(bcast_times) / max(1, len(bcast_times))) if bcast_times else 0
                max_calldata_ms = max(calldata_times, default=0)
                avg_calldata_ms = int(sum(calldata_times) / max(1, len(calldata_times))) if calldata_times else 0
                max_dispatch_ms = max((r.calldata_time_ms + r.broadcast_time_ms for r in broadcasted), default=0)
                if max_calldata_ms > 0:
                    os_part = (
                        f"Peak OS: {max_calldata_ms}ms (avg {avg_calldata_ms}ms)"
                        if len(calldata_times) > 1
                        else f"Peak OS: {max_calldata_ms}ms"
                    )
                    rpc_part = (
                        f"Peak RPC: {max_bcast_ms}ms (avg {avg_bcast_ms}ms)"
                        if len(bcast_times) > 1
                        else f"Peak RPC: {max_bcast_ms}ms"
                    )
                    summary_time = f"<b>{max_dispatch_ms} ms</b> ({os_part} | {rpc_part})"
                else:
                    summary_time = (
                        f"<b>{max_bcast_ms} ms</b> (RPC: {max_bcast_ms}ms, avg {avg_bcast_ms}ms)"
                        if len(bcast_times) > 1
                        else f"<b>{max_bcast_ms} ms</b> (RPC: {max_bcast_ms}ms)"
                    )
                asyncio.create_task(
                    notify(f"✅ Dispatched {len(broadcasted)} transaction(s) in {summary_time}! Tracking receipts...")
                )

            # 7. Concurrently Track Receipts with per-wallet timing (and auto-retry once if scheduled Public hits T-1s NotActive)
            async def track_receipt(r: WalletMintResult) -> None:
                if not r.tx_hash or r.status.startswith("CANCELLED") or r.status == "FAILED":
                    return
                t0 = time.time()
                w_idx = wallet_idx_map.get(r.wallet.address, 0)
                for r_try in range(2):
                    try:
                        rec = await active_chain.wait_for_receipt(r.tx_hash, timeout_seconds=30.0, poll_interval=0.05)
                        r.confirm_time_seconds = round(time.time() - t0, 2)
                        r.total_time_seconds = round(time.time() - broadcast_start, 2)
                        if rec and not isinstance(rec, Exception):
                            if rec.status == 1:
                                r.status = "SUCCESS"
                                r.gas_used = rec.gas_used
                                r.minted_tokens = extract_minted_tokens_from_logs(
                                    getattr(rec, "logs", []) or [],
                                    r.wallet.address,
                                    preferred_contract=collection.contract_address,
                                )
                                return

                            r.status = "REVERTED"
                            r.error_message = "Transaction reverted on-chain"
                            meta = prepared_tx_meta.get(r.wallet.address)
                            if meta:
                                to_addr, val_wei, cdata_bytes = meta
                                cdata_hex = "0x" + cdata_bytes.hex()
                                try:
                                    try:
                                        await active_chain.call(
                                            to_addr,
                                            cdata_hex,
                                            from_address=r.wallet.address,
                                            value_wei=val_wei,
                                        )
                                    except TypeError:
                                        await active_chain.call(to_addr, cdata_hex)
                                except Exception as sim_ex:
                                    sim_raw = str(sim_ex)
                                    d_err = decode_seadrop_error(sim_raw)
                                    if d_err:
                                        r.error_message = f"Reverted: {d_err}"
                                    else:
                                        r.error_message = f"Reverted: {sim_raw[:120]}"

                                    is_not_active = (
                                        "0x13da22f2" in sim_raw.lower()
                                        or "0xd415a9ab" in sim_raw.lower()
                                        or (d_err and "notactive" in d_err.lower())
                                    )
                                    sim_or_dec_l = f"{sim_raw} {d_err}".lower()
                                    is_cached_sig_revert = (
                                        r_try == 0
                                        and r.os_cached
                                        and any(
                                            k in sim_or_dec_l
                                            for k in ("invalidsignature", "signaturealreadyused", "invalidsignedmintparameters", "0xd855c4f4", "0x900bb2c9", "0xf2611aac")
                                        )
                                    )
                                    if is_cached_sig_revert:
                                        try:
                                            t_fb1 = time.time()
                                            fb_act = await self.opensea.get_mint_action_hot(
                                                collection,
                                                r.wallet,
                                                r.quantity,
                                                stage,
                                                max_attempts=3,
                                                retry_interval_ms=10,
                                            )
                                            if (expected_price_wei == 0 and fb_act.value > 0) or (
                                                expected_price_wei is not None
                                                and fb_act.value > (expected_price_wei * fb_act.quantity)
                                            ):
                                                r.status = "CANCELLED_PRICE_EXCEEDED"
                                                r.error_message = "Fallback OpenSea calldata exceeded expected price"
                                                return
                                            next_nonce = nonces.get(r.wallet.address, 0) + 1
                                            nonces[r.wallet.address] = next_nonce
                                            retry_tx = {
                                                "type": 2,
                                                "chainId": chain_id,
                                                "nonce": next_nonce,
                                                "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                                                "maxFeePerGas": gas_fees.max_fee_per_gas,
                                                "gas": self.config.gas_limit,
                                                "to": to_checksum_address(fb_act.target),
                                                "value": fb_act.value,
                                                "data": fb_act.calldata,
                                            }
                                            retry_raw, retry_hash = await asyncio.to_thread(r.wallet.sign_transaction, retry_tx)
                                            prepared_tx_meta[r.wallet.address] = (
                                                to_checksum_address(fb_act.target),
                                                fb_act.value,
                                                fb_act.calldata,
                                            )
                                            await self._send_raw_sharded(active_chain, retry_raw, w_idx)
                                            r.tx_hash = retry_hash
                                            r.explorer_url = get_tx_explorer_url(chain_id, retry_hash)
                                            r.status = "PENDING"
                                            r.error_message = ""
                                            r.os_cached = False
                                            r.calldata_time_ms += int((time.time() - t_fb1) * 1000)
                                            r.os_attempts += getattr(fb_act, "attempts", 1)
                                            print(f"[T-0] {r.wallet.label}: Refreshed single signature after cached revert (nonce={next_nonce})")
                                            continue
                                        except Exception as fb_ex:
                                            r.status = "REVERTED"
                                            r.error_message = f"Reverted (Cached sig refresh failed: {fb_ex})"
                                            return
                                    if (
                                        r_try == 0
                                        and is_public
                                        and is_scheduled
                                        and is_not_active
                                        and time.time() < target_start_ts + 4.0
                                    ):
                                        await asyncio.sleep(0.20)
                                        try:
                                            next_nonce = nonces.get(r.wallet.address, 0) + 1
                                            nonces[r.wallet.address] = next_nonce
                                            retry_tx = {
                                                "type": 2,
                                                "chainId": chain_id,
                                                "nonce": next_nonce,
                                                "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                                                "maxFeePerGas": gas_fees.max_fee_per_gas,
                                                "gas": self.config.gas_limit,
                                                "to": to_addr,
                                                "value": val_wei,
                                                "data": cdata_bytes,
                                            }
                                            retry_raw, retry_hash = r.wallet.sign_transaction(retry_tx)
                                            await self._send_raw_sharded(active_chain, retry_raw, w_idx)
                                            r.tx_hash = retry_hash
                                            r.explorer_url = get_tx_explorer_url(chain_id, retry_hash)
                                            r.status = "PENDING"
                                            r.error_message = ""
                                            print(f"[T-0] {r.wallet.label}: Retrying after early NotActive (nonce={next_nonce})")
                                            continue
                                        except Exception as retry_ex:
                                            r.status = "REVERTED"
                                            r.error_message = f"Reverted (NotActive retry failed: {retry_ex})"
                            return
                        else:
                            r.status = "UNCONFIRMED"
                            r.error_message = "Timeout waiting for on-chain receipt"
                            return
                    except Exception as ex:
                        r.confirm_time_seconds = round(time.time() - t0, 2)
                        r.total_time_seconds = round(time.time() - broadcast_start, 2)
                        r.status = "FAILED"
                        r.error_message = str(ex)
                        return

            await asyncio.gather(*[track_receipt(r) for r in results])

            total_elapsed = round(time.time() - broadcast_start, 2)
            success_count = sum(1 for r in results if r.status == "SUCCESS")
            await notify(
                f"🏁 Mint Completed: <b>{success_count}/{len(results)} Wallets Succeeded</b> "
                f"in <b>{total_elapsed}s</b>! ⚡"
            )

            # 8. Optional Auto-Transfer & Post-Mint Auto-Sell at Top Offers
            success_results = [r for r in results if r.status == "SUCCESS"]
            has_transfer = bool(transfer_to and is_address(transfer_to.strip()) and success_count > 0)
            has_sell = bool(sell_count != 0 and success_count > 0)

            if has_sell:
                known_wallets: dict[str, WalletAccount] = {
                    w.address.lower(): w for w in (list(wallets) + list(available_wallets or []))
                }
                if has_transfer:
                    target_checksum = to_checksum_address(transfer_to.strip())
                    hub_wallet = known_wallets.get(target_checksum.lower())
                    if hub_wallet is not None:
                        await self._transfer_minted_nfts(
                            active_chain=active_chain,
                            chain_id=chain_id,
                            results=success_results,
                            transfer_to=target_checksum,
                            notify=notify,
                        )
                        hub_units = self._build_sell_units(
                            [r for r in success_results if r.transfer_status in ("SENT", "SKIPPED_SAME_WALLET")],
                            override_wallet=hub_wallet,
                        )
                        self.last_sell_summary = await self._sell_minted_nfts(
                            active_chain=active_chain,
                            chain_id=chain_id,
                            collection=collection,
                            units=hub_units,
                            requested_count=sell_count,
                            sell_min_price=sell_min_price,
                            sell_min_currency=sell_min_currency,
                            fast_mode=fast_mode,
                            mode="consolidated_1_wallet",
                            seller_address=target_checksum,
                            notify=notify,
                        )
                    else:
                        await notify(
                            "ℹ️ <b>Auto-Sell Notice:</b> <code>/to</code> target is an external wallet (key not in bot). "
                            "Selling requested NFTs from mint wallets first, then transferring leftovers..."
                        )
                        direct_units = self._build_sell_units(success_results)
                        sell_summary = await self._sell_minted_nfts(
                            active_chain=active_chain,
                            chain_id=chain_id,
                            collection=collection,
                            units=direct_units,
                            requested_count=sell_count,
                            sell_min_price=sell_min_price,
                            sell_min_currency=sell_min_currency,
                            fast_mode=fast_mode,
                            mode="multi_wallet",
                            seller_address="",
                            notify=notify,
                        )
                        self.last_sell_summary = sell_summary
                        self._remove_sold_tokens_before_transfer(success_results, sell_summary)
                        leftover_results = [r for r in success_results if r.minted_tokens]
                        for r in success_results:
                            if not r.minted_tokens:
                                r.transfer_to = target_checksum
                                r.transfer_status = "SOLD_BEFORE_TRANSFER"
                        if leftover_results:
                            await self._transfer_minted_nfts(
                                active_chain=active_chain,
                                chain_id=chain_id,
                                results=leftover_results,
                                transfer_to=target_checksum,
                                notify=notify,
                            )
                else:
                    direct_units = self._build_sell_units(success_results)
                    self.last_sell_summary = await self._sell_minted_nfts(
                        active_chain=active_chain,
                        chain_id=chain_id,
                        collection=collection,
                        units=direct_units,
                        requested_count=sell_count,
                        sell_min_price=sell_min_price,
                        sell_min_currency=sell_min_currency,
                        fast_mode=fast_mode,
                        mode="multi_wallet",
                        seller_address="",
                        notify=notify,
                    )
            elif has_transfer:
                await self._transfer_minted_nfts(
                    active_chain=active_chain,
                    chain_id=chain_id,
                    results=success_results,
                    transfer_to=transfer_to.strip(),
                    notify=notify,
                )

            return results

        finally:
            try:
                self.opensea.stop_heartbeat(collection.slug)
            except TypeError:
                self.opensea.stop_heartbeat()
            if nonces_reserved:
                await NonceTracker.release_nonces(chain_id, addresses, broadcasted=broadcast_started)
            if should_close_active_chain:
                await active_chain.close()

    @staticmethod
    def _format_transfer_error(ex: Exception) -> str:
        msg = str(ex)
        decoded = decode_seadrop_error(msg)
        if decoded:
            return f"Not able to send ({decoded})"
        clean = msg.replace("RPC Error [eth_call]: ", "").strip()
        if len(clean) > 90:
            clean = clean[:87] + "..."
        return f"Not able to send ({clean or 'NFT transfer blocked'})"

    async def _transfer_minted_nfts(
        self,
        active_chain: ChainClient,
        chain_id: int,
        results: list[WalletMintResult],
        transfer_to: str,
        notify: Callable[[str], asyncio.Future[Any] | Any],
    ) -> None:
        """Simulate & transfer newly minted NFTs per wallet; marks NOT_ABLE_TO_SEND cleanly for soulbound/locked drops."""
        target_checksum = to_checksum_address(transfer_to)
        short_target = f"{target_checksum[:6]}...{target_checksum[-4:]}"
        await notify(f"📤 Auto-transferring minted NFT(s) to <code>{short_target}</code>...")

        addrs = [r.wallet.address for r in results]
        try:
            nonces_map, balances_map, gas_fees = await asyncio.gather(
                active_chain.get_nonces_batch(addrs),
                active_chain.get_balances_batch(addrs),
                active_chain.get_gas_fees(
                    fee_multiplier=self.config.fee_multiplier,
                    priority_fee_gwei=self.config.max_priority_fee_gwei,
                ),
            )
        except Exception as ex:
            for r in results:
                r.transfer_to = target_checksum
                r.transfer_status = "NOT_ABLE_TO_SEND"
                r.transfer_error = self._format_transfer_error(ex)
            await notify(f"⚠️ Auto-transfer failed before broadcast: {r.transfer_error}")
            return

        async def _send_wallet_tokens(r: WalletMintResult, t_idx: int = 0) -> None:
            r.transfer_to = target_checksum
            if r.wallet.address.lower() == target_checksum.lower():
                r.transfer_status = "SKIPPED_SAME_WALLET"
                return
            if not r.minted_tokens:
                r.transfer_status = "NOT_ABLE_TO_SEND"
                r.transfer_error = "Not able to send (no transferable NFT log in receipt)"
                return

            nonce = nonces_map.get(r.wallet.address, 0)
            balance = balances_map.get(r.wallet.address, 0)

            for tok in r.minted_tokens:
                if tok.standard == "ERC1155":
                    cdata = encode_erc1155_safe_transfer_from(
                        r.wallet.address, target_checksum, tok.token_id, tok.amount
                    )
                else:
                    cdata = encode_erc721_transfer_from(r.wallet.address, target_checksum, tok.token_id)

                cdata_hex = "0x" + cdata.hex()
                # Pre-flight eth_call detects soulbound / non-transferable NFTs without wasting gas!
                try:
                    try:
                        await active_chain.call(tok.contract, cdata_hex, from_address=r.wallet.address)
                    except TypeError:
                        await active_chain.call(tok.contract, cdata_hex)
                except Exception as sim_ex:
                    r.transfer_status = "NOT_ABLE_TO_SEND"
                    r.transfer_error = self._format_transfer_error(sim_ex)
                    return

                if hasattr(active_chain, "estimate_gas"):
                    gas_limit = await active_chain.estimate_gas(
                        tok.contract, cdata_hex, from_address=r.wallet.address, default_gas=120_000
                    )
                else:
                    gas_limit = 120_000

                needed_wei = gas_limit * gas_fees.max_fee_per_gas
                if balance < needed_wei:
                    r.transfer_status = "NOT_ABLE_TO_SEND"
                    r.transfer_error = "Not able to send (insufficient ETH for transfer gas)"
                    return

                tx_dict = {
                    "type": 2,
                    "chainId": chain_id,
                    "nonce": nonce,
                    "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                    "maxFeePerGas": gas_fees.max_fee_per_gas,
                    "gas": gas_limit,
                    "to": to_checksum_address(tok.contract),
                    "value": 0,
                    "data": cdata,
                }
                raw_bytes, tx_hash = r.wallet.sign_transaction(tx_dict)
                try:
                    await self._send_raw_sharded(active_chain, raw_bytes, t_idx)
                    rec = await active_chain.wait_for_receipt(tx_hash, timeout_seconds=30.0, poll_interval=0.2)
                except Exception as tx_ex:
                    r.transfer_status = "NOT_ABLE_TO_SEND"
                    r.transfer_error = self._format_transfer_error(tx_ex)
                    return

                if rec and rec.status == 1:
                    r.transfer_tx_hashes.append(tx_hash)
                    nonce += 1
                    eff_price = rec.effective_gas_price or gas_fees.max_fee_per_gas
                    balance = max(0, balance - (rec.gas_used * eff_price))
                elif rec and rec.status == 0:
                    r.transfer_status = "NOT_ABLE_TO_SEND"
                    r.transfer_error = "Not able to send (NFT transfer reverted on-chain)"
                    return
                else:
                    r.transfer_status = "NOT_ABLE_TO_SEND"
                    r.transfer_error = "Not able to send (timeout waiting for transfer receipt)"
                    return

            r.transfer_status = "SENT"

        await asyncio.gather(*[_send_wallet_tokens(r, i) for i, r in enumerate(results)], return_exceptions=True)
        sent_cnt = sum(1 for r in results if r.transfer_status == "SENT")
        fail_cnt = sum(1 for r in results if r.transfer_status == "NOT_ABLE_TO_SEND")
        if fail_cnt == 0:
            await notify(f"📤 <b>Auto-Transfer Done:</b> {sent_cnt}/{len(results)} wallet(s) sent to <code>{short_target}</code>!")
        else:
            await notify(f"📤 <b>Auto-Transfer Done:</b> {sent_cnt} sent, <b>{fail_cnt} not able to send</b>.")

    @staticmethod
    def _build_sell_units(
        results: list[WalletMintResult],
        override_wallet: WalletAccount | None = None,
    ) -> list[_SellUnit]:
        units: list[_SellUnit] = []
        idx = 0
        for r in results:
            owner_wallet = override_wallet or r.wallet
            for tok in (r.minted_tokens or []):
                contract = getattr(tok, "contract", "")
                standard = getattr(tok, "standard", "ERC721")
                token_id = int(getattr(tok, "token_id", 0))
                amount = max(1, int(getattr(tok, "amount", 1)))
                copies = amount if standard == "ERC1155" else 1
                for _ in range(copies):
                    units.append(
                        _SellUnit(
                            wallet=owner_wallet,
                            contract=contract,
                            standard=standard,
                            token_id=token_id,
                            mint_result=r,
                            orig_index=idx,
                        )
                    )
                    idx += 1
        return units

    @staticmethod
    def _remove_sold_tokens_before_transfer(
        results: list[WalletMintResult],
        summary: AutoSellSummary,
    ) -> None:
        sold_counts: dict[tuple[str, str, int], int] = {}
        for item in summary.items:
            if item.status == "SOLD":
                key = (item.wallet_address.lower(), item.contract.lower(), int(item.token_id))
                sold_counts[key] = sold_counts.get(key, 0) + 1
        if not sold_counts:
            return
        for r in results:
            remaining: list[Any] = []
            for tok in (r.minted_tokens or []):
                key = (r.wallet.address.lower(), getattr(tok, "contract", "").lower(), int(getattr(tok, "token_id", 0)))
                to_drop = sold_counts.get(key, 0)
                if to_drop <= 0:
                    remaining.append(tok)
                    continue
                if getattr(tok, "standard", "ERC721") == "ERC1155":
                    amt = int(getattr(tok, "amount", 1))
                    if amt > to_drop:
                        sold_counts[key] = 0
                        tok.amount = amt - to_drop
                        remaining.append(tok)
                    else:
                        sold_counts[key] = to_drop - amt
                else:
                    sold_counts[key] = to_drop - 1
            r.minted_tokens = remaining

    async def _sell_minted_nfts(
        self,
        active_chain: ChainClient,
        chain_id: int,
        collection: CollectionInfo,
        units: list[_SellUnit],
        requested_count: int,
        sell_min_price: float,
        sell_min_currency: str,
        fast_mode: bool,
        mode: str,
        seller_address: str,
        notify: Callable[[str], asyncio.Future[Any] | Any],
    ) -> AutoSellSummary:
        """Accept top OpenSea offers using waterfall pricing up to `requested_count` NFTs."""
        total_units = len(units)
        target_sell = total_units if requested_count < 0 else min(total_units, requested_count)
        summary = AutoSellSummary(
            requested_count=requested_count,
            target_count=target_sell,
            total_minted_units=total_units,
            kept_count=total_units,
            mode=mode,
            seller_address=seller_address,
        )
        if total_units == 0 or target_sell <= 0:
            summary.stop_reason = "No minted transferable NFT token ID found" if total_units == 0 else ""
            if total_units == 0:
                await notify("⚠️ <b>Auto-Sell Skipped:</b> No minted transferable NFT token ID found in receipts.")
            return summary

        await notify(
            f"💰 <b>Auto-Sell Starting:</b> Checking top OpenSea offers for <b>{target_sell}/{total_units}</b> NFT(s)..."
        )

        native_sym = get_chain_info(chain_id).get("symbol", "ETH")
        native_usd_rate = 2600.0
        try:
            if hasattr(active_chain, "get_native_price_usd"):
                native_usd_rate = await active_chain.get_native_price_usd(native_sym)
            elif hasattr(active_chain, "get_eth_price_usd"):
                native_usd_rate = await active_chain.get_eth_price_usd()
        except Exception:
            native_usd_rate = {"BNB": 600.0, "POL": 0.5, "MATIC": 0.5, "HYPE": 25.0}.get(native_sym, 2600.0)

        usd_rates = {
            native_sym: native_usd_rate,
            f"W{native_sym}": native_usd_rate,
            "NATIVE": native_usd_rate,
        }

        if not hasattr(self.opensea, "fetch_sell_offers_waterfall") or not hasattr(self.opensea, "get_offer_fulfillment_data"):
            summary.stop_reason = "OpenSea offer client unavailable"
            await notify("⚠️ <b>Auto-Sell Skipped:</b> OpenSea offer endpoint not available.")
            return summary

        try:
            waterfall = await self.opensea.fetch_sell_offers_waterfall(
                collection,
                token_ids=[u.token_id for u in units],
                usd_rates=usd_rates,
            )
        except Exception as ex:
            summary.stop_reason = f"Failed to load OpenSea offers: {str(ex)[:90]}"
            await notify(f"⚠️ <b>Auto-Sell Failed:</b> {summary.stop_reason}")
            return summary

        if not waterfall.offers:
            summary.stop_reason = "No active OpenSea offers found"
            await notify("ℹ️ <b>Auto-Sell Finished:</b> No active OpenSea offers found — all NFTs kept.")
            return summary

        # Verify at least one offer satisfies minimum threshold before querying nonces/RPC
        any_qualifying = any(
            waterfall.best_price_for_token(
                u.token_id,
                min_price=sell_min_price,
                min_currency=sell_min_currency,
                native_usd_rate=native_usd_rate,
            )
            is not None
            for u in units
        )
        if not any_qualifying:
            summary.stop_reason = (
                f"Best live offer is below min (${sell_min_price:.2f})"
                if sell_min_currency == "USD"
                else f"Best live offer is below min ({sell_min_price:g} {native_sym})"
            )
            await notify(f"🛑 <b>Auto-Sell Stopped:</b> {summary.stop_reason} — all {total_units} NFT(s) kept safely.")
            return summary

        seller_addrs = list(dict.fromkeys(u.wallet.address for u in units))
        try:
            nonces_map, balances_map, gas_fees = await asyncio.gather(
                active_chain.get_nonces_batch(seller_addrs),
                active_chain.get_balances_batch(seller_addrs),
                active_chain.get_gas_fees(
                    fee_multiplier=max(self.config.fee_multiplier, 1.5),
                    priority_fee_gwei=self.config.max_priority_fee_gwei,
                    fast_mode=fast_mode,
                ),
            )
        except Exception as ex:
            summary.stop_reason = f"RPC setup error before sell: {str(ex)[:90]}"
            await notify(f"⚠️ <b>Auto-Sell Failed:</b> {summary.stop_reason}")
            return summary

        # Order units: funded wallets first, highest available token-specific offer first, preserve mint order
        def _unit_rank(u: _SellUnit) -> tuple[int, float, int]:
            has_gas = 1 if balances_map.get(u.wallet.address, 0) > 0 else 0
            best_o = waterfall.best_price_for_token(
                u.token_id,
                min_price=sell_min_price,
                min_currency=sell_min_currency,
                native_usd_rate=native_usd_rate,
            )
            best_usd = best_o.usd_price if best_o is not None else -1.0
            return (-has_gas, -best_usd, u.orig_index)

        ordered_units = sorted(units, key=_unit_rank)

        waterfall_lock = asyncio.Lock()
        state_lock = asyncio.Lock()
        wallet_locks: dict[str, asyncio.Lock] = {addr.lower(): asyncio.Lock() for addr in seller_addrs}
        wallet_state: dict[str, dict[str, Any]] = {
            addr.lower(): {
                "nonce": nonces_map.get(addr, 0),
                "balance": balances_map.get(addr, 0),
                "approved": {},
            }
            for addr in seller_addrs
        }
        skipped_pairs: set[tuple[str, int]] = set()
        sold_items: list[AutoSellItem] = []
        other_items: list[AutoSellItem] = []
        next_idx = 0
        in_flight = 0
        saw_below_min = False

        async def _ensure_operator_approved(
            unit: _SellUnit,
            operator: str,
            ws: dict[str, Any],
        ) -> tuple[bool, str]:
            ap_key = (unit.contract.lower(), operator.lower())
            if ws["approved"].get(ap_key):
                return True, ""

            is_approved = False
            try:
                ap_calldata = encode_is_approved_for_all(unit.wallet.address, operator)
                try:
                    ap_hex = await active_chain.call(unit.contract, ap_calldata, from_address=unit.wallet.address)
                except TypeError:
                    ap_hex = await active_chain.call(unit.contract, ap_calldata)
                is_approved = decode_bool_result(ap_hex)
            except Exception:
                is_approved = False

            if is_approved:
                ws["approved"][ap_key] = True
                return True, ""

            set_ap_bytes = encode_set_approval_for_all(operator, True)
            set_ap_hex = "0x" + set_ap_bytes.hex()
            if hasattr(active_chain, "estimate_gas"):
                try:
                    ap_gas = await active_chain.estimate_gas(
                        unit.contract, set_ap_hex, from_address=unit.wallet.address, default_gas=75_000
                    )
                except Exception:
                    ap_gas = 75_000
            else:
                ap_gas = 75_000

            needed_wei = ap_gas * gas_fees.max_fee_per_gas
            if ws["balance"] < needed_wei:
                return False, "Insufficient ETH for Seaport approval gas"

            ap_tx = {
                "type": 2,
                "chainId": chain_id,
                "nonce": ws["nonce"],
                "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                "maxFeePerGas": gas_fees.max_fee_per_gas,
                "gas": ap_gas,
                "to": to_checksum_address(unit.contract),
                "value": 0,
                "data": set_ap_bytes,
            }
            raw_bytes, ap_hash = unit.wallet.sign_transaction(ap_tx)
            try:
                await self._send_raw_sharded(active_chain, raw_bytes, unit.orig_index)
                rec = await active_chain.wait_for_receipt(ap_hash, timeout_seconds=30.0, poll_interval=0.2)
            except Exception as ap_ex:
                return False, f"Approval tx failed: {str(ap_ex)[:70]}"

            ws["nonce"] += 1
            if rec:
                eff_p = rec.effective_gas_price or gas_fees.max_fee_per_gas
                ws["balance"] = max(0, ws["balance"] - (rec.gas_used * eff_p))
            if not rec or rec.status != 1:
                return False, "Approval transaction reverted or timed out"

            ws["approved"][ap_key] = True
            return True, ""

        async def _sell_single_unit(unit: _SellUnit) -> AutoSellItem:
            nonlocal saw_below_min
            last_err = ""
            addr_low = unit.wallet.address.lower()
            w_lock = wallet_locks[addr_low]
            ws = wallet_state[addr_low]

            for _ in range(6):
                async with waterfall_lock:
                    chosen = waterfall.reserve_best_for_token(
                        unit.token_id,
                        min_price=sell_min_price,
                        min_currency=sell_min_currency,
                        native_usd_rate=native_usd_rate,
                        skipped_pairs=skipped_pairs,
                    )
                    if chosen is None and sell_min_price > 0:
                        unfiltered = waterfall.best_price_for_token(unit.token_id, skipped_pairs=skipped_pairs)
                        if unfiltered is not None:
                            saw_below_min = True

                if chosen is None:
                    reason = last_err or (
                        "Remaining offers below min limit" if saw_below_min else "No matching offer remaining"
                    )
                    return AutoSellItem(
                        wallet_address=unit.wallet.address,
                        wallet_label=unit.wallet.label,
                        contract=unit.contract,
                        standard=unit.standard,
                        token_id=unit.token_id,
                        status="SKIPPED",
                        error=reason,
                    )

                try:
                    to_addr, value_wei, sell_calldata, conduit_key = await self.opensea.get_offer_fulfillment_data(
                        chosen,
                        collection,
                        unit.wallet.address,
                        unit.token_id,
                        units_to_fill=1,
                    )
                except Exception as f_ex:
                    err_low = str(f_ex).lower()
                    async with waterfall_lock:
                        if any(k in err_low for k in ("criteria", "trait", "merkle", "proof", "does not match")):
                            waterfall.release_reservation(chosen.order_hash)
                            skipped_pairs.add((chosen.order_hash, unit.token_id))
                        else:
                            waterfall.mark_dead(chosen.order_hash)
                    last_err = str(f_ex)[:90]
                    continue

                sell_hex = "0x" + sell_calldata.hex()
                async with w_lock:
                    operator = await resolve_conduit_operator(conduit_key, to_addr, active_chain)
                    ok_ap, ap_err = await _ensure_operator_approved(unit, operator, ws)
                    if not ok_ap:
                        async with waterfall_lock:
                            waterfall.release_reservation(chosen.order_hash)
                        return AutoSellItem(
                            wallet_address=unit.wallet.address,
                            wallet_label=unit.wallet.label,
                            contract=unit.contract,
                            standard=unit.standard,
                            token_id=unit.token_id,
                            status="FAILED",
                            error=ap_err,
                        )

                    # Free eth_call simulation catches snatched/cancelled offers without wasting gas
                    try:
                        try:
                            await active_chain.call(
                                to_addr, sell_hex, from_address=unit.wallet.address, value_wei=value_wei
                            )
                        except TypeError:
                            await active_chain.call(to_addr, sell_hex)
                    except Exception as sim_ex:
                        sim_low = str(sim_ex).lower()
                        async with waterfall_lock:
                            if any(k in sim_low for k in ("criteria", "trait", "proof")):
                                waterfall.release_reservation(chosen.order_hash)
                                skipped_pairs.add((chosen.order_hash, unit.token_id))
                            else:
                                waterfall.mark_dead(chosen.order_hash)
                        last_err = f"Offer unavailable ({str(sim_ex)[:65]})"
                        continue

                    if hasattr(active_chain, "estimate_gas"):
                        try:
                            sell_gas = await active_chain.estimate_gas(
                                to_addr,
                                sell_hex,
                                from_address=unit.wallet.address,
                                value_wei=value_wei,
                                default_gas=250_000,
                            )
                        except TypeError:
                            try:
                                sell_gas = await active_chain.estimate_gas(to_addr, sell_hex, unit.wallet.address)
                            except Exception:
                                sell_gas = 250_000
                        except Exception:
                            sell_gas = 250_000
                    else:
                        sell_gas = 250_000

                    needed_wei = value_wei + (sell_gas * gas_fees.max_fee_per_gas)
                    if ws["balance"] < needed_wei:
                        async with waterfall_lock:
                            waterfall.release_reservation(chosen.order_hash)
                        return AutoSellItem(
                            wallet_address=unit.wallet.address,
                            wallet_label=unit.wallet.label,
                            contract=unit.contract,
                            standard=unit.standard,
                            token_id=unit.token_id,
                            status="FAILED",
                            error="Insufficient ETH for sell tx gas",
                        )

                    sell_tx = {
                        "type": 2,
                        "chainId": chain_id,
                        "nonce": ws["nonce"],
                        "maxPriorityFeePerGas": gas_fees.max_priority_fee_per_gas,
                        "maxFeePerGas": gas_fees.max_fee_per_gas,
                        "gas": sell_gas,
                        "to": to_checksum_address(to_addr),
                        "value": value_wei,
                        "data": sell_calldata,
                    }
                    raw_bytes, sell_hash = unit.wallet.sign_transaction(sell_tx)
                    try:
                        await self._send_raw_sharded(active_chain, raw_bytes, unit.orig_index)
                        rec = await active_chain.wait_for_receipt(sell_hash, timeout_seconds=30.0, poll_interval=0.2)
                    except Exception as tx_ex:
                        async with waterfall_lock:
                            waterfall.mark_dead(chosen.order_hash)
                        last_err = f"Sell broadcast failed: {str(tx_ex)[:65]}"
                        continue

                    ws["nonce"] += 1
                    if rec:
                        eff_p = rec.effective_gas_price or gas_fees.max_fee_per_gas
                        ws["balance"] = max(0, ws["balance"] - value_wei - (rec.gas_used * eff_p))

                    if rec and rec.status == 1:
                        return AutoSellItem(
                            wallet_address=unit.wallet.address,
                            wallet_label=unit.wallet.label,
                            contract=unit.contract,
                            standard=unit.standard,
                            token_id=unit.token_id,
                            status="SOLD",
                            price_unit=chosen.price_unit,
                            currency=chosen.currency,
                            usd_price=chosen.usd_price,
                            tx_hash=sell_hash,
                            explorer_url=get_tx_explorer_url(chain_id, sell_hash),
                        )

                    async with waterfall_lock:
                        waterfall.mark_dead(chosen.order_hash)
                    last_err = "Sell reverted on-chain (offer likely taken)"

            return AutoSellItem(
                wallet_address=unit.wallet.address,
                wallet_label=unit.wallet.label,
                contract=unit.contract,
                standard=unit.standard,
                token_id=unit.token_id,
                status="FAILED",
                error=last_err or "Failed after offer retries",
            )

        async def _worker() -> None:
            nonlocal next_idx, in_flight
            while True:
                async with state_lock:
                    if len(sold_items) + in_flight >= target_sell or next_idx >= len(ordered_units):
                        return
                    unit = ordered_units[next_idx]
                    next_idx += 1
                    in_flight += 1

                item_res: AutoSellItem | None = None
                try:
                    item_res = await _sell_single_unit(unit)
                except Exception as w_ex:
                    item_res = AutoSellItem(
                        wallet_address=unit.wallet.address,
                        wallet_label=unit.wallet.label,
                        contract=unit.contract,
                        standard=unit.standard,
                        token_id=unit.token_id,
                        status="FAILED",
                        error=str(w_ex)[:80],
                    )
                finally:
                    async with state_lock:
                        in_flight -= 1
                        if item_res is not None:
                            if item_res.status == "SOLD":
                                sold_items.append(item_res)
                            else:
                                other_items.append(item_res)
                            if unit.mint_result is not None:
                                unit.mint_result.sell_records.append(
                                    {
                                        "token_id": item_res.token_id,
                                        "status": item_res.status,
                                        "price_unit": item_res.price_unit,
                                        "currency": item_res.currency,
                                        "usd_price": item_res.usd_price,
                                        "tx_hash": item_res.tx_hash,
                                        "error": item_res.error,
                                    }
                                )

        worker_count = 1 if mode == "consolidated_1_wallet" else min(4, max(1, target_sell))
        await asyncio.gather(*[_worker() for _ in range(worker_count)])

        totals_cur: dict[str, float] = {}
        total_usd = 0.0
        for s_it in sold_items:
            totals_cur[s_it.currency] = totals_cur.get(s_it.currency, 0.0) + s_it.price_unit
            total_usd += s_it.usd_price

        summary.sold_count = len(sold_items)
        summary.kept_count = max(0, total_units - len(sold_items))
        summary.totals_by_currency = totals_cur
        summary.total_usd = total_usd
        summary.items = sold_items + other_items
        if summary.sold_count < target_sell and saw_below_min:
            summary.stop_reason = (
                f"Stopped cleanly: remaining offers below min (${sell_min_price:.2f})"
                if sell_min_currency == "USD"
                else f"Stopped cleanly: remaining offers below min ({sell_min_price:g} {native_sym})"
            )
        elif summary.sold_count < target_sell and other_items:
            summary.stop_reason = other_items[-1].error

        totals_str = (
            ", ".join(f"{amt:.6g} {cur}" for cur, amt in totals_cur.items())
            if totals_cur
            else f"0 {native_sym}"
        )
        await notify(
            f"💰 <b>Auto-Sell Done:</b> Sold <b>{summary.sold_count}/{target_sell}</b> NFT(s) "
            f"(Kept: <b>{summary.kept_count}</b>) — Total: <b>{totals_str}</b> (~${total_usd:.2f})"
        )
        return summary

