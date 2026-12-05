"""Benchmark configured Robinhood RPCs and OpenSea GraphQL directly on the VPS.

Usage:
    python3 benchmark_rpcs.py

Recommendation:
    Keep the fastest 4 RPCs (<150ms median) in your primary pool
    (RPC_URL, FALLBACK_RPC_URL, ROBINHOOD_RPC_3, ROBINHOOD_RPC_4),
    drop any endpoint >150ms warm, and leave public drpc/publicnode
    as extra_broadcast_rpcs fallbacks only.
"""

from __future__ import annotations

import asyncio
import statistics
import time
from urllib.parse import urlsplit

import httpx

from minter.config import AppConfig
from minter.constants import APP_ID, CHAINS, GRAPHQL_URL, SITE_URL


def sanitize_host(url: str) -> str:
    """Return hostname (plus port if present) without exposing API key path segments."""
    try:
        sp = urlsplit(url)
        if sp.netloc:
            return sp.netloc
    except Exception:
        pass
    return url.split("//", 1)[-1].split("/", 1)[0]


async def measure_endpoint(
    client: httpx.AsyncClient,
    label: str,
    url: str,
    payload: dict,
    headers: dict[str, str],
    samples: int = 5,
) -> dict:
    rtts: list[float] = []
    last_err = ""
    # 1 warmup call so median measures warm keep-alive latency
    try:
        warm_resp = await client.post(url, json=payload, headers=headers)
        if warm_resp.status_code >= 400:
            last_err = f"HTTP {warm_resp.status_code}"
    except Exception as ex:
        return {"label": label, "ok": False, "median_ms": 99999.0, "min_ms": 99999.0, "max_ms": 99999.0, "error": type(ex).__name__}

    for _ in range(samples):
        t0 = time.perf_counter()
        try:
            resp = await client.post(url, json=payload, headers=headers)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code == 200:
                rtts.append(dt_ms)
            else:
                last_err = f"HTTP {resp.status_code}"
        except Exception as ex:
            last_err = type(ex).__name__

    if not rtts:
        return {"label": label, "ok": False, "median_ms": 99999.0, "min_ms": 99999.0, "max_ms": 99999.0, "error": last_err or "Failed"}

    return {
        "label": label,
        "ok": True,
        "median_ms": round(statistics.median(rtts), 1),
        "min_ms": round(min(rtts), 1),
        "max_ms": round(max(rtts), 1),
        "error": "",
    }


async def main() -> None:
    cfg = AppConfig.load()
    candidates: list[str] = []
    raw_urls = (
        cfg.get_primary_rpcs_for_chain(4663)
        + cfg.get_extra_rpcs_for_chain(4663)
        + list(CHAINS[4663].get("extra_rpcs", []))
    )
    for u in raw_urls:
        u_clean = (u or "").strip()
        if u_clean and u_clean not in candidates:
            candidates.append(u_clean)

    rpc_payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}
    rpc_headers = {"Content-Type": "application/json"}
    os_payload = {"operationName": "BenchCheck", "query": "query BenchCheck { __typename }", "variables": {}}
    os_headers = {"accept": "application/json", "origin": SITE_URL, "x-app-id": APP_ID}

    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        tasks = [
            measure_endpoint(client, sanitize_host(u), u, rpc_payload, rpc_headers, samples=5)
            for u in candidates
        ]
        rpc_results = await asyncio.gather(*tasks)
        os_result = await measure_endpoint(client, sanitize_host(GRAPHQL_URL), GRAPHQL_URL, os_payload, os_headers, samples=5)

    rpc_results.sort(key=lambda r: (0 if r["ok"] else 1, r["median_ms"]))

    print("=== Robinhood RPC Benchmark (5 warm samples, ranked fastest first) ===")
    for idx, res in enumerate(rpc_results, start=1):
        if res["ok"]:
            warn = " [DROP >150ms]" if res["median_ms"] > 150.0 else ""
            print(f"{idx}. OK   {res['label']:<42} median={res['median_ms']:>6}ms  (min={res['min_ms']}ms, max={res['max_ms']}ms){warn}")
        else:
            print(f"{idx}. FAIL {res['label']:<42} err={res['error']}")

    print("\n=== OpenSea GraphQL Benchmark (5 warm samples) ===")
    if os_result["ok"]:
        print(f"OK   {os_result['label']:<42} median={os_result['median_ms']:>6}ms  (min={os_result['min_ms']}ms, max={os_result['max_ms']}ms)")
    else:
        print(f"FAIL {os_result['label']:<42} err={os_result['error']}")

    print(
        "\nGuide: Keep the fastest 4 RPCs as primaries (rpc_url, fallback_rpc_url, robinhood_rpc_3, robinhood_rpc_4),\n"
        "drop anything >150ms warm, and keep drpc/publicnode as extra_broadcast_rpcs fallbacks only."
    )


if __name__ == "__main__":
    asyncio.run(main())
