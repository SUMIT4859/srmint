# Mint Bot Speed Optimization Notes

This guide summarizes the bottlenecks identified (`P1`–`P8`), the optimizations applied (`S1`–`S9`), and the practical setup for **Robinhood Chain (4663)** with **15 wallets** on **AWS `us-east-1`**.

---

## Problems Addressed (`P1`–`P8`)

| # | What Was Slow | What Changed |
|---|---|---|
| **P1** | `get_nonces_batch()`, `get_balances_batch()`, and `get_gas_fees()` sent separate per-wallet / per-method RPC POSTs (~30+ round-trips for 15 wallets at T-10). | **S1 (`minter/chain.py`):** Added `ChainClient._batch_rpc(url, calls)` with a monotonic request ID counter and order-preserving ID mapping. `get_nonces_batch()` & `get_balances_batch()` split addresses round-robin across `get_primary_pool()` (all 4 Robinhood RPCs) in 1 batched POST per RPC (with per-wallet fallback if a node rejects batches). `get_gas_fees()` batches `eth_getBlockByNumber`, `eth_maxPriorityFeePerGas`, and `eth_chainId` into one HTTP call (with separate-call fallback on error). |
| **P2** | `broadcast_raw_transaction()` waited `300ms` on primary shard pairs before escalating to remaining fallback RPCs. | **S2 (`minter/chain.py`):** Reduced escalation threshold (`escalate_at`) from `0.300s` to `0.050s` while preserving primary pair sharding cleanly. |
| **P3** | `wallet.sign_transaction()` ran sequentially on the asyncio event loop (`~5–20ms` × 15 wallets). | **S3 (`minter/engine.py`):** Public mint builds tx dicts first and signs all wallets in parallel via `asyncio.gather(*(asyncio.to_thread(...)))`; allowlist pre-sign and T-0 pipeline also sign via `await asyncio.to_thread(w.sign_transaction, tx_dict)`. |
| **P4** | OpenSea REST v2 (`/drops/{slug}/mint`, ~700ms) raced GraphQL (`~25ms`) inside the T-0 unlock window. | **S4 (`minter/client.py`):** Skips `use_rest` strictly within `[stage.start_timestamp - 1.0, stage.start_timestamp + 1.5]` (`_at_t0`) so GraphQL runs uncontested at T-0 while keeping REST enabled outside T-0 for already-live drops. |
| **P5** | Speculative second GraphQL request waited `280ms` before firing on solo-IP slots. | **S5 (`minter/client.py`):** Reduced speculative hedging wait to `timeout=0.005` (`5ms`) for dedicated 1-wallet-per-IP slots. |
| **P6** | Final countdown loop used `asyncio.sleep(0.01)`, adding up to ~10ms wake overshoot. | **S6 (`minter/engine.py`):** Tightened final sleep step to `asyncio.sleep(min(0.005, max(0.001, rem_final - 0.002)))` without CPU busy-spinning; receipt polling in engine explicitly passes `poll_interval=0.05` while keeping `ChainClient.wait_for_receipt` default at `0.15`. |
| **P7** | Conservative defaults (`1.25x`, `2.0x`, `0.002 Gwei`) risked mempool ordering behind higher-tip buyers. | **S7 (`minter/config.py`, `config.example.json`):** Updated defaults to `fee_multiplier=3.0`, `scheduled_fee_multiplier=4.0`, `max_priority_fee_gwei=0.05`, `opensea_timeout_ms=5000`, `retry_interval_ms=10` (keeping `gas_limit=250000`, and keeping engine `0.0s` L2 public lead / `30ms` L1 / `5ms` allowlist). Higher gas costs more per tx in exchange for stronger inclusion priority. |
| **P8** | Default `asyncio` selector loop and unproxied 15-wallet allowlist bursts hitting >4/IP pacing. | **S8 (`bot.py`, `requirements.txt`):** Installs `uvloop` at startup on non-Windows hosts cleanly (`try/except`). Allowlist bursts rely on proxies (4 US-East proxies + Direct IP = 5 slots, 3 wallets/IP -> zero wave pacing). |

