"""Configuration manager for OpenSea Multi-Wallet Bot."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import load_dotenv

load_dotenv()


def normalize_proxy_url(raw: str) -> str:
    """Normalize proxy string into a valid HTTP/SOCKS proxy URL.

    Supports:
    - http://user:pass@ip:port (or https://, socks5://)
    - user:pass@ip:port
    - ip:port:user:pass (Webshare default export format)
    - ip:port
    """
    s = (raw or "").strip().strip("'\"")
    if not s or s.startswith("#"):
        return ""
    if "://" in s:
        return s
    if "@" in s:
        return f"http://{s}"
    parts = s.split(":")
    if len(parts) >= 4 and parts[1].isdigit():
        host = parts[0].strip()
        port = parts[1].strip()
        user = parts[2].strip()
        password = ":".join(parts[3:]).strip()
        return f"http://{user}:{password}@{host}:{port}"
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{s}"
    return ""


def parse_proxy_list(raw_text: str | list[str] | None) -> list[str]:
    """Parse newline, comma, semicolon, or space separated proxies into deduplicated URLs."""
    if not raw_text:
        return []
    if isinstance(raw_text, list):
        tokens = [str(item) for item in raw_text]
    else:
        tokens = re.split(r"[\r\n,;\s]+", str(raw_text))
    result: list[str] = []
    for tok in tokens:
        norm = normalize_proxy_url(tok)
        if norm and norm not in result:
            result.append(norm)
    return result


def mask_proxy_url(proxy_url: str) -> str:
    """Return a display-safe proxy label without exposing credentials."""
    try:
        sp = urlsplit(proxy_url)
        scheme = f"{sp.scheme}://" if sp.scheme else ""
        if sp.hostname and sp.port:
            return f"{scheme}{sp.hostname}:{sp.port}"
        if sp.hostname:
            return f"{scheme}{sp.hostname}"
    except Exception:
        pass
    if "@" in proxy_url:
        return proxy_url.split("@", 1)[-1]
    return proxy_url


@dataclass
class AppConfig:
    telegram_bot_token: str = ""
    telegram_admin_id: int = 0
    rpc_url: str = "https://rpc.mainnet.chain.robinhood.com"
    fallback_rpc_url: str = "https://rpc.mainnet.chain.robinhood.com"
    robinhood_rpc_3: str = ""
    robinhood_rpc_4: str = ""
    robinhood_sequencer_url: str = "https://sequencer.mainnet.chain.robinhood.com"
    ink_rpc_url: str = "https://rpc-gel.inkonchain.com"
    ink_fallback_rpc_url: str = "https://rpc-qnd.inkonchain.com"
    eth_rpc_url: str = "https://ethereum-rpc.publicnode.com"
    eth_fallback_rpc_url: str = "https://1rpc.io/eth"
    soneium_rpc_url: str = "https://rpc.soneium.org"
    soneium_fallback_rpc_url: str = "https://rpc.nodeflare.app/soneium/public"
    elysium_rpc_url: str = "https://rpc.elysium.kinetiq.xyz"
    elysium_fallback_rpc_url: str = "https://rpc-live.elysp.com"
    bnb_rpc_url: str = "https://bsc-dataseed.binance.org"
    bnb_fallback_rpc_url: str = "https://bsc-rpc.publicnode.com"
    gas_limit: int = 250000
    fee_multiplier: float = 3.0
    scheduled_fee_multiplier: float = 4.0
    max_priority_fee_gwei: float = 0.05
    broadcast_lead_ms: int = 80
    wallets_file: str = "wallets.json"
    proxies_file: str = "proxies.txt"
    opensea_timeout_ms: int = 5000
    max_retry_attempts: int = 30
    retry_interval_ms: int = 10
    session_heartbeat_interval_seconds: int = 20
    opensea_api_key: str = ""
    extra_broadcast_rpcs: list[str] = field(default_factory=list)
    opensea_proxies: list[str] = field(default_factory=list)
    _config_path: str = "config.json"

    def get_rpc_for_chain(self, chain_id: int) -> tuple[str, str]:
        """Return (primary_rpc, fallback_rpc) for the specified chain ID."""
        if chain_id == 56:
            return (self.bnb_rpc_url, self.bnb_fallback_rpc_url)
        if chain_id == 99901:
            return (self.elysium_rpc_url, self.elysium_fallback_rpc_url)
        if chain_id == 1868:
            return (self.soneium_rpc_url, self.soneium_fallback_rpc_url)
        if chain_id == 1:
            return (self.eth_rpc_url, self.eth_fallback_rpc_url)
        if chain_id == 57073:
            return (self.ink_rpc_url, self.ink_fallback_rpc_url)
        if chain_id == 4663:
            return (self.rpc_url, self.fallback_rpc_url)
        from .constants import get_chain_info
        info = get_chain_info(chain_id)
        return (info.get("default_rpc", ""), info.get("fallback_rpc", ""))

    def get_primary_rpcs_for_chain(self, chain_id: int) -> list[str]:
        """Return deduplicated user-configured primary/dedicated RPC pool for the chain."""
        primary, fallback = self.get_rpc_for_chain(chain_id)
        if chain_id == 4663:
            candidates = [
                primary,
                fallback,
                self.robinhood_rpc_3,
                self.robinhood_rpc_4,
            ] + list(self.extra_broadcast_rpcs)
        else:
            candidates = [primary, fallback]
        rpcs: list[str] = []
        for u in candidates:
            u_clean = (u or "").strip()
            if u_clean and u_clean not in rpcs:
                rpcs.append(u_clean)
        return rpcs

    def get_extra_rpcs_for_chain(self, chain_id: int) -> list[str]:
        """Return deduplicated extra broadcast RPCs for the target chain ID."""
        from .constants import get_extra_rpcs
        rpcs: list[str] = []
        if chain_id == 4663:
            candidates = [
                self.robinhood_rpc_3,
                self.robinhood_rpc_4,
            ] + list(self.extra_broadcast_rpcs) + get_extra_rpcs(chain_id)
        else:
            candidates = get_extra_rpcs(chain_id)
        for u in candidates:
            u_clean = (u or "").strip()
            if u_clean and u_clean not in rpcs:
                rpcs.append(u_clean)
        return rpcs

    @classmethod
    def load(cls, config_path: str = "config.json") -> AppConfig:
        cfg = cls()
        cfg._config_path = config_path

        # Load from config.json if exists
        p = Path(config_path)
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for k, v in data.items():
                        if hasattr(cfg, k):
                            setattr(cfg, k, v)
            except Exception as e:
                print(f"Warning: Failed to parse {config_path}: {e}")

        # Override with environment variables if present
        cfg.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", cfg.telegram_bot_token)
        admin_id_str = os.getenv("TELEGRAM_ADMIN_ID")
        if admin_id_str and admin_id_str.isdigit():
            cfg.telegram_admin_id = int(admin_id_str)

        cfg.rpc_url = (os.getenv("RPC_URL", cfg.rpc_url) or "").strip()
        cfg.fallback_rpc_url = (os.getenv("FALLBACK_RPC_URL", cfg.fallback_rpc_url) or "").strip()
        cfg.robinhood_rpc_3 = (os.getenv("ROBINHOOD_RPC_3", cfg.robinhood_rpc_3) or "").strip()
        cfg.robinhood_rpc_4 = (os.getenv("ROBINHOOD_RPC_4", cfg.robinhood_rpc_4) or "").strip()
        cfg.robinhood_sequencer_url = os.getenv("ROBINHOOD_SEQUENCER_URL", cfg.robinhood_sequencer_url)
        cfg.ink_rpc_url = os.getenv("INK_RPC_URL", cfg.ink_rpc_url)
        cfg.ink_fallback_rpc_url = os.getenv("INK_FALLBACK_RPC_URL", cfg.ink_fallback_rpc_url)
        cfg.eth_rpc_url = os.getenv("ETH_RPC_URL", cfg.eth_rpc_url)
        cfg.eth_fallback_rpc_url = os.getenv("ETH_FALLBACK_RPC_URL", cfg.eth_fallback_rpc_url)
        cfg.soneium_rpc_url = os.getenv("SONEIUM_RPC_URL", cfg.soneium_rpc_url)
        cfg.soneium_fallback_rpc_url = os.getenv("SONEIUM_FALLBACK_RPC_URL", cfg.soneium_fallback_rpc_url)
        cfg.elysium_rpc_url = os.getenv("ELYSIUM_RPC_URL", cfg.elysium_rpc_url)
        cfg.elysium_fallback_rpc_url = os.getenv("ELYSIUM_FALLBACK_RPC_URL", cfg.elysium_fallback_rpc_url)
        cfg.bnb_rpc_url = (os.getenv("BNB_RPC_URL", os.getenv("BSC_RPC_URL", cfg.bnb_rpc_url)) or "").strip()
        cfg.bnb_fallback_rpc_url = (os.getenv("BNB_FALLBACK_RPC_URL", os.getenv("BSC_FALLBACK_RPC_URL", cfg.bnb_fallback_rpc_url)) or "").strip()

        if os.getenv("GAS_LIMIT"):
            try:
                cfg.gas_limit = int(os.getenv("GAS_LIMIT"))
            except ValueError:
                pass

        if os.getenv("BROADCAST_LEAD_MS"):
            try:
                cfg.broadcast_lead_ms = int(os.getenv("BROADCAST_LEAD_MS"))
            except ValueError:
                pass

        if os.getenv("WALLETS_FILE"):
            cfg.wallets_file = os.getenv("WALLETS_FILE")

        if os.getenv("PROXIES_FILE"):
            cfg.proxies_file = os.getenv("PROXIES_FILE")

        if os.getenv("OPENSEA_API_KEY"):
            cfg.opensea_api_key = os.getenv("OPENSEA_API_KEY")
        elif os.getenv("opensea_api_key"):
            cfg.opensea_api_key = os.getenv("opensea_api_key")

        if os.getenv("EXTRA_BROADCAST_RPCS"):
            cfg.extra_broadcast_rpcs = [u.strip() for u in os.getenv("EXTRA_BROADCAST_RPCS", "").split(",") if u.strip()]
        elif os.getenv("EXTRA_RPC_URLS"):
            cfg.extra_broadcast_rpcs = [u.strip() for u in os.getenv("EXTRA_RPC_URLS", "").split(",") if u.strip()]

        # Load OpenSea proxies from config.json, OPENSEA_PROXIES env, and proxies.txt
        merged_proxies: list[str] = parse_proxy_list(cfg.opensea_proxies)
        if os.getenv("OPENSEA_PROXIES"):
            for pr in parse_proxy_list(os.getenv("OPENSEA_PROXIES")):
                if pr not in merged_proxies:
                    merged_proxies.append(pr)

        proxies_path = Path(cfg.proxies_file)
        if not proxies_path.is_absolute() and p.parent != Path("."):
            proxies_path = p.parent / cfg.proxies_file
        if proxies_path.exists():
            try:
                raw_lines = proxies_path.read_text(encoding="utf-8")
                for pr in parse_proxy_list(raw_lines):
                    if pr not in merged_proxies:
                        merged_proxies.append(pr)
            except Exception as e:
                print(f"Warning: Failed to read {proxies_path}: {e}")

        cfg.opensea_proxies = merged_proxies
        return cfg

    def save(self, config_path: str = "config.json") -> None:
        data = {
            "telegram_bot_token": self.telegram_bot_token,
            "telegram_admin_id": self.telegram_admin_id,
            "rpc_url": self.rpc_url,
            "fallback_rpc_url": self.fallback_rpc_url,
            "robinhood_rpc_3": self.robinhood_rpc_3,
            "robinhood_rpc_4": self.robinhood_rpc_4,
            "ink_rpc_url": self.ink_rpc_url,
            "ink_fallback_rpc_url": self.ink_fallback_rpc_url,
            "eth_rpc_url": self.eth_rpc_url,
            "eth_fallback_rpc_url": self.eth_fallback_rpc_url,
            "soneium_rpc_url": self.soneium_rpc_url,
            "soneium_fallback_rpc_url": self.soneium_fallback_rpc_url,
            "elysium_rpc_url": self.elysium_rpc_url,
            "elysium_fallback_rpc_url": self.elysium_fallback_rpc_url,
            "bnb_rpc_url": self.bnb_rpc_url,
            "bnb_fallback_rpc_url": self.bnb_fallback_rpc_url,
            "gas_limit": self.gas_limit,
            "fee_multiplier": self.fee_multiplier,
            "scheduled_fee_multiplier": self.scheduled_fee_multiplier,
            "max_priority_fee_gwei": self.max_priority_fee_gwei,
            "broadcast_lead_ms": self.broadcast_lead_ms,
            "wallets_file": self.wallets_file,
            "proxies_file": self.proxies_file,
            "opensea_timeout_ms": self.opensea_timeout_ms,
            "max_retry_attempts": self.max_retry_attempts,
            "retry_interval_ms": self.retry_interval_ms,
            "session_heartbeat_interval_seconds": self.session_heartbeat_interval_seconds,
            "opensea_api_key": self.opensea_api_key,
            "extra_broadcast_rpcs": self.extra_broadcast_rpcs,
            "opensea_proxies": self.opensea_proxies,
        }
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

