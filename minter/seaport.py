"""Seaport V1.6 offer parsing, approval helpers, and fulfillment calldata encoder."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from eth_abi import decode, encode
from eth_utils import keccak
from eth_utils.address import to_checksum_address

from .constants import (
    CONDUIT_CONTROLLER_GET_CONDUIT_SELECTOR,
    ERC721_IS_APPROVED_FOR_ALL_SELECTOR,
    ERC721_SET_APPROVAL_FOR_ALL_SELECTOR,
    OPENSEA_CONDUIT_ADDRESS,
    OPENSEA_CONDUIT_CONTROLLER_ADDRESS,
    OPENSEA_CONDUIT_KEY,
    OPENSEA_SEAPORT_16_ADDRESS,
)

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
ZERO_BYTES32 = b"\x00" * 32

_OFFER_ITEM_TYPE = "(uint8,address,uint256,uint256,uint256)"
_CONSIDERATION_ITEM_TYPE = "(uint8,address,uint256,uint256,uint256,address)"
_ORDER_PARAMS_TYPE = (
    f"(address,address,{_OFFER_ITEM_TYPE}[],{_CONSIDERATION_ITEM_TYPE}[],"
    "uint8,uint256,uint256,bytes32,uint256,bytes32,uint256)"
)
_ORDER_TYPE = f"({_ORDER_PARAMS_TYPE},bytes)"
_ADVANCED_ORDER_TYPE = f"({_ORDER_PARAMS_TYPE},uint120,uint120,bytes,bytes)"
_CRITERIA_RESOLVER_TYPE = "(uint256,uint8,uint256,uint256,bytes32[])"
_FULFILLMENT_COMPONENT_TYPE = "(uint256,uint256)"
_FULFILLMENT_TYPE = f"({_FULFILLMENT_COMPONENT_TYPE}[],{_FULFILLMENT_COMPONENT_TYPE}[])"
_BASIC_ORDER_PARAMS_TYPE = (
    "(address,uint256,uint256,address,address,address,uint256,uint256,"
    "uint8,uint256,uint256,bytes32,uint256,bytes32,bytes32,uint256,"
    "(uint256,address)[],bytes)"
)

_SEAPORT_SELECTORS: dict[str, tuple[bytes, list[str]]] = {
    "fulfillBasicOrder_efficient_6GL6yc": (
        keccak(text=f"fulfillBasicOrder_efficient_6GL6yc({_BASIC_ORDER_PARAMS_TYPE})")[:4],
        [_BASIC_ORDER_PARAMS_TYPE],
    ),
    "fulfillBasicOrder": (
        keccak(text=f"fulfillBasicOrder({_BASIC_ORDER_PARAMS_TYPE})")[:4],
        [_BASIC_ORDER_PARAMS_TYPE],
    ),
    "fulfillOrder": (
        keccak(text=f"fulfillOrder({_ORDER_TYPE},bytes32)")[:4],
        [_ORDER_TYPE, "bytes32"],
    ),
    "fulfillAdvancedOrder": (
        keccak(text=f"fulfillAdvancedOrder({_ADVANCED_ORDER_TYPE},{_CRITERIA_RESOLVER_TYPE}[],bytes32,address)")[:4],
        [_ADVANCED_ORDER_TYPE, f"{_CRITERIA_RESOLVER_TYPE}[]", "bytes32", "address"],
    ),
    "fulfillAvailableOrders": (
        keccak(
            text=(
                f"fulfillAvailableOrders({_ORDER_TYPE}[],{_FULFILLMENT_COMPONENT_TYPE}[][],"
                f"{_FULFILLMENT_COMPONENT_TYPE}[][],bytes32,uint256)"
            )
        )[:4],
        [
            f"{_ORDER_TYPE}[]",
            f"{_FULFILLMENT_COMPONENT_TYPE}[][]",
            f"{_FULFILLMENT_COMPONENT_TYPE}[][]",
            "bytes32",
            "uint256",
        ],
    ),
    "fulfillAvailableAdvancedOrders": (
        keccak(
            text=(
                f"fulfillAvailableAdvancedOrders({_ADVANCED_ORDER_TYPE}[],{_CRITERIA_RESOLVER_TYPE}[],"
                f"{_FULFILLMENT_COMPONENT_TYPE}[][],{_FULFILLMENT_COMPONENT_TYPE}[][],bytes32,address,uint256)"
            )
        )[:4],
        [
            f"{_ADVANCED_ORDER_TYPE}[]",
            f"{_CRITERIA_RESOLVER_TYPE}[]",
            f"{_FULFILLMENT_COMPONENT_TYPE}[][]",
            f"{_FULFILLMENT_COMPONENT_TYPE}[][]",
            "bytes32",
            "address",
            "uint256",
        ],
    ),
    "matchOrders": (
        keccak(text=f"matchOrders({_ORDER_TYPE}[],{_FULFILLMENT_TYPE}[])")[:4],
        [f"{_ORDER_TYPE}[]", f"{_FULFILLMENT_TYPE}[]"],
    ),
    "matchAdvancedOrders": (
        keccak(text=f"matchAdvancedOrders({_ADVANCED_ORDER_TYPE}[],{_CRITERIA_RESOLVER_TYPE}[],{_FULFILLMENT_TYPE}[],address)")[:4],
        [f"{_ADVANCED_ORDER_TYPE}[]", f"{_CRITERIA_RESOLVER_TYPE}[]", f"{_FULFILLMENT_TYPE}[]", "address"],
    ),
}

_STABLECOIN_SYMBOLS = {"USDC", "USDT", "DAI", "USDBC", "USDCE", "FDUSD"}
_WRAPPED_OR_NATIVE_SYMBOLS = {"ETH", "WETH", "BNB", "WBNB", "POL", "WPOL", "MATIC", "WMATIC", "HYPE", "WHYPE", "LAVA"}


def _to_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.startswith(("0x", "0X")):
        return int(s, 16)
    return int(s)


def _to_addr(value: Any) -> str:
    if not value:
        return ZERO_ADDRESS
    return to_checksum_address(str(value).strip())


def _to_bytes(value: Any) -> bytes:
    if value is None or value == "" or value == "0x":
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    s = str(value).strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    if not s:
        return b""
    if len(s) % 2 == 1:
        s = "0" + s
    return bytes.fromhex(s)


def _to_bytes32(value: Any) -> bytes:
    if value is None or value == "" or value == "0x":
        return ZERO_BYTES32
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return raw[:32].rjust(32, b"\x00") if len(raw) < 32 else raw[:32]
    if isinstance(value, int):
        return value.to_bytes(32, "big")
    s = str(value).strip()
    if s.startswith(("0x", "0X")):
        clean = s[2:].zfill(64)
        return bytes.fromhex(clean[:64])
    return int(s).to_bytes(32, "big")


def _pack_offer_item(item: dict[str, Any] | list[Any] | tuple[Any, ...]) -> tuple[int, str, int, int, int]:
    if isinstance(item, (list, tuple)):
        return (_to_int(item[0]), _to_addr(item[1]), _to_int(item[2]), _to_int(item[3]), _to_int(item[4]))
    return (
        _to_int(item.get("itemType")),
        _to_addr(item.get("token")),
        _to_int(item.get("identifierOrCriteria")),
        _to_int(item.get("startAmount")),
        _to_int(item.get("endAmount")),
    )


def _pack_consideration_item(item: dict[str, Any] | list[Any] | tuple[Any, ...]) -> tuple[int, str, int, int, int, str]:
    if isinstance(item, (list, tuple)):
        return (
            _to_int(item[0]),
            _to_addr(item[1]),
            _to_int(item[2]),
            _to_int(item[3]),
            _to_int(item[4]),
            _to_addr(item[5]),
        )
    return (
        _to_int(item.get("itemType")),
        _to_addr(item.get("token")),
        _to_int(item.get("identifierOrCriteria")),
        _to_int(item.get("startAmount")),
        _to_int(item.get("endAmount")),
        _to_addr(item.get("recipient")),
    )


def _pack_order_parameters(params: dict[str, Any]) -> tuple[Any, ...]:
    offers = [_pack_offer_item(it) for it in (params.get("offer") or [])]
    considerations = [_pack_consideration_item(it) for it in (params.get("consideration") or [])]
    return (
        _to_addr(params.get("offerer")),
        _to_addr(params.get("zone")),
        offers,
        considerations,
        _to_int(params.get("orderType")),
        _to_int(params.get("startTime")),
        _to_int(params.get("endTime")),
        _to_bytes32(params.get("zoneHash")),
        _to_int(params.get("salt")),
        _to_bytes32(params.get("conduitKey")),
        _to_int(params.get("totalOriginalConsiderationItems", len(considerations))),
    )


def _pack_order(order: dict[str, Any]) -> tuple[Any, ...]:
    return (_pack_order_parameters(order.get("parameters") or {}), _to_bytes(order.get("signature")))


def _pack_advanced_order(adv: dict[str, Any]) -> tuple[Any, ...]:
    return (
        _pack_order_parameters(adv.get("parameters") or {}),
        _to_int(adv.get("numerator", 1)),
        _to_int(adv.get("denominator", 1)),
        _to_bytes(adv.get("signature")),
        _to_bytes(adv.get("extraData")),
    )


def _pack_criteria_resolver(cr: dict[str, Any] | list[Any] | tuple[Any, ...]) -> tuple[Any, ...]:
    if isinstance(cr, (list, tuple)):
        return (_to_int(cr[0]), _to_int(cr[1]), _to_int(cr[2]), _to_int(cr[3]), [_to_bytes32(p) for p in cr[4]])
    return (
        _to_int(cr.get("orderIndex")),
        _to_int(cr.get("side")),
        _to_int(cr.get("index")),
        _to_int(cr.get("identifier")),
        [_to_bytes32(p) for p in (cr.get("criteriaProof") or [])],
    )


def _pack_fulfillment_component(fc: dict[str, Any] | list[Any] | tuple[Any, ...]) -> tuple[int, int]:
    if isinstance(fc, (list, tuple)):
        return (_to_int(fc[0]), _to_int(fc[1]))
    return (_to_int(fc.get("orderIndex")), _to_int(fc.get("itemIndex")))


def _pack_fulfillment(f: dict[str, Any]) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    offer_c = [_pack_fulfillment_component(c) for c in (f.get("offerComponents") or [])]
    cons_c = [_pack_fulfillment_component(c) for c in (f.get("considerationComponents") or [])]
    return (offer_c, cons_c)


def _pack_basic_order_params(params: dict[str, Any]) -> tuple[Any, ...]:
    recips = []
    for r in (params.get("additionalRecipients") or []):
        if isinstance(r, (list, tuple)):
            recips.append((_to_int(r[0]), _to_addr(r[1])))
        else:
            recips.append((_to_int(r.get("amount")), _to_addr(r.get("recipient"))))
    return (
        _to_addr(params.get("considerationToken")),
        _to_int(params.get("considerationIdentifier")),
        _to_int(params.get("considerationAmount")),
        _to_addr(params.get("offerer")),
        _to_addr(params.get("zone")),
        _to_addr(params.get("offerToken")),
        _to_int(params.get("offerIdentifier")),
        _to_int(params.get("offerAmount")),
        _to_int(params.get("basicOrderType")),
        _to_int(params.get("startTime")),
        _to_int(params.get("endTime")),
        _to_bytes32(params.get("zoneHash")),
        _to_int(params.get("salt")),
        _to_bytes32(params.get("offererConduitKey")),
        _to_bytes32(params.get("fulfillerConduitKey")),
        _to_int(params.get("totalOriginalAdditionalRecipients", len(recips))),
        recips,
        _to_bytes(params.get("signature")),
    )


def _extract_fulfiller_conduit_key(func_name: str, input_data: dict[str, Any]) -> str:
    if func_name.startswith("fulfillBasicOrder"):
        params = input_data.get("parameters", input_data)
        raw = params.get("fulfillerConduitKey") or ""
        return "0x" + _to_bytes32(raw).hex()
    if "fulfillerConduitKey" in input_data:
        return "0x" + _to_bytes32(input_data.get("fulfillerConduitKey")).hex()
    # For matchOrders / matchAdvancedOrders, inspect orders whose offer items include ERC721/1155
    for ord_obj in (input_data.get("orders") or []):
        params = ord_obj.get("parameters") or {}
        for off in (params.get("offer") or []):
            if _to_int(off.get("itemType")) in (2, 3, 4, 5):
                ckey = params.get("conduitKey")
                if ckey:
                    return "0x" + _to_bytes32(ckey).hex()
    return OPENSEA_CONDUIT_KEY


def encode_fulfillment_transaction(fulfillment_tx: dict[str, Any]) -> tuple[str, int, bytes, str]:
    """Encode an OpenSea v2 fulfillment_data.transaction payload into (to_addr, value_wei, calldata, conduit_key_hex)."""
    to_addr = _to_addr(fulfillment_tx.get("to") or OPENSEA_SEAPORT_16_ADDRESS)
    value_wei = _to_int(fulfillment_tx.get("value", 0))
    input_data = fulfillment_tx.get("input_data") or {}
    raw_func = str(fulfillment_tx.get("function") or "").strip()
    func_name = raw_func.split("(", 1)[0].strip()

    raw_data_hex = fulfillment_tx.get("data")
    if isinstance(raw_data_hex, str) and raw_data_hex.startswith("0x") and len(raw_data_hex) > 10:
        return to_addr, value_wei, bytes.fromhex(raw_data_hex[2:]), _extract_fulfiller_conduit_key(func_name, input_data)

    if func_name not in _SEAPORT_SELECTORS:
        raise ValueError(f"Unsupported Seaport fulfillment function: {func_name or '<empty>'}")

    selector, abi_types = _SEAPORT_SELECTORS[func_name]
    conduit_key_hex = _extract_fulfiller_conduit_key(func_name, input_data)

    if func_name in ("fulfillBasicOrder_efficient_6GL6yc", "fulfillBasicOrder"):
        params_dict = input_data.get("parameters", input_data)
        args = [_pack_basic_order_params(params_dict)]
    elif func_name == "fulfillOrder":
        args = [
            _pack_order(input_data.get("order") or {}),
            _to_bytes32(input_data.get("fulfillerConduitKey")),
        ]
    elif func_name == "fulfillAdvancedOrder":
        args = [
            _pack_advanced_order(input_data.get("advancedOrder") or {}),
            [_pack_criteria_resolver(cr) for cr in (input_data.get("criteriaResolvers") or [])],
            _to_bytes32(input_data.get("fulfillerConduitKey")),
            _to_addr(input_data.get("recipient")),
        ]
    elif func_name == "fulfillAvailableOrders":
        args = [
            [_pack_order(o) for o in (input_data.get("orders") or [])],
            [[_pack_fulfillment_component(c) for c in grp] for grp in (input_data.get("offerFulfillments") or [])],
            [
                [_pack_fulfillment_component(c) for c in grp]
                for grp in (input_data.get("considerationFulfillments") or [])
            ],
            _to_bytes32(input_data.get("fulfillerConduitKey")),
            _to_int(input_data.get("maximumFulfilled", len(input_data.get("orders") or []) or 1)),
        ]
    elif func_name == "fulfillAvailableAdvancedOrders":
        args = [
            [_pack_advanced_order(o) for o in (input_data.get("orders") or input_data.get("advancedOrders") or [])],
            [_pack_criteria_resolver(cr) for cr in (input_data.get("criteriaResolvers") or [])],
            [[_pack_fulfillment_component(c) for c in grp] for grp in (input_data.get("offerFulfillments") or [])],
            [
                [_pack_fulfillment_component(c) for c in grp]
                for grp in (input_data.get("considerationFulfillments") or [])
            ],
            _to_bytes32(input_data.get("fulfillerConduitKey")),
            _to_addr(input_data.get("recipient")),
            _to_int(
                input_data.get(
                    "maximumFulfilled",
                    len(input_data.get("orders") or input_data.get("advancedOrders") or []) or 1,
                )
            ),
        ]
    elif func_name == "matchOrders":
        args = [
            [_pack_order(o) for o in (input_data.get("orders") or [])],
            [_pack_fulfillment(f) for f in (input_data.get("fulfillments") or [])],
        ]
    else:  # matchAdvancedOrders
        args = [
            [_pack_advanced_order(o) for o in (input_data.get("orders") or input_data.get("advancedOrders") or [])],
            [_pack_criteria_resolver(cr) for cr in (input_data.get("criteriaResolvers") or [])],
            [_pack_fulfillment(f) for f in (input_data.get("fulfillments") or [])],
            _to_addr(input_data.get("recipient")),
        ]

    calldata = selector + encode(abi_types, args)
    return to_addr, value_wei, calldata, conduit_key_hex


def encode_is_approved_for_all(owner: str, operator: str) -> str:
    encoded = encode(["address", "address"], [to_checksum_address(owner), to_checksum_address(operator)])
    return "0x" + (ERC721_IS_APPROVED_FOR_ALL_SELECTOR + encoded).hex()


def decode_bool_result(raw_hex: str) -> bool:
    if not raw_hex or raw_hex == "0x":
        return False
    clean = raw_hex[2:] if raw_hex.startswith(("0x", "0X")) else raw_hex
    if not clean:
        return False
    return int(clean[-64:], 16) != 0


def encode_set_approval_for_all(operator: str, approved: bool = True) -> bytes:
    encoded = encode(["address", "bool"], [to_checksum_address(operator), bool(approved)])
    return ERC721_SET_APPROVAL_FOR_ALL_SELECTOR + encoded


async def resolve_conduit_operator(
    conduit_key: str,
    seaport_address: str,
    chain_client: Any = None,
) -> str:
    """Resolve Seaport conduitKey into the ERC721/ERC1155 operator address that needs approval."""
    key_bytes = _to_bytes32(conduit_key)
    if key_bytes == ZERO_BYTES32:
        return _to_addr(seaport_address or OPENSEA_SEAPORT_16_ADDRESS)
    if ("0x" + key_bytes.hex()).lower() == OPENSEA_CONDUIT_KEY.lower():
        return OPENSEA_CONDUIT_ADDRESS

    if chain_client is not None and hasattr(chain_client, "call"):
        try:
            call_data = "0x" + (CONDUIT_CONTROLLER_GET_CONDUIT_SELECTOR + encode(["bytes32"], [key_bytes])).hex()
            res_hex = await chain_client.call(OPENSEA_CONDUIT_CONTROLLER_ADDRESS, call_data)
            if res_hex and res_hex != "0x":
                raw = bytes.fromhex(res_hex[2:] if res_hex.startswith("0x") else res_hex)
                conduit_addr, exists = decode(["address", "bool"], raw)
                if exists and conduit_addr and conduit_addr != ZERO_ADDRESS:
                    return to_checksum_address(conduit_addr)
        except Exception:
            pass

    return OPENSEA_CONDUIT_ADDRESS


@dataclass
class OpenSeaOffer:
    order_hash: str
    protocol_address: str
    chain: str
    price_wei: int
    decimals: int
    currency: str
    price_unit: float
    usd_price: float
    remaining_quantity: int
    criteria_type: str = "collection"  # "collection", "trait", or "item"
    target_token_ids: set[int] = field(default_factory=set)
    exhausted: bool = False
    is_criteria_offer: bool = True
    restrict_to_targets: bool = False


def _extract_currency_usd_rate(currency: str, usd_rates: dict[str, float]) -> float:
    sym = (currency or "ETH").strip().upper()
    if sym in _STABLECOIN_SYMBOLS:
        return 1.0
    if sym in usd_rates and usd_rates[sym] > 0:
        return usd_rates[sym]
    base_sym = sym[1:] if (sym.startswith("W") and len(sym) > 2) else sym
    if base_sym in usd_rates and usd_rates[base_sym] > 0:
        return usd_rates[base_sym]
    if "NATIVE" in usd_rates and usd_rates["NATIVE"] > 0:
        return usd_rates["NATIVE"]
    return {"BNB": 600.0, "WBNB": 600.0, "POL": 0.5, "WPOL": 0.5, "HYPE": 25.0}.get(sym, 2600.0)


def parse_opensea_offer(
    raw: dict[str, Any],
    usd_rates: dict[str, float],
    default_chain: str = "ethereum",
    matched_token_id: int | None = None,
) -> OpenSeaOffer | None:
    """Parse an OpenSea REST v2 offer JSON object into an OpenSeaOffer."""
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status") or "ACTIVE").upper()
    if status not in ("ACTIVE", ""):
        return None

    order_hash = str(raw.get("order_hash") or "").strip()
    if not order_hash:
        return None

    rem_qty = _to_int(raw.get("remaining_quantity", 1))
    if rem_qty <= 0:
        return None

    # OpenSea v2 offers return price_per_item or price (nested under .current or direct)
    price_obj = raw.get("price_per_item") or raw.get("price") or {}
    curr = price_obj.get("current", price_obj) if isinstance(price_obj, dict) else {}
    currency = str(curr.get("currency") or "WETH").strip().upper()
    decimals = int(curr.get("decimals") if curr.get("decimals") is not None else 18)
    raw_val = _to_int(curr.get("value", 0))

    # Fallback: if only total `price` was provided on multi-quantity offer, check protocol_data consideration amount
    params = (raw.get("protocol_data") or {}).get("parameters") or {}
    cons_list = params.get("consideration") or []
    if "price_per_item" not in raw and rem_qty > 1 and cons_list:
        nft_amt = max(1, _to_int(cons_list[0].get("startAmount", 1)))
        if nft_amt > 1 and raw_val > 0:
            raw_val = raw_val // nft_amt

    if raw_val <= 0:
        return None

    price_unit = raw_val / (10**decimals)
    usd_rate = _extract_currency_usd_rate(currency, usd_rates)
    usd_price = price_unit * usd_rate

    criteria = raw.get("criteria") or {}
    target_ids: set[int] = set()
    is_criteria = False
    criteria_type = "collection"

    if isinstance(criteria, dict) and criteria:
        if criteria.get("trait"):
            criteria_type = "trait"
            is_criteria = True
        elif criteria.get("collection"):
            criteria_type = "collection"
            is_criteria = True
    elif cons_list:
        c0 = cons_list[0]
        it_type = _to_int(c0.get("itemType"))
        if it_type in (4, 5):
            criteria_type = "collection"
            is_criteria = True
        elif it_type in (2, 3):
            criteria_type = "item"
            is_criteria = False
            tid = _to_int(c0.get("identifierOrCriteria"))
            target_ids.add(tid)

    if matched_token_id is not None:
        target_ids.add(int(matched_token_id))

    restrict_targets = criteria_type in ("trait", "item")

    chain_val = str(raw.get("chain") or default_chain).strip().lower()
    proto = _to_addr(raw.get("protocol_address") or OPENSEA_SEAPORT_16_ADDRESS)

    return OpenSeaOffer(
        order_hash=order_hash,
        protocol_address=proto,
        chain=chain_val,
        price_wei=raw_val,
        decimals=decimals,
        currency=currency,
        price_unit=price_unit,
        usd_price=usd_price,
        remaining_quantity=rem_qty,
        criteria_type=criteria_type,
        target_token_ids=target_ids,
        exhausted=False,
        is_criteria_offer=is_criteria,
        restrict_to_targets=restrict_targets,
    )


def offer_meets_min_price(
    offer: OpenSeaOffer,
    min_price: float,
    min_currency: str = "NATIVE",
    native_usd_rate: float = 2600.0,
) -> bool:
    """Return True if offer meets or exceeds user's min price filter."""
    if min_price <= 0:
        return True
    curr_mode = (min_currency or "NATIVE").strip().upper()
    if curr_mode == "USD":
        return offer.usd_price + 1e-9 >= min_price
    if offer.currency in _WRAPPED_OR_NATIVE_SYMBOLS:
        return offer.price_unit + 1e-12 >= min_price
    if native_usd_rate > 0:
        return (offer.usd_price / native_usd_rate) + 1e-12 >= min_price
    return offer.price_unit + 1e-12 >= min_price