---

## Robinhood / 15 Wallets / AWS `us-east-1` Setup

1. **Template config:** Copy `config.robinhood-15.example.json` -> `config.json` and fill in your Telegram token, OpenSea key, and 4 dedicated Robinhood RPCs (`rpc_url`, `fallback_rpc_url`, `robinhood_rpc_3`, `robinhood_rpc_4`), keeping `robinhood.drpc.org` and `robinhood-rpc.publicnode.com` in `extra_broadcast_rpcs` as fallbacks only.
2. **Benchmark ON the VPS:** Run `python3 benchmark_rpcs.py` directly on your AWS `us-east-1` VPS (never from home PC):
   - Keep the fastest 4 RPCs (`<150ms` median warm latency) as primaries.
   - Remove any RPC >150ms median warm from the primary pool.
3. **Proxies for Allowlist Drops (15 wallets):** Add **4 fast US-East proxies** (`<80ms` from VPS) so `4 proxies + 1 Direct VPS IP = 5 IP slots` (`3 wallets per IP`), keeping Smart Wave pacing at `0ms` and avoiding OpenSea `429` bursts.
4. **VPS & Clock:** Use at least `2 vCPU` (for 15 parallel `asyncio.to_thread` signings) and confirm NTP clock sync (`/doctor` block timestamp skew near `0s`).

---

## Honest Limits vs Compiled Bots (e.g. Zyper)

Code optimizations eliminate redundant round-trips and serialization stalls, **but cannot overcome external physics**:
- **Runtime overhead:** Python + `httpx` still has interpreter & TLS/HTTP parsing overhead (`~5–20ms`) compared to a single static Rust/Go binary (`Zyper`).
- **Network & RPC quality:** Broadcast-to-sequencer propagation and RPC node congestion depend strictly on geographic proximity (`us-east-1`) and private RPC throughput/tier.
- **On-chain inclusion:** RPC submission time != block inclusion time; under contested FCFS drops, validators/sequencers prioritize higher effective priority fees (`Gas War` / `max_priority_fee_gwei`), which trades higher gas spend for faster inclusion.

---

## BitForge VI Post-Mortem & OpenSea T-0 Improvements (`S1`–`S7`)

Live evidence from **BitForge VI** (Robinhood 4663, 21 wallets, 6 IPs):
- `Total Time Taken: 9.91s` (`OpenSea: 9824ms` avg `2942ms` | `RPC: 496ms` avg `358ms` | `On-chain: 0.06s` avg `0.04s`)
- `Result: 16 SUCCESS / 5 FAILED` (`Stage supply pool exhausted / allocation limit reached on OpenSea`)
- Why `/doctor` showed `21–47ms` while mint OpenSea averaged `2.94s`: `/doctor` measures lightweight `__typename` keepalives, whereas `MintActionTimelineQuery` executes server-side allocation & swap simulation under T-0 launch load.

### OpenSea Fixes Applied

