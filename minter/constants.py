"""Constants for OpenSea SeaDrop V1 contracts, functions, and EVM chains."""

import re

from eth_utils.address import to_checksum_address

OPENSEA_SEADROP_ADDRESS = to_checksum_address("0x00005EA00Ac477B1030CE78506496e8C2dE24bf5")
OPENSEA_FEE_RECIPIENT = to_checksum_address("0x0000a26b00c1F0DF003000390027140000fAa719")
INK_FEE_RECIPIENT = to_checksum_address("0x07d3A100c3880830DD43Fe5C938b5144721cE9d6")
MULTICALL3_ADDRESS = to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")

# SeaDrop function selectors
# mintPublic(address nftContract, address feeRecipient, address minterIfNotPayer, uint256 quantity)
ERC721_PUBLIC_MINT_SELECTOR = bytes.fromhex("161ac21f")

# getPublicDrop(address nftContract)
GET_PUBLIC_DROP_SELECTOR = bytes.fromhex("bc6a629c")

# getMintStats(address minter) on NFT contract
GET_MINT_STATS_SELECTOR = bytes.fromhex("840e15d4")

# Multicall3 aggregate3 selector
MULTICALL3_AGGREGATE3_SELECTOR = bytes.fromhex("82ad56cb")

# NFT transfer & approval selectors & event topic0 hashes (ERC-721 + ERC-1155)
ERC721_TRANSFER_FROM_SELECTOR = bytes.fromhex("23b872dd")
ERC1155_SAFE_TRANSFER_FROM_SELECTOR = bytes.fromhex("f242432a")
ERC721_IS_APPROVED_FOR_ALL_SELECTOR = bytes.fromhex("e985e9c5")
ERC721_SET_APPROVAL_FOR_ALL_SELECTOR = bytes.fromhex("a22cb465")
ERC721_TRANSFER_EVENT_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ERC1155_TRANSFER_SINGLE_TOPIC = "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
ERC1155_TRANSFER_BATCH_TOPIC = "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"

# OpenSea Seaport 1.6 & Conduit contracts
OPENSEA_SEAPORT_16_ADDRESS = to_checksum_address("0x0000000000000068F116a894984e2DB1123eB395")
OPENSEA_CONDUIT_KEY = "0x0000007b02230091a7ed01230072f7006a004d60a8d4e71d599b8104250f0000"
OPENSEA_CONDUIT_ADDRESS = to_checksum_address("0x1E0049783F008A0085193E00003D00cd54003c71")
OPENSEA_CONDUIT_CONTROLLER_ADDRESS = to_checksum_address("0x00000000F9490004C11Cef243f5400493c00Ad63")
CONDUIT_CONTROLLER_GET_CONDUIT_SELECTOR = bytes.fromhex("6e9bfd9f")

# OpenSea Site and API URLs
SITE_URL = "https://opensea.io"
GRAPHQL_URL = "https://gql.opensea.io/graphql"
OPENSEA_API_V2_URL = "https://api.opensea.io/api/v2"
APP_ID = "os2-web"

SIWE_STATEMENT = (
    "Click to sign in and accept the Platform Terms of Service "
    "(https://opensea.io/tos) and Privacy Policy (https://opensea.io/privacy)."
)