@dataclass
class OfferWaterfall:
    """Thread/coroutine-safe ranked pool of OpenSea offers for waterfall fulfillment."""

    offers: list[OpenSeaOffer] = field(default_factory=list)
    _by_hash: dict[str, OpenSeaOffer] = field(default_factory=dict, repr=False)

    def add_or_merge(self, offer: OpenSeaOffer) -> None:
        existing = self._by_hash.get(offer.order_hash)
        if existing is None:
            self._by_hash[offer.order_hash] = offer
            self.offers.append(offer)
        else:
            existing.target_token_ids.update(offer.target_token_ids)
            if offer.price_unit > existing.price_unit:
                existing.price_unit = offer.price_unit
                existing.price_wei = offer.price_wei
                existing.usd_price = offer.usd_price
            existing.remaining_quantity = max(existing.remaining_quantity, offer.remaining_quantity)

    def sort(self) -> None:
        self.offers.sort(key=lambda o: (o.usd_price, o.price_unit, o.remaining_quantity), reverse=True)

    def is_eligible_for_token(self, offer: OpenSeaOffer, token_id: int) -> bool:
        if offer.exhausted or offer.remaining_quantity <= 0:
            return False
        if offer.restrict_to_targets:
            return token_id in offer.target_token_ids
        if offer.criteria_type == "collection":
            return True
        if offer.criteria_type in ("item", "trait"):
            return (not offer.target_token_ids) or (token_id in offer.target_token_ids)
        return True

    def best_price_for_token(
        self,
        token_id: int,
        min_price: float = 0.0,
        min_currency: str = "NATIVE",
        native_usd_rate: float = 2600.0,
        skipped_pairs: set[tuple[str, int]] | None = None,
    ) -> OpenSeaOffer | None:
        self.sort()
        for off in self.offers:
            if not self.is_eligible_for_token(off, token_id):
                continue
            if skipped_pairs and (off.order_hash, token_id) in skipped_pairs:
                continue
            if not offer_meets_min_price(off, min_price, min_currency, native_usd_rate):
                continue
            return off
        return None

    def reserve_best_for_token(
        self,
        token_id: int,
        min_price: float = 0.0,
        min_currency: str = "NATIVE",
        native_usd_rate: float = 2600.0,
        skipped_pairs: set[tuple[str, int]] | None = None,
    ) -> OpenSeaOffer | None:
        chosen = self.best_price_for_token(
            token_id=token_id,
            min_price=min_price,
            min_currency=min_currency,
            native_usd_rate=native_usd_rate,
            skipped_pairs=skipped_pairs,
        )
        if chosen is not None:
            chosen.remaining_quantity -= 1
        return chosen

    def release_reservation(self, order_hash: str) -> None:
        off = self._by_hash.get(order_hash)
        if off is not None and not off.exhausted:
            off.remaining_quantity += 1

    def mark_dead(self, order_hash: str) -> None:
        off = self._by_hash.get(order_hash)
        if off is not None:
            off.remaining_quantity = 0
            off.exhausted = True