| # | Problem Observed | Change Applied |
|---|---|---|
| **S1** | All wallets needing T-0 calldata fired heavy `MintActionTimelineQuery` bursts at once before stage unlock. | **Single-wallet T-0 stage gate (`minter/engine.py`):** Polls `wallets_needing_t0[0]` every `~8ms` starting at `start_ts - 0.2s` (up to `1.5s` timeout), holding `wallets_needing_t0[1:]` on `asyncio.Event` until `"ok"` (fires all in parallel), stage-wide fatal error (fails fast), or timeout fallback. Keeps T-10 single probe unchanged. |
| **S2** | Hedging turned off whenever `>1` wallet shared an IP (all 21 wallets on 6 IPs had hedging disabled). | **Cross-IP hedging (`minter/client.py`, `minter/engine.py`):** Whenever `>=2` IP slots exist, any T-0 wallet delayed past `75ms` fires 1 speculative 2nd request on a **different** healthy IP slot via `_hedge_clients` (`<=2` concurrent calls per wallet). Legacy `5ms` solo-IP behavior is preserved when `proxies=[]` and `group_size==1`. |
| **S3** | `4.5s` per-attempt timeout and `0.45–0.60s` backoff loops burned up to `9.8s`, and sold-out retries waited 5 attempts. | **Strict T-0 budgets (`minter/client.py`):** Inside `[start-1.0, start+1.5]`, per-attempt GQL timeout is `1.0s`, `429`/`5xx` delays are capped at `<=100ms`, total per-wallet T-0 budget is capped at `2.0s`, and `InsufficientMintsRemainingError` / allocation exhaustion fails after `2` attempts once `now >= start_timestamp`. |
| **S4** | `T-2.5s` only ran `KeepWarm` (`__typename`), and `proxy_fallback` always ran full SIWE nonce+verify. | **Real GQL warmup & JWT reuse (`minter/engine.py`, `minter/client.py`):** Fires one `MintActionTimelineQuery` (`single_attempt=True, skip_rest=True`) warmup on Wallet #1 at `T-2.5s` plus warms alternate hedge HTTP/2 sockets. Checks JWT `exp` before re-authenticating on `proxy_fallback`; invalidates tokens only on HTTP `401`/`403`. |
| **S5** | Unbounded burst per IP and slow `>150ms` proxies risked queuing; `403` cooloff pushed sibling wallets to Direct. | **Per-IP concurrency & slot pruning (`minter/client.py`, `minter/engine.py`):** Enforces per-IP `asyncio.Semaphore(2)` (loop-safe) with `25ms` micro-stagger on 3rd/4th wallet (`<=4/IP`), keeps `0.06 * wave_num` for `>4/IP`, drops `>150ms` proxies at `T-2.5s` onto fastest slots (`<=4/IP`), and isolates `proxy_fallback` strictly to the single affected wallet. |
| **S6** | No visibility into which attempt, HTTP code, or proxy caused `9.8s` OpenSea waits. | **Per-attempt OpenSea telemetry (`minter/client.py`, `minter/engine.py`, `bot.py`):** Logs `[T-0] {label}: OS={ms}ms (tries={n}, last={status}, ip={ip}) | RPC={ms}ms`, prints full attempt tuple trace on failures, and adds `OS attempts: X, 429s: Y, timeouts: Z, NotStarted: W` to the Telegram final summary when OpenSea was used. |
| **S7** | Consecutive GQL `429` throttling had no escape valve during tight T-0 windows. | **Emergency REST race (`minter/client.py`):** Fires REST v2 once (`25ms` non-blocking race window) per wallet inside T-0 if GQL returns `429` / rate-limited twice in a row (and `api_key` is configured). |
| **UX** | `/wallets` queried Robinhood sequentially before 4 other chains with unchunked 21-item RPC batches and 4s timeouts. | **Fast parallel `/wallets` (`bot.py`, `minter/chain.py`):** Chunks `_spread_batch_hex_reads` to `<=10` addresses per parallel `_batch_rpc` request and runs all 5 chains concurrently in one `asyncio.gather` capped at `2.0s` per chain. |

### Honest Limits at OpenSea Allowlist T-0
- OpenSea's `MintActionTimelineQuery` runtime is controlled by OpenSea servers and varies under heavy drop load; code eliminates client stalls and hung sockets (`<=2.0s` cap), **not** server-side OpenSea capacity limits.
- Public SeaDrop stages (`mintPublic` / `0x161ac21f`) bypass OpenSea at T-0 completely and remain unaffected (`0ms` OpenSea).

---

## THE PANDONS Post-Mortem & T-5s Signed Calldata Prefetch (`S1`–`S5`)

