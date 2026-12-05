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
