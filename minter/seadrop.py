"""SeaDrop V1 on-chain calldata encoder and response parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from eth_abi import decode, encode
from eth_utils.address import to_checksum_address

from .constants import (
    ERC721_PUBLIC_MINT_SELECTOR,
    ERC721_TRANSFER_EVENT_TOPIC,
    ERC721_TRANSFER_FROM_SELECTOR,
    ERC1155_SAFE_TRANSFER_FROM_SELECTOR,
    ERC1155_TRANSFER_BATCH_TOPIC,
    ERC1155_TRANSFER_SINGLE_TOPIC,
    GET_MINT_STATS_SELECTOR,
    GET_PUBLIC_DROP_SELECTOR,
    OPENSEA_FEE_RECIPIENT,
    OPENSEA_SEADROP_ADDRESS,
)


@dataclass
class OnChainPublicDrop:
    mint_price: int
    start_time: int
    end_time: int
    max_total_mintable_by_wallet: int
    fee_bps: int
    restrict_fee_recipients: bool


@dataclass
class OnChainMintStats:
    minter_num_minted: int
    current_total_supply: int
    max_supply: int


@dataclass
class MintedTokenTransfer:
    contract: str
    standard: str  # "ERC721" or "ERC1155"
    token_id: int
    amount: int = 1


def _topic_to_address(topic_hex: str) -> str:
    clean = topic_hex.lower().replace("0x", "")
    if len(clean) < 40:
        return ""
    return "0x" + clean[-40:]


def extract_minted_tokens_from_logs(
    logs: list[dict[str, Any]],
    recipient_address: str,
    preferred_contract: str = "",
) -> list[MintedTokenTransfer]:
    """Extract net ERC-721 / ERC-1155 tokens received by `recipient_address` from TX receipt logs."""
    if not logs:
        return []

    target_lower = recipient_address.lower()
    pref_lower = preferred_contract.lower() if preferred_contract else ""
    balances: dict[tuple[str, str, int], int] = {}

    def _add_delta(contract_addr: str, standard: str, token_id: int, delta: int) -> None:
        key = (to_checksum_address(contract_addr), standard, int(token_id))
        balances[key] = balances.get(key, 0) + delta

    for log in logs:
        if not isinstance(log, dict):
            continue
        raw_addr = log.get("address") or ""
        topics = [str(t).lower() for t in (log.get("topics") or [])]
        if not raw_addr or not topics:
            continue
        topic0 = topics[0]
        data_hex = str(log.get("data") or "0x").replace("0x", "")

        # ERC-721 Transfer(address indexed from, address indexed to, uint256 indexed tokenId)
        if topic0 == ERC721_TRANSFER_EVENT_TOPIC and len(topics) == 4:
            from_addr = _topic_to_address(topics[1])
            to_addr = _topic_to_address(topics[2])
            token_id = int(topics[3], 16)
            if to_addr == target_lower and from_addr != target_lower:
                _add_delta(raw_addr, "ERC721", token_id, 1)
            elif from_addr == target_lower and to_addr != target_lower:
                _add_delta(raw_addr, "ERC721", token_id, -1)

        # ERC-1155 TransferSingle(operator, from, to, id, value)
        elif topic0 == ERC1155_TRANSFER_SINGLE_TOPIC and len(topics) == 4 and len(data_hex) >= 128:
            from_addr = _topic_to_address(topics[2])
            to_addr = _topic_to_address(topics[3])
            try:
                tok_id, tok_val = decode(["uint256", "uint256"], bytes.fromhex(data_hex))
            except Exception:
                continue
            if to_addr == target_lower and from_addr != target_lower:
                _add_delta(raw_addr, "ERC1155", int(tok_id), int(tok_val))
            elif from_addr == target_lower and to_addr != target_lower:
                _add_delta(raw_addr, "ERC1155", int(tok_id), -int(tok_val))

        # ERC-1155 TransferBatch(operator, from, to, ids[], values[])
        elif topic0 == ERC1155_TRANSFER_BATCH_TOPIC and len(topics) == 4 and data_hex:
            from_addr = _topic_to_address(topics[2])
            to_addr = _topic_to_address(topics[3])
            try:
                tok_ids, tok_vals = decode(["uint256[]", "uint256[]"], bytes.fromhex(data_hex))
            except Exception:
                continue
            for tid, tval in zip(tok_ids, tok_vals):
                if to_addr == target_lower and from_addr != target_lower:
                    _add_delta(raw_addr, "ERC1155", int(tid), int(tval))
                elif from_addr == target_lower and to_addr != target_lower:
                    _add_delta(raw_addr, "ERC1155", int(tid), -int(tval))

    positive = [
        MintedTokenTransfer(contract=c, standard=std, token_id=tid, amount=amt)
        for (c, std, tid), amt in balances.items()
        if amt > 0
    ]
    if pref_lower:
        preferred = [t for t in positive if t.contract.lower() == pref_lower]
        if preferred:
            return preferred
    return positive


def encode_erc721_transfer_from(from_address: str, to_address: str, token_id: int) -> bytes:
    """Encode ERC-721 transferFrom(address,address,uint256) calldata."""
    encoded = encode(
        ["address", "address", "uint256"],
        [to_checksum_address(from_address), to_checksum_address(to_address), int(token_id)],
    )
    return ERC721_TRANSFER_FROM_SELECTOR + encoded


def encode_erc1155_safe_transfer_from(
    from_address: str,
    to_address: str,
    token_id: int,
    amount: int,
) -> bytes:
    """Encode ERC-1155 safeTransferFrom(address,address,uint256,uint256,bytes) calldata."""
    encoded = encode(
        ["address", "address", "uint256", "uint256", "bytes"],
        [to_checksum_address(from_address), to_checksum_address(to_address), int(token_id), int(amount), b""],
    )
    return ERC1155_SAFE_TRANSFER_FROM_SELECTOR + encoded


def encode_public_mint(
    nft_contract: str,
    minter_recipient: str,
    quantity: int,
    fee_recipient: str | None = None,
) -> bytes:
    """Encode direct mintPublic(address,address,address,uint256) SeaDrop calldata.
    
    This executes 100% on-chain with zero GraphQL latency.
    """
    if fee_recipient is None:
        fee_recipient = OPENSEA_FEE_RECIPIENT
    args = [
        to_checksum_address(nft_contract),
        to_checksum_address(fee_recipient),
        to_checksum_address(minter_recipient),
        quantity,
    ]
    encoded_args = encode(["address", "address", "address", "uint256"], args)
    return ERC721_PUBLIC_MINT_SELECTOR + encoded_args


def encode_get_public_drop(nft_contract: str) -> str:
    encoded_args = encode(["address"], [to_checksum_address(nft_contract)])
    return "0x" + (GET_PUBLIC_DROP_SELECTOR + encoded_args).hex()


def decode_get_public_drop(raw_hex: str) -> OnChainPublicDrop:
    clean_hex = raw_hex[2:] if raw_hex.startswith(("0x", "0X")) else raw_hex
    data = bytes.fromhex(clean_hex)
    decoded = decode(["uint80", "uint48", "uint48", "uint16", "uint16", "bool"], data)
    return OnChainPublicDrop(
        mint_price=decoded[0],
        start_time=decoded[1],
        end_time=decoded[2],
        max_total_mintable_by_wallet=decoded[3],
        fee_bps=decoded[4],
        restrict_fee_recipients=decoded[5],
    )


def encode_get_mint_stats(minter: str) -> str:
    encoded_args = encode(["address"], [to_checksum_address(minter)])
    return "0x" + (GET_MINT_STATS_SELECTOR + encoded_args).hex()


def decode_get_mint_stats(raw_hex: str) -> OnChainMintStats:
    clean_hex = raw_hex[2:] if raw_hex.startswith(("0x", "0X")) else raw_hex
    data = bytes.fromhex(clean_hex)
    decoded = decode(["uint256", "uint256", "uint256"], data)
    return OnChainMintStats(
        minter_num_minted=decoded[0],
        current_total_supply=decoded[1],
        max_supply=decoded[2],
    )