Live evidence from **THE PANDONS** (Robinhood 4663, 12 wallets, AWS `us-east-1`):
- `Total Time Taken: 5.18s` (`OpenSea: 1061ms` avg `767ms` | `RPC: 814ms` avg `607ms` | `On-chain: 0.04s` avg `0.03s`)
- `OS attempts: 13, 429s: 0, timeouts: 1, NotStarted: 0`
- `Result: 0 SUCCESS / 10 REVERTED / 2 FAILED (insufficient funds)`
- Revert error: `0xe12d2314...` (previously undecoded hex due to stale selector map)

### Block-211 Timeline (Robinhood On-Chain State)
- Contract `0x14bee41aa5486cad3fb375128cbec4696aba711f`, `maxSupply = 4520`.
- At block `131566091` (`15:59:48 UTC` / `21:29:48 IST`, `T-12s`): `totalSupply = 3895` (`625` supply remaining).
- At block `131566211` (`16:00:00 UTC` / `21:30:00 IST`, first stage block): `77` PANDONS SeaDrop txs succeeded and `totalSupply` reached `4520`.
- First wallet tx landed in block `131566213` (`16:00:01 UTC` / `21:30:01 IST`) — **1 second (2 blocks) late** despite paying `9.28 Gwei` vs block-211 median `0.106 Gwei` (max `1.0 Gwei`).

### Why `767ms` OpenSea Lost It & Why Hedging Alone Cannot Fix a Signed Mint
- The stage used SeaDrop signed minting (`0x4b61cd6f`, unique per-wallet 65-byte signature + allocation parameters) rather than unsigned `mintPublic` (`0x161ac21f`), so calldata cannot be constructed locally on-chain.
- `429s: 0` proved it was not rate-limiting — OpenSea's backend itself took `~700ms` per query at T-0, so hedging onto another IP still waited ~700ms on both sockets.
- `OS attempts: 13` proved `T-10s` and `T-2.5s` did not cache per-wallet signed calldata ahead of T-0, and the S1 stage gate only detected start without prefetching all 12 wallets before T-0.

### Changes Applied (`S1`–`S5`)
- **T-5s Wallet #1 probe + one-shot prefetch fan-out (`minter/engine.py`, `minter/client.py`):** Starting at `target_start_ts - 5.0s`, polls **only Wallet #1** every `100ms` (with `1.0s` GQL timeout) to avoid multi-wallet pre-T-0 OpenSea rate limits (`429`). The instant Wallet #1 receives `"ok"`, it fetches each remaining uncached wallet **once** (respecting per-IP `Semaphore(2)` and `25ms` micro-stagger), validates Price Guard, pre-signs locally, and caches calldata (`OS=0ms` at T-0). If Wallet #1 never unlocks before T-0, wallets #2..N stay untouched until T-0.
- **Zero-OS broadcast & single-wallet fallback (`minter/engine.py`):** Prefetched wallets wait only on the `T-0` countdown and broadcast immediately with zero OpenSea calls at T-0; only uncached wallets wait on the S1 stage gate. If cached signature broadcast/simulation fails, only that wallet refreshes once from OpenSea.
- **Verified SeaDrop error decoding (`minter/constants.py`):** Recomputed `SEADROP_ERROR_SELECTORS` via `keccak256` from `SeaDropErrorsAndEvents.sol` (`0xe12d2314` -> `MintQuantityExceedsMaxSupply(total=..., maxSupply=...)`, `0x13da22f2` -> `NotActive(current=..., start=..., end=...)`, `0xedc01273`, `0xb98dabea`, `0x0d35e921`, `0x198441cb`, `0xf477d26f`, `0x5136e8d5`, `0x8ba509a6`, etc.).
- **Telemetry (`minter/engine.py`, `bot.py`):** Logs `[T-0] {label}: cached=yes/no, prefetched_at=T-{x}s, OS={ms}ms (tries={n}, last={status}, ip={ip})` and displays `Prefetched: {n}/{total} wallets` alongside `OS attempts` in Telegram.

