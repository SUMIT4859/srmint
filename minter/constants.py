"""Constants for OpenSea SeaDrop V1 contracts, functions, and EVM chains."""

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

# NFT transfer selectors & event topic0 hashes (ERC-721 + ERC-1155)
ERC721_TRANSFER_FROM_SELECTOR = bytes.fromhex("23b872dd")
ERC1155_SAFE_TRANSFER_FROM_SELECTOR = bytes.fromhex("f242432a")
ERC721_TRANSFER_EVENT_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ERC1155_TRANSFER_SINGLE_TOPIC = "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
ERC1155_TRANSFER_BATCH_TOPIC = "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"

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


SEADROP_ERROR_SELECTORS = {
    "0xf477d26f": "FeeRecipientNotAllowed (Wrong fee recipient)",
    "0x5136e8d5": "FeeRecipientCannotBeZeroAddress",
    "0x3a4b9534": "MintQuantityCannotBeZero",
    "0x6d0426f8": "MintQuantityExceedsMaxMintedPerWallet (Wallet Limit Reached)",
    "0x3a824151": "MintQuantityExceedsMaxSupply (Drop sold out - Supply exhausted)",
    "0xd415a9ab": "NotActive (Drop stage not active yet or already ended)",
    "0x61f95304": "IncorrectPayment (Price mismatch)",
    "0xe651581a": "CreatorPaymentMethodNotAllowed",
}


def decode_seadrop_error(error_hex: str) -> str:
    if not error_hex or not isinstance(error_hex, str):
        return ""
    err_lower = error_hex.lower()
    for sel, name in SEADROP_ERROR_SELECTORS.items():
        if sel in err_lower:
            return name
    if any(k in err_lower for k in ("exceeds max supply", "drop sold out", "sold out", "max supply")):
        return "MintQuantityExceedsMaxSupply (Drop 100% Sold Out / Supply Exhausted)"
    return ""
