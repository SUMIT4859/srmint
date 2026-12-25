"""Telegram Bot UI for OpenSea Multi-Wallet SeaDrop Minter."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from eth_utils.address import is_address, to_checksum_address

from minter.chain import ChainClient
from minter.client import CollectionInfo, DropStage, OpenSeaClient, WalletEligibility, get_eth_usd_rate
from minter.config import AppConfig, mask_proxy_url, parse_proxy_list
from minter.constants import CHAINS, get_chain_info, get_tx_explorer_url
from minter.engine import MintEngine, WalletMintResult
from minter.wallet import WalletAccount, WalletManager


class TelegramBot:
    def __init__(self, config: AppConfig, wallet_mgr: WalletManager) -> None:
        self.config = config
        self.wallets = wallet_mgr
        rb_primary = (
            config.get_primary_rpcs_for_chain(4663)
            if hasattr(config, "get_primary_rpcs_for_chain")
            else [u for u in (config.rpc_url, config.fallback_rpc_url) if u]
        )
        rb_extra = (
            config.get_extra_rpcs_for_chain(4663)
            if hasattr(config, "get_extra_rpcs_for_chain")
            else list(getattr(config, "extra_broadcast_rpcs", []))
        )
        self.chain = ChainClient(
            config.rpc_url,
            config.fallback_rpc_url,
            sequencer_url=config.robinhood_sequencer_url,
            extra_rpcs=rb_extra,
            primary_rpcs=rb_primary,
        )
        self.opensea = OpenSeaClient(
            timeout_seconds=config.opensea_timeout_ms / 1000.0,
            api_key=getattr(config, "opensea_api_key", ""),
            proxies=getattr(config, "opensea_proxies", []),
        )
        self.engine = MintEngine(self.config, self.chain, self.opensea)

        self.token = config.telegram_bot_token
        self.api_url = f"https://api.telegram.org/bot{self.token}"
        self.admin_id = config.telegram_admin_id
        self._http: httpx.AsyncClient | None = None
        self._card_sessions: dict[int, dict[str, Any]] = {}  # message_id -> card state
        self._active_sessions: dict[int, dict[str, Any]] = {}  # chat_id -> fallback state
        self._active_mints: dict[str, dict[str, Any]] = {}  # job_id -> active mint job
        self._active_mint_tasks: dict[int, asyncio.Task] = {}  # chat_id -> active mint execution task
        self._launching_jobs: set[str] = set()
        self._poll_offset: int = 0
        self._seen_update_ids: set[int] = set()

    @staticmethod
    def _parse_sell_args(raw_arg: str, current_sell_count: int = 0) -> tuple[int, float, str] | None:
        """Parse `/sell` arguments into `(sell_count, min_price, min_currency)` or `None` if invalid."""
        tokens = [t.strip() for t in (raw_arg or "").split() if t.strip()]
        if not tokens:
            return None

        first_low = tokens[0].lower()
        if first_low in ("off", "0", "none", "reset", "clear", "disable", "false"):
            return (0, 0.0, "NATIVE")

        idx = 0
        if first_low == "all":
            sell_count = -1
            idx = 1
        elif first_low.isdigit():
            sell_count = int(first_low)
            if sell_count <= 0:
                return (0, 0.0, "NATIVE")
            idx = 1
        elif first_low in ("min", "floor", ">=", "gte") or first_low.startswith("$"):
            sell_count = current_sell_count if current_sell_count != 0 else -1
        else:
            return None

        rest = tokens[idx:]
        if not rest:
            return (sell_count, 0.0, "NATIVE")

        if rest[0].lower() in ("min", "floor", ">=", "gte"):
            rest = rest[1:]
        if not rest:
            return None

        price_tok = rest[0]
        is_usd = price_tok.startswith("$") or price_tok.lower().endswith("usd")
        clean_num = price_tok.lstrip("$")
        if clean_num.lower().endswith("usd"):
            clean_num = clean_num[:-3]
        if len(rest) >= 2 and rest[1].lower() in ("usd", "$"):
            is_usd = True
        elif len(rest) >= 2 and rest[1].lower() not in ("eth", "weth", "bnb", "wbnb", "pol", "matic"):
            return None
        if len(rest) > 2:
            return None

        try:
            min_price = float(clean_num)
        except ValueError:
            return None
        if min_price < 0:
            return None
        return (sell_count, min_price, "USD" if is_usd else "NATIVE")

    async def get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=45.0, write=15.0, pool=15.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60.0),
            )
        return self._http

    async def reset_http(self) -> None:
        if self._http and not self._http.is_closed:
            try:
                await self._http.aclose()
            except Exception:
                pass
        self._http = None

    async def close(self) -> None:
        await self.reset_http()
        await self.chain.close()
        await self.opensea.close()

    async def send_request(self, method: str, data: dict[str, Any]) -> dict[str, Any]:
        client = await self.get_http()
        try:
            resp = await client.post(f"{self.api_url}/{method}", json=data)
            return resp.json()
        except Exception as e:
            return {"ok": False, "description": str(e)}

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = await self.send_request("sendMessage", payload)
        if res.get("ok"):
            return res.get("result", {}).get("message_id")
        return None

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self.send_request("editMessageText", payload)

    async def answer_callback(self, callback_id: str, text: str = "", show_alert: bool = False) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id, "text": text}
        if show_alert:
            payload["show_alert"] = True
        await self.send_request("answerCallbackQuery", payload)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        await self.send_request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def is_authorized(self, user_id: int) -> bool:
        if not self.admin_id or self.admin_id == 0:
            # Auto-assign first user as admin
            self.admin_id = user_id
            self.config.telegram_admin_id = user_id
            self.config.save()
            return True
        return user_id == self.admin_id

    # ------------------ Main Handlers ------------------

    async def handle_start(self, chat_id: int) -> None:
        wallet_count = self.wallets.count()
        try:
            chain_id = await self.chain.get_chain_id()
            chain_info = get_chain_info(chain_id)
            chain_text = f"{chain_info['name']} (ID: {chain_id})"
        except Exception:
            chain_text = f"Robinhood ({self.config.rpc_url})"

        proxy_cnt = len(getattr(self.opensea, "proxies", []))
        proxy_line = (
            f"🛡️ <b>OpenSea Proxies:</b> {proxy_cnt} Proxy + Direct ({proxy_cnt + 1} IPs active)"
            if proxy_cnt > 0
            else "⚡ <b>OpenSea Mode:</b> Smart Wave (Direct IP — add /proxies for 10+ wallets)"
        )
        text = (
            "<b>🌊 OpenSea High-Speed Multi-Wallet Minter</b>\n\n"
            f"⚡ <b>Status:</b> Ready\n"
            f"🔗 <b>Supported Chains:</b> Robinhood (4663), Ink (57073), Ethereum (1), Soneium (1868), Elysium (99901) & BNB Chain (56)\n"
            f"⚡ <b>Default Route:</b> {chain_text}\n"
            f"💼 <b>Configured Wallets:</b> {wallet_count} wallet(s)\n"
            f"{proxy_line}\n"
            f"🚀 <b>Lead Broadcast:</b> {self.config.broadcast_lead_ms} ms\n\n"
            "<b>Quick Commands:</b>\n"
            "• <code>/mint &lt;url_or_contract&gt;</code> - Inspect Drop (or paste URL/Contract directly)\n"
            "• <code>/to &lt;address&gt;</code> - Auto-send minted NFTs to wallet (<code>/to off</code> to reset)\n"
            "• <code>/sell &lt;qty|all|off&gt; [min &lt;price&gt;]</code> - Auto-sell minted NFTs at top offers\n"
            "• <code>/mints</code> - View Active/Scheduled Drops\n"
            "• <code>/wallets</code> - Manage Wallets & Balances\n"
            "• <code>/addwallet &lt;private_key&gt;</code> - Add New Wallet\n"
            "• <code>/proxies</code> / <code>/setproxies</code> - View & Configure OpenSea Proxies\n"
            "• <code>/balance</code> - Check All Wallet Balances\n"
            "• <code>/doctor</code> - Run Connectivity, RPC & Proxy Diagnostic\n"
            "• <code>/cancel [all]</code> - Cancel Active Mint(s)"
        )

        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "💼 View Wallets", "callback_data": "menu_wallets"},
                    {"text": "💰 Check Balances", "callback_data": "menu_balance"},
                ],
                [
                    {"text": "🩺 Run Doctor", "callback_data": "menu_doctor"},
                    {"text": "🛡️ OpenSea Proxies", "callback_data": "menu_proxies"},
                ],
                [
                    {"text": "⚙️ Settings", "callback_data": "menu_settings"},
                ],
            ]
        }
        await self.send_message(chat_id, text, reply_markup=keyboard)

    async def handle_mint_command(self, chat_id: int, locator: str) -> None:
        msg_id = await self.send_message(chat_id, f"🔍 Inspecting drop: <code>{locator}</code>...")
        if not msg_id:
            return

        try:
            coll = await self.opensea.fetch_collection(locator, chain_client=self.chain)
            if hasattr(self.opensea, "clear_eligibility_cache"):
                self.opensea.clear_eligibility_cache(coll.slug)
            initial_stage = coll.stages[0] if coll.stages else None
            card_state = {
                "message_id": msg_id,
                "chat_id": chat_id,
                "collection": coll,
                "selected_stage": initial_stage,
                "quantity": 1,
                "selected_wallets": self.wallets.get_all(),
                "contract_address": coll.contract_address,
                "chain_id": coll.chain_id,
                "expected_price_wei": initial_stage.price_wei if initial_stage else 0,
                "expected_price_unit": initial_stage.price_unit if initial_stage else 0.0,
                "expected_price_symbol": initial_stage.price_symbol if initial_stage else "ETH",
                "fast_mode": False,
                "custom_gas_usd": 0.0,
                "sell_count": 0,
                "sell_min_price": 0.0,
                "sell_min_currency": "NATIVE",
            }
            self._card_sessions[msg_id] = card_state
            self._active_sessions[chat_id] = card_state

            await self.render_mint_card(chat_id, msg_id, force_refresh_eligibility=True)
        except Exception as e:
            await self.edit_message(
                chat_id,
                msg_id,
                f"❌ <b>Failed to load drop:</b> {e}\n\nPlease check the URL or contract address.",
            )

    async def render_mint_card(self, chat_id: int, message_id: int, force_refresh_eligibility: bool = False) -> None:
        session = self._card_sessions.get(message_id) or self._active_sessions.get(chat_id)
        if not session:
            return

        coll: CollectionInfo = session["collection"]
        stage: DropStage = session["selected_stage"]
        qty: int = session["quantity"]
        wallets: list[WalletAccount] = session["selected_wallets"]
        fast_mode: bool = bool(session.get("fast_mode", False))
        custom_gas_usd: float = float(session.get("custom_gas_usd", 0.0))
        transfer_to: str = str(session.get("transfer_to", "") or "")
        sell_count: int = int(session.get("sell_count", 0))
        sell_min_price: float = float(session.get("sell_min_price", 0.0))
        sell_min_currency: str = str(session.get("sell_min_currency", "NATIVE"))

        chain_info = get_chain_info(coll.chain_id)
        now = int(time.time())
        is_live = stage.is_active(now)
        rem_sec = stage.start_timestamp - now

        if is_live:
            status_text = "🟢 <b>LIVE NOW</b>"
        elif rem_sec > 0:
            status_text = f"⏳ <b>STARTS IN {rem_sec // 60}m {rem_sec % 60}s</b>"
        else:
            status_text = "🔴 <b>ENDED</b>"

        # Prominently format mint price
        native_sym = chain_info.get("symbol", "ETH")
        if stage.price_wei == 0:
            price_display = f"🆓 <b>FREE (0 {native_sym})</b>"
            guard_label = f"FREE (0 {native_sym})"
        else:
            price_display = f"<b>{stage.price_unit} {stage.price_symbol}</b> (~{stage.price_wei / 1e18:.6f} {native_sym})"
            guard_label = f"{stage.price_unit} {stage.price_symbol}"

        all_configured_wallets = self.wallets.get_all()
        eth_usd_rate = await get_eth_usd_rate() if native_sym == "ETH" else await get_eth_usd_rate(native_sym)

        # Check eligibility upfront for private/allowlist stages
        if force_refresh_eligibility:
            session.pop("eligibility_cache", None)
            self.opensea.clear_eligibility_cache(coll.slug)

        eligibility_cache = session.setdefault("eligibility_cache", {})

        # Pre-fetch eligibility for uncached/failed wallets concurrently across all IPs
        if not stage.is_public:
            if isinstance(self.opensea, OpenSeaClient) and all_configured_wallets:
                self.opensea.assign_wallet_proxies(all_configured_wallets, preserve_existing=True)
            uncached = [
                w for w in all_configured_wallets
                if force_refresh_eligibility
                or (stage.uuid, w.address) not in eligibility_cache
                or str(getattr(eligibility_cache.get((stage.uuid, w.address)), "reason", "")).startswith("Check Failed")
            ]
            if uncached:
                has_proxies = bool(getattr(self.opensea, "proxies", []))
                # Only throttle concurrency when unproxied (>5 wallets on 1 IP); proxied pools run 100% parallel!
                direct_sem = None if (has_proxies or len(uncached) <= 5) else asyncio.Semaphore(5)
                addr_to_wallet_addr = {aw.address.lower(): aw.address for aw in all_configured_wallets}

                async def fetch_one(w: WalletAccount):
                    try:
                        async with (direct_sem if direct_sem is not None else nullcontext()):
                            all_stage_map = await self.opensea.check_wallet_eligibility_all_stages(
                                coll, w, force_refresh=force_refresh_eligibility, chain_client=self.chain
                            )
                        for s_uuid, el in all_stage_map.items():
                            eligibility_cache[(s_uuid, w.address)] = el
                        # Sync cross-populated wallets cleanly in O(1) lookup
                        raw_stage_cache = getattr(self.opensea, "_wallet_stage_elig_cache", None)
                        if isinstance(raw_stage_cache, dict):
                            for (c_slug, w_addr), st_map in raw_stage_cache.items():
                                orig_addr = addr_to_wallet_addr.get(w_addr) if c_slug == coll.slug else None
                                if orig_addr:
                                    for s_uuid, el in st_map.items():
                                        eligibility_cache[(s_uuid, orig_addr)] = el
                    except Exception:
                        eligibility_cache[(stage.uuid, w.address)] = WalletEligibility(False, reason="Check Failed (Tap Refresh)")

                await asyncio.gather(*(fetch_one(w) for w in uncached))

        # Automatically select ONLY eligible wallets with remaining allocation (> 0) on stage load or when switching stages
        if session.get("auto_filtered_stage") != stage.uuid or force_refresh_eligibility:
            if not stage.is_public:
                eligible_wallets = [
                    w for w in all_configured_wallets
                    if eligibility_cache.get((stage.uuid, w.address))
                    and eligibility_cache[(stage.uuid, w.address)].is_eligible
                    and eligibility_cache[(stage.uuid, w.address)].max_mintable > 0
                ]
                session["selected_wallets"] = eligible_wallets
                wallets = eligible_wallets
            else:
                session["selected_wallets"] = list(all_configured_wallets)
                wallets = list(all_configured_wallets)
            session["auto_filtered_stage"] = stage.uuid

        selected_addrs = {w.address for w in wallets}

        wallet_lines = []
        for idx, w in enumerate(all_configured_wallets):
            icon = "✅" if w.address in selected_addrs else "⬜"
            if stage.is_public:
                if stage.price_wei == 0:
                    price_str = "🟢 FREE ($0.00)"
                else:
                    usd = stage.price_unit * eth_usd_rate
                    price_str = f"💎 {stage.price_unit:.6g} {stage.price_symbol} (~${usd:.2f})"
                alloc_note = f" (Max: {stage.max_per_wallet})" if stage.max_per_wallet > 1 else ""
                badge = f"🟢 Public | {price_str}{alloc_note}"
            else:
                cache_key = (stage.uuid, w.address)
                cached_elig = eligibility_cache.get(cache_key)
                elig: WalletEligibility = cached_elig if cached_elig is not None else WalletEligibility(False, reason="Not on Allowlist")
                if elig.is_eligible:
                    price_str = elig.format_price(eth_usd_rate)
                    alloc_note = f" (Max: {elig.max_mintable})" if elig.max_mintable > 1 else ""
                    if elig.is_free:
                        badge = f"🟢 Eligible | 🟢 {price_str}{alloc_note}"
                    else:
                        badge = f"🟢 Eligible | ⚠️ <b>{price_str}</b>{alloc_note}"
                else:
                    badge = f"🔴 Not Eligible ({elig.reason})"

            wallet_lines.append(f"{icon} <b>{w.label}</b> (<code>{w.short_address}</code>) — {badge}")

        transfer_line = (
            f"📤 <b>Auto-Send NFTs:</b> <code>{transfer_to[:6]}...{transfer_to[-4:]}</code> (after mint!)\n"
            if transfer_to
            else "📤 <b>Auto-Send NFTs:</b> Default (stay in mint wallets)\n"
        )
        if sell_count == 0:
            sell_line = "💰 <b>Auto-Sell Top Offer:</b> OFF (<code>/sell 10</code> or button)\n"
        else:
            sell_qty_lbl = "ALL minted" if sell_count < 0 else f"{sell_count} NFT(s)"
            if sell_min_price > 0:
                min_lbl = (
                    f"${sell_min_price:.2f}"
                    if sell_min_currency == "USD"
                    else f"{sell_min_price:g} {native_sym}"
                )
                sell_line = f"💰 <b>Auto-Sell Top Offer:</b> 🔥 <b>Sell {sell_qty_lbl}</b> (Min ≥ {min_lbl})\n"
            else:
                sell_line = f"💰 <b>Auto-Sell Top Offer:</b> 🔥 <b>Sell {sell_qty_lbl}</b> (Any Top Offer)\n"
        text = (
            f"🖼️ <b>{coll.name}</b> (<code>{coll.slug}</code>)\n\n"
            f"🔗 <b>Network:</b> {chain_info['name']} (ID: {coll.chain_id})\n"
            f"📜 <b>Contract:</b> <code>{coll.contract_address}</code>\n"
            f"📦 <b>Supply:</b> {coll.total_supply} / {coll.max_supply}\n\n"
            f"🏷️ <b>Selected Stage:</b> {stage.label} ({stage.stage_type})\n"
            f"💰 <b>Mint Price:</b> {price_display}\n"
            f"🛡️ <b>Price Guard:</b> 🔒 Locked to {guard_label} (Auto-cancels if changed!)\n"
            f"⛽ <b>Gas Mode:</b> {'🔥 <b>GAS WAR ($' + f'{custom_gas_usd:.2f})</b>' if custom_gas_usd > 0 else ('⚡ <b>FAST (Max Priority)</b>' if fast_mode else '🟢 Normal')}\n"
            f"{transfer_line}"
            f"{sell_line}"
            f"⏱️ <b>Status:</b> {status_text}\n"
            f"🔢 <b>Quantity per Wallet:</b> {qty}\n\n"
            f"👥 <b>Selected Wallets ({len(wallets)}/{len(all_configured_wallets)}):</b>\n"
            + ("\n".join(wallet_lines) if wallet_lines else "<i>No wallets found. Add with /addwallet</i>")
        )

        buttons = []

        # Stage selector buttons in rows of 2
        if len(coll.stages) > 1:
            stage_rows = []
            curr_row = []
            for idx, st in enumerate(coll.stages):
                prefix = "✅ " if (stage and st.uuid == stage.uuid) else ""
                curr_row.append({"text": f"{prefix}{st.label[:12]}", "callback_data": f"stage_{idx}"})
                if len(curr_row) == 2:
                    stage_rows.append(curr_row)
                    curr_row = []
            if curr_row:
                stage_rows.append(curr_row)
            buttons.extend(stage_rows)

        # Quantity adjustment
        buttons.append([
            {"text": "➖ 1", "callback_data": "qty_dec"},
            {"text": f"Qty: {qty}", "callback_data": "qty_curr"},
            {"text": "➕ 1", "callback_data": "qty_inc"},
        ])

        # Individual Wallet Selector buttons (toggle on/off)
        if len(all_configured_wallets) > 1:
            w_rows = []
            curr_w_row = []
            for idx, w in enumerate(all_configured_wallets):
                is_sel = w.address in selected_addrs
                prefix = "✅ " if is_sel else "⬜ "
                if stage.is_public:
                    status_icon = " [🟢]"
                else:
                    elig_obj = eligibility_cache.get((stage.uuid, w.address))
                    if elig_obj and elig_obj.is_eligible:
                        status_icon = " [🟢]"
                    else:
                        status_icon = " [🔴]"
                curr_w_row.append({
                    "text": f"{prefix}{w.label[:8]}{status_icon}",
                    "callback_data": f"toggle_wallet_{idx}",
                })
                if len(curr_w_row) == 2:
                    w_rows.append(curr_w_row)
                    curr_w_row = []
            if curr_w_row:
                w_rows.append(curr_w_row)
            buttons.extend(w_rows)

            # Quick Select All / Deselect All
            buttons.append([
                {"text": "✨ Select All Wallets", "callback_data": "wallet_select_all"},
                {"text": "🔘 Clear Selection", "callback_data": "wallet_deselect_all"},
            ])

        if not stage.is_public:
            buttons.append([{"text": "🔄 Refresh Eligibility", "callback_data": "refresh_eligibility"}])

        if custom_gas_usd > 0:
            gas_btn_text = f"🔥 Gas: WAR (${custom_gas_usd:.2f})"
        elif fast_mode:
            gas_btn_text = "⚡ Gas: FAST (Max Priority)"
        else:
            gas_btn_text = "⛽ Gas: Normal (Tap to Change)"

        buttons.append([
            {"text": gas_btn_text, "callback_data": "cycle_gas_mode"},
            {"text": "💵 Set Custom $", "callback_data": "prompt_custom_gas"},
        ])

        send_btn_text = (
            f"📤 Send To: {transfer_to[:6]}...{transfer_to[-4:]}"
            if transfer_to
            else "📤 Auto-Send: OFF (/to)"
        )
        buttons.append([
            {"text": send_btn_text, "callback_data": "prompt_transfer_to"},
        ])

        sell_btn_text = (
            "💰 Sell: ALL"
            if sell_count < 0
            else (f"💰 Sell: {sell_count}" if sell_count > 0 else "💰 Auto-Sell: OFF")
        )
        if sell_count != 0 and sell_min_price > 0:
            min_tag = f"${sell_min_price:g}" if sell_min_currency == "USD" else f"{sell_min_price:g}"
            sell_btn_text += f" (≥{min_tag})"
        buttons.append([
            {"text": sell_btn_text, "callback_data": "cycle_sell_mode"},
            {"text": "🏷️ Set Sell/Min", "callback_data": "prompt_sell_help"},
        ])

        # Fire Button
        if len(wallets) == 0:
            fire_label = "⚠️ SELECT AT LEAST 1 WALLET"
        elif is_live:
            fire_label = f"🚀 FIRE MINT ({len(wallets)} Wallet{'s' if len(wallets) > 1 else ''})"
        else:
            fire_label = f"⏳ SCHEDULE MINT ({len(wallets)} Wallet{'s' if len(wallets) > 1 else ''})"

        buttons.append([{"text": fire_label, "callback_data": "mint_launch"}])
        buttons.append([{"text": "❌ Cancel", "callback_data": "mint_cancel"}])

        await self.edit_message(chat_id, message_id, text, reply_markup={"inline_keyboard": buttons})

    async def handle_mint_launch(
        self,
        chat_id: int,
        message_id: int,
        job_id: str | None = None,
        session: dict[str, Any] | None = None,
    ) -> None:
        if session is None:
            session = self._card_sessions.get(message_id) or self._active_sessions.get(chat_id)
        if not session:
            await self.send_message(chat_id, "⚠️ Mint session expired. Please run /mint again.")
            return

        coll: CollectionInfo = session["collection"]
        stage: DropStage = session["selected_stage"]
        qty: int = session["quantity"]
        wallets: list[WalletAccount] = session["selected_wallets"]
        fast_mode: bool = bool(session.get("fast_mode", False))
        custom_gas_usd: float = float(session.get("custom_gas_usd", 0.0))
        transfer_to: str = str(session.get("transfer_to", "") or "")
        sell_count: int = int(session.get("sell_count", 0))
        sell_min_price: float = float(session.get("sell_min_price", 0.0))
        sell_min_currency: str = str(session.get("sell_min_currency", "NATIVE"))
        expected_price_wei: int = session.get("expected_price_wei", stage.price_wei)

        if not wallets:
            await self.send_message(chat_id, "⚠️ <b>No wallets selected!</b> Please tap a wallet button on the card above to select at least 1 wallet.")
            return

        if not job_id:
            job_id = f"{coll.slug[:10]}_{message_id}"

        # Dedicated engine instance for this drop to ensure complete cancellation & execution isolation
        job_engine = MintEngine(self.config, self.chain, self.opensea)
        current_task = asyncio.current_task()
        self._active_mints[job_id] = {
            "job_id": job_id,
            "collection_name": coll.name,
            "collection_slug": coll.slug,
            "stage_label": stage.label,
            "engine": job_engine,
            "task": current_task,
            "chat_id": chat_id,
            "message_id": message_id,
            "start_time": time.time(),
        }

        # Upfront eligibility & per-wallet price verification BEFORE schedule or fire!
        launch_sym = get_chain_info(coll.chain_id).get("symbol", "ETH")
        eth_usd_rate = await get_eth_usd_rate() if launch_sym == "ETH" else await get_eth_usd_rate(launch_sym)

        if not stage.is_public:
            valid_wallets = []
            ineligible_wallets = []
            wallet_eligs: dict[str, WalletEligibility] = {}

            uncached = [w for w in wallets if (stage.uuid, w.address) not in session.get("eligibility_cache", {})]
            if uncached:
                async def fetch_missing(w: WalletAccount):
                    try:
                        all_m = await self.opensea.check_wallet_eligibility_all_stages(coll, w)
                        for s_u, el in all_m.items():
                            session.setdefault("eligibility_cache", {})[(s_u, w.address)] = el
                        for (c_slug, w_addr), st_map in self.opensea._wallet_stage_elig_cache.items():
                            if c_slug == coll.slug:
                                for s_uuid, el in st_map.items():
                                    for act_w in wallets:
                                        if act_w.address.lower() == w_addr:
                                            session.setdefault("eligibility_cache", {})[(s_uuid, act_w.address)] = el
                    except Exception:
                        pass
                await asyncio.gather(*(fetch_missing(w) for w in uncached))

            for w in wallets:
                cache_key = (stage.uuid, w.address)
                elig = session.get("eligibility_cache", {}).get(cache_key)
                if not elig or not elig.is_eligible:
                    elig = await self.opensea.check_wallet_eligibility(coll, stage, w, force_refresh=True, chain_client=self.chain)
                    session.setdefault("eligibility_cache", {})[cache_key] = elig
                wallet_eligs[w.address] = elig
                if elig.is_eligible and elig.max_mintable > 0:
                    valid_wallets.append(w)
                else:
                    ineligible_wallets.append((w, elig.reason or "Allocation limit reached"))

            if not valid_wallets:
                inelig_details = "\n".join(f"• <b>{w.label}</b> ({w.short_address}): <i>{r}</i>" for w, r in ineligible_wallets)
                await self.send_message(
                    chat_id,
                    f"❌ <b>Eligibility Check Failed!</b>\n\n"
                    f"None of your selected wallet(s) have remaining allocation for <b>{stage.label}</b>:\n{inelig_details}\n\n"
                    f"💡 <i>Tip: Select an eligible wallet or switch to Public stage!</i>",
                )
                return

            if ineligible_wallets:
                inelig_msg = ", ".join(f"<b>{w.label}</b> (<i>{r}</i>)" for w, r in ineligible_wallets)
                await self.send_message(
                    chat_id,
                    f"⚠️ <b>Notice:</b> {inelig_msg} was removed from {stage.label} (no remaining allocation).\n"
                    f"Proceeding with {len(valid_wallets)} eligible wallet(s).",
                )
                wallets = valid_wallets
                session["selected_wallets"] = valid_wallets

            # SAFETY FEATURE 1: Free Mint Protection
            # If the stage is Free (0 ETH) or user expects Free, but ANY selected wallet has a paid price:
            # CANCEL IMMEDIATELY TO PROTECT USER FUNDS!
            is_free_stage = (stage.price_wei == 0) and (expected_price_wei == 0)
            paid_wallets = [
                (w, wallet_eligs[w.address])
                for w in wallets
                if not wallet_eligs[w.address].is_free
            ]
            if is_free_stage and paid_wallets:
                paid_details = "\n".join(
                    f"• <b>{w.label}</b> ({w.short_address}): ⚠️ <code>{e.format_price(eth_usd_rate)}</code>"
                    for w, e in paid_wallets
                )
                await self.send_message(
                    chat_id,
                    f"🚨 <b>FREE MINT PROTECTION TRIGGERED — MINT CANCELLED!</b>\n\n"
                    f"This stage is set as <b>FREE (0 ETH)</b>, but OpenSea configured paid pricing for the following selected wallet(s):\n"
                    f"{paid_details}\n\n"
                    f"🛡️ <b>Mint Aborted:</b> No transactions were prepared or broadcasted to protect your funds!\n\n"
                    f"👉 <b>How to fix:</b> Tap the wallet buttons on the mint card above to unselect paid wallets and keep only FREE wallets, or ensure all wallets match.",
                )
                return

            # SAFETY FEATURE 2: Price Uniformity Rule
            # All selected wallets must have the exact same mint price!
            distinct_prices = {wallet_eligs[w.address].price_wei for w in wallets}
            if len(distinct_prices) > 1:
                price_breakdown = "\n".join(
                    f"• <b>{w.label}</b> ({w.short_address}): <code>{wallet_eligs[w.address].format_price(eth_usd_rate)}</code>"
                    for w in wallets
                )
                await self.send_message(
                    chat_id,
                    f"🚨 <b>PRICE MISMATCH DETECTED — MINT CANCELLED!</b>\n\n"
                    f"Your selected wallets have <b>different mint prices</b> for <b>{stage.label}</b>:\n"
                    f"{price_breakdown}\n\n"
                    f"⚠️ <b>Safety Rule:</b> All wallets fired in a batch must have the exact same price (all Free or all identical Paid price). "
                    f"Mixing different price tiers or mixing Free and Paid wallets is blocked to protect your funds.\n\n"
                    f"👉 <b>How to fix:</b> Select only wallets with matching mint prices.",
                )
                return

        # Determine each wallet's optimal eligible mint quantity (up to requested qty)
        wallet_quantities: dict[str, int] = {}
        qty_variations: list[str] = []
        for w in wallets:
            if not stage.is_public:
                w_elig = wallet_eligs.get(w.address)
                if w_elig and w_elig.is_eligible and w_elig.max_mintable > 0:
                    w_qty = min(qty, w_elig.max_mintable)
                else:
                    stage_max = stage.max_per_wallet if stage.max_per_wallet > 0 else qty
                    w_qty = min(qty, stage_max)
            else:
                stage_max = stage.max_per_wallet if stage.max_per_wallet > 0 else qty
                w_qty = min(qty, stage_max)

            w_qty = max(1, w_qty)
            wallet_quantities[w.address] = w_qty
            if w_qty != qty:
                qty_variations.append(f"{w.label} (Qty: {w_qty})")

        if qty_variations:
            note_str = ", ".join(qty_variations)
            await self.send_message(
                chat_id,
                f"💡 <b>Dynamic Allocation Active:</b> Wallets configured to their maximum eligible amount:\n"
                f"• {note_str} (Requested: {qty})",
            )

        timer_msg_ids: list[int] = []

        async def _delete_timer_safely(old_mid: int) -> None:
            try:
                await self.delete_message(chat_id, old_mid)
            except Exception:
                pass

        async def on_progress(status_text: str) -> None:
            active_count = sum(1 for m in self._active_mints.values() if m.get("task") and not m["task"].done())
            prefix = ""
            if active_count > 1 and f"[{coll.name}]" not in status_text and coll.name not in status_text:
                prefix = f"🏷️ <b>[{coll.name}]</b>\n"
            formatted_text = f"{prefix}{status_text}"

            status_lower = status_text.lower()
            is_timer_tick = "until mint starts" in status_lower
            is_countdown = any(kw in status_lower for kw in ["countdown", "until mint starts", "mint opens at", "t-"])
            if is_countdown and "firing" not in status_lower:
                keyboard = {
                    "inline_keyboard": [
                        [{"text": f"🛑 Cancel {coll.name[:18]}", "callback_data": f"abort_job_{job_id}"}]
                    ]
                }
                sent_mid = await self.send_message(chat_id, formatted_text, reply_markup=keyboard)
                if is_timer_tick and isinstance(sent_mid, int) and not isinstance(sent_mid, bool):
                    timer_msg_ids.append(sent_mid)
                    # After 3rd timer message arrives, delete #1; when #4 arrives, delete #2 (keeps latest 2 timers visible)
                    while len(timer_msg_ids) >= 3:
                        oldest_mid = timer_msg_ids.pop(0)
                        asyncio.create_task(_delete_timer_safely(oldest_mid))
            else:
                await self.send_message(chat_id, formatted_text)

        await self.edit_message(chat_id, message_id, f"🚀 <b>Minting Initiated for {coll.name}!</b> Updates will follow below:")

        try:
            exec_kwargs: dict[str, Any] = {
                "collection": coll,
                "stage": stage,
                "wallets": wallets,
                "quantity_per_wallet": qty,
                "wallet_quantities": wallet_quantities,
                "expected_price_wei": expected_price_wei,
                "fast_mode": fast_mode,
                "custom_gas_usd": custom_gas_usd,
                "on_progress": on_progress,
            }
            if transfer_to:
                exec_kwargs["transfer_to"] = transfer_to
            if sell_count != 0:
                exec_kwargs["sell_count"] = sell_count
                exec_kwargs["sell_min_price"] = sell_min_price
                exec_kwargs["sell_min_currency"] = sell_min_currency
                exec_kwargs["available_wallets"] = self.wallets.get_all()
            results: list[WalletMintResult] = await job_engine.execute_mint(**exec_kwargs)
        except asyncio.CancelledError:
            job_engine.cancel()
            await self.send_message(
                chat_id,
                f"🛑 <b>Mint Operation for {coll.name} Cancelled!</b>\nCountdown stopped. Wallets were not charged."
            )
            return
        finally:
            self._active_mints.pop(job_id, None)
            if self._active_mint_tasks.get(chat_id) == current_task:
                self._active_mint_tasks.pop(chat_id, None)
            # Clear eligibility cache for this collection so future stages or re-mints check fresh on-chain allocations!
            self.opensea.clear_eligibility_cache(coll.slug)
            if session:
                session.pop("eligibility_cache", None)
                session.pop("auto_filtered_stage", None)

        if any(r.status.startswith("CANCELLED") for r in results):
            first_cancelled = next(r for r in results if r.status.startswith("CANCELLED"))
            if first_cancelled.status == "CANCELLED_BY_USER":
                await self.send_message(
                    chat_id,
                    f"🛑 <b>Mint for {coll.name} Cancelled by User!</b>\nAll operations and countdowns have been stopped. Wallets were not charged."
                )
            else:
                summary_lines = [
                    f"🛑 <b>MINT FOR {coll.name.upper()} ABORTED BY SAFETY GUARD!</b>\n",
                    f"⚠️ <b>Reason:</b> {first_cancelled.error_message or first_cancelled.status}",
                    "🛡️ <b>Protection:</b> No transactions were broadcasted. Your wallet balances were not touched.",
                ]
                await self.send_message(chat_id, "\n".join(summary_lines))
            return

        # Final Summary
        total_success = sum(1 for r in results if r.status == "SUCCESS")
        max_total_time = max((r.total_time_seconds for r in results if r.total_time_seconds > 0), default=0.0)
        confirm_times = [r.confirm_time_seconds for r in results if r.confirm_time_seconds > 0]
        avg_confirm_time = sum(confirm_times) / max(1, len(confirm_times)) if confirm_times else 0.0
        max_confirm_time = max(confirm_times, default=0.0)
        bcast_times = [r.broadcast_time_ms for r in results if r.broadcast_time_ms > 0]
        broadcast_ms = max(bcast_times, default=0)
        avg_bcast_ms = int(sum(bcast_times) / max(1, len(bcast_times))) if bcast_times else 0

        summary_lines = [f"<b>📊 Final Mint Results: {coll.name}</b>"]
        if max_total_time > 0:
            os_times = [getattr(r, "calldata_time_ms", 0) for r in results if getattr(r, "calldata_time_ms", 0) > 0]
            max_calldata_ms = max(os_times, default=0)
            avg_os_ms = int(sum(os_times) / max(1, len(os_times))) if os_times else 0
            on_chain_str = f"On-chain: {max_confirm_time:.2f}s (avg: {avg_confirm_time:.2f}s)" if len(confirm_times) > 1 else f"On-chain: {max_confirm_time:.2f}s"
            os_str = f"OpenSea: {max_calldata_ms}ms (avg: {avg_os_ms}ms)" if len(os_times) > 1 else f"OpenSea: {max_calldata_ms}ms"
            rpc_str = f"RPC: {broadcast_ms}ms (avg: {avg_bcast_ms}ms)" if len(bcast_times) > 1 else f"RPC: {broadcast_ms}ms"
            if max_calldata_ms > 0:
                breakdown = f"{os_str} | {rpc_str} | {on_chain_str}"
            else:
                breakdown = f"Direct SeaDrop (0ms OS) | {rpc_str} | {on_chain_str}"
            summary_lines.append(
                f"⏱️ <b>Total Time Taken:</b> <b>{max_total_time:.2f}s</b> ({breakdown})"
            )
        else:
            summary_lines.append("")

        prefetched_count = sum(1 for r in results if getattr(r, "os_cached", False))
        total_os_attempts = sum(getattr(r, "os_attempts", 0) for r in results)
        total_os_429 = sum(getattr(r, "os_429s", 0) for r in results)
        total_os_timeouts = sum(getattr(r, "os_timeouts", 0) for r in results)
        total_os_not_started = sum(getattr(r, "os_not_started", 0) for r in results)
        used_os = (
            total_os_attempts > 0
            or prefetched_count > 0
            or max((getattr(r, "calldata_time_ms", 0) for r in results), default=0) > 0
        )
        if used_os:
            summary_lines.append(
                f"Prefetched: {prefetched_count}/{len(results)} wallets\n"
                f"OS attempts: {total_os_attempts}, 429s: {total_os_429}, "
                f"timeouts: {total_os_timeouts}, NotStarted: {total_os_not_started}\n"
            )
        elif max_total_time > 0:
            summary_lines[-1] = summary_lines[-1] + "\n"

        for r in results:
            icon = "✅" if r.status == "SUCCESS" else ("❌" if r.status == "FAILED" else "⚠️")
            qty_tag = f" (Qty: {r.quantity})" if r.quantity > 0 else ""
            line = f"{icon} <b>{r.wallet.label}</b> ({r.wallet.short_address}): {r.status}{qty_tag}"
            if r.tx_hash:
                line += f"\n   Tx: <a href='{r.explorer_url}'>{r.tx_hash[:10]}...{r.tx_hash[-8:]}</a>"
            details = []
            if r.confirm_time_seconds > 0:
                details.append(f"⏱️ {r.confirm_time_seconds:.2f}s")
            if r.gas_used:
                details.append(f"Gas: {r.gas_used}")
            if details:
                line += f" ({' | '.join(details)})"
            t_status = getattr(r, "transfer_status", "")
            if t_status == "SENT":
                t_dest = getattr(r, "transfer_to", "")
                short_dest = f"{t_dest[:6]}...{t_dest[-4:]}" if len(t_dest) >= 12 else t_dest
                t_hashes = getattr(r, "transfer_tx_hashes", []) or []
                links = ", ".join(
                    f"<a href='{get_tx_explorer_url(coll.chain_id, th)}'>{th[:10]}...{th[-6:]}</a>"
                    for th in t_hashes
                )
                link_part = f" ({links})" if links else ""
                line += f"\n   📤 Sent -> <code>{short_dest}</code>{link_part}"
            elif t_status == "NOT_ABLE_TO_SEND":
                t_err = getattr(r, "transfer_error", "") or "Not able to send"
                line += f"\n   ⚠️ <b>{t_err}</b>"
            elif t_status == "SKIPPED_SAME_WALLET":
                line += "\n   📤 Transfer: Skipped (already in target wallet)"
            elif t_status == "SOLD_BEFORE_TRANSFER":
                line += "\n   💰 Auto-Sold directly (no leftover to transfer)"
            if r.error_message:
                line += f"\n   Err: <i>{r.error_message[:110]}</i>"
            summary_lines.append(line)

        await self.send_message(chat_id, "\n".join(summary_lines))

        sell_summary = getattr(job_engine, "last_sell_summary", None)
        if sell_summary is not None:
            native_sym = get_chain_info(coll.chain_id).get("symbol", "ETH")
            totals_cur = getattr(sell_summary, "totals_by_currency", {}) or {}
            total_usd = float(getattr(sell_summary, "total_usd", 0.0) or 0.0)
            totals_str = (
                ", ".join(f"<b>{amt:.6g} {cur}</b>" for cur, amt in totals_cur.items())
                if totals_cur
                else f"<b>0 {native_sym}</b>"
            )
            mode_label = (
                f"1-Wallet (<code>{sell_summary.seller_address[:6]}...{sell_summary.seller_address[-4:]}</code>)"
                if getattr(sell_summary, "mode", "") == "consolidated_1_wallet" and getattr(sell_summary, "seller_address", "")
                else "Multi-Wallet Direct"
            )
            sell_lines = [
                f"<b>💰 Auto-Sell Results: {coll.name}</b>",
                f"📊 <b>Sold:</b> {sell_summary.sold_count}/{sell_summary.target_count} target "
                f"| <b>Kept:</b> {sell_summary.kept_count}/{sell_summary.total_minted_units} NFT(s)",
                f"💵 <b>Total Received:</b> {totals_str} (~${total_usd:.2f})",
                f"⚙️ <b>Sell Mode:</b> {mode_label}",
            ]
            if getattr(sell_summary, "stop_reason", ""):
                sell_lines.append(f"ℹ️ <b>Note:</b> <i>{sell_summary.stop_reason}</i>")
            sell_lines.append("")
            for it in (getattr(sell_summary, "items", []) or []):
                if it.status == "SOLD":
                    tx_part = (
                        f" (<a href='{it.explorer_url}'>{it.tx_hash[:10]}...{it.tx_hash[-6:]}</a>)"
                        if it.tx_hash
                        else ""
                    )
                    sell_lines.append(
                        f"✅ <b>{it.wallet_label}</b> | Token <code>#{it.token_id}</code> → "
                        f"<b>{it.price_unit:.6g} {it.currency}</b> (~${it.usd_price:.2f}){tx_part}"
                    )
                elif it.status == "FAILED":
                    sell_lines.append(
                        f"❌ <b>{it.wallet_label}</b> | Token <code>#{it.token_id}</code>: {it.error[:90]}"
                    )
            chunk = "\n".join(sell_lines)
            if len(chunk) <= 3900:
                await self.send_message(chat_id, chunk)
            else:
                header_part = "\n".join(sell_lines[:5])
                buf = [header_part]
                for ln in sell_lines[5:]:
                    if sum(len(x) + 1 for x in buf) + len(ln) > 3800:
                        await self.send_message(chat_id, "\n".join(buf))
                        buf = [ln]
                    else:
                        buf.append(ln)
                if buf:
                    await self.send_message(chat_id, "\n".join(buf))

    # ------------------ Wallet Handlers ------------------

    async def handle_wallets_menu(self, chat_id: int) -> None:
        wallets = self.wallets.get_all()
        if not wallets:
            text = (
                "💼 <b>No wallets configured yet.</b>\n\n"
                "Add your first wallet using:\n"
                "<code>/addwallet &lt;private_key&gt; [label]</code>\n\n"
                "<i>Your private keys remain 100% local on your phone/machine.</i>"
            )
            await self.send_message(chat_id, text)
            return

        addresses = [w.address for w in wallets]

        async def fetch_rb_balances() -> dict:
            try:
                return await asyncio.wait_for(self.chain.get_balances_batch(addresses), timeout=2.0)
            except Exception:
                return {}

        async def fetch_chain_balances(rpc: str, fallback: str) -> dict:
            try:
                async with ChainClient(rpc, fallback_rpc_url=fallback, timeout_seconds=2.0) as cl:
                    return await asyncio.wait_for(cl.get_balances_batch(addresses), timeout=2.0)
            except Exception:
                return {}

        rb_balances, ink_balances, eth_balances, soneium_balances, elysium_balances, bnb_balances = await asyncio.gather(
            fetch_rb_balances(),
            fetch_chain_balances(self.config.ink_rpc_url, self.config.ink_fallback_rpc_url),
            fetch_chain_balances(self.config.eth_rpc_url, self.config.eth_fallback_rpc_url),
            fetch_chain_balances(self.config.soneium_rpc_url, self.config.soneium_fallback_rpc_url),
            fetch_chain_balances(self.config.elysium_rpc_url, self.config.elysium_fallback_rpc_url),
            fetch_chain_balances(self.config.bnb_rpc_url, self.config.bnb_fallback_rpc_url),
            return_exceptions=False,
        )

        lines = [
            f"💼 <b>Configured Wallets ({len(wallets)}):</b>",
            "<i>Multi-Chain Active: Robinhood, Ink, Ethereum, Soneium, Elysium & BNB Chain</i>\n",
        ]
        for idx, w in enumerate(wallets):
            rb_bal = rb_balances.get(w.address, 0) / 1e18
            ink_bal = ink_balances.get(w.address, 0) / 1e18
            eth_bal = eth_balances.get(w.address, 0) / 1e18
            son_bal = soneium_balances.get(w.address, 0) / 1e18
            ely_bal = elysium_balances.get(w.address, 0) / 1e18
            bnb_bal = bnb_balances.get(w.address, 0) / 1e18
            lines.append(
                f"<b>{idx+1}. {w.label}</b> (<code>{w.short_address}</code>)\n"
                f"   • <b>Robinhood:</b> <code>{rb_bal:.5f} ETH</code>\n"
                f"   • <b>Ink:</b> <code>{ink_bal:.5f} ETH</code>\n"
                f"   • <b>Ethereum:</b> <code>{eth_bal:.5f} ETH</code>\n"
                f"   • <b>Soneium:</b> <code>{son_bal:.5f} ETH</code>\n"
                f"   • <b>Elysium:</b> <code>{ely_bal:.5f} HYPE</code>\n"
                f"   • <b>BNB Chain:</b> <code>{bnb_bal:.5f} BNB</code>\n"
            )

        lines.append("To delete a wallet: <code>/delwallet &lt;number&gt;</code>")
        lines.append("To add a wallet: <code>/addwallet &lt;private_key&gt; [label]</code>")

        keyboard = {
            "inline_keyboard": [
                [{"text": "🔄 Refresh Balances", "callback_data": "menu_balance"}],
            ]
        }
        await self.send_message(chat_id, "\n".join(lines), reply_markup=keyboard)

    def _format_priority_summary(self, w_count: int) -> str:
        """Render a concise Speed-Priority Routing summary using OpenSeaClient's measured slot tiers."""
        if not hasattr(self.opensea, "get_slot_tiers") or not hasattr(self.opensea, "build_slot_schedule"):
            return ""
        lat_map = getattr(self.opensea, "_slot_latency_ms", {})
        failed_set = getattr(self.opensea, "_slot_failed", set())
        if not lat_map:
            return ""
        fast_slots, slow_slots, usable = self.opensea.get_slot_tiers()
        if not fast_slots or not any(s in lat_map and s not in failed_set for s in usable):
            return ""

        def _short_slot_name(slot: str | None) -> str:
            ms = int(round(lat_map.get(slot, 0)))
            name = "Direct" if slot is None else mask_proxy_url(slot).replace("http://", "")
            return f"{name} ({ms}ms)" if ms > 0 else name

        fast_desc = ", ".join(_short_slot_name(s) for s in fast_slots[:4])
        if len(fast_slots) > 4:
            fast_desc += f" +{len(fast_slots) - 4} more"

        target_w = w_count if w_count > 0 else 9
        schedule = self.opensea.build_slot_schedule(target_w)
        fast_set = set(fast_slots)
        fast_wallet_cnt = sum(1 for s in schedule if s in fast_set)
        if slow_slots:
            overflow_cnt = len(schedule) - fast_wallet_cnt
            extra_note = (
                f"; {overflow_cnt} overflow to slower IPs"
                if overflow_cnt > 0
                else " (slower IPs skipped!)"
            )
            return (
                f"⚡ <b>Speed-Priority:</b> Fast tier [<code>{fast_desc}</code>] "
                f"handles <b>{fast_wallet_cnt}/{len(schedule)}</b> wallets first (max 3/IP){extra_note}"
            )
        per_ip = max(1, (len(schedule) + len(usable) - 1) // max(1, len(usable)))
        return f"⚡ <b>Speed-Priority:</b> Fastest-first balanced across {len(usable)} IPs (~{per_ip}/IP)"

    async def handle_proxies_menu(self, chat_id: int) -> None:
        proxies = list(getattr(self.opensea, "proxies", []))
        w_count = self.wallets.count()
        total_ips = len(proxies) + 1
        lat_map = getattr(self.opensea, "_slot_latency_ms", {})
        failed_set = getattr(self.opensea, "_slot_failed", set())

        if lat_map and hasattr(self.opensea, "get_slot_tiers"):
            _, _, ordered_slots = self.opensea.get_slot_tiers([None] + proxies)
        else:
            ordered_slots = [None] + proxies

        schedule = (
            self.opensea.build_slot_schedule(w_count, slots=[None] + proxies)
            if w_count > 0 and hasattr(self.opensea, "build_slot_schedule")
            else []
        )
        load_counts: dict[str | None, int] = {}
        for s in schedule:
            load_counts[s] = load_counts.get(s, 0) + 1

        lines = [
            f"🛡️ <b>OpenSea Proxy Pool ({len(proxies)} Proxies + 1 Server Direct = {total_ips} IPs):</b>\n",
        ]
        for rank, slot in enumerate(ordered_slots, start=1):
            base_label = "Direct (Server IP)" if slot is None else mask_proxy_url(slot)
            if slot in failed_set:
                speed_tag = " — ❌ <i>Failed</i>"
            elif slot in lat_map:
                speed_tag = f" — <b>{int(round(lat_map[slot]))}ms</b>"
            else:
                speed_tag = ""
            alloc_tag = f" <i>[{load_counts.get(slot, 0)}w]</i>" if w_count > 0 and schedule else ""
            lines.append(f"• <b>#{rank}:</b> <code>{base_label}</code>{speed_tag}{alloc_tag}")

        lines.append("")
        priority_line = self._format_priority_summary(w_count)
        if priority_line:
            lines.append(priority_line)
        elif proxies:
            per_ip = max(1, (w_count + total_ips - 1) // total_ips) if w_count > 0 else 0
            lines.append(f"📊 <b>Load Balance:</b> ~{per_ip} wallet(s) per IP (across {w_count} wallets)")
        else:
            lines.append("⚡ <b>Mode:</b> Smart Wave (No proxies set — Top 5 full speed, rest staggered)")

        lines.append(
            "\n<b>How to Update Proxies:</b>\n"
            "Paste Webshare lines (<code>ip:port:user:pass</code>) or <code>http://user:pass@ip:port</code>:\n"
            "<code>/setproxies\n208.66.76.85:6009:user:pass\n45.58.244.169:6582:user:pass</code>\n"
            "• Use <code>/clearproxies</code> to remove all proxies."
        )
        keyboard = {
            "inline_keyboard": [
                [{"text": "🩺 Test All Proxies Now", "callback_data": "menu_doctor"}],
            ]
        }
        await self.send_message(chat_id, "\n".join(lines), reply_markup=keyboard)

    async def handle_set_proxies(self, chat_id: int, msg_id: int, raw_arg: str) -> None:
        await self.delete_message(chat_id, msg_id)
        parsed = parse_proxy_list(raw_arg)
        if not parsed:
            await self.send_message(
                chat_id,
                "⚠️ <b>No valid proxies detected!</b>\n\n"
                "Send your proxies right after <code>/setproxies</code> (1 per line or comma-separated):\n"
                "<code>/setproxies\n208.66.76.85:6009:user:pass\n45.58.244.169:6582:user:pass</code>\n\n"
                "<i>Supports both Webshare <code>ip:port:user:pass</code> and <code>http://user:pass@ip:port</code>.</i>",
            )
            return

        proxies_path = Path(self.config.proxies_file)
        proxies_path.write_text("\n".join(parsed) + "\n", encoding="utf-8")
        self.config.opensea_proxies = list(parsed)
        cfg_path = getattr(self.config, "_config_path", "config.json")
        if Path(cfg_path).exists():
            self.config.save(cfg_path)
        await self.opensea.set_proxies(parsed)

        wait_id = await self.send_message(
            chat_id,
            f"🔄 <b>Saved {len(parsed)} proxy(s) live!</b> Testing OpenSea speed...\n"
            "<i>(Your message with credentials was auto-deleted for security.)</i>",
        )
        results = await self.opensea.test_proxies_opensea(parsed)
        lines = [f"🛡️ <b>OpenSea Proxy Pool Active ({len(parsed)} Proxies + Direct):</b>\n"]
        ok_count = 0
        for res in results:
            if res["ok"]:
                ok_count += 1
                lines.append(f"✅ <code>{res['label']}</code> — <b>{res['warm_ms']}ms</b> (cold: {res['cold_ms']}ms)")
            else:
                lines.append(f"❌ <code>{res['label']}</code> — <i>{res['error']}</i>")
        lines.append(f"\n📊 <b>Healthy IPs:</b> {ok_count}/{len(results)}")
        priority_line = self._format_priority_summary(self.wallets.count())
        if priority_line:
            lines.append(priority_line)
        if wait_id:
            await self.edit_message(chat_id, wait_id, "\n".join(lines))
        else:
            await self.send_message(chat_id, "\n".join(lines))

    async def handle_clear_proxies(self, chat_id: int) -> None:
        proxies_path = Path(self.config.proxies_file)
        if proxies_path.exists():
            proxies_path.write_text("", encoding="utf-8")
        self.config.opensea_proxies = []
        cfg_path = getattr(self.config, "_config_path", "config.json")
        if Path(cfg_path).exists():
            self.config.save(cfg_path)
        await self.opensea.set_proxies([])
        await self.send_message(
            chat_id,
            "🗑️ <b>All OpenSea proxies cleared!</b> Bot switched to Smart Wave (Direct IP) mode.",
        )

    async def handle_doctor(self, chat_id: int) -> None:
        msg_id = await self.send_message(chat_id, "🩺 <b>Running diagnostic check (RPCs + OpenSea + Proxies)...</b>")
        if not msg_id:
            return

        report = ["<b>🩺 Diagnostics Report:</b>\n"]

        async def _check_robinhood() -> list[str]:
            lines: list[str] = []
            t0 = time.time()
            try:
                chain_id = await self.chain.get_chain_id()
                block_num = await self.chain.get_block_number()
                block_ts = await self.chain.get_block_timestamp()
                rpc_ms = int((time.time() - t0) * 1000)
                chain_info = get_chain_info(chain_id)
                skew = abs(int(time.time()) - block_ts)
                lines.append(
                    f"✅ <b>Robinhood Primary:</b> {chain_info['name']} (ID: {chain_id})\n"
                    f"   Latency: <b>{rpc_ms} ms</b> | Block: #{block_num} | Skew: ~{skew}s"
                )
                extra_endpoints = (
                    self.chain.get_all_rpc_endpoints()
                    if hasattr(self.chain, "get_all_rpc_endpoints")
                    else []
                )
                if len(extra_endpoints) > 1:
                    async def probe_rpc(u: str) -> str:
                        tp = time.time()
                        try:
                            cl = await self.chain.get_client()
                            rp = await cl.post(u, json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}, headers={"Content-Type": "application/json"})
                            dt = int((time.time() - tp) * 1000)
                            host = u.split("//", 1)[-1].split("/", 1)[0]
                            if rp.status_code == 200 and rp.json().get("result"):
                                return f"   • ✅ <code>{host}</code>: <b>{dt}ms</b>"
                            return f"   • ⚠️ <code>{host}</code>: HTTP {rp.status_code}"
                        except Exception as ex:
                            host = u.split("//", 1)[-1].split("/", 1)[0]
                            return f"   • ❌ <code>{host}</code>: {type(ex).__name__}"

                    ep_lines = await asyncio.gather(*[probe_rpc(u) for u in extra_endpoints])
                    lines.append("\n".join(ep_lines) + "\n")
                else:
                    lines.append("")
            except Exception as e:
                lines.append(f"❌ <b>Robinhood RPC Error:</b> {e}\n")
            return lines

        async def _check_chain(title: str, net_label: str, rpc_url: str, fallback_url: str) -> str:
            t_ch = time.time()
            try:
                async with ChainClient(rpc_url, fallback_rpc_url=fallback_url, timeout_seconds=5.0) as ch_cl:
                    ch_id = await ch_cl.get_chain_id()
                    ch_block = await ch_cl.get_block_number()
                    ch_ms = int((time.time() - t_ch) * 1000)
                    return (
                        f"✅ <b>{title}:</b> {net_label} (ID: {ch_id})\n"
                        f"   Latency: <b>{ch_ms} ms</b> | Latest Block: #{ch_block}\n"
                    )
            except Exception as e:
                return f"❌ <b>{title} Error:</b> {e}\n"

        async def _check_opensea() -> list[str]:
            lines: list[str] = []
            try:
                if hasattr(self.opensea, "test_proxies_opensea"):
                    px_results = await self.opensea.test_proxies_opensea()
                    ok_cnt = sum(1 for r in px_results if r["ok"])
                    lines.append(f"🛡️ <b>OpenSea & Proxies ({ok_cnt}/{len(px_results)} Healthy):</b>")
                    for res in px_results:
                        if res["ok"]:
                            lines.append(f"   • ✅ <code>{res['label']}</code>: <b>{res['warm_ms']}ms</b> (cold: {res['cold_ms']}ms)")
                        else:
                            lines.append(f"   • ❌ <code>{res['label']}</code>: <i>{res['error']}</i>")
                    priority_line = self._format_priority_summary(self.wallets.count())
                    if priority_line:
                        lines.append(f"   {priority_line}")
                    lines.append("")
                else:
                    t1 = time.time()
                    client = await self.opensea.get_client()
                    resp = await client.post(
                        "https://gql.opensea.io/graphql",
                        json={"operationName": "DoctorCheck", "query": "query DoctorCheck { __typename }", "variables": {}},
                        headers={"accept": "application/json", "x-app-id": "os2-web", "origin": "https://opensea.io"},
                    )
                    os_ms = int((time.time() - t1) * 1000)
                    if resp.status_code == 200:
                        lines.append(f"✅ <b>OpenSea GraphQL Connected:</b> {os_ms} ms\n")
                    else:
                        lines.append(f"⚠️ <b>OpenSea Status:</b> HTTP {resp.status_code}\n")
            except Exception as e:
                lines.append(f"❌ <b>OpenSea Error:</b> {e}\n")
            return lines

        rb_lines, ink_line, eth_line, son_line, ely_line, bnb_line, os_lines = await asyncio.gather(
            _check_robinhood(),
            _check_chain("Ink RPC", "Ink Mainnet", self.config.ink_rpc_url, self.config.ink_fallback_rpc_url),
            _check_chain("Ethereum RPC", "Ethereum Mainnet", self.config.eth_rpc_url, self.config.eth_fallback_rpc_url),
            _check_chain("Soneium RPC", "Soneium", self.config.soneium_rpc_url, self.config.soneium_fallback_rpc_url),
            _check_chain("Elysium RPC", "Elysium", self.config.elysium_rpc_url, self.config.elysium_fallback_rpc_url),
            _check_chain("BNB Chain RPC", "BNB Smart Chain", self.config.bnb_rpc_url, self.config.bnb_fallback_rpc_url),
            _check_opensea(),
        )
        report.extend(rb_lines)
        report.extend([ink_line, eth_line, son_line, ely_line, bnb_line])
        report.extend(os_lines)

        # 8. Wallets Check
        w_count = self.wallets.count()
        report.append(f"💼 <b>Wallets Loaded:</b> {w_count} wallet(s)")

        await self.edit_message(chat_id, msg_id, "\n".join(report))

    async def handle_settings(self, chat_id: int) -> None:
        try:
            chain_id = await self.chain.get_chain_id()
            chain_info = get_chain_info(chain_id)
            network_name = f"{chain_info['name']} (ID: {chain_id})"
        except Exception:
            network_name = f"Custom ({self.config.rpc_url})"

        extra_cnt = len(self.chain.get_all_rpc_endpoints()) if hasattr(self.chain, "get_all_rpc_endpoints") else 1
        primary_cnt = len(self.chain.get_primary_pool()) if hasattr(self.chain, "get_primary_pool") else 1
        px_cnt = len(getattr(self.opensea, "proxies", []))
        px_summary = f"{px_cnt} proxy(s) + Direct ({px_cnt + 1} IPs)" if px_cnt > 0 else "None (Smart Wave Direct)"

        rb_slots = (
            self.config.get_primary_rpcs_for_chain(4663)
            if hasattr(self.config, "get_primary_rpcs_for_chain")
            else [self.config.rpc_url]
        )
        rb_hosts = ", ".join(u.split("//", 1)[-1].split("/", 1)[0] for u in rb_slots if u) or "None"

        text = (
            "<b>⚙️ Current Bot Settings:</b>\n\n"
            f"• <b>Robinhood Parallel RPCs ({primary_cnt} custom / {extra_cnt} total):</b> <code>{rb_hosts}</code>\n"
            f"• <b>OpenSea Proxy Pool:</b> {px_summary}\n"
            f"• <b>Ink RPC:</b> <code>{self.config.ink_rpc_url}</code>\n"
            f"• <b>Ethereum RPC:</b> <code>{self.config.eth_rpc_url}</code>\n"
            f"• <b>Soneium RPC:</b> <code>{self.config.soneium_rpc_url}</code>\n"
            f"• <b>Elysium RPC:</b> <code>{self.config.elysium_rpc_url}</code>\n"
            f"• <b>BNB Chain RPC:</b> <code>{self.config.bnb_rpc_url}</code>\n"
            f"• <b>Default Network:</b> {network_name}\n"
            f"• <b>Gas Limit:</b> {self.config.gas_limit}\n"
            f"• <b>Active Fee Multiplier:</b> {self.config.fee_multiplier}x\n"
            f"• <b>Scheduled Fee Multiplier:</b> {self.config.scheduled_fee_multiplier}x\n"
            f"• <b>Priority Fee:</b> {self.config.max_priority_fee_gwei} Gwei\n"
            f"• <b>Broadcast Lead:</b> {self.config.broadcast_lead_ms} ms\n"
            f"• <b>Calldata Retry Attempts:</b> {self.config.max_retry_attempts} attempts\n"
            f"• <b>Heartbeat Interval:</b> {self.config.session_heartbeat_interval_seconds}s"
        )
        await self.send_message(chat_id, text)

    # ------------------ Callback Query Dispatcher ------------------

    async def _refresh_card_eligibility(self, chat_id: int, msg_id: int, session: dict[str, Any]) -> None:
        """Clear stale per-collection/per-card eligibility cache and force a fresh check."""
        coll: CollectionInfo = session["collection"]
        session.pop("eligibility_cache", None)
        session.pop("auto_filtered_stage", None)
        if hasattr(self.opensea, "clear_eligibility_cache"):
            self.opensea.clear_eligibility_cache(coll.slug)
        await self.render_mint_card(chat_id, msg_id, force_refresh_eligibility=True)

    async def handle_callback(self, callback: dict[str, Any]) -> None:
        cb_id = callback.get("id", "")
        data = callback.get("data", "")
        message = callback.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        msg_id = message.get("message_id")

        if not chat_id or not msg_id:
            return

        await self.answer_callback(cb_id)

        session = self._card_sessions.get(msg_id) or self._active_sessions.get(chat_id)

        if data == "menu_wallets":
            await self.handle_wallets_menu(chat_id)
        elif data == "menu_balance":
            await self.handle_wallets_menu(chat_id)
        elif data == "menu_doctor":
            await self.handle_doctor(chat_id)
        elif data == "menu_proxies":
            await self.handle_proxies_menu(chat_id)
        elif data == "menu_settings":
            await self.handle_settings(chat_id)
        elif data.startswith("stage_"):
            idx = int(data.split("_")[1])
            if session:
                coll: CollectionInfo = session["collection"]
                if 0 <= idx < len(coll.stages):
                    new_stage = coll.stages[idx]
                    session["selected_stage"] = new_stage
                    session["expected_price_wei"] = new_stage.price_wei
                    session["expected_price_unit"] = new_stage.price_unit
                    session["expected_price_symbol"] = new_stage.price_symbol
                    # Use all-stage cache populated on initial check for instant stage switches;
                    # only uncached/failed wallets will query automatically, or user can tap Refresh Eligibility.
                    session.pop("auto_filtered_stage", None)
                    await self.render_mint_card(chat_id, msg_id, force_refresh_eligibility=False)
        elif data == "refresh_eligibility":
            if session:
                await self._refresh_card_eligibility(chat_id, msg_id, session)
        elif data == "qty_inc":
            if session:
                session["quantity"] = min(session["quantity"] + 1, 50)
                await self.render_mint_card(chat_id, msg_id)
        elif data == "qty_dec":
            if session:
                session["quantity"] = max(session["quantity"] - 1, 1)
                await self.render_mint_card(chat_id, msg_id)
        elif data in ("cycle_gas_mode", "toggle_fast_mode"):
            if session:
                curr_fast = bool(session.get("fast_mode", False))
                curr_custom = float(session.get("custom_gas_usd", 0.0))
                # Cycle: Normal -> Fast -> War $0.50 -> War $1.00 -> War $2.00 -> Normal
                if not curr_fast and curr_custom == 0.0:
                    session["fast_mode"] = True
                    session["custom_gas_usd"] = 0.0
                elif curr_fast and curr_custom == 0.0:
                    session["fast_mode"] = False
                    session["custom_gas_usd"] = 0.50
                elif curr_custom == 0.50:
                    session["fast_mode"] = False
                    session["custom_gas_usd"] = 1.00
                elif curr_custom == 1.00:
                    session["fast_mode"] = False
                    session["custom_gas_usd"] = 2.00
                else:
                    session["fast_mode"] = False
                    session["custom_gas_usd"] = 0.0
                await self.render_mint_card(chat_id, msg_id)
        elif data == "prompt_custom_gas":
            await self.answer_callback(
                cb_id,
                text="💡 To set exact custom $ max gas, send: /gas <amount> (e.g. /gas 0.75 or /gas 2.50). Send /gas 0 to reset.",
                show_alert=True,
            )
        elif data == "cycle_sell_mode":
            if session:
                curr_cnt = int(session.get("sell_count", 0))
                # Cycle: OFF (0) -> 5 -> 10 -> ALL (-1) -> OFF (0)
                if curr_cnt == 0:
                    session["sell_count"] = 5
                elif curr_cnt > 0 and curr_cnt < 10:
                    session["sell_count"] = 10
                elif curr_cnt >= 10:
                    session["sell_count"] = -1
                else:
                    session["sell_count"] = 0
                    session["sell_min_price"] = 0.0
                    session["sell_min_currency"] = "NATIVE"
                await self.render_mint_card(chat_id, msg_id)
        elif data == "prompt_sell_help":
            await self.answer_callback(
                cb_id,
                text=(
                    "💡 Send /sell 10 (sell 10 NFTs at top offer), /sell all, "
                    "/sell 10 min 0.002 (or min $2), or /sell off to disable."
                ),
                show_alert=True,
            )
        elif data == "prompt_transfer_to":
            cur_to = str((session or {}).get("transfer_to", "") or "")
            if cur_to:
                alert_txt = f"📤 Current Auto-Send Target: {cur_to}\n\nSend /to <new_0x_address> to change, or /to off to keep NFTs in mint wallets."
            else:
                alert_txt = "💡 Send /to <0xWalletAddress> (or /transfer <0x...>) to auto-send all minted NFTs after mint. Default: stays in mint wallets."
            await self.answer_callback(cb_id, text=alert_txt, show_alert=True)
        elif data.startswith("toggle_wallet_"):
            idx = int(data.split("_")[-1])
            if session:
                all_w = self.wallets.get_all()
                if 0 <= idx < len(all_w):
                    target_w = all_w[idx]
                    curr_sel = session["selected_wallets"]
                    if any(w.address == target_w.address for w in curr_sel):
                        session["selected_wallets"] = [w for w in curr_sel if w.address != target_w.address]
                    else:
                        stage = session.get("selected_stage")
                        if stage and not stage.is_public:
                            cache_key = (stage.uuid, target_w.address)
                            el = session.get("eligibility_cache", {}).get(cache_key)
                            if el is not None and (not el.is_eligible or el.max_mintable == 0):
                                await self.answer_callback(cb_id, text=f"⚠️ {target_w.label}: {el.reason or 'No remaining allocation'}", show_alert=True)
                                return
                        session["selected_wallets"].append(target_w)
                    await self.render_mint_card(chat_id, msg_id)
        elif data == "wallet_select_all":
            if session:
                stage = session.get("selected_stage")
                all_w = self.wallets.get_all()
                if stage and not stage.is_public:
                    elig_cache = session.get("eligibility_cache", {})
                    elig_w = [
                        w for w in all_w
                        if elig_cache.get((stage.uuid, w.address))
                        and elig_cache[(stage.uuid, w.address)].is_eligible
                        and elig_cache[(stage.uuid, w.address)].max_mintable > 0
                    ]
                    session["selected_wallets"] = elig_w if elig_w else list(all_w)
                else:
                    session["selected_wallets"] = list(all_w)
                await self.render_mint_card(chat_id, msg_id)
        elif data == "wallet_deselect_all":
            if session:
                session["selected_wallets"] = []
                await self.render_mint_card(chat_id, msg_id)
        elif data.startswith("abort_job_"):
            target_job_id = data.replace("abort_job_", "")
            job = self._active_mints.pop(target_job_id, None)
            if job:
                job["engine"].cancel()
                task = job.get("task")
                if task and not task.done():
                    task.cancel()
                c_name = job.get("collection_name", "Collection")
                await self.send_message(
                    chat_id,
                    f"🛑 <b>Scheduled Mint for {c_name} Cancelled!</b>\nCountdown stopped. Wallets were not charged."
                )
            else:
                await self.send_message(chat_id, "ℹ️ That mint has already completed or was already cancelled.")
        elif data == "abort_all_mints":
            cancelled_names = []
            for jid, job in list(self._active_mints.items()):
                job["engine"].cancel()
                task = job.get("task")
                if task and not task.done():
                    task.cancel()
                cancelled_names.append(job.get("collection_name", "Collection"))
                self._active_mints.pop(jid, None)
            self.engine.cancel()
            names_str = ", ".join(f"<b>{n}</b>" for n in cancelled_names) if cancelled_names else "All"
            await self.send_message(
                chat_id,
                f"🛑 <b>All Scheduled Mints Cancelled!</b> ({names_str})\n"
                f"Countdowns and workers stopped. Wallets were not charged."
            )
        elif data == "abort_active_mint":
            active_jobs = [m for m in self._active_mints.values() if m.get("task") and not m["task"].done()]
            if len(active_jobs) == 1:
                job = active_jobs[0]
                self._active_mints.pop(job["job_id"], None)
                job["engine"].cancel()
                if job.get("task") and not job["task"].done():
                    job["task"].cancel()
                await self.send_message(
                    chat_id,
                    f"🛑 <b>Scheduled Mint for {job['collection_name']} Cancelled!</b>\nCountdown stopped. Wallets were not charged."
                )
            elif len(active_jobs) > 1:
                buttons = [
                    [{"text": f"🛑 Cancel {m['collection_name'][:20]}", "callback_data": f"abort_job_{m['job_id']}"}]
                    for m in active_jobs
                ]
                buttons.append([{"text": "💥 Cancel ALL Active Mints", "callback_data": "abort_all_mints"}])
                await self.send_message(
                    chat_id,
                    f"⚠️ <b>{len(active_jobs)} Active Mints Running!</b>\nWhich mint would you like to cancel?",
                    reply_markup={"inline_keyboard": buttons},
                )
            else:
                self.engine.cancel()
                await self.send_message(chat_id, "ℹ️ No active mints running.")
        elif data == "mint_launch":
            if not session:
                await self.send_message(chat_id, "⚠️ Mint session expired. Please run /mint again.")
                return

            coll: CollectionInfo = session["collection"]
            job_id = f"{coll.slug[:10]}_{msg_id}"
            existing = self._active_mints.get(job_id)
            if job_id in self._launching_jobs or (existing and existing.get("task") and not existing["task"].done()):
                await self.send_message(
                    chat_id,
                    f"⚠️ Mint for <b>{coll.name}</b> is already actively running or scheduled!\nSee updates in chat."
                )
                return

            self._launching_jobs.add(job_id)
            task = asyncio.create_task(self.handle_mint_launch(chat_id, msg_id, job_id=job_id, session=session))
            task.add_done_callback(lambda _t, jid=job_id: self._launching_jobs.discard(jid))
            self._active_mint_tasks[chat_id] = task
        elif data == "mint_cancel":
            self._card_sessions.pop(msg_id, None)
            if self._active_sessions.get(chat_id, {}).get("message_id") == msg_id:
                self._active_sessions.pop(chat_id, None)
            await self.edit_message(chat_id, msg_id, "❌ Mint card cancelled.")

    async def handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = msg.get("chat", {}).get("id")
        text = msg.get("text", "").strip()
        msg_id = msg.get("message_id")

        if not text:
            return

        # Command routing
        if text == "/start" or text == "/help":
            await self.handle_start(chat_id)

        elif text.startswith("/mint"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1:
                await self.handle_mint_command(chat_id, parts[1])
            else:
                await self.send_message(
                    chat_id,
                    "Usage: <code>/mint &lt;url_or_contract&gt;</code>\n\n"
                    "<b>Examples:</b>\n"
                    "• <code>/mint https://opensea.io/collection/trenchstrokerz</code>\n"
                    "• <code>/mint 0x2c8c306f34969d05230bf1c7c8ca6becc8e97e6b</code>\n\n"
                    "<i>Tip: You can also paste the URL or Contract Address directly!</i>",
                )

        # Direct paste detection for OpenSea URL or 0x contract address
        elif (
            text.startswith("http://")
            or text.startswith("https://")
            or (text.startswith("0x") and len(text) == 42)
        ):
            await self.handle_mint_command(chat_id, text)

        elif text == "/wallets":
            await self.handle_wallets_menu(chat_id)

        elif text.startswith("/gas"):
            parts = text.split()
            if len(parts) >= 2:
                try:
                    val = float(parts[1].replace("$", "").strip())
                    active_s = self._active_sessions.get(chat_id)
                    if active_s:
                        if val > 0:
                            active_s["custom_gas_usd"] = val
                            active_s["fast_mode"] = False
                            await self.send_message(
                                chat_id,
                                f"🔥 <b>Gas War Set:</b> Max ${val:.2f} budget locked for this drop!",
                            )
                        else:
                            active_s["custom_gas_usd"] = 0.0
                            active_s["fast_mode"] = False
                            await self.send_message(chat_id, "🟢 <b>Gas Mode Reset to Normal.</b>")
                        msg_id = active_s.get("message_id")
                        if msg_id:
                            await self.render_mint_card(chat_id, msg_id)
                    else:
                        await self.send_message(
                            chat_id,
                            "ℹ️ No active mint card found. First run <code>/mint &lt;url&gt;</code> to open a card, then set /gas!",
                        )
                except ValueError:
                    await self.send_message(
                        chat_id,
                        "Usage: <code>/gas &lt;usd_amount&gt;</code>\nExample: <code>/gas 0.50</code> or <code>/gas 2.00</code>",
                    )
            else:
                await self.send_message(
                    chat_id,
                    "Usage: <code>/gas &lt;usd_amount&gt;</code>\nExample: <code>/gas 0.50</code>, <code>/gas 1.50</code> (or <code>/gas 0</code> to reset to Normal)",
                )

        elif text.split(maxsplit=1)[0].split("@", 1)[0].lower() in ("/to", "/transfer"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                await self.send_message(
                    chat_id,
                    "📤 <b>Auto-Transfer Minted NFTs:</b>\n"
                    "• Set target: <code>/to 0xYourWalletAddress</code>\n"
                    "• Turn off (default): <code>/to off</code>\n\n"
                    "<i>(First open a drop with /mint &lt;url&gt;, then send /to 0x... before firing!)</i>",
                )
            else:
                arg = parts[1].strip()
                active_s = self._active_sessions.get(chat_id)
                if not active_s:
                    await self.send_message(
                        chat_id,
                        "ℹ️ No active mint card found. First run <code>/mint &lt;url&gt;</code> to open a card, then send <code>/to 0x...</code>!",
                    )
                elif arg.lower() in ("off", "clear", "none", "default", "0", "reset"):
                    active_s["transfer_to"] = ""
                    await self.send_message(
                        chat_id,
                        "🔄 <b>Auto-Send Turned OFF:</b> Minted NFTs will stay in each minting wallet (default).",
                    )
                    card_mid = active_s.get("message_id")
                    if card_mid:
                        await self.render_mint_card(chat_id, card_mid)
                elif is_address(arg):
                    checksum_dest = to_checksum_address(arg)
                    active_s["transfer_to"] = checksum_dest
                    await self.send_message(
                        chat_id,
                        f"📤 <b>Auto-Send Set:</b> All minted NFTs from this drop will automatically transfer to:\n"
                        f"<code>{checksum_dest}</code>\n\n"
                        f"<i>(Send <code>/to off</code> to cancel auto-transfer.)</i>",
                    )
                    card_mid = active_s.get("message_id")
                    if card_mid:
                        await self.render_mint_card(chat_id, card_mid)
                else:
                    await self.send_message(
                        chat_id,
                        "❌ <b>Invalid wallet address!</b>\nUsage: <code>/to 0x1234...abcd</code> or <code>/to off</code>",
                    )

        elif text.split(maxsplit=1)[0].split("@", 1)[0].lower() in ("/sell", "/autosell"):
            parts = text.split(maxsplit=1)
            active_s = self._active_sessions.get(chat_id)
            if len(parts) < 2 or not parts[1].strip():
                await self.send_message(
                    chat_id,
                    "💰 <b>Auto-Sell Minted NFTs at Top OpenSea Offers:</b>\n"
                    "• Sell exact number: <code>/sell 10</code> (or <code>/sell all</code>)\n"
                    "• Set minimum price (WETH): <code>/sell 10 min 0.002</code>\n"
                    "• Set minimum price (USD): <code>/sell 10 min $2.00</code>\n"
                    "• Turn off: <code>/sell off</code>\n\n"
                    "<i>(First open a drop with /mint &lt;url&gt;, then send /sell before firing! Zero slowdown on mint speed.)</i>",
                )
            elif not active_s:
                await self.send_message(
                    chat_id,
                    "ℹ️ No active mint card found. First run <code>/mint &lt;url&gt;</code> to open a card, then send <code>/sell 10</code>!",
                )
            else:
                parsed = self._parse_sell_args(parts[1].strip(), int(active_s.get("sell_count", 0)))
                if parsed is None:
                    await self.send_message(
                        chat_id,
                        "❌ <b>Invalid /sell format!</b>\n"
                        "Examples: <code>/sell 10</code>, <code>/sell all</code>, "
                        "<code>/sell 10 min 0.002</code>, <code>/sell 10 min $2</code>, <code>/sell off</code>",
                    )
                else:
                    s_cnt, s_min, s_cur = parsed
                    active_s["sell_count"] = s_cnt
                    active_s["sell_min_price"] = s_min
                    active_s["sell_min_currency"] = s_cur
                    coll_obj = active_s.get("collection")
                    nsym = get_chain_info(getattr(coll_obj, "chain_id", 1)).get("symbol", "ETH")
                    if s_cnt == 0:
                        await self.send_message(chat_id, "🔄 <b>Auto-Sell Turned OFF:</b> All minted NFTs will be kept.")
                    else:
                        q_desc = "ALL minted NFTs" if s_cnt < 0 else f"up to <b>{s_cnt}</b> minted NFT(s)"
                        if s_min > 0:
                            min_desc = f"${s_min:.2f}" if s_cur == "USD" else f"{s_min:g} {nsym}"
                            guard_note = f"\n🛡️ <b>Min Offer Guard:</b> Will only accept offers ≥ <b>{min_desc}</b> (stops if lower!)."
                        else:
                            guard_note = "\n⚡ <b>Price Filter:</b> Any highest live OpenSea offer."
                        await self.send_message(
                            chat_id,
                            f"💰 <b>Auto-Sell Armed:</b> Will sell {q_desc} at top OpenSea offers after mint.{guard_note}",
                        )
                    card_mid = active_s.get("message_id")
                    if card_mid:
                        await self.render_mint_card(chat_id, card_mid)

        elif text.startswith("/addwallet"):
            # Delete the incoming message with private key immediately for security!
            await self.delete_message(chat_id, msg_id)
            parts = text.split()
            if len(parts) >= 2:
                pk = parts[1]
                label = parts[2] if len(parts) >= 3 else ""
                try:
                    w = self.wallets.add_wallet(pk, label=label)
                    await self.send_message(
                        chat_id,
                        f"✅ <b>Wallet Added:</b> {w.label}\n"
                        f"Address: <code>{w.address}</code>\n"
                        f"<i>(Your message containing the key was auto-deleted for security.)</i>",
                    )
                except Exception as e:
                    await self.send_message(chat_id, f"❌ Failed to add wallet: {e}")
            else:
                await self.send_message(
                    chat_id,
                    "Usage: <code>/addwallet &lt;private_key&gt; [label]</code>",
                )

        elif text.startswith("/delwallet"):
            parts = text.split()
            if len(parts) >= 2 and parts[1].isdigit():
                idx = int(parts[1]) - 1
                try:
                    removed = self.wallets.remove_wallet(idx)
                    await self.send_message(
                        chat_id,
                        f"🗑️ Removed wallet <b>{removed.label}</b> (<code>{removed.short_address}</code>)",
                    )
                except Exception as e:
                    await self.send_message(chat_id, f"❌ Error: {e}")
            else:
                await self.send_message(
                    chat_id, "Usage: <code>/delwallet &lt;number&gt;</code>"
                )

        elif text == "/balance":
            await self.handle_wallets_menu(chat_id)

        elif text == "/proxies":
            await self.handle_proxies_menu(chat_id)

        elif text.startswith("/setproxies"):
            raw_arg = text[len("/setproxies"):].strip()
            await self.handle_set_proxies(chat_id, msg_id, raw_arg)

        elif text == "/clearproxies":
            await self.handle_clear_proxies(chat_id)

        elif text == "/doctor":
            await self.handle_doctor(chat_id)

        elif text == "/settings" or text == "/config":
            await self.handle_settings(chat_id)

        elif text in ("/mints", "/active"):
            active_jobs = [m for m in self._active_mints.values() if m.get("task") and not m["task"].done()]
            if not active_jobs:
                await self.send_message(chat_id, "ℹ️ No mints are currently scheduled or executing.")
            else:
                lines = [f"📋 <b>Active / Scheduled Mints ({len(active_jobs)}):</b>\n"]
                buttons = []
                for idx, m in enumerate(active_jobs):
                    elapsed = int(time.time() - m["start_time"])
                    lines.append(
                        f"<b>{idx+1}. {m['collection_name']}</b>\n"
                        f"   • Stage: <b>{m['stage_label']}</b>\n"
                        f"   • Active since: {elapsed}s ago\n"
                    )
                    buttons.append([{"text": f"🛑 Cancel {m['collection_name'][:20]}", "callback_data": f"abort_job_{m['job_id']}"}])
                buttons.append([{"text": "💥 Cancel ALL Mints", "callback_data": "abort_all_mints"}])
                await self.send_message(
                    chat_id,
                    "\n".join(lines),
                    reply_markup={"inline_keyboard": buttons},
                )

        elif text == "/cancel" or text.startswith("/cancel"):
            subcmd = text.replace("/cancel", "").strip().lower()
            active_jobs = [m for m in self._active_mints.values() if m.get("task") and not m["task"].done()]

            if subcmd == "all":
                cancelled_names = []
                for jid, job in list(self._active_mints.items()):
                    job["engine"].cancel()
                    if job.get("task") and not job["task"].done():
                        job["task"].cancel()
                    cancelled_names.append(job.get("collection_name", "Collection"))
                    self._active_mints.pop(jid, None)
                self.engine.cancel()
                self._active_sessions.pop(chat_id, None)
                names_str = ", ".join(f"<b>{n}</b>" for n in cancelled_names) if cancelled_names else "All"
                await self.send_message(
                    chat_id,
                    f"🛑 <b>Cancelled all active mint operations!</b> ({names_str})\n"
                    "All ongoing countdowns and workers have been stopped. Wallet balances were not touched."
                )
            elif len(active_jobs) == 0:
                self.engine.cancel()
                self._active_sessions.pop(chat_id, None)
                await self.send_message(chat_id, "ℹ️ No active or scheduled mints are currently running.")
            elif len(active_jobs) == 1:
                job = active_jobs[0]
                jid = job["job_id"]
                job["engine"].cancel()
                if job.get("task") and not job["task"].done():
                    job["task"].cancel()
                self._active_mints.pop(jid, None)
                await self.send_message(
                    chat_id,
                    f"🛑 <b>Cancelled active mint for {job['collection_name']}!</b>\n"
                    "Countdown and mint workers stopped. Wallet balances were not touched."
                )
            else:
                buttons = [
                    [{"text": f"🛑 Cancel {m['collection_name'][:20]}", "callback_data": f"abort_job_{m['job_id']}"}]
                    for m in active_jobs
                ]
                buttons.append([{"text": "💥 Cancel ALL Mints", "callback_data": "abort_all_mints"}])
                await self.send_message(
                    chat_id,
                    f"⚠️ <b>{len(active_jobs)} Active Mints Running!</b>\n"
                    f"Choose which drop to cancel, or tap Cancel ALL:",
                    reply_markup={"inline_keyboard": buttons},
                )

    # ------------------ Telegram Polling Loop ------------------

    async def warmup_on_startup(self) -> None:
        """Warm RPCs and benchmark Direct + OpenSea proxy speeds in the background at startup."""
        try:
            tasks = []
            if hasattr(self.opensea, "benchmark_slot_latencies"):
                tasks.append(self.opensea.benchmark_slot_latencies())
            if hasattr(self.chain, "warmup_all_rpcs"):
                tasks.append(self.chain.warmup_all_rpcs())
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass

    async def run_polling(self) -> None:
        print("[*] OpenSea Telegram Minter Bot is running! Listening for updates...")
        asyncio.create_task(self.warmup_on_startup())

        while True:
            try:
                client = await self.get_http()
                resp = await client.post(
                    f"{self.api_url}/getUpdates",
                    json={"offset": self._poll_offset, "timeout": 20},
                    timeout=httpx.Timeout(connect=15.0, read=35.0, write=15.0, pool=15.0),
                )
                data = resp.json()
                if not data.get("ok"):
                    desc = data.get("description", "Unknown Telegram error")
                    err_code = data.get("error_code")
                    if err_code == 409:
                        print(
                            f"[!] Telegram Conflict 409: Another bot instance is running with this token! Waiting 5s..."
                        )
                        await asyncio.sleep(5.0)
                    else:
                        print(f"[!] Telegram API error ({err_code}): {desc}")
                        await asyncio.sleep(2.0)
                    continue

                updates = data.get("result", [])
                for update in updates:
                    uid = update.get("update_id")
                    if uid is not None:
                        self._poll_offset = max(self._poll_offset, uid + 1)
                        if uid in self._seen_update_ids:
                            continue
                        self._seen_update_ids.add(uid)
                        if len(self._seen_update_ids) > 500:
                            cutoff = uid - 250
                            self._seen_update_ids = {x for x in self._seen_update_ids if x >= cutoff}

                    # Handle Callback Queries (Buttons)
                    if "callback_query" in update:
                        cb = update["callback_query"]
                        user_id = cb.get("from", {}).get("id")
                        if self.is_authorized(user_id):
                            asyncio.create_task(self.handle_callback(cb))
                        continue

                    # Handle Messages
                    if "message" in update:
                        msg = update["message"]
                        user_id = msg.get("from", {}).get("id")
                        chat_id = msg.get("chat", {}).get("id")

                        if not self.is_authorized(user_id):
                            asyncio.create_task(self.send_message(chat_id, "⛔ Unauthorized user. This bot is private."))
                            continue

                        asyncio.create_task(self.handle_message(msg))

            except httpx.TimeoutException:
                # Normal long polling timeout (no messages from Telegram during poll interval). Continue smoothly.
                continue
            except (httpx.NetworkError, httpx.RemoteProtocolError) as net_err:
                err_label = type(net_err).__name__
                print(f"[*] Telegram connection refreshed ({err_label}). Reconnecting...")
                await self.reset_http()
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                err_name = type(e).__name__
                err_detail = str(e) or err_name
                print(f"[!] Polling recovered from [{err_name}]: {err_detail}. Reconnecting...")
                await self.reset_http()
                await asyncio.sleep(2.0)


async def main() -> None:
    config = AppConfig.load()
    if not config.telegram_bot_token:
        print("[!] Error: TELEGRAM_BOT_TOKEN is not configured!")
        print("Set it in config.json or in your .env file.")
        sys.exit(1)

    wallets = WalletManager(config.wallets_file)
    bot = TelegramBot(config, wallets)
    try:
        while True:
            try:
                await bot.run_polling()
                break
            except (KeyboardInterrupt, SystemExit):
                print("\n[*] Bot stopped by user.")
                break
            except Exception as e:
                print(f"[!] Bot runner exception: {repr(e)}. Auto-restarting in 3s...")
                await asyncio.sleep(3.0)
    finally:
        await bot.close()


if __name__ == "__main__":
    try:
        import uvloop  # type: ignore

        uvloop.install()
    except Exception:
        pass
    asyncio.run(main())