### Plain Limit of Prefetching
- **If OpenSea refuses to issue signed calldata until after `start_timestamp`** (returning `DropStageNotStarted` until T-0 on a strict stage), T-5s prefetching cannot obtain signatures early (`Prefetched: 0/N wallets`), and inclusion latency is still governed by OpenSea's first T-0 response plus the existing `2.0s` T-0 budget and cross-IP hedging.

---

## KITTY CATS Post-Mortem & GTD Simple Mode + Controlled FCFS (`S1`–`S7`)

Live evidence from **Kitty Cats** (2026-12-08 01:45 IST, Robinhood 4663, 8 wallets, GTD stage, 6 IPs):
- `Dispatched 8 transaction(s) in 1958 ms` (`Peak OS: 1870ms (avg 450ms) | Peak RPC: 242ms (avg 169ms)`)
- `Total Time Taken: 3.58s` (`OpenSea: 1870ms (avg: 450ms) | RPC: 242ms (avg: 169ms) | On-chain: 0.08s (avg: 0.04s)`)
- `Prefetched: 0/8 wallets`
- `OS attempts: 112, 429s: 98, timeouts: 0, NotStarted: 6`
- Result: `8/8 SUCCESS` (Qty 2 each — succeeded only because GTD is guaranteed allocation; `112` calls = `98 (429) + 6 (NotStarted) + 8 (success)`).

### Root Cause of the 429 Storm
1. **75ms hedging always fired:** Normal OpenSea `MintActionTimelineQuery` takes `~450ms`, so `75ms` hedging fired a duplicate request on **every wallet** by design, doubling request volume.
2. **100ms 429 backoff fed the storm:** Retrying an HTTP `429` endpoint every `<=100ms` kept OpenSea rate-limited, producing `98` `429` responses.
3. **Unnecessary pre-T-0 polling:** Stage-gate polling + T-5s prefetch polling stacked extra requests on the same IPs/accounts (`Prefetched: 0/8` gained nothing while burning OpenSea rate quota).
4. **No tight cap or circuit breaker:** Without a global 429 circuit breaker or tight attempt cap per wallet, wallets kept hedging and hammering OpenSea after the first `429`s.
5. **GTD never needed FCFS aggressiveness:** Guaranteed allocation (`150–200ms` baseline on this setup) gains nothing from arriving `200ms` earlier and only suffers from `429` storms (worst-case jumped to `1870ms`).

### Two Modes Implemented (`S1`–`S7`)