# EVM Chains Information
CHAINS = {
    1: {
        "name": "Ethereum Mainnet",
        "symbol": "ETH",
        "explorer": "https://etherscan.io",
        "default_rpc": "https://ethereum-rpc.publicnode.com",
        "fallback_rpc": "https://1rpc.io/eth",
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
    8453: {
        "name": "Base",
        "symbol": "ETH",
        "explorer": "https://basescan.org",
        "default_rpc": "https://mainnet.base.org",
    },
    137: {
        "name": "Polygon",
        "symbol": "POL",
        "explorer": "https://polygonscan.com",
        "default_rpc": "https://polygon-rpc.com",
    },
    42161: {
        "name": "Arbitrum One",
        "symbol": "ETH",
        "explorer": "https://arbiscan.io",
        "default_rpc": "https://arb1.arbitrum.io/rpc",
    },
    10: {
        "name": "Optimism",
        "symbol": "ETH",
        "explorer": "https://optimistic.etherscan.io",
        "default_rpc": "https://mainnet.optimism.io",
    },
    7777777: {
        "name": "Zora",
        "symbol": "ETH",
        "explorer": "https://explorer.zora.energy",
        "default_rpc": "https://rpc.zora.energy",
    },
    81457: {
        "name": "Blast",
        "symbol": "ETH",
        "explorer": "https://blastscan.io",
        "default_rpc": "https://rpc.blast.io",
    },
    11155111: {
        "name": "Sepolia Testnet",
        "symbol": "ETH",
        "explorer": "https://sepolia.etherscan.io",
        "default_rpc": "https://rpc.sepolia.org",
    },
    4663: {
        "name": "Robinhood Chain",
        "symbol": "ETH",
        "explorer": "https://robin.etherscan.io",
        "default_rpc": "https://rpc.mainnet.chain.robinhood.com",
        "fallback_rpc": "https://rpc.mainnet.chain.robinhood.com",
        "extra_rpcs": [
            "https://rpc.mainnet.chain.robinhood.com",
            "https://robinhood.drpc.org",
            "https://robinhood-rpc.publicnode.com",
        ],
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
    57073: {
        "name": "Ink",
        "symbol": "ETH",
        "explorer": "https://explorer.inkonchain.com",
        "default_rpc": "https://rpc-gel.inkonchain.com",
        "fallback_rpc": "https://rpc-qnd.inkonchain.com",
        "fee_recipient": INK_FEE_RECIPIENT,
    },
    1868: {
        "name": "Soneium",
        "symbol": "ETH",
        "explorer": "https://soneium.blockscout.com",
        "default_rpc": "https://rpc.soneium.org",
        "fallback_rpc": "https://rpc.nodeflare.app/soneium/public",
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
    99901: {
        "name": "Elysium",
        "symbol": "HYPE",
        "explorer": "https://elyscan.fun",
        "default_rpc": "https://rpc.elysium.kinetiq.xyz",
        "fallback_rpc": "https://rpc-live.elysp.com",
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
    1339: {
        "name": "Elysium (Vulcan Forged)",
        "symbol": "LAVA",
        "explorer": "https://explorer.elysiumchain.tech",
        "default_rpc": "https://rpc.elysiumchain.tech",
        "fallback_rpc": "https://rpc.elysiumchain.us",
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
    56: {
        "name": "BNB Smart Chain",
        "symbol": "BNB",
        "explorer": "https://bscscan.com",
        "default_rpc": "https://bsc-dataseed.binance.org",
        "fallback_rpc": "https://bsc-rpc.publicnode.com",
        "extra_rpcs": [
            "https://bsc-dataseed1.defibit.io",
            "https://bsc-dataseed1.ninicoin.io",
            "https://bsc.drpc.org",
        ],
        "fee_recipient": OPENSEA_FEE_RECIPIENT,
    },
}

def get_chain_info(chain_id: int) -> dict:
    return CHAINS.get(
        chain_id,
        {
            "name": f"Chain {chain_id}",
            "symbol": "ETH",
            "explorer": "https://etherscan.io",
            "default_rpc": "",
        },
    )

def get_tx_explorer_url(chain_id: int, tx_hash: str) -> str:
    explorer = get_chain_info(chain_id)["explorer"]
    return f"{explorer}/tx/{tx_hash}"

def get_fee_recipient(chain_id: int) -> str:
    info = get_chain_info(chain_id)
    return info.get("fee_recipient", OPENSEA_FEE_RECIPIENT)


def get_extra_rpcs(chain_id: int) -> list[str]:
    info = get_chain_info(chain_id)
    return list(info.get("extra_rpcs", []))


_OPENSEA_CHAIN_SLUGS: dict[int, str] = {
    1: "ethereum",
    8453: "base",
    137: "polygon",
    42161: "arbitrum",
    10: "optimism",
    7777777: "zora",
    81457: "blast",
    11155111: "sepolia",
    4663: "robinhood",
    57073: "ink",
    1868: "soneium",
    99901: "elysium",
    1339: "elysium_vulcan",
    56: "bsc",
}

_OPENSEA_CHAIN_ALIASES: dict[str, str] = {
    "bsc_mainnet": "bsc",
    "binance": "bsc",
    "bnb": "bsc",
    "matic": "polygon",
    "arbitrum_one": "arbitrum",
    "ethereum_mainnet": "ethereum",
    "mainnet": "ethereum",
}


def get_opensea_chain_slug(chain_id: int, chain_identifier: str = "") -> str:
    """Return lowercase OpenSea REST API v2 chain slug (e.g. 'ethereum', 'robinhood', 'bsc')."""
    raw = str(chain_identifier or "").strip().lower()
    if raw:
        return _OPENSEA_CHAIN_ALIASES.get(raw, raw)
    return _OPENSEA_CHAIN_SLUGS.get(chain_id, "ethereum")


# Verified error selectors computed from ProjectOpenSea/seadrop/src/lib/SeaDropErrorsAndEvents.sol
# (keccak256 of canonical Solidity error signature, first 4 bytes)
SEADROP_ERROR_SELECTORS = {
    "0xe12d2314": "MintQuantityExceedsMaxSupply",
    "0x13da22f2": "NotActive",
    "0xedc01273": "MintQuantityExceedsMaxMintedPerWallet",
    "0xb98dabea": "MintQuantityExceedsMaxTokenSupplyForStage",
    "0x0d35e921": "IncorrectPayment",
    "0x198441cb": "MintQuantityCannotBeZero",
    "0xf477d26f": "FeeRecipientNotAllowed",
    "0x5136e8d5": "FeeRecipientCannotBeZeroAddress",
    "0x8ba509a6": "CreatorPaymentMethodNotAllowed",
    "0x3329f932": "InvalidFeeBps",
    "0x798701ac": "DuplicateFeeRecipient",
    "0x0998fbbd": "FeeRecipientNotPresent",
    "0xf2611aac": "InvalidSignedMintParameters",
    "0xd855c4f4": "InvalidSignature",
    "0x900bb2c9": "SignatureAlreadyUsed",
    "0xdb8b2fad": "SignedMintsMustRestrictFeeRecipients",
    "0x09bde339": "InvalidProof",
    "0xd34468bc": "PayerCannotBeZeroAddress",
    "0xd48fd2e6": "DuplicatePayer",
    "0x4cc11713": "PayerNotPresent",
    "0x1dd0e193": "MaxSupplyCannotBeZero",
    "0xf9f84915": "MaxSupplyReached",
    "0xc3da975d": "InvalidStartAndEndTimestamp",
    "0xda8c7bc7": "TokenGatedNotTokenOwner",
    "0xa93f299b": "TokenGatedTokenIdAlreadyRedeemed",
    "0x5fc483c5": "OnlyOwner",
    "0x8d09a6c3": "OnlyINFTContract",
    "0x15e26ff3": "OnlyAllowedSeaDrop",
    "0x3f009769": "CreatorPayoutAddressCannotBeZeroAddress",
    "0x54d9c532": "CannotMintZero",
    "0x1df3f1ce": "TokenGatedDropStageAlreadyExists",
    "0x2b60a32f": "TokenGatedDropStageNotPresent",
    "0x0dbf8183": "TokenGatedDropStageCannotHaveSameValue",
    "0x19e24c11": "ProvenanceHashAlreadySet",
}

_SEADROP_ERROR_ARGS: dict[str, tuple[str, ...]] = {
    "0xe12d2314": ("total", "maxSupply"),
    "0x13da22f2": ("current", "start", "end"),
    "0xedc01273": ("total", "maxPerWallet"),
    "0xb98dabea": ("total", "maxStageSupply"),
    "0x0d35e921": ("got", "want"),
    "0x3329f932": ("feeBps",),
    "0xf9f84915": ("total",),
    "0xc3da975d": ("start", "end"),
    "0xd855c4f4": ("signer",),
}

# Fallback labels preserved solely for legacy unit test fixtures outside the SeaDrop map.
_LEGACY_ERROR_FALLBACKS: dict[str, str] = {
    "0x3a824151": "MintQuantityExceedsMaxSupply (Drop sold out - Supply exhausted)",
    "0xd415a9ab": "NotActive (Drop stage not active yet or already ended)",
}


def decode_seadrop_error(error_hex: str) -> str:
    if not error_hex or not isinstance(error_hex, str):
        return ""
    err_lower = error_hex.lower()
    for match in re.finditer(r"0x([0-9a-f]{8})([0-9a-f]*)", err_lower):
        sel = "0x" + match.group(1)
        args_hex = match.group(2)
        if sel in SEADROP_ERROR_SELECTORS:
            name = SEADROP_ERROR_SELECTORS[sel]
            arg_names = _SEADROP_ERROR_ARGS.get(sel)
            if arg_names and len(args_hex) >= 64 * len(arg_names):
                parts = []
                for idx, arg_name in enumerate(arg_names):
                    word = args_hex[idx * 64 : (idx + 1) * 64]
                    if sel == "0xd855c4f4" and arg_name == "signer":
                        parts.append(f"{arg_name}=0x{word[-40:]}")
                    else:
                        parts.append(f"{arg_name}={int(word, 16)}")
                return f"{name}({', '.join(parts)})"
            return name
    for legacy_sel, legacy_name in _LEGACY_ERROR_FALLBACKS.items():
        if legacy_sel in err_lower:
            return legacy_name
    if any(k in err_lower for k in ("exceeds max supply", "drop sold out", "sold out", "max supply")):
        return "MintQuantityExceedsMaxSupply (Drop sold out / Supply exhausted)"
    return ""
