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
