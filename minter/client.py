"""High-performance OpenSea GraphQL and SIWE client with active session keepalive."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx
from eth_utils.address import is_address, to_checksum_address

from .config import mask_proxy_url, parse_proxy_list
from .constants import (
    APP_ID,
    GET_PUBLIC_DROP_SELECTOR,
    GRAPHQL_URL,
    OPENSEA_API_V2_URL,
    OPENSEA_SEADROP_ADDRESS,
    SITE_URL,
    SIWE_STATEMENT,
    get_chain_info,
    get_opensea_chain_slug,
)
from .seaport import (
    OfferWaterfall,
    OpenSeaOffer,
    encode_fulfillment_transaction,
    parse_opensea_offer,
)
from .wallet import WalletAccount

CONTRACT_QUERY = """
query MintCollectionByContract($contract: ContractIdentifierInput!) {
  collectionByContract(contract: $contract) {
    name
    slug
    address
    imageUrl
    chain { identifier networkId }
  }
}
"""

COLLECTION_QUERY = """
query MintCollectionMetadata($slug: String!) {
  collectionBySlug(slug: $slug) {
    __typename
    ... on Collection {
      name
      slug
      address
      imageUrl
      chain { identifier networkId }
    }
  }
  dropBySlug(slug: $slug) {
    __typename
    disabledReason
    identifier { contractAddress chain { identifier } }
    ... on Erc721SeaDropV1 {
      maxSupply
      totalSupply
    }
    stages {
      __typename
      uuid
      label
      stageType
      stageIndex
      startTime
      endTime
      maxTotalMintableByWallet
      price {
        token { unit symbol contractAddress chain { identifier } }
      }
    }
  }
}
"""

ELIGIBILITY_QUERY = """
query DropEligibilityQuery($collectionSlug: String!, $address: Address!) {
  dropBySlug(slug: $collectionSlug) {
    ... on Erc721SeaDropV1 { minterQuantityMinted(minter: $address) }
    accountStageEligibility {
      wallets {
        address
        quantityMinted
        stages {
          dropStageUuid
          isEligible
          maxTotalMintableByWallet
          price {
            token { unit symbol contractAddress chain { identifier } }
          }
        }
      }
    }
    stages {
      uuid
      stageType
      stageIndex
      isEligible
      eligibleMinterAddress
      maxTotalMintableByWallet
      eligibleMaxTotalMintableByWallet
      eligiblePrice {
        token { unit symbol contractAddress chain { identifier } }
      }
    }
  }
}
"""

MINT_ACTION_QUERY = """
query MintActionTimelineQuery(
  $address: Address!
  $fromAssets: [AssetQuantityInput!]!
  $toAssets: [AssetQuantityInput!]!
  $recipient: Address
) {
  swap(
    address: $address
    fromAssets: $fromAssets
    toAssets: $toAssets
    recipient: $recipient
    action: MINT
  ) {
    actions {
      ... on TransactionAction {
        transactionSubmissionData {
          to
          data
          value
        }
      }
    }
    errors { __typename }
  }
}
"""


@dataclass
class DropStage:
    uuid: str
    label: str
    stage_type: str  # PUBLIC_SALE, SIGNED_PRESALE, MERKLE_PRESALE
    stage_index: int
    start_time: str
    end_time: str
    start_timestamp: int
    end_timestamp: int
    max_per_wallet: int
    price_wei: int
    price_symbol: str
    price_unit: float

    @property
    def is_public(self) -> bool:
        return self.stage_type == "PUBLIC_SALE"

    def is_active(self, now_ts: int | None = None) -> bool:
        now = now_ts or int(time.time())
        return self.start_timestamp <= now < self.end_timestamp


@dataclass
class CollectionInfo:
    name: str
    slug: str
    contract_address: str
    image_url: str
    chain_identifier: str
    chain_id: int
    total_supply: int
    max_supply: int
    stages: list[DropStage]
    disabled_reason: str | None = None


def _jwt_is_expired(token: str, margin_seconds: float = 15.0) -> bool:
    """Return True if a JWT has an expired (or nearly expired) exp claim."""
    if not token or token.count(".") != 2:
        return False
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)):
            return time.time() >= (float(exp) - margin_seconds)
    except Exception:
        return False
    return False


def _format_slot_label(slot: str | None) -> str:
    """Return safe display label (Direct or masked proxy host:port) without credentials."""
    if slot is None:
        return "Direct"
    return mask_proxy_url(slot)


@dataclass
class MintAction:
    target: str
    value: int
    calldata: bytes
    quantity: int = 1
    attempts: int = 1
    last_status: str = "ok"
    ip_label: str = "Direct"
    count_429: int = 0
    count_timeouts: int = 0
    count_not_started: int = 0
    hedged: bool = False
    ttfb_ms: int = 0
    attempt_log: list[tuple[int, int, str, str, int]] = field(default_factory=list)


@dataclass
class WalletEligibility:
    is_eligible: bool
    price_wei: int = 0
    price_unit: float = 0.0
    price_symbol: str = "ETH"
    reason: str = ""
    max_mintable: int = 1

    @property
    def is_free(self) -> bool:
        return self.price_wei == 0

    def format_price(self, eth_usd_rate: float = 2500.0) -> str:
        if not self.is_eligible:
            return "Ineligible"
        if self.is_free:
            return "FREE ($0.00)"
        usd = self.price_unit * eth_usd_rate
        unit_str = f"{self.price_unit:.8f}".rstrip("0").rstrip(".") if self.price_unit > 0 else "0"
        return f"{unit_str} {self.price_symbol} (~${usd:.2f})"

    def __bool__(self) -> bool:
        return self.is_eligible

    def __iter__(self):
        # Backward compatibility for code doing `is_eligible, reason = ...`
        return iter((self.is_eligible, self.reason))


_eth_usd_cache = {"price": 2500.0, "timestamp": 0.0}
_native_usd_caches: dict[str, dict[str, float]] = {}


async def get_eth_usd_rate(symbol: str = "ETH") -> float:
    """Fetch current native token USD rate (ETH, BNB, POL, etc.) with 5-minute caching."""
    sym = (symbol or "ETH").strip().upper()
    now = time.time()
    if sym == "ETH":
        cache = _eth_usd_cache
    else:
        defaults = {"BNB": 600.0, "POL": 0.5, "MATIC": 0.5, "HYPE": 25.0, "LAVA": 0.5}
        cache = _native_usd_caches.setdefault(sym, {"price": defaults.get(sym, 2500.0), "timestamp": 0.0})

    if now - cache["timestamp"] < 300.0 and cache["timestamp"] > 0:
        return cache["price"]

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"https://api.binance.com/api/v3/ticker/price?symbol={sym}USDT")
            if resp.status_code == 200:
                p = float(resp.json().get("price", 0))
                if p > 0:
                    cache["price"] = p
                    cache["timestamp"] = now
                    return p
    except Exception:
        pass

    cg_id = {"ETH": "ethereum", "BNB": "binancecoin", "POL": "polygon-ecosystem-token"}.get(sym)
    if cg_id:
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies=usd")
                if resp.status_code == 200:
                    p = float(resp.json().get(cg_id, {}).get("usd", 0))
                    if p > 0:
                        cache["price"] = p
                        cache["timestamp"] = now
                        return p
        except Exception:
            pass

    return cache["price"]


class OpenSeaClient:
    def __init__(
        self,
        timeout_seconds: float = 10.0,
        api_key: str = "",
        proxies: list[str] | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key
        self.proxies: list[str] = parse_proxy_list(proxies)
        self._ip_slots: list[str | None] = [None] + list(self.proxies)
        self._wallet_proxy_map: dict[str, str | None] = {}
        self._proxy_cooloff: dict[str, float] = {}
        self._slot_latency_ms: dict[str | None, float] = {}
        self._slot_failed: set[str | None] = set()
        self._client: httpx.AsyncClient | None = None
        self._rest_client: httpx.AsyncClient | None = None
        self._rest_clients: dict[str | None, httpx.AsyncClient] = {}
        self._rest_rate_limited_until: float = 0.0
        self._wallet_clients: dict[str, httpx.AsyncClient] = {}  # legacy/test mock overrides
        self._ip_clients: dict[str | None, httpx.AsyncClient] = {}  # shared HTTP/2 pool per IP slot
        self._ip_auth_locks: dict[tuple[int, str | None], asyncio.Lock] = {}
        self._wallet_sessions: dict[str, dict[str, str]] = {}  # address -> cookies/headers
        self._wallet_tokens: dict[str, str] = {}  # address -> access_token
        self._hedge_clients: dict[str | None, httpx.AsyncClient] = {}
        self._ip_slot_sems: dict[tuple[int, str | None], asyncio.Semaphore] = {}
        self._mint_429_tripped: bool = False
        self._mint_429_logged: bool = False
        self._mint_exhausted_err: str | None = None
        self._mint_exhausted_stage: str | None = None
        self._mint_hedges_used: int = 0
        self._mint_max_hedges: int | None = None
        self._ip_429_cooloff: dict[str | None, float] = {}
        self._ip_timeout_cooloff: dict[str | None, float] = {}
        self._slot_inflight: dict[str | None, int] = {}
        self._heartbeat_task: asyncio.Task | None = None
        self._heartbeat_tasks: dict[str, asyncio.Task] = {}  # slug -> heartbeat task
        self._authenticated_wallets: set[str] = set()  # address -> authenticated
        self._wallet_stage_elig_cache: dict[tuple[str, str], dict[str, WalletEligibility]] = {}

    def reset_mint_state(self, max_hedges: int | None = None) -> None:
        """Reset per-mint 429 breaker, hedge budget, exhaustion stop, and cooldowns cleanly at mint start."""
        self._mint_429_tripped = False
        self._mint_429_logged = False
        self._mint_exhausted_err = None
        self._mint_exhausted_stage = None
        self._mint_hedges_used = 0
        self._mint_max_hedges = max_hedges
        self._ip_429_cooloff.clear()
        self._ip_timeout_cooloff.clear()
        self._slot_inflight.clear()

    def trip_429_circuit_breaker(self) -> bool:
        """Activate global per-mint 429 circuit breaker once and log on first trigger."""
        first = not self._mint_429_tripped
        self._mint_429_tripped = True
        if not self._mint_429_logged:
            self._mint_429_logged = True
            print("[T-0] 429 circuit breaker ON, hedging disabled")
        return first

    def _slot_is_cooled(self, slot: str | None) -> bool:
        now = time.time()
        return now < max(self._ip_429_cooloff.get(slot, 0.0), self._ip_timeout_cooloff.get(slot, 0.0))

    def _active_ip_slots(self) -> list[str | None]:
        now = time.time()
        healthy = [p for p in self.proxies if now >= self._proxy_cooloff.get(p, 0.0)]
        return [None] + healthy

    async def set_proxies(self, proxies: list[str]) -> None:
        """Hot-reload OpenSea proxy pool and reset wallet HTTP clients safely."""
        self.proxies = parse_proxy_list(proxies)
        self._ip_slots = [None] + list(self.proxies)
        self._wallet_proxy_map.clear()
        self._proxy_cooloff.clear()
        self._ip_429_cooloff.clear()
        self._ip_timeout_cooloff.clear()
        self._slot_inflight.clear()
        self._mint_429_tripped = False
        self._mint_429_logged = False
        self._mint_exhausted_err = None
        self._mint_exhausted_stage = None
        self._mint_hedges_used = 0
        self._mint_max_hedges = None
        self._slot_latency_ms.clear()
        self._slot_failed.clear()
        self._authenticated_wallets.clear()
        self._wallet_tokens.clear()
        self._wallet_stage_elig_cache.clear()
        for cl in list(self._wallet_clients.values()):
            if cl and not cl.is_closed:
                await cl.aclose()
        self._wallet_clients.clear()
        for icl in list(self._ip_clients.values()):
            if icl and not icl.is_closed:
                await icl.aclose()
        self._ip_clients.clear()
        self._ip_auth_locks.clear()
        for hcl in list(self._hedge_clients.values()):
            if hcl and not hcl.is_closed:
                await hcl.aclose()
        self._hedge_clients.clear()
        self._ip_slot_sems.clear()
        for rcl in list(self._rest_clients.values()):
            if rcl and not rcl.is_closed:
                await rcl.aclose()
        self._rest_clients.clear()

    def get_slot_tiers(
        self, slots: list[str | None] | None = None
    ) -> tuple[list[str | None], list[str | None], list[str | None]]:
        """Partition active slots into (fast_slots, slow_slots, ordered_usable) based on measured latencies."""
        active = list(slots) if slots is not None else self._active_ip_slots()
        if not active:
            return [], [], []

        measured_healthy = [
            s for s in active if s not in self._slot_failed and s in self._slot_latency_ms
        ]
        if not measured_healthy:
            return list(active), [], list(active)

        def _sort_key(item: tuple[int, str | None]) -> tuple[float, int, int]:
            orig_idx, slot = item
            if slot in self._slot_failed:
                return (99999.0, 1, orig_idx)
            lat = self._slot_latency_ms.get(slot)
            if lat is not None:
                return (lat, 0 if slot is None else 1, orig_idx)
            return (9999.0, 0 if slot is None else 1, orig_idx)

        ordered = [s for _, s in sorted(enumerate(active), key=_sort_key)]
        healthy_usable = [s for s in ordered if s not in self._slot_failed]
        usable = healthy_usable if healthy_usable else ordered

        measured_usable = [s for s in usable if s in self._slot_latency_ms]
        if not measured_usable:
            return list(usable), [], list(usable)

        fastest_ms = max(1.0, self._slot_latency_ms[measured_usable[0]])
        fast_cutoff_ms = max(fastest_ms * 2.5, fastest_ms + 45.0)
        fast_slots = [
            s for s in usable
            if s in self._slot_latency_ms and self._slot_latency_ms[s] <= fast_cutoff_ms
        ]
        if not fast_slots:
            fast_slots = [usable[0]]
        slow_slots = [s for s in usable if s not in fast_slots]
        return fast_slots, slow_slots, usable

    def build_slot_schedule(self, num_wallets: int, slots: list[str | None] | None = None) -> list[str | None]:
        """Compute speed-prioritized IP slot assignments for N wallets while keeping <=3 wallets/IP safe."""
        active = list(slots) if slots is not None else self._active_ip_slots()
        if num_wallets <= 0 or not active:
            return []

        fast_slots, slow_slots, usable = self.get_slot_tiers(active)
        if not any(s in self._slot_latency_ms and s not in self._slot_failed for s in active):
            return [usable[i % len(usable)] for i in range(num_wallets)]

        max_safe_per_ip = 3
        counts: dict[str | None, int] = {s: 0 for s in usable}
        schedule: list[str | None] = []

        # Phase 1: Fill Fast Tier slots evenly (1, then 2, then 3 wallets/IP) before touching slower IPs
        for round_cap in range(1, max_safe_per_ip + 1):
            for s in fast_slots:
                if len(schedule) >= num_wallets:
                    return schedule
                if counts[s] < round_cap:
                    schedule.append(s)
                    counts[s] += 1

        # Phase 2: Spread remaining wallets evenly across slower overflow slots (up to 3/IP)
        for round_cap in range(1, max_safe_per_ip + 1):
            for s in slow_slots:
                if len(schedule) >= num_wallets:
                    return schedule
                if counts[s] < round_cap:
                    schedule.append(s)
                    counts[s] += 1

        # Phase 3: Above 3*usable slots, round-robin fastest-first across all usable slots
        extra_idx = 0
        while len(schedule) < num_wallets:
            schedule.append(usable[extra_idx % len(usable)])
            extra_idx += 1
        return schedule

    def assign_wallet_proxies(
        self,
        wallets: list[WalletAccount],
        preserve_existing: bool = False,
    ) -> dict[str, str | None]:
        """Distribute wallets across Direct + proxy IP slots using speed-priority scheduling."""
        slots = self._active_ip_slots()
        slot_set = set(slots)
        if preserve_existing and wallets and all(
            w.address.lower() in self._wallet_proxy_map
            and self._wallet_proxy_map[w.address.lower()] in slot_set
            for w in wallets
        ):
            return {w.address.lower(): self._wallet_proxy_map[w.address.lower()] for w in wallets}

        schedule = self.build_slot_schedule(len(wallets), slots=slots)
        assigned: dict[str, str | None] = {}
        for idx, w in enumerate(wallets):
            addr = w.address.lower()
            target_slot = schedule[idx]
            prev_slot = self._wallet_proxy_map.get(addr, target_slot)
            was_mapped = addr in self._wallet_proxy_map
            self._wallet_proxy_map[addr] = target_slot
            if was_mapped and prev_slot != target_slot:
                old_cl = self._wallet_clients.pop(addr, None)
                if old_cl and not old_cl.is_closed:
                    try:
                        asyncio.get_running_loop().create_task(old_cl.aclose())
                    except RuntimeError:
                        pass
            assigned[addr] = target_slot
        return assigned

    def get_wallet_proxy(self, wallet_address: str) -> str | None:
        addr = wallet_address.lower()
        if addr not in self._wallet_proxy_map:
            slots = self._active_ip_slots()
            _, _, ordered = self.get_slot_tiers(slots)
            target_list = ordered if ordered else slots
            self._wallet_proxy_map[addr] = target_list[len(self._wallet_proxy_map) % len(target_list)]
        return self._wallet_proxy_map[addr]

    def invalidate_wallet_auth(self, wallet_address: str) -> None:
        """Clear cached SIWE auth/JWT only when a wallet token is actually rejected (401/403)."""
        addr = wallet_address.lower()
        self._authenticated_wallets.discard(addr)
        self._wallet_tokens.pop(addr, None)

    def get_ip_slot_semaphore(self, wallet_address: str, limit: int = 4) -> asyncio.Semaphore:
        """Per-IP concurrency limiter safely scoped to active asyncio loop, slot, and limit."""
        slot = self.get_wallet_proxy(wallet_address)
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (loop_id, slot, limit)
        sem = self._ip_slot_sems.get(key)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            self._ip_slot_sems[key] = sem
        return sem

    def rebalance_slow_slots_for_t0(
        self,
        wallets: list[WalletAccount],
        max_warm_ms: float = 90.0,
        max_per_ip: int = 4,
    ) -> list[str]:
        """At warmup, move wallets off slow (>90ms) proxy slots onto fastest healthy slots (up to 4/IP)."""
        active = [s for s in self._active_ip_slots() if s not in self._slot_failed]
        if len(active) <= 1:
            return []
        measured = [self._slot_latency_ms[s] for s in active if s in self._slot_latency_ms]
        if measured and min(measured) < max_warm_ms:
            cutoff_ms = max_warm_ms
        elif measured:
            cutoff_ms = max(max_warm_ms, min(measured) + 55.0)
        else:
            cutoff_ms = max_warm_ms
        slow_proxies = [
            s for s in active
            if s is not None and s in self._slot_latency_ms and self._slot_latency_ms[s] > cutoff_ms
        ]
        if not slow_proxies:
            return []
        healthy_fast = [s for s in active if s not in slow_proxies]
        if not healthy_fast:
            return []
        healthy_fast.sort(key=lambda s: self._slot_latency_ms.get(s, 9999.0))
        counts: dict[str | None, int] = {s: 0 for s in healthy_fast}
        for w in wallets:
            cur = self.get_wallet_proxy(w.address)
            if cur in counts:
                counts[cur] += 1

        dropped_labels: list[str] = []
        moved_any = False
        for w in wallets:
            addr = w.address.lower()
            cur = self._wallet_proxy_map.get(addr)
            if cur not in slow_proxies:
                continue
            cur_ms = self._slot_latency_ms.get(cur, 9999.0)
            target = min(healthy_fast, key=lambda s: (counts[s], self._slot_latency_ms.get(s, 9999.0)))
            if counts[target] >= max_per_ip or self._slot_latency_ms.get(target, 9999.0) >= cur_ms:
                continue
            self._wallet_proxy_map[addr] = target
            counts[target] += 1
            old_cl = self._wallet_clients.pop(addr, None)
            if old_cl and not old_cl.is_closed:
                try:
                    asyncio.get_running_loop().create_task(old_cl.aclose())
                except RuntimeError:
                    pass
            moved_any = True
            lbl = _format_slot_label(cur)
            if lbl not in dropped_labels:
                dropped_labels.append(lbl)
        if moved_any:
            for sp in slow_proxies:
                if all(self._wallet_proxy_map.get(w.address.lower()) != sp for w in wallets):
                    self._slot_failed.add(sp)
        return dropped_labels

    def format_ip_ranking(self, dropped_labels: list[str] | None = None) -> str:
        """Format measured IP slot warm latencies sorted fastest-first."""
        dropped_set = set(dropped_labels or [])
        active = self._active_ip_slots()
        ranked = sorted(
            active,
            key=lambda s: (
                1 if s in self._slot_failed else 0,
                self._slot_latency_ms.get(s, 9999.0),
                0 if s is None else 1,
            ),
        )
        parts: list[str] = []
        for s in ranked:
            lbl = _format_slot_label(s)
            lat = self._slot_latency_ms.get(s)
            lat_str = f"{int(round(lat))}ms" if lat is not None and lat < 90000 else "fail"
            if lbl in dropped_set:
                lat_str += "(moved)"
            elif s in self._slot_failed:
                lat_str += "(failed)"
            parts.append(f"{lbl}={lat_str}")
        return ", ".join(parts)

    async def get_ip_client(self, slot: str | None) -> httpx.AsyncClient:
        """Shared persistent HTTP/2 client pool per IP slot (one TCP/TLS pool per IP, never per wallet)."""
        cl = self._ip_clients.get(slot)
        if cl is None or cl.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": self.timeout_seconds,
                "headers": {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"},
                "limits": httpx.Limits(max_connections=30, max_keepalive_connections=30, keepalive_expiry=120.0),
                "http2": True,
                "follow_redirects": True,
            }
            if slot:
                kwargs["proxy"] = slot
            cl = httpx.AsyncClient(**kwargs)
            self._ip_clients[slot] = cl
        return cl

    async def get_alternate_wallet_client(
        self, wallet_address: str
    ) -> tuple[httpx.AsyncClient | None, str | None]:
        """Return a warm HTTP/2 client on a DIFFERENT healthy uncooled IP slot balanced by live load."""
        primary_slot = self.get_wallet_proxy(wallet_address)
        other_slots = [
            s for s in self._active_ip_slots()
            if s != primary_slot and s not in self._slot_failed and not self._slot_is_cooled(s)
        ]
        if not other_slots:
            return None, primary_slot
        measured = [s for s in other_slots if s in self._slot_latency_ms]
        if measured:
            fastest = min(self._slot_latency_ms[s] for s in measured)
            fast_alts = [s for s in other_slots if s in self._slot_latency_ms and self._slot_latency_ms[s] <= max(150.0, fastest + 60.0)]
            if len(fast_alts) < min(2, len(other_slots)):
                sorted_usable = sorted(other_slots, key=lambda s: self._slot_latency_ms.get(s, 9999.0))
                fast_alts = [s for s in sorted_usable[:min(3, len(sorted_usable))] if self._slot_latency_ms.get(s, 200.0) <= 300.0] or sorted_usable
            pool = fast_alts or sorted(other_slots, key=lambda s: self._slot_latency_ms.get(s, 9999.0))
        else:
            pool = other_slots
        min_load = min(self._slot_inflight.get(s, 0) for s in pool)
        least_loaded = [s for s in pool if self._slot_inflight.get(s, 0) == min_load]
        idx = sum(ord(c) for c in wallet_address.lower()) % len(least_loaded)
        alt_slot = least_loaded[idx]
        hcl = self._hedge_clients.get(alt_slot)
        if hcl is not None and not hcl.is_closed:
            return hcl, alt_slot
        return await self.get_ip_client(alt_slot), alt_slot

    async def get_ready_wallet_client(
        self, wallet_address: str, prefer_uncooled: bool = True
    ) -> tuple[httpx.AsyncClient, str | None]:
        """Return the wallet client or shift onto a free uncooled healthy IP if its primary IP is in 429 cooloff."""
        primary_slot = self.get_wallet_proxy(wallet_address)
        if prefer_uncooled and self._slot_is_cooled(primary_slot):
            alt_cl, alt_slot = await self.get_alternate_wallet_client(wallet_address)
            if alt_cl is not None and alt_slot != primary_slot:
                return alt_cl, alt_slot
        cl = await self.get_wallet_client(wallet_address)
        return cl, self._wallet_proxy_map.get(wallet_address.lower(), primary_slot)

    async def warmup_hedge_clients(self, slug: str) -> None:
        """Warm shared TLS/HTTP2 sockets across all active IP slots at T-2.5s and refresh warm latency."""
        active = [s for s in self._active_ip_slots() if s not in self._slot_failed]
        if not active:
            return
        hdrs = self._get_headers(slug=slug, include_api_key=False)

        async def _warm_slot(slot: str | None) -> None:
            hcl = self._hedge_clients.get(slot)
            if hcl is None or hcl.is_closed:
                hcl = await self.get_ip_client(slot)
            t0 = time.time()
            try:
                resp = await asyncio.wait_for(
                    hcl.post(
                        GRAPHQL_URL,
                        json={"query": "query KeepWarm { __typename }", "variables": {}},
                        headers=hdrs,
                    ),
                    timeout=1.5,
                )
                if isinstance(hcl, httpx.AsyncClient):
                    hcl.cookies.clear()
                if getattr(resp, "status_code", 0) == 200 and isinstance(hcl, httpx.AsyncClient):
                    self._slot_latency_ms[slot] = float(max(1, int((time.time() - t0) * 1000)))
            except Exception:
                pass

        await asyncio.gather(*[_warm_slot(s) for s in active], return_exceptions=True)

    def get_ip_group_size(self, wallet_address: str, active_wallets: list[WalletAccount] | None = None) -> int:
        target_slot = self.get_wallet_proxy(wallet_address)
        if active_wallets:
            return sum(1 for w in active_wallets if self.get_wallet_proxy(w.address) == target_slot)
        return max(1, sum(1 for v in self._wallet_proxy_map.values() if v == target_slot))

    def get_wallet_slot_indices(
        self,
        wallets: list[WalletAccount],
        preserve_existing: bool = False,
    ) -> dict[str, tuple[int, int]]:
        """For each wallet address, return (index_within_same_ip, total_wallets_on_that_ip)."""
        self.assign_wallet_proxies(wallets, preserve_existing=preserve_existing)
        buckets: dict[str | None, list[str]] = {}
        for w in wallets:
            slot = self.get_wallet_proxy(w.address)
            buckets.setdefault(slot, []).append(w.address)
        res: dict[str, tuple[int, int]] = {}
        for addr_list in buckets.values():
            total = len(addr_list)
            for idx, addr in enumerate(addr_list):
                res[addr] = (idx, total)
        return res

    async def _fallback_wallet_to_direct(self, wallet_address: str, failed_proxy: str | None) -> None:
        addr = wallet_address.lower()
        if failed_proxy:
            self._proxy_cooloff[failed_proxy] = time.time() + 180.0
        self._wallet_proxy_map[addr] = None
        old_cl = self._wallet_clients.pop(addr, None)
        if old_cl and not old_cl.is_closed:
            try:
                await old_cl.aclose()
            except Exception:
                pass

    def _get_headers(
        self,
        wallet_address: str | None = None,
        slug: str | None = None,
        include_api_key: bool = True,
    ) -> dict[str, str]:
        """Construct standard OpenSea API headers including auth token and optional API key."""
        headers = {
            "accept": "application/json",
            "origin": SITE_URL,
            "referer": f"{SITE_URL}/collection/{slug}" if slug else f"{SITE_URL}/",
            "x-app-id": APP_ID,
        }
        if include_api_key and self.api_key:
            headers["x-api-key"] = self.api_key
        if wallet_address:
            token = self._wallet_tokens.get(wallet_address.lower())
            if token:
                headers["authorization"] = f"Bearer {token}"
                headers["cookie"] = f"access_token={token}"
        return headers

    async def get_client(self) -> httpx.AsyncClient:
        """General unauthenticated client for public collection metadata."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"},
                limits=httpx.Limits(max_connections=30, max_keepalive_connections=30, keepalive_expiry=120.0),
                http2=True,
                follow_redirects=True,
            )
        return self._client

    async def get_wallet_client(self, wallet_address: str) -> httpx.AsyncClient:
        """Return injected mock client if overridden in tests, else shared per-IP HTTP/2 client pool."""
        addr = wallet_address.lower()
        cl = self._wallet_clients.get(addr)
        if cl is not None and not cl.is_closed:
            return cl
        proxy_url = self.get_wallet_proxy(addr)
        return await self.get_ip_client(proxy_url)

    async def get_rest_client(self, wallet_address: str | None = None) -> httpx.AsyncClient:
        """Dedicated HTTP/1.1 parallel connection pool per IP slot for OpenSea REST API v2."""
        # Preserve direct client mock override when unproxied or tests assign _rest_client directly
        if wallet_address is None:
            if self._rest_client is None or self._rest_client.is_closed:
                self._rest_client = httpx.AsyncClient(
                    timeout=self.timeout_seconds,
                    headers={"accept": "application/json", "user-agent": "OpenSeaMintBot/2.0"},
                    limits=httpx.Limits(max_connections=30, max_keepalive_connections=30, keepalive_expiry=120.0),
                    http2=False,
                    follow_redirects=True,
                )
            return self._rest_client

        proxy_url = self.get_wallet_proxy(wallet_address)
        if proxy_url is None:
            return await self.get_rest_client(None)

        # Even if proxies are set, if a unit test injected a custom _rest_client mock directly (no real pool)
        if self._rest_client is not None and not isinstance(self._rest_client, httpx.AsyncClient):
            return self._rest_client

        rcl = self._rest_clients.get(proxy_url)
        if rcl is None or rcl.is_closed:
            rcl = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                headers={"accept": "application/json", "user-agent": "OpenSeaMintBot/2.0"},
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=20, keepalive_expiry=120.0),
                http2=False,
                proxy=proxy_url,
                follow_redirects=True,
            )
            self._rest_clients[proxy_url] = rcl
        return rcl

    async def warmup_rest(self) -> None:
        """Pre-warm TLS/HTTP sockets to api.opensea.io across Direct + all proxy slots."""
        if not self.api_key:
            return
        async def _warm_one(rcl: httpx.AsyncClient) -> None:
            try:
                await rcl.head(
                    f"{OPENSEA_API_V2_URL}/",
                    headers={"x-api-key": self.api_key, "accept": "application/json"},
                )
            except Exception:
                pass

        coros = []
        base_rcl = await self.get_rest_client(None)
        coros.append(_warm_one(base_rcl))
        for proxy_url in self.proxies:
            if time.time() < self._proxy_cooloff.get(proxy_url, 0.0):
                continue
            rcl = self._rest_clients.get(proxy_url)
            if rcl is None or rcl.is_closed:
                rcl = httpx.AsyncClient(
                    timeout=self.timeout_seconds,
                    headers={"accept": "application/json", "user-agent": "OpenSeaMintBot/2.0"},
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=20, keepalive_expiry=120.0),
                    http2=False,
                    proxy=proxy_url,
                    follow_redirects=True,
                )
                self._rest_clients[proxy_url] = rcl
            coros.append(_warm_one(rcl))
        await asyncio.gather(*coros, return_exceptions=True)

    async def test_proxies_opensea(self, proxies: list[str] | None = None) -> list[dict[str, Any]]:
        """Test Direct + all proxies against OpenSea GraphQL (handshake + warm RTT) and cache slot speeds."""
        parsed_arg = parse_proxy_list(proxies) if proxies is not None else list(self.proxies)
        targets: list[str | None] = [None] + parsed_arg

        async def _probe(slot: str | None) -> dict[str, Any]:
            label = "Direct (Server IP)" if slot is None else mask_proxy_url(slot)
            kwargs: dict[str, Any] = {
                "timeout": 7.0,
                "headers": {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"},
                "http2": True,
                "follow_redirects": True,
            }
            if slot:
                kwargs["proxy"] = slot
            try:
                async with httpx.AsyncClient(**kwargs) as cl:
                    t0 = time.time()
                    r1 = await cl.post(
                        GRAPHQL_URL,
                        json={"operationName": "DoctorCheck", "query": "query DoctorCheck { __typename }", "variables": {}},
                        headers=self._get_headers(),
                    )
                    cold_ms = int((time.time() - t0) * 1000)
                    if r1.status_code != 200:
                        return {"label": label, "proxy": slot, "ok": False, "status_code": r1.status_code, "cold_ms": cold_ms, "warm_ms": 0, "error": f"HTTP {r1.status_code}"}
                    t1 = time.time()
                    r2 = await cl.post(
                        GRAPHQL_URL,
                        json={"operationName": "DoctorCheck", "query": "query DoctorCheck { __typename }", "variables": {}},
                        headers=self._get_headers(),
                    )
                    warm_ms = int((time.time() - t1) * 1000)
                    if r2.status_code == 200:
                        return {"label": label, "proxy": slot, "ok": True, "status_code": 200, "cold_ms": cold_ms, "warm_ms": warm_ms, "error": ""}
                    return {"label": label, "proxy": slot, "ok": False, "status_code": r2.status_code, "cold_ms": cold_ms, "warm_ms": warm_ms, "error": f"HTTP {r2.status_code}"}
            except Exception as ex:
                return {"label": label, "proxy": slot, "ok": False, "status_code": 0, "cold_ms": 0, "warm_ms": 0, "error": f"{type(ex).__name__}: {str(ex)[:60]}"}

        raw_results = list(await asyncio.gather(*[_probe(s) for s in targets]))
        if proxies is None or parsed_arg == self.proxies:
            for res in raw_results:
                slot = res.get("proxy")
                if res.get("ok"):
                    self._slot_failed.discard(slot)
                    self._slot_latency_ms[slot] = float(max(1, res.get("warm_ms", 1)))
                else:
                    self._slot_failed.add(slot)
                    self._slot_latency_ms[slot] = 99999.0
            if not self._heartbeat_tasks:
                self._wallet_proxy_map.clear()

        raw_results.sort(
            key=lambda r: (
                0 if r.get("ok") else 1,
                r.get("warm_ms", 99999) if r.get("ok") else 99999,
                0 if r.get("proxy") is None else 1,
            )
        )
        return raw_results

    async def benchmark_slot_latencies(self, force: bool = False) -> dict[str | None, float]:
        """Measure Direct + active proxy latencies once if missing or when forced."""
        slots = self._active_ip_slots()
        if not force and slots and all(s in self._slot_latency_ms or s in self._slot_failed for s in slots):
            return dict(self._slot_latency_ms)
        try:
            await self.test_proxies_opensea()
        except Exception:
            pass
        return dict(self._slot_latency_ms)

    async def close(self) -> None:
        self.stop_heartbeat()
        self._authenticated_wallets.clear()
        self._wallet_tokens.clear()
        self._wallet_stage_elig_cache.clear()
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        if self._rest_client and not self._rest_client.is_closed:
            await self._rest_client.aclose()
        for rcl in self._rest_clients.values():
            if not rcl.is_closed:
                await rcl.aclose()
        self._rest_clients.clear()
        for cl in self._wallet_clients.values():
            if not cl.is_closed:
                await cl.aclose()
        self._wallet_clients.clear()
        for icl in self._ip_clients.values():
            if not icl.is_closed:
                await icl.aclose()
        self._ip_clients.clear()
        self._ip_auth_locks.clear()
        for hcl in self._hedge_clients.values():
            if not hcl.is_closed:
                await hcl.aclose()
        self._hedge_clients.clear()
        self._ip_slot_sems.clear()

    def clear_eligibility_cache(self, slug: str | None = None) -> None:
        """Clear cached stage eligibility so subsequent stages query fresh real-time minted counts."""
        if slug:
            self._wallet_stage_elig_cache = {
                k: v for k, v in self._wallet_stage_elig_cache.items() if k[0] != slug
            }
        else:
            self._wallet_stage_elig_cache.clear()

    def start_heartbeat(self, slug: str, wallets: list[WalletAccount], interval_seconds: int = 20) -> None:
        """Start background 20s session keepalive across active IP pools to prevent cold TLS handshakes."""
        self.stop_heartbeat(slug)
        task = asyncio.create_task(self._heartbeat_loop(slug, wallets, interval_seconds))
        self._heartbeat_tasks[slug] = task
        self._heartbeat_task = task

    def stop_heartbeat(self, slug: str | None = None) -> None:
        if slug is not None:
            task = self._heartbeat_tasks.pop(slug, None)
            if task and not task.done():
                task.cancel()
            if self._heartbeat_task == task:
                self._heartbeat_task = None
        else:
            for task in self._heartbeat_tasks.values():
                if not task.done():
                    task.cancel()
            self._heartbeat_tasks.clear()
            if self._heartbeat_task and not self._heartbeat_task.done():
                self._heartbeat_task.cancel()
            self._heartbeat_task = None

    async def _heartbeat_loop(self, slug: str, wallets: list[WalletAccount], interval_seconds: int) -> None:
        """Keeps shared HTTP/2 IP connections to gql.opensea.io warm without per-wallet KeepAlive spam."""
        while True:
            try:
                await asyncio.sleep(interval_seconds)
                tasks = []
                active_slots = [s for s in self._active_ip_slots() if s not in self._slot_failed]
                for slot in active_slots:
                    ip_cl = await self.get_ip_client(slot)
                    tasks.append(
                        ip_cl.post(
                            GRAPHQL_URL,
                            json={"query": "query KeepAlive { __typename }", "variables": {}},
                            headers=self._get_headers(slug=slug, include_api_key=False),
                        )
                    )
                for w in wallets:
                    mock_cl = self._wallet_clients.get(w.address.lower())
                    if mock_cl is not None and not getattr(mock_cl, "is_closed", False):
                        tasks.append(
                            mock_cl.post(
                                GRAPHQL_URL,
                                json={"query": "query KeepAlive { __typename }", "variables": {}},
                                headers=self._get_headers(w.address, slug=slug, include_api_key=False),
                            )
                        )
                if self.api_key:
                    tasks.append(self.warmup_rest())
                await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    @staticmethod
    def parse_slug(locator: str) -> str:
        s = locator.strip()
        if s.startswith("http://") or s.startswith("https://"):
            parsed = urlsplit(s)
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            if len(parts) >= 2 and parts[0] == "collection":
                return parts[1]
            if len(parts) >= 3 and parts[0] == "mint":
                return parts[1]
            if parts:
                return parts[-1]
        return s

    async def resolve_contract_to_slug(self, contract_address: str) -> str | None:
        """Resolve a contract address to an OpenSea collection slug."""
        client = await self.get_client()
        headers = self._get_headers()
        chains_to_try = ["ROBINHOOD", "INK", "SONEIUM", "ELYSIUM", "BSC", "BASE", "ARBITRUM", "ETHEREUM", "POLYGON", "OPTIMISM", "ZORA"]
        checksummed = to_checksum_address(contract_address)

        for chain in chains_to_try:
            try:
                resp = await client.post(
                    GRAPHQL_URL,
                    json={
                        "operationName": "MintCollectionByContract",
                        "query": CONTRACT_QUERY,
                        "variables": {"contract": {"address": checksummed, "chain": chain}},
                    },
                    headers=headers,
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", {})
                    coll = data.get("collectionByContract")
                    if coll and coll.get("slug"):
                        return coll["slug"]
            except Exception:
                continue
        return None

    async def fetch_onchain_collection(self, chain_client: Any, contract_address: str) -> CollectionInfo:
        """Fallback to resolve drop metadata directly from smart contract on-chain."""
        from eth_abi import decode
        from eth_utils import function_signature_to_4byte_selector

        checksummed = to_checksum_address(contract_address)

        # 1. Fetch token name
        try:
            name_sel = function_signature_to_4byte_selector("name()")
            res_name = await chain_client.call(checksummed, "0x" + name_sel.hex())
            name = decode(["string"], bytes.fromhex(res_name[2:]))[0]
        except Exception:
            name = f"Drop {checksummed[:6]}...{checksummed[-4:]}"

        # 2. Fetch getPublicDrop on SeaDrop
        addr_padded = bytes.fromhex(checksummed[2:].lower()).rjust(32, b"\x00")
        call_data = "0x" + (GET_PUBLIC_DROP_SELECTOR + addr_padded).hex()
        res_drop = await chain_client.call(OPENSEA_SEADROP_ADDRESS, call_data)
        decoded = decode(["uint80", "uint48", "uint48", "uint16", "uint16", "bool"], bytes.fromhex(res_drop[2:]))
        mint_price_wei, start_time, end_time, max_per_wallet, fee_bps, restrict_fee = decoded

        try:
            chain_id = await chain_client.get_chain_id()
        except Exception:
            chain_id = 4663

        st_time_str = datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat() if start_time else ""
        end_time_str = datetime.fromtimestamp(end_time, tz=timezone.utc).isoformat() if end_time else ""

        chain_meta = get_chain_info(chain_id)
        stage = DropStage(
            uuid="onchain_public_drop",
            label="Public Sale",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time=st_time_str,
            end_time=end_time_str,
            start_timestamp=start_time,
            end_timestamp=end_time or 2147483647,
            max_per_wallet=max_per_wallet or 1,
            price_wei=mint_price_wei,
            price_symbol=chain_meta.get("symbol", "ETH"),
            price_unit=mint_price_wei / 1e18,
        )

        return CollectionInfo(
            name=name,
            slug=contract_address.lower(),
            contract_address=checksummed,
            image_url="",
            chain_identifier=(
                "robinhood" if chain_id == 4663
                else "ink" if chain_id == 57073
                else "soneium" if chain_id == 1868
                else "elysium" if chain_id == 99901
                else "bsc" if chain_id == 56
                else "ethereum" if chain_id == 1
                else "evm"
            ),
            chain_id=chain_id,
            total_supply=0,
            max_supply=0,
            stages=[stage],
        )

    async def fetch_collection(self, locator: str, chain_client: Any = None) -> CollectionInfo:
        loc = locator.strip()
        is_addr = False
        try:
            if loc.startswith("0x") and len(loc) == 42:
                is_addr = is_address(loc)
        except Exception:
            is_addr = False

        if is_addr:
            slug = await self.resolve_contract_to_slug(loc)
            if not slug and chain_client:
                # Direct on-chain fallback
                return await self.fetch_onchain_collection(chain_client, loc)
            if not slug:
                raise ValueError(f"Could not find OpenSea collection for contract address {loc}")
        else:
            slug = self.parse_slug(loc)

        client = await self.get_client()
        payload = {
            "operationName": "MintCollectionMetadata",
            "query": COLLECTION_QUERY,
            "variables": {"slug": slug},
        }
        headers = self._get_headers(slug=slug)
        resp = await client.post(GRAPHQL_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json().get("data", {})
        coll_data = data.get("collectionBySlug")
        drop_data = data.get("dropBySlug")

        if not coll_data or not drop_data:
            raise ValueError(f"Collection '{slug}' not found or does not have a SeaDrop.")

        chain_info = coll_data.get("chain", {})
        chain_ident = chain_info.get("identifier", "ethereum")
        raw_net_id = chain_info.get("networkId")
        if raw_net_id is not None:
            chain_id = int(raw_net_id)
        else:
            ident_low = str(chain_ident or "").lower()
            chain_id = 56 if ident_low in ("bsc", "bnb", "binance", "bsc_mainnet") else 1

        stages: list[DropStage] = []
        for st in drop_data.get("stages", []):
            st_type = st.get("stageType", "PUBLIC_SALE")
            uuid = st.get("uuid", "")
            lbl = st.get("label") or ("Public Sale" if st_type == "PUBLIC_SALE" else "Presale")
            idx = int(st.get("stageIndex", 0))
            st_time = st.get("startTime", "")
            end_time = st.get("endTime", "")

            # Parse start and end timestamps
            try:
                start_ts = int(datetime.fromisoformat(st_time.replace("Z", "+00:00")).timestamp())
            except Exception:
                start_ts = 0
            try:
                end_ts = int(datetime.fromisoformat(end_time.replace("Z", "+00:00")).timestamp())
            except Exception:
                end_ts = 2147483647

            max_mint = int(st.get("maxTotalMintableByWallet") or 1)

            price_info = st.get("price", {}).get("token", {})
            raw_unit = price_info.get("unit") or 0
            unit_val = float(raw_unit)
            sym = price_info.get("symbol", "ETH")
            try:
                price_wei = int(Decimal(str(raw_unit)) * Decimal(10**18))
            except Exception:
                price_wei = int(unit_val * 1e18)

            stages.append(
                DropStage(
                    uuid=uuid,
                    label=lbl,
                    stage_type=st_type,
                    stage_index=idx,
                    start_time=st_time,
                    end_time=end_time,
                    start_timestamp=start_ts,
                    end_timestamp=end_ts,
                    max_per_wallet=max_mint,
                    price_wei=price_wei,
                    price_symbol=sym,
                    price_unit=unit_val,
                )
            )

        return CollectionInfo(
            name=coll_data.get("name", slug),
            slug=slug,
            contract_address=to_checksum_address(coll_data.get("address", "")),
            image_url=coll_data.get("imageUrl", ""),
            chain_identifier=chain_ident,
            chain_id=chain_id,
            total_supply=int(drop_data.get("totalSupply") or 0),
            max_supply=int(drop_data.get("maxSupply") or 0),
            stages=stages,
            disabled_reason=drop_data.get("disabledReason"),
        )

    @staticmethod
    def _get_retry_delay(resp: httpx.Response | None, attempt: int, base: float = 0.18, max_delay: float = 0.65) -> float:
        """Compute bounded short retry delay from Retry-After header (if real headers exist) or backoff."""
        if resp is not None:
            hdrs = getattr(resp, "headers", None)
            if isinstance(hdrs, (dict, httpx.Headers)):
                ra = hdrs.get("retry-after")
                if ra is not None:
                    try:
                        return min(max_delay, max(0.10, float(ra)))
                    except (TypeError, ValueError):
                        pass
        return min(max_delay, base * (1.5 ** attempt) + random.uniform(0.01, 0.05))

    async def authenticate_wallet(self, wallet: WalletAccount, chain_id: int, slug: str) -> None:
        """Authenticate wallet using SIWE on OpenSea with retry + automatic Direct IP fallback."""
        addr_lower = wallet.address.lower()
        existing_tok = self._wallet_tokens.get(addr_lower)
        if addr_lower in self._authenticated_wallets and existing_tok and not _jwt_is_expired(existing_tok):
            return

        req_timeout = min(4.5, max(2.0, float(self.timeout_seconds)))
        max_auth_tries = 3
        async def _run_auth_attempt() -> tuple[str, Any]:
            client = await self.get_wallet_client(wallet.address)
            assigned_proxy = self._wallet_proxy_map.get(addr_lower)
            is_shared_pool = addr_lower not in self._wallet_clients and isinstance(client, httpx.AsyncClient)
            try:
                loop_id = id(asyncio.get_running_loop())
            except RuntimeError:
                loop_id = 0
            lock_ctx = (
                self._ip_auth_locks.setdefault((loop_id, assigned_proxy), asyncio.Lock())
                if is_shared_pool
                else None
            )

            async def _inner() -> tuple[str, Any]:
                headers = {
                    "accept": "application/json",
                    "origin": SITE_URL,
                    "referer": f"{SITE_URL}/collection/{slug}",
                }
                if self.api_key and not assigned_proxy and not self.proxies:
                    headers["x-api-key"] = self.api_key
                if isinstance(client, httpx.AsyncClient):
                    client.cookies.clear()
                try:
                    # 1. Fetch nonce via POST (bounded 4.5s wait avoids 10s socket stalls blocking UI batch)
                    nonce_resp = await asyncio.wait_for(
                        client.post(f"{SITE_URL}/__api/auth/siwe/nonce", headers=headers),
                        timeout=req_timeout,
                    )
                    if nonce_resp.status_code == 403 and assigned_proxy:
                        return ("proxy_403", assigned_proxy)
                    if nonce_resp.status_code in (429, 500, 502, 503, 504):
                        return ("retry_resp", nonce_resp)
                    nonce_resp.raise_for_status()
                    nonce_data = nonce_resp.json()
                    nonce = nonce_data.get("nonce") if isinstance(nonce_data, dict) else str(nonce_data)

                    # 2. Construct SIWE message strictly per OpenSea requirements
                    domain = "opensea.io"
                    issued_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    address = wallet.address

                    message = (
                        f"{domain} wants you to sign in with your Ethereum account:\n{address}\n\n"
                        f"{SIWE_STATEMENT}\n\nURI: {SITE_URL}\nVersion: 1\nChain ID: {chain_id}\n"
                        f"Nonce: {nonce}\nIssued At: {issued_at}"
                    )

                    signature = wallet.sign_personal_message(message.encode("utf-8"))

                    # 3. Verify (forward any nonce cookies explicitly so shared IP client remains cookie-isolated)
                    verify_headers = dict(headers)
                    nonce_cookies = getattr(nonce_resp, "cookies", None)
                    if nonce_cookies and hasattr(nonce_cookies, "items"):
                        ck_pairs = [f"{k}={v}" for k, v in nonce_cookies.items()]
                        if ck_pairs:
                            verify_headers["cookie"] = "; ".join(ck_pairs)

                    verify_body = {
                        "message": {
                            "domain": domain,
                            "address": address,
                            "statement": SIWE_STATEMENT,
                            "uri": SITE_URL,
                            "version": "1",
                            "chainId": str(chain_id),
                            "nonce": nonce,
                            "issuedAt": issued_at,
                            "accountType": "Ethereum",
                        },
                        "signature": signature,
                        "chainArch": "EVM",
                    }
                    verify_resp = await asyncio.wait_for(
                        client.post(f"{SITE_URL}/__api/auth/siwe/verify", json=verify_body, headers=verify_headers),
                        timeout=req_timeout,
                    )
                    if verify_resp.status_code == 403 and assigned_proxy:
                        return ("proxy_403", assigned_proxy)
                    if verify_resp.status_code in (429, 500, 502, 503, 504):
                        return ("retry_soft", verify_resp)
                    if verify_resp.status_code == 200:
                        self._authenticated_wallets.add(addr_lower)
                        v_cookies = getattr(verify_resp, "cookies", None)
                        tok = v_cookies.get("access_token") if v_cookies and hasattr(v_cookies, "get") else None
                        if tok:
                            self._wallet_tokens[addr_lower] = str(tok)
                        else:
                            jar = getattr(getattr(client, "cookies", None), "jar", None) or []
                            for cookie in jar:
                                if getattr(cookie, "name", "") == "access_token":
                                    self._wallet_tokens[addr_lower] = cookie.value
                                    break
                    return ("done", None)
                finally:
                    if isinstance(client, httpx.AsyncClient):
                        client.cookies.clear()

            if lock_ctx is not None:
                async with lock_ctx:
                    return await _inner()
            return await _inner()

        for auth_try in range(max_auth_tries):
            assigned_proxy = self._wallet_proxy_map.get(addr_lower)
            try:
                outcome, obj = await _run_auth_attempt()
                if outcome == "proxy_403":
                    await self._fallback_wallet_to_direct(wallet.address, obj)
                    continue
                if outcome == "retry_resp":
                    if auth_try < max_auth_tries - 1:
                        await asyncio.sleep(self._get_retry_delay(obj, auth_try))
                        continue
                    obj.raise_for_status()
                if outcome == "retry_soft":
                    if auth_try < max_auth_tries - 1:
                        await asyncio.sleep(self._get_retry_delay(obj, auth_try))
                        continue
                    return
                return
            except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout):
                if assigned_proxy:
                    await self._fallback_wallet_to_direct(wallet.address, assigned_proxy)
                    continue
                if auth_try < max_auth_tries - 1:
                    await asyncio.sleep(self._get_retry_delay(None, auth_try))
                    continue
                raise
            except (httpx.TimeoutException, httpx.NetworkError, TimeoutError):
                if auth_try < max_auth_tries - 1:
                    await asyncio.sleep(self._get_retry_delay(None, auth_try))
                    continue
                raise

    async def authenticate_all_wallets(self, wallets: list[WalletAccount], chain_id: int, slug: str) -> None:
        """Benchmark unmeasured IP slots, assign speed-priority proxy slots, and authenticate concurrently."""
        if self.proxies and not self._wallet_clients:
            slots = self._active_ip_slots()
            if not all(s in self._slot_latency_ms or s in self._slot_failed for s in slots):
                await self.benchmark_slot_latencies()
        self.assign_wallet_proxies(wallets)
        tasks = [self.authenticate_wallet(w, chain_id, slug) for w in wallets]
        await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _build_mint_action(
        to_raw: str | None,
        data_raw: str,
        value_raw: Any,
        quantity: int,
        attempt: int,
    ) -> MintAction | None:
        if not isinstance(data_raw, str):
            return None
        hex_body = data_raw[2:] if data_raw.startswith(("0x", "0X")) else data_raw
        if not hex_body or (len(hex_body) % 2 != 0):
            return None
        try:
            calldata = bytes.fromhex(hex_body)
        except ValueError:
            return None

        target = to_checksum_address(to_raw or OPENSEA_SEADROP_ADDRESS)
        if isinstance(value_raw, str):
            val = int(value_raw, 16) if value_raw.startswith(("0x", "0X")) else int(value_raw or "0")
        else:
            val = int(value_raw or 0)
        return MintAction(target=target, value=val, calldata=calldata, quantity=quantity, attempts=attempt)

    async def _query_rest_mint_action_once(
        self,
        collection: CollectionInfo,
        wallet: WalletAccount,
        stage: DropStage,
        current_q: int,
        attempt: int,
    ) -> tuple[str, Any, float]:
        """Try official OpenSea API v2 drop mint endpoint; never blocks GQL fallback."""
        try:
            rest_cl = await self.get_rest_client(wallet.address)
            resp = await asyncio.wait_for(
                rest_cl.post(
                    f"{OPENSEA_API_V2_URL}/drops/{collection.slug}/mint",
                    json={
                        "minter": wallet.address,
                        "quantity": current_q,
                        "skip_balance_check": True,
                    },
                    headers={
                        "accept": "application/json",
                        "content-type": "application/json",
                        "x-api-key": self.api_key,
                    },
                ),
                timeout=1.5,
            )
            if resp.status_code == 200:
                payload = resp.json()
                tx_obj = payload.get("transaction") if isinstance(payload.get("transaction"), dict) else payload
                if isinstance(tx_obj, dict):
                    act = self._build_mint_action(
                        tx_obj.get("to"),
                        tx_obj.get("data", ""),
                        tx_obj.get("value", 0),
                        current_q,
                        attempt,
                    )
                    if act is not None:
                        return ("ok", act, 0.0)
                return ("unavailable", RuntimeError("Empty calldata from OpenSea REST API"), 0.0)

            if resp.status_code == 429:
                retry_hdr = resp.headers.get("retry-after")
                cooldown = 15.0
                if retry_hdr:
                    try:
                        cooldown = min(60.0, max(2.0, float(retry_hdr)))
                    except ValueError:
                        cooldown = 15.0
                self._rest_rate_limited_until = time.time() + cooldown
                return ("unavailable", RuntimeError("OpenSea REST API 429 rate limited"), 0.0)

            if resp.status_code in (400, 401, 403, 404, 405):
                cooldown = 300.0 if resp.status_code in (401, 403) else 120.0
                self._rest_rate_limited_until = time.time() + cooldown
                return ("unavailable", RuntimeError(f"OpenSea REST API HTTP {resp.status_code}"), 0.0)

            if resp.status_code == 422:
                body_lower = resp.text.lower()
                if any(k in body_lower for k in ("exceed", "allocation", "quantity", "maximum", "supply")):
                    if current_q > 1:
                        return ("decrement", RuntimeError("REST allocation exceeded"), 0.0)
                return ("unavailable", RuntimeError("REST 422"), 0.0)

            return ("unavailable", RuntimeError(f"OpenSea REST HTTP {resp.status_code}"), 0.0)
        except asyncio.TimeoutError:
            self._rest_rate_limited_until = max(self._rest_rate_limited_until, time.time() + 15.0)
            return ("unavailable", RuntimeError("OpenSea REST API timeout"), 0.0)
        except Exception as ex:
            return ("unavailable", ex, 0.0)

    async def _query_gql_mint_action_once(
        self,
        client: httpx.AsyncClient,
        stage: DropStage,
        variables: dict[str, Any],
        headers: dict[str, str],
        attempt: int,
        has_proxy: bool = False,
        req_timeout: float | None = None,
        trace: dict[str, Any] | None = None,
        attempt_429_idx: int = 0,
        attempt_err_idx: int = 0,
    ) -> tuple[str, Any, float]:
        """Execute one attempt against OpenSea GraphQL (os2-web) MintActionTimelineQuery."""
        t_q0 = time.time()

        def _set_trace(http_code: int, err_code: str, ttfb_val: int | None = None) -> None:
            if trace is not None:
                now_ms = int((time.time() - t_q0) * 1000)
                trace["http_status"] = http_code
                trace["code"] = err_code
                trace["ms"] = now_ms
                trace["ttfb_ms"] = now_ms if ttfb_val is None else ttfb_val

        def _compute_429_delay(resp_obj: httpx.Response | Any) -> float:
            hdrs = getattr(resp_obj, "headers", None)
            if isinstance(hdrs, (dict, httpx.Headers)):
                ra = hdrs.get("retry-after")
                if ra is not None:
                    try:
                        return max(0.40, min(8.0, float(ra)))
                    except (TypeError, ValueError):
                        pass
            base_d = 0.40 if attempt_429_idx == 0 else 0.80
            return base_d + random.uniform(0.0, 0.10)

        def _compute_err_delay() -> float:
            # Fast 15ms failover retry — zero 200-250ms error sleep anywhere
            return 0.015 + random.uniform(0.0, 0.005)

        ttfb_measured: int | None = None
        try:
            post_coro = client.post(
                GRAPHQL_URL,
                json={
                    "operationName": "MintActionTimelineQuery",
                    "query": MINT_ACTION_QUERY,
                    "variables": variables,
                },
                headers=headers,
            )
            if req_timeout is not None:
                resp = await asyncio.wait_for(post_coro, timeout=req_timeout)
            else:
                resp = await post_coro
            ttfb_measured = int((time.time() - t_q0) * 1000)
            if isinstance(client, httpx.AsyncClient) and len(client.cookies) > 0:
                client.cookies.clear()

            if resp.status_code == 403 and has_proxy:
                _set_trace(403, "Proxy403", ttfb_measured)
                return ("proxy_fallback", RuntimeError("OpenSea HTTP 403 on proxy; switching to direct fallback"), 0.001)

            if resp.status_code in (401, 403):
                _set_trace(resp.status_code, f"HTTP {resp.status_code}", ttfb_measured)
                return ("auth_retry", RuntimeError(f"OpenSea HTTP {resp.status_code}"), 0.02)

            if resp.status_code == 429:
                delay = _compute_429_delay(resp)
                _set_trace(429, "HTTP 429", ttfb_measured)
                return ("retry", RuntimeError(f"OpenSea: Rate Limited (HTTP 429), backing off {delay:.2f}s"), delay)

            if resp.status_code != 200:
                delay = _compute_err_delay()
                _set_trace(resp.status_code, f"HTTP {resp.status_code}", ttfb_measured)
                return ("retry", RuntimeError(f"OpenSea HTTP {resp.status_code}"), delay)

            resp_json = resp.json()
            errors = resp_json.get("errors") or []
            last_err: Exception | None = None
            if errors:
                err_msgs = [e.get("message", "") for e in errors if isinstance(e, dict)]
                err_text = ", ".join(err_msgs)
                err_lower = err_text.lower()

                if "too many requests" in err_lower or "rate limit" in err_lower or "throttled" in err_lower:
                    delay = _compute_429_delay(resp)
                    _set_trace(200, "RateLimited", ttfb_measured)
                    return ("retry", RuntimeError(f"OpenSea: Rate Limited ({err_text}), backing off {delay:.2f}s"), delay)

                if (
                    "can not perform trading operations" in err_lower
                    or "cannot perform trading operations" in err_lower
                    or "max minted" in err_lower
                    or "already minted" in err_lower
                ):
                    _set_trace(200, "NotEligible", ttfb_measured)
                    return ("fatal_elig", RuntimeError("Wallet is not on the Allowlist / Not eligible for this private stage"), 0.0)

                last_err = RuntimeError(f"OpenSea: {err_text}")

            data = resp_json.get("data")
            if data and isinstance(data, dict):
                swap = data.get("swap") or {}
                actions = swap.get("actions", [])
                if actions:
                    sub_data = actions[0].get("transactionSubmissionData", {})
                    if sub_data and "data" in sub_data:
                        actual_qty = int(variables["toAssets"][0]["quantity"])
                        act = self._build_mint_action(
                            sub_data.get("to"),
                            sub_data["data"],
                            sub_data.get("value", 0),
                            actual_qty,
                            attempt,
                        )
                        if act is not None:
                            act.ttfb_ms = ttfb_measured
                            _set_trace(200, "ok", ttfb_measured)
                            return ("ok", act, 0.0)

                swap_errors = swap.get("errors", [])
                if swap_errors:
                    err_names = [e.get("__typename", "") for e in swap_errors if isinstance(e, dict)]
                    first_err = err_names[0] if err_names else "SwapError"
                    is_not_started = (
                        "MinterNotEligibleForActiveDropStageError" in err_names
                        or "DropStageNotStartedError" in err_names
                        or "DropStageInactiveError" in err_names
                        or "DropNotStartedError" in err_names
                        or "StageNotActiveError" in err_names
                    )
                    if is_not_started:
                        now_ts = time.time()
                        if stage.start_timestamp > 0 and now_ts < (stage.start_timestamp + 8.0):
                            poll_delay = 0.015
                            _set_trace(200, first_err, ttfb_measured)
                            return ("retry", RuntimeError("Waiting for OpenSea stage activation..."), poll_delay)
                        _set_trace(200, first_err, ttfb_measured)
                        return ("fatal", RuntimeError("Wallet is not on the Allowlist for this stage"), 0.0)

                    if "InsufficientMintsRemainingError" in err_names or "MintQuantityMoreThanAllocatedForMinterError" in err_names:
                        current_q = int(variables["toAssets"][0]["quantity"])
                        if current_q > 1:
                            _set_trace(200, "QuantityExceeded", ttfb_measured)
                            return ("decrement", RuntimeError("Quantity exceeds allocation"), 0.0)
                        now_ts = time.time()
                        # Before start_timestamp, briefly wait in case OpenSea stage allocation unlocks at T-0;
                        # once stage is active (or timestamp unknown), stop IMMEDIATELY on supply/allocation exhaustion.
                        if stage.start_timestamp > 0 and now_ts < stage.start_timestamp:
                            _set_trace(200, "AllocUnlockWait", ttfb_measured)
                            return ("retry", RuntimeError("Waiting for OpenSea stage allocation unlock..."), 0.015)
                        if "InsufficientMintsRemainingError" in err_names:
                            _set_trace(200, "SupplyExhausted", ttfb_measured)
                            return ("fatal", RuntimeError("Stage supply pool exhausted / allocation limit reached on OpenSea"), 0.0)
                        _set_trace(200, "WalletAllocExhausted", ttfb_measured)
                        return ("fatal_alloc", RuntimeError("Wallet allocation limit reached / already minted on OpenSea"), 0.0)

                    _set_trace(200, first_err, ttfb_measured)
                    last_err = RuntimeError(f"OpenSea: {', '.join(err_names)}")

            _set_trace(resp.status_code, "EmptyResponse", ttfb_measured)
            return ("fallback_retry", last_err or RuntimeError("Empty OpenSea GraphQL response"), 0.0)
        except (asyncio.TimeoutError, httpx.TimeoutException) as to_err:
            _set_trace(0, "Timeout", ttfb_measured)
            return ("timeout_retry", RuntimeError(f"OpenSea timeout ({type(to_err).__name__})"), 0.015)
        except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout) as px_err:
            _set_trace(0, type(px_err).__name__, ttfb_measured)
            if has_proxy:
                return ("proxy_fallback", px_err, 0.001)
            return ("exception", px_err, 0.0)
        except Exception as e:
            _set_trace(0, type(e).__name__, ttfb_measured)
            return ("exception", e, 0.0)

    async def get_mint_action_hot(
        self,
        collection: CollectionInfo,
        wallet: WalletAccount,
        quantity: int,
        stage: DropStage,
        max_attempts: int = 30,
        retry_interval_ms: int = 10,
        single_attempt: bool = False,
        allow_hedging: bool | None = None,
        skip_rest: bool = False,
        max_budget_seconds: float | None = None,
        hedge_after_ms: int = 350,
        request_timeout_s: float | None = None,
    ) -> MintAction:
        """Fetch private/allowlist mint calldata using Hybrid REST v2 + GraphQL race with proxy awareness."""
        zero_addr = "0x0000000000000000000000000000000000000000"
        variables = {
            "address": wallet.address,
            "fromAssets": [
                {
                    "asset": {
                        "contractAddress": zero_addr,
                        "chain": collection.chain_identifier,
                    }
                }
            ],
            "toAssets": [
                {
                    "asset": {
                        "contractAddress": collection.contract_address,
                        "chain": collection.chain_identifier,
                        "tokenId": "0",
                    },
                    "quantity": str(quantity),
                }
            ],
            "recipient": None,
        }

        last_err: Exception | None = None
        attempts = 1 if single_attempt else max_attempts
        t_hot_start = time.time()
        entered_at_t0 = bool(stage.start_timestamp) and (
            stage.start_timestamp - 1.0 <= t_hot_start <= stage.start_timestamp + 1.5
        )
        attempt_log: list[tuple[int, int, str, str, int]] = []
        counters: dict[str, Any] = {
            "429": 0,
            "timeouts": 0,
            "errs": 0,
            "not_started": 0,
            "consecutive_429": 0,
            "emergency_rest_used": False,
            "hedged": False,
            "last_ttfb_ms": 0,
            "last_status": "pending",
            "last_ip": _format_slot_label(self._wallet_proxy_map.get(wallet.address.lower())),
        }

        def _attach_stats(target_obj: Any) -> Any:
            target_obj.attempts = max(len(attempt_log), attempts_dispatched) or 1
            target_obj.last_status = counters["last_status"]
            target_obj.ip_label = counters["last_ip"]
            target_obj.count_429 = counters["429"]
            target_obj.count_timeouts = counters["timeouts"]
            target_obj.count_not_started = counters["not_started"]
            target_obj.hedged = counters["hedged"]
            if not getattr(target_obj, "ttfb_ms", 0):
                target_obj.ttfb_ms = counters["last_ttfb_ms"]
            target_obj.attempt_log = list(attempt_log)
            return target_obj

        def _record_trace(
            att_num: int,
            status_tag: str,
            payload_obj: Any,
            trace_dict: dict[str, Any],
            ip_lbl: str,
            used_slot: str | None,
            is_alt: bool,
        ) -> tuple[str, Any, float, bool, str | None]:
            http_code = int(trace_dict.get("http_status", 200 if status_tag == "ok" else 0))
            err_code = str(trace_dict.get("code") or status_tag)
            ms_val = int(trace_dict.get("ms", 0))
            ttfb_val = int(trace_dict.get("ttfb_ms", ms_val))
            attempt_log.append((att_num, http_code, err_code, ip_lbl, ms_val))
            counters["last_status"] = err_code
            counters["last_ip"] = ip_lbl
            counters["last_ttfb_ms"] = ttfb_val
            if http_code == 429 or err_code == "RateLimited":
                counters["429"] += 1
                counters["consecutive_429"] += 1
                self._ip_429_cooloff[used_slot] = max(
                    self._ip_429_cooloff.get(used_slot, 0.0), time.time() + 0.800
                )
                self.trip_429_circuit_breaker()
            else:
                if status_tag == "timeout_retry" or err_code == "Timeout":
                    counters["timeouts"] += 1
                    counters["errs"] += 1
                    self._ip_timeout_cooloff[used_slot] = max(
                        self._ip_timeout_cooloff.get(used_slot, 0.0), time.time() + 1.0
                    )
                elif status_tag == "retry" and http_code >= 500:
                    counters["errs"] += 1
                if err_code in (
                    "MinterNotEligibleForActiveDropStageError",
                    "DropStageNotStartedError",
                    "DropStageInactiveError",
                    "DropNotStartedError",
                    "StageNotActiveError",
                ):
                    counters["not_started"] += 1
                counters["consecutive_429"] = 0
            if status_tag == "ok" and isinstance(payload_obj, MintAction):
                _attach_stats(payload_obj)
            return (status_tag, payload_obj, trace_dict.get("_delay", 0.0), is_alt, used_slot)

        async def _query_once(
            att: int,
            use_alt_ip: bool = False,
            force_rest_race: bool = False,
        ) -> tuple[str, Any, float, bool, str | None]:
            if use_alt_ip:
                cur_client, used_slot = await self.get_alternate_wallet_client(wallet.address)
                if cur_client is None:
                    cur_client, used_slot = await self.get_ready_wallet_client(wallet.address, prefer_uncooled=True)
                    use_alt_ip = False
            else:
                cur_client, used_slot = await self.get_ready_wallet_client(wallet.address, prefer_uncooled=True)

            # Enforce per-IP 800ms cooldown if this slot recently returned 429 and no free healthy IP exists
            cool_rem = self._ip_429_cooloff.get(used_slot, 0.0) - time.time()
            if cool_rem > 0:
                await asyncio.sleep(cool_rem)

            has_proxy = used_slot is not None
            ip_lbl = _format_slot_label(used_slot)
            # Never share one x-api-key rate-limit bucket across proxies or multi-wallet (>2) GQL bursts;
            # os2-web GraphQL relies on per-IP + per-wallet SIWE JWT isolation when proxies are active.
            send_key_on_gql = (not has_proxy) and (not self.proxies) and (not skip_rest)
            headers = self._get_headers(wallet.address, collection.slug, include_api_key=send_key_on_gql)
            cur_q = int(variables["toAssets"][0]["quantity"])
            now_t0 = time.time()
            _at_t0 = bool(stage.start_timestamp) and (
                stage.start_timestamp - 1.0 <= now_t0 <= stage.start_timestamp + 1.5
            )
            _in_prefetch = (
                bool(stage.start_timestamp)
                and single_attempt
                and (stage.start_timestamp - 5.5 <= now_t0 <= stage.start_timestamp + 1.5)
            )
            elapsed_hot = now_t0 - t_hot_start
            if request_timeout_s is not None:
                gql_req_timeout = request_timeout_s
            elif _at_t0 or _in_prefetch or max_budget_seconds is not None:
                # Unified timeout: 1.25s during aggressive first 2.0s (avoids premature 750ms cuts on ~800-1100ms hyped OS replies),
                # 2.5s during patient tail (2s-15s).
                gql_req_timeout = 1.25 if elapsed_hot < 2.0 else 2.5
            else:
                gql_req_timeout = None
            use_rest = (
                ((not skip_rest and not _at_t0) or force_rest_race)
                and bool(self.api_key)
                and (force_rest_race or now_t0 >= self._rest_rate_limited_until)
            )
            trace: dict[str, Any] = {}
            c429_idx = counters["429"]
            cerr_idx = counters["errs"]

            if use_rest:
                gql_task = asyncio.create_task(
                    self._query_gql_mint_action_once(
                        cur_client,
                        stage,
                        variables,
                        headers,
                        att,
                        has_proxy=has_proxy,
                        req_timeout=gql_req_timeout,
                        trace=trace,
                        attempt_429_idx=c429_idx,
                        attempt_err_idx=cerr_idx,
                    )
                )
                rest_task = asyncio.create_task(
                    self._query_rest_mint_action_once(collection, wallet, stage, cur_q, att)
                )
                done, pending = await asyncio.wait({gql_task, rest_task}, return_when=asyncio.FIRST_COMPLETED)

                gql_res: tuple[str, Any, float] | None = None
                rest_res: tuple[str, Any, float] | None = None

                for t in done:
                    res = t.result()
                    if res[0] == "ok":
                        for pt in pending:
                            pt.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if t is rest_task and not trace:
                            rest_ms = int((time.time() - now_t0) * 1000)
                            trace = {"http_status": 200, "code": "REST_ok", "ms": rest_ms, "ttfb_ms": rest_ms}
                        trace["_delay"] = res[2]
                        return _record_trace(att, res[0], res[1], trace, ip_lbl, used_slot, use_alt_ip)
                    if t is gql_task:
                        gql_res = res
                    else:
                        rest_res = res

                if pending:
                    if gql_task in pending:
                        rem_results = await asyncio.gather(*pending, return_exceptions=True)
                        for pt, res in zip(pending, rem_results):
                            if isinstance(res, tuple) and res[0] == "ok":
                                if pt is rest_task and not trace:
                                    rest_ms = int((time.time() - now_t0) * 1000)
                                    trace = {"http_status": 200, "code": "REST_ok", "ms": rest_ms, "ttfb_ms": rest_ms}
                                trace["_delay"] = res[2]
                                return _record_trace(att, res[0], res[1], trace, ip_lbl, used_slot, use_alt_ip)
                            if pt is gql_task and isinstance(res, tuple):
                                gql_res = res
                            elif pt is rest_task and isinstance(res, tuple):
                                rest_res = res
                    else:
                        # GQL already responded with non-"ok" (e.g. DropStageNotStarted in ~25ms).
                        # Give REST at most 25ms to beat it with "ok", otherwise cancel REST and cool
                        # it down briefly so slow REST (~700ms) never stalls fast GQL retry polling.
                        d_rest, p_rest = await asyncio.wait(pending, timeout=0.025)
                        for t in d_rest:
                            try:
                                res = t.result()
                            except Exception:
                                res = None
                            if isinstance(res, tuple) and res[0] == "ok":
                                rest_ms = int((time.time() - now_t0) * 1000)
                                trace = {"http_status": 200, "code": "REST_ok", "ms": rest_ms, "ttfb_ms": rest_ms}
                                trace["_delay"] = res[2]
                                return _record_trace(att, res[0], res[1], trace, ip_lbl, used_slot, use_alt_ip)
                            if isinstance(res, tuple):
                                rest_res = res
                        for pt in p_rest:
                            pt.cancel()
                        if p_rest:
                            self._rest_rate_limited_until = max(
                                self._rest_rate_limited_until, time.time() + 2.0
                            )
                            await asyncio.gather(*p_rest, return_exceptions=True)

                status_r, payload_r, delay_r = gql_res or ("fallback_retry", RuntimeError("OpenSea unavailable"), 0.0)
                if status_r != "decrement" and rest_res and rest_res[0] == "decrement" and cur_q > 1:
                    status_r = "decrement"
                trace["_delay"] = delay_r
                return _record_trace(att, status_r, payload_r, trace, ip_lbl, used_slot, use_alt_ip)
            else:
                self._slot_inflight[used_slot] = self._slot_inflight.get(used_slot, 0) + 1
                try:
                    status_g, payload_g, delay_g = await self._query_gql_mint_action_once(
                        cur_client,
                        stage,
                        variables,
                        headers,
                        att,
                        has_proxy=has_proxy,
                        req_timeout=gql_req_timeout,
                        trace=trace,
                        attempt_429_idx=c429_idx,
                        attempt_err_idx=cerr_idx,
                    )
                finally:
                    self._slot_inflight[used_slot] = max(0, self._slot_inflight.get(used_slot, 1) - 1)
                trace["_delay"] = delay_g
                return _record_trace(att, status_g, payload_g, trace, ip_lbl, used_slot, use_alt_ip)

        active_slots = self._active_ip_slots()
        has_multi_ip = len(active_slots) >= 2
        if allow_hedging is None:
            enable_hedging = (not single_attempt) and has_multi_ip and (not self._mint_429_tripped)
        else:
            enable_hedging = bool(allow_hedging) and (not single_attempt) and has_multi_ip and (not self._mint_429_tripped)
        hedge_wait_s = max(0.05, float(hedge_after_ms) / 1000.0)
        effective_budget = max_budget_seconds if max_budget_seconds is not None else (15.0 if entered_at_t0 else None)

        wallet_hedged = False
        attempts_dispatched = 0
        attempt = 1
        while attempts_dispatched < attempts and len(attempt_log) < attempts:
            if effective_budget is not None and attempts_dispatched > 0 and (time.time() - t_hot_start) >= effective_budget:
                break

            current_q = int(variables["toAssets"][0]["quantity"])
            now_ts = time.time()
            _in_t0 = bool(stage.start_timestamp) and (
                stage.start_timestamp - 1.0 <= now_ts <= stage.start_timestamp + 1.5
            )
            trigger_emergency_rest = (
                _in_t0
                and counters["consecutive_429"] >= 2
                and (not counters["emergency_rest_used"])
                and bool(self.api_key)
            )
            if trigger_emergency_rest:
                counters["emergency_rest_used"] = True

            hedge_budget_ok = (self._mint_max_hedges is None) or (self._mint_hedges_used < self._mint_max_hedges)
            # Max 1 hedge per wallet onto a DIFFERENT healthy uncooled IP; capped globally & disabled on first 429.
            can_hedge_now = (
                enable_hedging
                and hedge_budget_ok
                and (not wallet_hedged)
                and (not self._mint_429_tripped)
                and (attempts_dispatched + 2 <= attempts)
                and stage.start_timestamp > 0
                and now_ts < (stage.start_timestamp + 1.5)
            )

            used_alt_res = False
            res_slot_used: str | None = self._wallet_proxy_map.get(wallet.address.lower())

            if can_hedge_now:
                attempts_dispatched += 1
                task1 = asyncio.create_task(
                    _query_once(attempt, use_alt_ip=False, force_rest_race=trigger_emergency_rest)
                )
                done, _ = await asyncio.wait({task1}, timeout=hedge_wait_s)
                if task1 in done:
                    status, payload, delay, used_alt_res, res_slot_used = task1.result()
                    attempt += 1
                else:
                    # Check dynamically after hedge_wait_s: respect 429 breaker AND per-mint hedge cap!
                    other_free = [
                        s for s in self._active_ip_slots()
                        if s != res_slot_used and s not in self._slot_failed and not self._slot_is_cooled(s)
                    ]
                    hedge_still_ok = (self._mint_max_hedges is None) or (self._mint_hedges_used < self._mint_max_hedges)
                    if self._mint_429_tripped or (not hedge_still_ok) or (not other_free) or (attempts_dispatched + 1 > attempts):
                        status, payload, delay, used_alt_res, res_slot_used = await task1
                        attempt += 1
                    else:
                        wallet_hedged = True
                        self._mint_hedges_used += 1
                        counters["hedged"] = True
                        attempts_dispatched += 1
                        task2 = asyncio.create_task(
                            _query_once(attempt + 1, use_alt_ip=True, force_rest_race=False)
                        )
                        d2, p2 = await asyncio.wait({task1, task2}, return_when=asyncio.FIRST_COMPLETED)
                        first_res = None
                        for t in d2:
                            res = t.result()
                            if res[0] == "ok":
                                for pt in p2:
                                    pt.cancel()
                                if p2:
                                    await asyncio.gather(*p2, return_exceptions=True)
                                _attach_stats(res[1])
                                return res[1]
                            first_res = res
                        # If task1 timed out/retried while backup task2 is already in flight, give task2 up to 900ms to win
                        if p2:
                            first_status = first_res[0] if first_res else ""
                            p2_wait = 0.050 if first_status in ("fatal", "fatal_alloc", "fatal_elig", "decrement") else 0.900
                            d3, p3 = await asyncio.wait(p2, timeout=p2_wait)
                            for t in d3:
                                r_item = t.result()
                                if isinstance(r_item, tuple) and r_item[0] == "ok":
                                    for pt in p3:
                                        pt.cancel()
                                    _attach_stats(r_item[1])
                                    return r_item[1]
                                if isinstance(r_item, tuple) and first_res is None:
                                    first_res = r_item
                            for pt in p3:
                                pt.cancel()
                            if p3:
                                await asyncio.gather(*p3, return_exceptions=True)
                        status, payload, delay, used_alt_res, res_slot_used = first_res or (
                            "fallback_retry",
                            RuntimeError("OpenSea unavailable"),
                            0.0,
                            False,
                            res_slot_used,
                        )
                        attempt += 2
            else:
                attempts_dispatched += 1
                status, payload, delay, used_alt_res, res_slot_used = await _query_once(
                    attempt, use_alt_ip=False, force_rest_race=trigger_emergency_rest
                )
                attempt += 1

            if status == "ok":
                return payload

            if status == "proxy_fallback":
                if used_alt_res and res_slot_used:
                    self._slot_failed.add(res_slot_used)
                    self._proxy_cooloff[res_slot_used] = time.time() + 180.0
                else:
                    failed_px = self._wallet_proxy_map.get(wallet.address.lower())
                    await self._fallback_wallet_to_direct(wallet.address, failed_px)
                    if not stage.is_public:
                        try:
                            await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
                        except Exception:
                            pass
                continue

            if status == "auth_retry":
                self.invalidate_wallet_auth(wallet.address)
                if not stage.is_public and len(attempt_log) < attempts:
                    try:
                        await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
                    except Exception:
                        pass

            last_err = payload if isinstance(payload, Exception) else RuntimeError(str(payload))
            if single_attempt:
                _attach_stats(last_err)
                raise last_err

            if status == "decrement":
                if current_q > 1:
                    variables["toAssets"][0]["quantity"] = str(current_q - 1)
                    continue
                _attach_stats(last_err)
                raise last_err

            if status in ("fatal", "fatal_alloc"):
                if (
                    status == "fatal"
                    and not single_attempt
                    and stage.start_timestamp > 0
                    and time.time() >= stage.start_timestamp
                    and ("supply pool exhausted" in str(last_err).lower() or "allocation limit reached" in str(last_err).lower())
                ):
                    self._mint_exhausted_err = str(last_err)
                    self._mint_exhausted_stage = stage.uuid
                _attach_stats(last_err)
                raise last_err

            if status == "fatal_elig":
                now_ts = time.time()
                if stage.start_timestamp <= 0 or now_ts >= stage.start_timestamp:
                    _attach_stats(last_err)
                    raise last_err

            if status == "exception":
                now_ts = time.time()
                is_live = stage.start_timestamp <= 0 or now_ts >= stage.start_timestamp
                err_str = str(last_err).lower()
                if (
                    "supply pool exhausted" in err_str
                    or "allocation limit reached" in err_str
                    or "not on the allowlist" in err_str
                    or "not eligible" in err_str
                    or "max minted" in err_str
                    or "already minted" in err_str
                ):
                    if is_live or len(attempt_log) >= 5:
                        if not single_attempt and ("supply pool exhausted" in err_str) and is_live and stage.start_timestamp > 0:
                            self._mint_exhausted_err = str(last_err)
                            self._mint_exhausted_stage = stage.uuid
                        _attach_stats(last_err)
                        raise last_err

            if attempts_dispatched >= attempts or len(attempt_log) >= attempts:
                break
            if (
                not single_attempt
                and self._mint_exhausted_err
                and self._mint_exhausted_stage == stage.uuid
                and stage.start_timestamp > 0
                and time.time() >= stage.start_timestamp
            ):
                ex_shared = RuntimeError(self._mint_exhausted_err)
                _attach_stats(ex_shared)
                raise ex_shared

            is_429_err = "429" in str(last_err) or "rate limit" in str(last_err).lower()
            sleep_dur = 0.0
            if status in ("retry", "timeout_retry", "auth_retry") and delay > 0:
                sleep_dur = delay
            elif retry_interval_ms > 0:
                sleep_dur = retry_interval_ms / 1000.0
            # Patient tail (>2.0s elapsed) spaces non-429 retries modestly (50ms) without any 200-250ms stall
            if not is_429_err and (time.time() - t_hot_start) >= 2.0 and status not in ("timeout_retry",):
                sleep_dur = max(sleep_dur, 0.05)

            if effective_budget is not None:
                rem_budget = effective_budget - (time.time() - t_hot_start)
                if rem_budget <= 0:
                    break
                if is_429_err and sleep_dur > rem_budget:
                    # Never retry a 429 faster than >=400ms backoff if budget would be exceeded
                    break
                if sleep_dur > 0:
                    sleep_dur = min(sleep_dur, max(0.0, rem_budget))

            if sleep_dur > 0:
                await asyncio.sleep(sleep_dur)

        if effective_budget is not None and (time.time() - t_hot_start) >= effective_budget:
            err = RuntimeError(f"OpenSea mint calldata unavailable ({effective_budget:.1f}s budget): {last_err}")
        else:
            err = RuntimeError(f"OpenSea mint calldata unavailable: {last_err}")
        _attach_stats(err)
        raise err

    async def check_wallet_eligibility_all_stages(
        self,
        collection: CollectionInfo,
        wallet: WalletAccount,
        force_refresh: bool = False,
        chain_client: Any = None,
    ) -> dict[str, WalletEligibility]:
        """
        Verify wallet eligibility across ALL drop stages in a single query.
        Returns a dict mapping stage.uuid -> WalletEligibility.
        """
        cache_key = (collection.slug, wallet.address.lower())
        if not force_refresh and cache_key in self._wallet_stage_elig_cache:
            return self._wallet_stage_elig_cache[cache_key]

        results: dict[str, WalletEligibility] = {}

        # Check on-chain balance AND ensure SIWE auth concurrently so RPC + SIWE never add sequentially
        async def _fetch_onchain_balance() -> int:
            if chain_client and getattr(collection, "contract_address", ""):
                try:
                    addr_padded = wallet.address[2:].lower().rjust(64, "0")
                    call_data = "0x70a08231" + addr_padded
                    bal_hex = await chain_client.call(collection.contract_address, call_data)
                    if bal_hex and bal_hex != "0x":
                        return int(bal_hex, 16)
                except Exception:
                    return 0
            return 0

        async def _ensure_siwe() -> None:
            try:
                await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
            except Exception:
                pass

        on_chain_balance, _ = await asyncio.gather(_fetch_onchain_balance(), _ensure_siwe())

        # 1. Pre-fill any public stages
        for st in collection.stages:
            if st.is_public:
                max_w = st.max_per_wallet or 1
                rem = max(0, max_w - on_chain_balance) if on_chain_balance > 0 else max_w
                results[st.uuid] = WalletEligibility(
                    is_eligible=(rem > 0),
                    price_wei=st.price_wei,
                    price_unit=st.price_unit,
                    price_symbol=st.price_symbol,
                    reason=f"Eligible ({rem} Left)" if rem > 0 else f"Already minted maximum allocation ({on_chain_balance}/{max_w})",
                    max_mintable=rem,
                )

        assigned_proxy = self._wallet_proxy_map.get(wallet.address.lower())

        async def _post_elig() -> httpx.Response:
            cl = await self.get_wallet_client(wallet.address)
            hdrs = self._get_headers(wallet.address, collection.slug)
            return await asyncio.wait_for(
                cl.post(
                    GRAPHQL_URL,
                    json={
                        "operationName": "DropEligibilityQuery",
                        "query": ELIGIBILITY_QUERY,
                        "variables": {
                            "collectionSlug": collection.slug,
                            "address": wallet.address,
                        },
                    },
                    headers=hdrs,
                ),
                timeout=min(4.5, max(2.0, float(self.timeout_seconds))),
            )

        # Query DropEligibilityQuery with transient retry & Direct IP fallback; NEVER cache failed checks as "Not on Allowlist"
        query_succeeded = False
        last_err_reason = "Check Failed (Tap Refresh)"
        max_elig_attempts = 3

        for elig_attempt in range(max_elig_attempts):
            assigned_proxy = self._wallet_proxy_map.get(wallet.address.lower())
            try:
                resp = await _post_elig()
            except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout) as px_ex:
                last_err_reason = f"Check Failed ({type(px_ex).__name__})"
                if assigned_proxy:
                    await self._fallback_wallet_to_direct(wallet.address, assigned_proxy)
                    await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
                    continue
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(None, elig_attempt))
                    continue
                break
            except Exception as ex:
                last_err_reason = f"Check Failed ({type(ex).__name__})"
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(None, elig_attempt))
                    continue
                break

            if resp.status_code == 403 and assigned_proxy:
                last_err_reason = "Check Failed (HTTP 403)"
                await self._fallback_wallet_to_direct(wallet.address, assigned_proxy)
                await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
                continue

            if resp.status_code == 401:
                last_err_reason = "Check Failed (Auth Refresh)"
                addr_l = wallet.address.lower()
                self._authenticated_wallets.discard(addr_l)
                self._wallet_tokens.pop(addr_l, None)
                try:
                    await self.authenticate_wallet(wallet, collection.chain_id, collection.slug)
                except Exception:
                    pass
                if elig_attempt < max_elig_attempts - 1:
                    continue
                break

            if resp.status_code in (429, 500, 502, 503, 504):
                last_err_reason = "Check Failed (429 Rate Limit)" if resp.status_code == 429 else f"Check Failed (HTTP {resp.status_code})"
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                    continue
                break

            if resp.status_code != 200:
                last_err_reason = f"Check Failed (HTTP {resp.status_code})"
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                    continue
                break

            try:
                resp_json = resp.json() or {}
            except Exception as j_ex:
                last_err_reason = f"Check Failed ({type(j_ex).__name__})"
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                    continue
                break

            errors = resp_json.get("errors") or []
            d = (resp_json.get("data") or {}).get("dropBySlug")
            if errors:
                err_text = ", ".join(str(e.get("message", "")) for e in errors if isinstance(e, dict))
                err_low = err_text.lower()
                if any(k in err_low for k in ("too many requests", "rate limit", "throttled")):
                    last_err_reason = "Check Failed (Rate Limit)"
                    if elig_attempt < max_elig_attempts - 1:
                        await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                        continue
                    break
                if not isinstance(d, dict):
                    last_err_reason = "Check Failed (OpenSea Error)"
                    if elig_attempt < max_elig_attempts - 1:
                        await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                        continue
                    break

            if not isinstance(d, dict):
                last_err_reason = "Check Failed (Empty Response)"
                if elig_attempt < max_elig_attempts - 1:
                    await asyncio.sleep(self._get_retry_delay(resp, elig_attempt))
                    continue
                break

            try:
                query_succeeded = True
                account_elig = d.get("accountStageEligibility") or {}
                wallets_list = account_elig.get("wallets") or []
                stages_list = d.get("stages") or []
                minter_qty_minted = int(d.get("minterQuantityMinted") or 0)

                # Build fallback price mapping per stage uuid or index
                chain_sym = get_chain_info(getattr(collection, "chain_id", 1)).get("symbol", "ETH")
                top_stage_prices: dict[str, tuple[float, str, int]] = {}
                for st in stages_list:
                    u = st.get("uuid", "")
                    el_p = (st.get("eligiblePrice") or {}).get("token") or {}
                    if el_p.get("unit") is not None:
                        unit = float(el_p.get("unit") or 0.0)
                        sym = el_p.get("symbol") or chain_sym
                        wei = int(round(unit * 1e18))
                        top_stage_prices[u] = (unit, sym, wei)

                # Process and cross-populate cache for ALL wallets returned by OpenSea in this query!
                for w_info in wallets_list:
                    w_addr_lower = w_info.get("address", "").lower()
                    w_qty_minted = max(int(w_info.get("quantityMinted") or 0), minter_qty_minted)
                    if w_addr_lower == wallet.address.lower() and on_chain_balance > 0:
                        w_qty_minted = max(w_qty_minted, on_chain_balance)

                    w_stage_results: dict[str, WalletEligibility] = {}

                    for st in collection.stages:
                        if st.is_public:
                            max_w = st.max_per_wallet or 1
                            rem = max(0, max_w - w_qty_minted) if w_qty_minted > 0 else max_w
                            w_stage_results[st.uuid] = WalletEligibility(
                                is_eligible=(rem > 0),
                                price_wei=st.price_wei,
                                price_unit=st.price_unit,
                                price_symbol=st.price_symbol,
                                reason=f"Eligible ({rem} Left)" if rem > 0 else f"Already minted maximum allocation ({w_qty_minted}/{max_w})",
                                max_mintable=rem,
                            )

                    for st_info in w_info.get("stages", []):
                        u = st_info.get("dropStageUuid", "")
                        matching_stage = next((s for s in collection.stages if s.uuid == u), None)
                        fb_unit = matching_stage.price_unit if matching_stage else 0.0
                        fb_sym = matching_stage.price_symbol if matching_stage else chain_sym
                        fb_wei = matching_stage.price_wei if matching_stage else 0
                        if u in top_stage_prices:
                            fb_unit, fb_sym, fb_wei = top_stage_prices[u]

                        max_total = st_info.get("maxTotalMintableByWallet")
                        if max_total is None:
                            top_st = next((s for s in stages_list if s.get("uuid") == u), None)
                            if top_st:
                                max_total = top_st.get("eligibleMaxTotalMintableByWallet") or top_st.get("maxTotalMintableByWallet")
                        if max_total is None and matching_stage:
                            max_total = matching_stage.max_per_wallet
                        max_total_int = int(max_total or 1)
                        remaining_mintable = max(0, max_total_int - w_qty_minted)

                        if st_info.get("isEligible") is True:
                            if remaining_mintable <= 0:
                                w_stage_results[u] = WalletEligibility(
                                    is_eligible=False,
                                    price_wei=0,
                                    price_unit=0.0,
                                    price_symbol=chain_sym,
                                    reason=f"Already minted maximum allocation ({w_qty_minted}/{max_total_int})",
                                    max_mintable=0,
                                )
                                continue

                            p_tok = (st_info.get("price") or {}).get("token") or {}
                            if p_tok.get("unit") is not None:
                                p_unit = float(p_tok.get("unit") or 0.0)
                                p_sym = p_tok.get("symbol") or chain_sym
                                p_wei = int(round(p_unit * 1e18))
                            else:
                                p_unit, p_sym, p_wei = fb_unit, fb_sym, fb_wei
                            w_stage_results[u] = WalletEligibility(
                                is_eligible=True,
                                price_wei=p_wei,
                                price_unit=p_unit,
                                price_symbol=p_sym,
                                reason=f"Eligible ({remaining_mintable} Left)",
                                max_mintable=remaining_mintable,
                            )
                        elif st_info.get("isEligible") is False:
                            w_stage_results[u] = WalletEligibility(
                                is_eligible=False,
                                price_wei=0,
                                price_unit=0.0,
                                price_symbol=chain_sym,
                                reason="Not on Allowlist",
                                max_mintable=0,
                            )

                    for st in collection.stages:
                        if st.uuid not in w_stage_results:
                            w_stage_results[st.uuid] = WalletEligibility(
                                is_eligible=False,
                                price_wei=0,
                                price_unit=0.0,
                                price_symbol=chain_sym,
                                reason="Not on Allowlist",
                            )

                    if w_addr_lower:
                        self._wallet_stage_elig_cache[(collection.slug, w_addr_lower)] = w_stage_results

                if cache_key in self._wallet_stage_elig_cache:
                    results = self._wallet_stage_elig_cache[cache_key]

                # Fallback to top-level stages array if any stage was not in wallets_list
                for st in stages_list:
                    u = st.get("uuid", "")
                    if u not in results:
                        el_minter = (st.get("eligibleMinterAddress") or "").lower()
                        matching_stage = next((s for s in collection.stages if s.uuid == u), None)
                        fb_unit = matching_stage.price_unit if matching_stage else 0.0
                        fb_sym = matching_stage.price_symbol if matching_stage else chain_sym
                        fb_wei = matching_stage.price_wei if matching_stage else 0
                        top_max = st.get("eligibleMaxTotalMintableByWallet") or st.get("maxTotalMintableByWallet") or (matching_stage.max_per_wallet if matching_stage else 1)
                        top_max_int = int(top_max or 1)
                        rem = max(0, top_max_int - on_chain_balance) if on_chain_balance > 0 else top_max_int

                        if (not el_minter or el_minter == wallet.address.lower()) and st.get("isEligible") is True:
                            if rem <= 0:
                                results[u] = WalletEligibility(
                                    is_eligible=False,
                                    price_wei=0,
                                    price_unit=0.0,
                                    price_symbol=chain_sym,
                                    reason=f"Already minted maximum allocation ({on_chain_balance}/{top_max_int})",
                                    max_mintable=0,
                                )
                                continue

                            el_p = (st.get("eligiblePrice") or {}).get("token") or {}
                            if el_p.get("unit") is not None:
                                p_unit = float(el_p.get("unit") or 0.0)
                                p_sym = el_p.get("symbol") or chain_sym
                                p_wei = int(round(p_unit * 1e18))
                            else:
                                p_unit, p_sym, p_wei = fb_unit, fb_sym, fb_wei
                            results[u] = WalletEligibility(
                                is_eligible=True,
                                price_wei=p_wei,
                                price_unit=p_unit,
                                price_symbol=p_sym,
                                reason=f"Eligible ({rem} Left)",
                                max_mintable=rem,
                            )
                        elif not el_minter and st.get("isEligible") is True and not wallets_list:
                            if rem <= 0:
                                results[u] = WalletEligibility(
                                    is_eligible=False,
                                    price_wei=0,
                                    price_unit=0.0,
                                    price_symbol=chain_sym,
                                    reason=f"Already minted maximum allocation ({on_chain_balance}/{top_max_int})",
                                    max_mintable=0,
                                )
                                continue

                            el_p = (st.get("eligiblePrice") or {}).get("token") or {}
                            if el_p.get("unit") is not None:
                                p_unit = float(el_p.get("unit") or 0.0)
                                p_sym = el_p.get("symbol") or chain_sym
                                p_wei = int(round(p_unit * 1e18))
                            else:
                                p_unit, p_sym, p_wei = fb_unit, fb_sym, fb_wei
                            results[u] = WalletEligibility(
                                is_eligible=True,
                                price_wei=p_wei,
                                price_unit=p_unit,
                                price_symbol=p_sym,
                                reason=f"Eligible ({rem} Left)",
                                max_mintable=rem,
                            )
                break
            except Exception as ex:
                query_succeeded = False
                last_err_reason = f"Check Failed ({type(ex).__name__})"
                break

        fallback_sym = get_chain_info(getattr(collection, "chain_id", 1)).get("symbol", "ETH")
        if query_succeeded:
            # Fill any remaining stages cleanly as not eligible and cache result
            for st in collection.stages:
                if st.uuid not in results:
                    results[st.uuid] = WalletEligibility(
                        is_eligible=False,
                        price_wei=0,
                        price_unit=0.0,
                        price_symbol=fallback_sym,
                        reason="Not on Allowlist",
                    )
            self._wallet_stage_elig_cache[cache_key] = results
        else:
            # Do NOT cache temporary rate-limit/network failures or mislabel them "Not on Allowlist"
            for st in collection.stages:
                if st.uuid not in results:
                    results[st.uuid] = WalletEligibility(
                        is_eligible=False,
                        price_wei=0,
                        price_unit=0.0,
                        price_symbol=fallback_sym,
                        reason=last_err_reason,
                    )

        return results

    async def check_wallet_eligibility(
        self,
        collection: CollectionInfo,
        stage: DropStage,
        wallet: WalletAccount,
        force_refresh: bool = False,
        chain_client: Any = None,
    ) -> WalletEligibility:
        """
        Verify if a wallet is eligible to mint in the given drop stage,
        and retrieve the exact per-wallet mint price.
        Returns WalletEligibility.
        """
        if stage.is_public:
            on_chain_balance = 0
            if chain_client and getattr(collection, "contract_address", ""):
                try:
                    addr_padded = wallet.address[2:].lower().rjust(64, "0")
                    call_data = "0x70a08231" + addr_padded
                    bal_hex = await chain_client.call(collection.contract_address, call_data)
                    if bal_hex and bal_hex != "0x":
                        on_chain_balance = int(bal_hex, 16)
                except Exception:
                    on_chain_balance = 0
            max_w = stage.max_per_wallet or 1
            rem = max(0, max_w - on_chain_balance) if on_chain_balance > 0 else max_w
            return WalletEligibility(
                is_eligible=(rem > 0),
                price_wei=stage.price_wei,
                price_unit=stage.price_unit,
                price_symbol=stage.price_symbol,
                reason=f"Eligible ({rem} Left)" if rem > 0 else f"Already minted maximum allocation ({on_chain_balance}/{max_w})",
                max_mintable=rem,
            )

        all_eligs = await self.check_wallet_eligibility_all_stages(
            collection, wallet, force_refresh=force_refresh, chain_client=chain_client
        )
        if stage.uuid in all_eligs:
            return all_eligs[stage.uuid]

        # Direct simulation fallback (ONLY if stage is live!)
        now_ts = time.time()
        if stage.start_timestamp <= now_ts:
            try:
                act = await self.get_mint_action_hot(
                    collection,
                    wallet,
                    1,
                    stage,
                    max_attempts=1,
                )
                if act and act.calldata:
                    p_wei = act.value
                    p_unit = act.value / 1e18
                    el = WalletEligibility(
                        is_eligible=True,
                        price_wei=p_wei,
                        price_unit=p_unit,
                        price_symbol=get_chain_info(getattr(collection, "chain_id", 1)).get("symbol", "ETH"),
                        reason="Eligible (Calldata Ready)",
                    )
                    all_eligs[stage.uuid] = el
                    return el
            except Exception as e:
                err_str = str(e).lower()
                if "not on the allowlist" in err_str or "not eligible" in err_str or "trading operations" in err_str:
                    el = WalletEligibility(
                        is_eligible=False,
                        price_wei=0,
                        price_unit=0.0,
                        price_symbol=get_chain_info(getattr(collection, "chain_id", 1)).get("symbol", "ETH"),
                        reason="Not on Allowlist",
                    )
                    all_eligs[stage.uuid] = el
                    return el

        return WalletEligibility(
            is_eligible=False,
            price_wei=0,
            price_unit=0.0,
            price_symbol=get_chain_info(getattr(collection, "chain_id", 1)).get("symbol", "ETH"),
            reason="Not on Allowlist",
        )

    async def _rest_request_with_retry(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        wallet_address: str | None = None,
        max_attempts: int = 3,
    ) -> httpx.Response:
        """Execute post-mint OpenSea REST API v2 request with gentle 429/5xx backoff."""
        rcl = await self.get_rest_client(wallet_address)
        last_resp: httpx.Response | None = None
        for attempt in range(max_attempts):
            if method == "POST":
                resp = await rcl.post(url, headers=headers, json=json_body, timeout=8.0)
            else:
                resp = await rcl.get(url, headers=headers, timeout=8.0)
            last_resp = resp
            if resp.status_code == 429 and attempt + 1 < max_attempts:
                retry_after = 0.0
                try:
                    ra_val = resp.headers.get("retry-after")
                    if ra_val is not None:
                        retry_after = float(ra_val)
                except Exception:
                    retry_after = 0.0
                delay = max(retry_after, 0.5 * (attempt + 1) + random.uniform(0.05, 0.2))
                await asyncio.sleep(min(delay, 3.0))
                continue
            if resp.status_code >= 500 and attempt + 1 < max_attempts:
                await asyncio.sleep(0.25 * (attempt + 1))
                continue
            return resp
        assert last_resp is not None
        return last_resp

    async def fetch_sell_offers_waterfall(
        self,
        collection: CollectionInfo,
        token_ids: list[int] | None = None,
        usd_rates: dict[str, float] | None = None,
    ) -> OfferWaterfall:
        """Fetch active collection, trait, and item offers and rank them highest-price first."""
        waterfall = OfferWaterfall()
        rates = usd_rates or {}
        chain_slug = get_opensea_chain_slug(getattr(collection, "chain_id", 1), getattr(collection, "chain_identifier", ""))
        headers = {"accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        async def _safe_get(url: str) -> dict[str, Any] | None:
            try:
                resp = await self._rest_request_with_retry("GET", url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, dict) else None
            except Exception:
                pass
            return None

        col_url = f"{OPENSEA_API_V2_URL}/offers/collection/{collection.slug}"
        all_url = f"{OPENSEA_API_V2_URL}/offers/collection/{collection.slug}/all?limit=50"
        col_data, all_data = await asyncio.gather(_safe_get(col_url), _safe_get(all_url))

        def _ingest_offer_list(payload: dict[str, Any] | None, matched_tid: int | None = None) -> None:
            if not isinstance(payload, dict):
                return
            items = payload.get("offers")
            if items is None:
                items = payload.get("orders")
            if items is None and payload.get("order_hash"):
                items = [payload]
            if not isinstance(items, list):
                return
            for raw in items:
                parsed = parse_opensea_offer(
                    raw,
                    usd_rates=rates,
                    default_chain=chain_slug,
                    matched_token_id=matched_tid,
                )
                if parsed is not None:
                    waterfall.add_or_merge(parsed)

        _ingest_offer_list(col_data)
        _ingest_offer_list(all_data)

        # Follow one next cursor if /all returned a second page
        next_cursor = all_data.get("next") if isinstance(all_data, dict) else None
        if next_cursor and isinstance(next_cursor, str):
            page2 = await _safe_get(f"{OPENSEA_API_V2_URL}/offers/collection/{collection.slug}/all?limit=50&next={next_cursor}")
            _ingest_offer_list(page2)

        # Check /nfts/{token_id}/best for higher item-specific or trait offers on minted tokens
        unique_tids = list(dict.fromkeys(int(t) for t in (token_ids or [])))[:25]
        if unique_tids:
            sem = asyncio.Semaphore(4)

            async def _fetch_best_for_tid(tid: int) -> None:
                async with sem:
                    best_url = f"{OPENSEA_API_V2_URL}/offers/collection/{collection.slug}/nfts/{tid}/best"
                    data = await _safe_get(best_url)
                    if data:
                        _ingest_offer_list(data, matched_tid=tid)

            await asyncio.gather(*[_fetch_best_for_tid(t) for t in unique_tids], return_exceptions=True)

        waterfall.sort()
        return waterfall

    async def get_offer_fulfillment_data(
        self,
        offer: OpenSeaOffer,
        collection: CollectionInfo,
        fulfiller_address: str,
        token_id: int,
        units_to_fill: int = 1,
    ) -> tuple[str, int, bytes, str]:
        """Request Seaport fulfillment calldata for accepting `offer` with `token_id`."""
        chain_slug = offer.chain or get_opensea_chain_slug(
            getattr(collection, "chain_id", 1),
            getattr(collection, "chain_identifier", ""),
        )
        headers = {"accept": "application/json", "content-type": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        url = f"{OPENSEA_API_V2_URL}/offers/fulfillment_data"
        payload: dict[str, Any] = {
            "offer": {
                "hash": offer.order_hash,
                "chain": chain_slug,
                "protocol_address": offer.protocol_address,
            },
            "fulfiller": {"address": to_checksum_address(fulfiller_address)},
            "include_optional_creator_fees": False,
            "units_to_fill": max(1, int(units_to_fill)),
        }
        if offer.is_criteria_offer:
            payload["consideration"] = {
                "asset_contract_address": to_checksum_address(collection.contract_address),
                "token_id": str(token_id),
            }

        resp = await self._rest_request_with_retry(
            "POST",
            url,
            headers=headers,
            json_body=payload,
            wallet_address=fulfiller_address,
        )
        if resp.status_code != 200:
            err_body = ""
            try:
                err_body = resp.text[:240]
            except Exception:
                err_body = ""
            raise RuntimeError(f"OpenSea offer fulfillment HTTP {resp.status_code}: {err_body}")

        data = resp.json()
        tx_obj = (data.get("fulfillment_data") or {}).get("transaction") or data.get("transaction")
        if not isinstance(tx_obj, dict) or not tx_obj:
            raise RuntimeError("OpenSea fulfillment_data missing transaction payload")
        return encode_fulfillment_transaction(tx_obj)