| Area | Change Applied |
|---|---|
| **S1 Mode selection** | Added `mint_mode` config (`"auto"` default, `"gtd"`, `"fcfs"`, plus `MINT_MODE` env override). `"auto"` matches `"gtd"` / `"guaranteed"` in `stage.label` (case-insensitive) -> **GTD mode**; everything else -> **FCFS mode**. |
| **S2 GTD mode** | Parallel zero-gate T-0 burst (`limit=4` concurrent/IP, `0ms` stagger for `<=4/IP`; keeps `T-10` single probe + `T-2.5s` / late-launch socket warmup). At T-0: fires 1 request/wallet concurrently; fast `<320ms` wallets never hedge, while up to **2** slow `>320ms` outliers per mint fire 1 backup hedge onto least-loaded healthy IP, max **5** attempts, `3.0s` per-try timeout, **`15s`** budget. |
| **S3 FCFS mode** | Parallel zero-gate T-0 burst (`limit=4` concurrent/IP, `0ms` stagger for `<=4/IP` — never holds W2..WN behind W1; no pre-T-0 poll loop outside single `T-10` + `T-2.5s` / late-launch socket warmup). Hedging uses adaptive delay (`280ms` for `<=6` wallets, `420ms` for `>6` wallets) capped globally at `max(2, active_IPs)` per mint so 18-wallet bursts never double traffic (`32+` calls -> eliminated), disabled once `429` breaker trips. Max **4** attempts/wallet, `0.75s` per-try timeout with `15ms` immediate alternate-IP failover on timeout (instead of `1.0s + 225ms`), **`2.0s`** budget, `15ms` `NotStarted` retry, and shared `SupplyExhausted` stop. |
| **S4 429 Backoff & IP cooldown** | On HTTP `429` / rate limit: honours `Retry-After` if present, else **`400ms` -> `800ms` + up to `100ms` jitter** (never `<400ms`). Cools that IP for **`800ms`** (`_ip_429_cooloff`) and moves next attempt to a healthy free IP. On socket **timeout**, cools timed-out IP for `1.0s` (`_ip_timeout_cooloff`) and retries in **`15ms`** onto a different healthy least-loaded IP; `5xx` uses `200ms -> 400ms + jitter`; post-T-0 `NotStarted` uses `15ms`. |
| **S5 Global 429 breaker** | First `429` in a mint logs `[T-0] 429 circuit breaker ON, hedging disabled` and turns hedging + T-2.5s fan-out OFF for remaining wallets (resets at next mint start). |
| **S6 Per-IP concurrency** | Up to **4** concurrent `MintAction` requests per IP (`Semaphore(4)`) with `0ms` stagger for `<=4/IP` at T-0 (`0.06s` wave pacing preserved if `>4/IP`) in both modes — eliminating sequential IP queuing while keeping 429 controls intact. |
| **S7 Telemetry** | Logs `[T-0] {label}: mode={gtd|fcfs}, cached={yes/no}, OS={ms}ms (tries={n}, hedged={yes/no}, last={status}, ip={ip}) | RPC={ms}ms` and appends `Mode: {gtd|fcfs} ({reason})` in Telegram summary. |

### Honest Limits
- **Server-side OpenSea latency:** If OpenSea's own backend takes `~700ms` to compute a `MintAction` swap/signature response, **no client-side change makes it `<200ms`**.
- **Pre-T-0 signature prefetch still unproven:** `Prefetched: 0/8` on Kitty Cats confirms that OpenSea does not reliably return signed calldata ahead of `start_timestamp` on all stages — early prefetch availability on strict drops remains unproven.

---

## THE NOTTIES Post-Mortem & One Unified Fast Path (No Mode Toggle)

### Live Comparison Across 3 Drops (Why Modes Were Removed)
- **Kitty Cats (GTD, before hedge cap):** `8` wallets -> `112` OS attempts, `98 x 429`, OpenSea max `1870ms` (avg `450ms`), `Prefetched: 0/8`, `8/8` success (`14.0` tries/wallet self-inflicted 429 storm).
- **Hood Mainframes (GTD stage mis-classified as FCFS):** `18` wallets -> `32` OS attempts, `0 x 429`, `2` timeouts, OpenSea max `1506ms` (avg `460ms`), `Prefetched: 0/18`, `18/18` success (`1.8` tries/wallet).
- **The Notties (GTD, auto-matched):** `11` wallets -> `13` OS attempts, `0 x 429`, `0` timeouts, OpenSea max `432ms` (avg `308ms`), RPC max `298ms` (avg `213ms`), On-chain `0.17s` (avg `0.06s`), Total `0.82s`, `Prefetched: 0/11`, `11/11` success (`1.2` tries/wallet).

### Key Takeaways
1. Hedge capping (`max(2, active_IPs)`), `>=400ms` 429 backoff, and `15ms` timeout failover eliminated the 429 storm (`14.0 -> 1.2` attempts/wallet).
2. `Prefetched` was `0` on **all three live drops** (`0/8`, `0/18`, `0/11`) — OpenSea did not return signed calldata ahead of `T-0`.
3. Maintaining separate `GTD` vs `FCFS` paths and manual Telegram mode buttons caused stage mis-classification (`Hood Mainframes`) and forced manual toggling for the user. Replacing both with **one unified fast path** keeps aggressive sub-second first-try speed AND a patient recovery tail without any user toggles.

### The Unified Fast Path (Every Stage Identical)
- **Removed completely:** `mint_mode` config / `MINT_MODE` env var, stage-label auto-detection (`resolve_mint_mode`), Telegram `AUTO/GTD/FCFS` card toggle (`cycle_mint_mode`), and summary `Mode:` line.
- **T-0 Burst:** All wallets needing T-0 fire immediately in parallel (`0ms` wait, no stage gate, no waiting for Wallet #1). Per-IP semaphore stays `Semaphore(4)` (`0ms` wave stagger when `<=4` wallets/IP; `0.06s * wave` preserved if `>4/IP`).
- **Hedge & 429 Circuit Breaker:** Fires 1 speculative alternate-IP hedge ONLY if a wallet's primary call stays pending past **`350ms`**, routed to the least-loaded healthy IP and capped per mint at **`max(2, active_IPs)`**. First `429` disables hedging and polling for the rest of the mint (`_mint_429_tripped`).
- **Fast Aggressive Window + Patient Recovery Tail:**
  - First **`2.0s`**: **`0.75s`** per-attempt HTTP timeout; on timeout, cool timed-out IP `1.0s` and failover onto a healthy alternate IP in **`15ms`**. HTTP `5xx` retries in **`15ms`** (zero `200–250ms` error sleeps).
  - HTTP `429`: honours `Retry-After`, else **`400ms` -> `800ms` + up to `100ms` jitter** with **`800ms` per-IP cooldown** (never retries a `429` faster than `400ms`).
  - Patient tail (`2.0s`–`15.0s`, max **`6`** attempts/wallet): relaxes socket timeout to `2.5s` so temporarily throttled/slow wallets recover up to **`15.0s`** total, while decoded `InsufficientMintsRemainingError` / `NotEligible` / `MaxMinted` errors stop retries **immediately** (attempt 1) so sold-out FCFS drops fail fast cleanly.
- **Pre-T-0 Polling:** Multi-wallet T-5s prefetch polling stays OFF. Keeps the single `T-10` Wallet #1 probe + single `T-2.5s` real `MintAction` warmup (retaining the opportunistic `OS=0ms` cache path if early unlocked).

### Connection Pooling, Slot Ranking & S2 Latency Instrumentation
- **Shared HTTP/2 IP Pool (`minter/client.py`):** Replaced per-wallet OpenSea clients with **one shared persistent HTTP/2 `httpx.AsyncClient` per IP slot (`_ip_clients`)**, keeping per-wallet `authorization` + `cookie: access_token=...` headers strictly isolated and clearing client cookies after every response. Background KeepAlive heartbeats ping `gql.opensea.io` across active IP slots every **`20s`**.
- **T-2.5s Slow-IP Pruning & Ranking:** At `T-2.5s`, `warmup_hedge_clients` refreshes live warm RTTs per IP slot, logs `[T-2.5] IP ranking: ...`, and `rebalance_slow_slots_for_t0(..., max_warm_ms=90.0)` moves wallets off `>90ms` slow proxies onto faster `<90ms` slots up to `4/IP`.
- **`[T-0]` Per-Wallet Latency Breakdown:**
  `[T-0] {label}: OS={ms}ms (tries={n}, hedged={yes/no}, ip={ip}, ttfb={ms}ms, queue={ms}ms) | RPC={ms}ms`
  - `queue` measures time spent waiting on the per-IP concurrency slot before the HTTP request starts.
  - `ttfb` measures HTTP response latency from request dispatch to first response parsed (`Direct` vs proxy TTFB).
- **Where the `308ms` OpenSea Average Goes (Pending Next Live Capture):** This instrumentation isolates client queueing (`queue=`) vs network/OpenSea server time (`ttfb=`) on the next live mint. **Do not claim `<200ms` until measured live:** if `ttfb` itself remains `>200ms` with `queue=0ms`, OpenSea's backend computation time cannot be beaten in Python client code, and the remaining levers in priority order are **(1) fewer/lower-latency US-East proxies, (2) higher Direct VPS IP share, and (3) query weight**.
