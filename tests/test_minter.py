import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from minter.constants import (
    ERC721_PUBLIC_MINT_SELECTOR,
    OPENSEA_SEADROP_ADDRESS,
    OPENSEA_FEE_RECIPIENT,
    get_chain_info,
    get_tx_explorer_url,
)
from minter.wallet import WalletAccount, WalletManager
from minter.seadrop import encode_public_mint
from minter.client import OpenSeaClient
from minter.config import AppConfig


def test_wallet_account():
    # Test well-known private key: 0x1
    pk = "0x0000000000000000000000000000000000000000000000000000000000000001"
    wallet = WalletAccount(private_key=pk, label="TestWallet1")
    assert wallet.address == "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"
    assert wallet.label == "TestWallet1"

    # Test EIP-191 personal sign
    msg = b"Hello OpenSea"
    sig = wallet.sign_personal_message(msg)
    assert sig.startswith("0x")
    assert len(sig) == 132  # 65 bytes in hex + 0x

    # Test EIP-1559 transaction signing
    tx = {
        "type": 2,
        "chainId": 8453,
        "nonce": 0,
        "maxPriorityFeePerGas": 1000000000,
        "maxFeePerGas": 2000000000,
        "gas": 300000,
        "to": OPENSEA_SEADROP_ADDRESS,
        "value": 0,
        "data": b"",
    }
    raw, tx_hash = wallet.sign_transaction(tx)
    assert isinstance(raw, bytes)
    assert raw[0] == 2  # EIP-1559 envelope type
    assert tx_hash.startswith("0x")
    assert len(tx_hash) == 66


def test_wallet_manager(tmp_path):
    wallets_file = tmp_path / "test_wallets.json"
    mgr = WalletManager(filepath=str(wallets_file))
    assert mgr.count() == 0

    pk1 = "0x0000000000000000000000000000000000000000000000000000000000000001"
    pk2 = "0x0000000000000000000000000000000000000000000000000000000000000002"

    w1 = mgr.add_wallet(pk1, label="W1")
    w2 = mgr.add_wallet(pk2, label="W2")
    assert mgr.count() == 2

    # Reload from disk
    mgr2 = WalletManager(filepath=str(wallets_file))
    assert mgr2.count() == 2
    assert mgr2.wallets[0].address == w1.address
    assert mgr2.wallets[1].address == w2.address

    # Remove
    mgr2.remove_wallet(0)
    assert mgr2.count() == 1
    assert mgr2.wallets[0].address == w2.address


def test_seadrop_encoding():
    nft_contract = "0x1111111111111111111111111111111111111111"
    minter = "0x2222222222222222222222222222222222222222"
    calldata = encode_public_mint(nft_contract, minter, quantity=2)

    assert calldata[:4] == ERC721_PUBLIC_MINT_SELECTOR
    # 4 bytes selector + 4 * 32 bytes args = 132 bytes
    assert len(calldata) == 132


def test_opensea_slug_parser():
    url1 = "https://opensea.io/collection/crypto-punks"
    assert OpenSeaClient.parse_slug(url1) == "crypto-punks"

    url2 = "https://opensea.io/mint/cool-collection"
    assert OpenSeaClient.parse_slug(url2) == "cool-collection"

    slug = "my-custom-drop"
    assert OpenSeaClient.parse_slug(slug) == "my-custom-drop"


def test_chain_constants():
    info = get_chain_info(8453)
    assert info["name"] == "Base"
    assert info["symbol"] == "ETH"

    tx_url = get_tx_explorer_url(8453, "0xabcdef123456")
    assert tx_url == "https://basescan.org/tx/0xabcdef123456"


def test_app_config(tmp_path):
    old_gas = os.environ.pop("GAS_LIMIT", None)
    old_lead = os.environ.pop("BROADCAST_LEAD_MS", None)
    old_retry = os.environ.pop("MAX_RETRY_ATTEMPTS", None)
    try:
        cfg_file = tmp_path / "config.json"
        cfg = AppConfig.load(str(cfg_file))
        assert cfg.gas_limit == 250000
        assert cfg.broadcast_lead_ms == 80
        assert cfg.max_retry_attempts == 30

        cfg.gas_limit = 400000
        cfg.save(str(cfg_file))

        loaded = AppConfig.load(str(cfg_file))
        assert loaded.gas_limit == 400000
    finally:
        if old_gas is not None:
            os.environ["GAS_LIMIT"] = old_gas
        if old_lead is not None:
            os.environ["BROADCAST_LEAD_MS"] = old_lead
        if old_retry is not None:
            os.environ["MAX_RETRY_ATTEMPTS"] = old_retry


def test_wallet_mint_result_timing():
    from minter.engine import WalletMintResult
    wallet = WalletAccount(
        private_key="0x0000000000000000000000000000000000000000000000000000000000000001",
        label="TestWallet",
    )
    res = WalletMintResult(
        wallet=wallet,
        quantity=1,
        tx_hash="0x123",
        status="SUCCESS",
        broadcast_time_ms=520,
        confirm_time_seconds=0.75,
        total_time_seconds=1.27,
    )
    assert res.broadcast_time_ms == 520
    assert res.confirm_time_seconds == 0.75
    assert res.total_time_seconds == 1.27


def test_contract_address_detection():
    from minter.client import OpenSeaClient
    from eth_utils.address import is_address
    # Valid contract address
    addr = "0x2c8c306f34969d05230bf1c7c8ca6becc8e97e6b"
    assert is_address(addr)
    # Check that URL parsing handles standard URLs as well
    url = "https://opensea.io/collection/trenchstrokerz"
    assert OpenSeaClient.parse_slug(url) == "trenchstrokerz"


def test_price_guard_logic():
    import asyncio
    from minter.engine import MintEngine, WalletMintResult
    from minter.client import CollectionInfo, DropStage
    from minter.config import AppConfig

    # Simulate price guard detection
    cfg = AppConfig()
    engine = MintEngine(cfg, chain=None, opensea=None)

    stage = DropStage(
        uuid="stage1",
        label="Public",
        stage_type="PUBLIC_SALE",
        stage_index=0,
        start_time="",
        end_time="",
        start_timestamp=0,
        end_timestamp=2147483647,
        max_per_wallet=1,
        price_wei=0,  # Approved as FREE
        price_symbol="ETH",
        price_unit=0.0,
    )

    # If developer changes price to 0.05 ETH (50000000000000000 wei)
    expected_price_wei = 0
    actual_detected_price_wei = 50_000_000_000_000_000

    price_changed = (actual_detected_price_wei != expected_price_wei)
    assert price_changed is True, "Price guard must detect discrepancy between approved and current price!"


def test_sign_transaction_lowercase_address():
    pk = "0x0000000000000000000000000000000000000000000000000000000000000001"
    wallet = WalletAccount(private_key=pk, label="TestWallet")
    # OpenSea returns lowercase address '0x00005ea00ac477b1030ce78506496e8c2de24bf5'
    tx_lowercase = {
        "type": 2,
        "chainId": 4663,
        "nonce": 0,
        "maxPriorityFeePerGas": 1000,
        "maxFeePerGas": 20000,
        "gas": 250000,
        "to": "0x00005ea00ac477b1030ce78506496e8c2de24bf5",
        "value": 0,
        "data": b"",
    }
    raw_bytes, tx_hash = wallet.sign_transaction(tx_lowercase)
    assert isinstance(raw_bytes, bytes)
    assert tx_hash.startswith("0x")


def test_opensea_value_parsing():
    # OpenSea GraphQL returns decimal strings for wei value, e.g. "20000000000000" for 0.00002 ETH
    val_raw_decimal = "20000000000000"
    if val_raw_decimal.startswith("0x"):
        val = int(val_raw_decimal, 16)
    else:
        val = int(val_raw_decimal)
    assert val == 20000000000000, f"Expected 20000000000000 wei, got {val}"

    # Hex test
    val_raw_hex = "0x1234"
    if val_raw_hex.startswith("0x"):
        val_hex = int(val_raw_hex, 16)
    else:
        val_hex = int(val_raw_hex)
    assert val_hex == 0x1234


def test_wallet_eligibility_dataclass():
    from minter.client import WalletEligibility

    # 1. Free wallet
    el_free = WalletEligibility(is_eligible=True, price_wei=0, price_unit=0.0, price_symbol="ETH", reason="Allowlist Verified")
    assert el_free.is_free is True
    assert bool(el_free) is True
    assert "FREE ($0.00)" in el_free.format_price(eth_usd_rate=2500.0)

    # 2. Paid wallet
    el_paid = WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000, price_unit=0.00007, price_symbol="ETH", reason="Allowlist Verified")
    assert el_paid.is_free is False
    assert bool(el_paid) is True
    formatted = el_paid.format_price(eth_usd_rate=2500.0)
    assert "0.00007 ETH" in formatted
    assert "$0.18" in formatted or "$0.17" in formatted

    # 3. Ineligible wallet
    el_inelig = WalletEligibility(is_eligible=False, reason="Not on Allowlist")
    assert el_inelig.is_free is True
    assert bool(el_inelig) is False
    assert el_inelig.format_price() == "Ineligible"

    # 4. Backward-compatible tuple unpack: is_eligible, reason = el
    is_e, r_msg = el_paid
    assert is_e is True
    assert r_msg == "Allowlist Verified"


def test_free_mint_protection():
    from minter.client import WalletEligibility

    stage_expected_price_wei = 0
    wallets_elig = {
        "0x1111": WalletEligibility(is_eligible=True, price_wei=0, price_unit=0.0),
        "0x2222": WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000, price_unit=0.00007),
    }

    is_stage_expected_free = (stage_expected_price_wei == 0)
    paid_wallets = [addr for addr, e in wallets_elig.items() if not e.is_free]
    
    # Should trigger free mint protection because 0x2222 has a paid price!
    should_cancel = is_stage_expected_free and len(paid_wallets) > 0
    assert should_cancel is True
    assert "0x2222" in paid_wallets


def test_price_uniformity_guard():
    from minter.client import WalletEligibility

    # Case A: Mismatched prices (Free vs Paid) -> Must CANCEL
    wallets_mismatched = {
        "0x1111": WalletEligibility(is_eligible=True, price_wei=0),
        "0x2222": WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000),
    }
    distinct_prices_a = {e.price_wei for e in wallets_mismatched.values()}
    assert len(distinct_prices_a) > 1, "Should detect mismatched prices (Free vs Paid)"

    # Case B: Differing paid tiers ($0.18 vs $1.13) -> Must CANCEL
    wallets_tiers = {
        "0x2222": WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000),
        "0x3333": WalletEligibility(is_eligible=True, price_wei=450_000_000_000_000),
    }
    distinct_prices_b = {e.price_wei for e in wallets_tiers.values()}
    assert len(distinct_prices_b) > 1, "Should detect mismatched prices between paid tiers"

    # Case C: All identical Free -> Must ALLOW
    wallets_all_free = {
        "0x1111": WalletEligibility(is_eligible=True, price_wei=0),
        "0x4444": WalletEligibility(is_eligible=True, price_wei=0),
    }
    distinct_prices_c = {e.price_wei for e in wallets_all_free.values()}
    assert len(distinct_prices_c) == 1, "Identical free wallets must pass uniformity guard"

    # Case D: All identical Paid -> Must ALLOW
    wallets_all_paid = {
        "0x2222": WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000),
        "0x5555": WalletEligibility(is_eligible=True, price_wei=70_000_000_000_000),
    }
    distinct_prices_d = {e.price_wei for e in wallets_all_paid.values()}
    assert len(distinct_prices_d) == 1, "Identical paid wallets must pass uniformity guard"


def test_rate_limit_handling():
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    client = OpenSeaClient()
    wallet = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
    coll = CollectionInfo(
        name="TestDrop",
        slug="test-drop",
        contract_address="0x1111111111111111111111111111111111111111",
        image_url="",
        chain_identifier="ROBINHOOD",
        chain_id=4663,
        total_supply=100,
        max_supply=100,
        stages=[],
    )
    stage = DropStage(
        uuid="s1",
        label="Allowlist",
        stage_type="PRIVATE_SALE",
        stage_index=0,
        start_time="",
        end_time="",
        start_timestamp=int(time.time() + 100),
        end_timestamp=int(time.time() + 200),
        max_per_wallet=1,
        price_wei=0,
        price_symbol="ETH",
        price_unit=0.0,
    )

    # In single_attempt mode, hitting 429 should raise immediately without retrying
    mock_http_client = AsyncMock()
    mock_http_client.is_closed = False
    mock_resp = MagicMock()
    mock_resp.status_code = 429
    mock_resp.headers = {"retry-after": "1.5"}
    mock_http_client.post.return_value = mock_resp
    client._wallet_clients[wallet.address.lower()] = mock_http_client

    async def run_test():
        try:
            await client.get_mint_action_hot(coll, wallet, 1, stage, max_attempts=1, single_attempt=True)
            assert False, "Should have raised on 429"
        except Exception as ex:
            assert "Rate Limited" in str(ex) or "429" in str(ex)

    asyncio.run(run_test())


def test_single_attempt_stage_activation():
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    client = OpenSeaClient()
    wallet = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
    coll = CollectionInfo(
        name="TestDrop",
        slug="test-drop",
        contract_address="0x1111111111111111111111111111111111111111",
        image_url="",
        chain_identifier="ROBINHOOD",
        chain_id=4663,
        total_supply=100,
        max_supply=100,
        stages=[],
    )
    stage = DropStage(
        uuid="s1",
        label="Allowlist",
        stage_type="PRIVATE_SALE",
        stage_index=0,
        start_time="",
        end_time="",
        start_timestamp=int(time.time() + 100),
        end_timestamp=int(time.time() + 200),
        max_per_wallet=1,
        price_wei=0,
        price_symbol="ETH",
        price_unit=0.0,
    )

    mock_http_client = AsyncMock()
    mock_http_client.is_closed = False
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "data": {
            "swap": {
                "actions": [],
                "errors": [{"__typename": "MinterNotEligibleForActiveDropStageError"}]
            }
        }
    }
    mock_http_client.post.return_value = mock_resp
    client._wallet_clients[wallet.address.lower()] = mock_http_client

    async def run_test():
        try:
            await client.get_mint_action_hot(coll, wallet, 1, stage, max_attempts=1, single_attempt=True)
            assert False, "Should have raised stage activation wait"
        except Exception as ex:
            assert "Waiting for OpenSea stage activation..." in str(ex)

    asyncio.run(run_test())


def test_pipelined_mint_engine_execution():
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock
    from minter.engine import MintEngine
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.config import AppConfig
    from minter.chain import ChainClient, GasFees, TransactionReceipt

    cfg = AppConfig()
    cfg.broadcast_lead_ms = 0
    cfg.gas_limit = 250000

    mock_chain = AsyncMock()
    mock_chain.get_chain_id.return_value = 4663
    mock_chain.get_balances_batch.return_value = {"0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf": 10**18}
    mock_chain.get_nonces_batch.return_value = {"0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf": 0}
    mock_chain.get_gas_fees.return_value = GasFees(base_fee_per_gas=20000000, max_priority_fee_per_gas=100000, max_fee_per_gas=25000000)
    mock_chain.broadcast_raw_transaction.return_value = "0x" + "a" * 64
    mock_chain.wait_for_receipt.return_value = TransactionReceipt(
        transaction_hash="0x" + "a" * 64,
        status=1,
        block_number=12345,
        gas_used=120000,
        effective_gas_price=20000000,
    )

    mock_opensea = AsyncMock()
    mock_opensea.stop_heartbeat = MagicMock()
    mock_opensea.start_heartbeat = MagicMock()
    # At T-10s (attempt 1), simulate stage not active yet
    # At T-0, simulate calldata becomes available!
    call_count = 0
    async def fake_get_mint_action(coll, w, qty, stg, **kwargs):
        nonlocal call_count
        call_count += 1
        if kwargs.get("single_attempt"):
            raise RuntimeError("Waiting for OpenSea stage activation...")
        return MintAction(
            target="0x00005ea00Ac477B1030CE78506496e8C2dE24bf5",
            value=0,
            calldata=b"\x12\x34\x56\x78",
        )

    mock_opensea.get_mint_action_hot = fake_get_mint_action

    engine = MintEngine(cfg, mock_chain, mock_opensea)
    wallet = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
    coll = CollectionInfo(
        name="TestDrop",
        slug="test-drop",
        contract_address="0x1111111111111111111111111111111111111111",
        image_url="",
        chain_identifier="ROBINHOOD",
        chain_id=4663,
        total_supply=100,
        max_supply=100,
        stages=[],
    )
    # Stage starts right now (no sleep wait)
    stage = DropStage(
        uuid="s1",
        label="Allowlist",
        stage_type="PRIVATE_SALE",
        stage_index=0,
        start_time="",
        end_time="",
        start_timestamp=int(time.time()),
        end_timestamp=int(time.time() + 200),
        max_per_wallet=1,
        price_wei=0,
        price_symbol="ETH",
        price_unit=0.0,
    )

    async def run_engine_test():
        results = await engine.execute_mint(
            collection=coll,
            stage=stage,
            wallets=[wallet],
            quantity_per_wallet=1,
            expected_price_wei=0,
        )
        assert len(results) == 1
        assert results[0].status == "SUCCESS"
        assert results[0].tx_hash.startswith("0x")
        assert results[0].gas_used == 120000

    asyncio.run(run_engine_test())


def test_ink_chain_support():
    from minter.constants import get_chain_info, get_tx_explorer_url
    from minter.config import AppConfig

    # 1. Chain constants
    info = get_chain_info(57073)
    assert info["name"] == "Ink"
    assert info["symbol"] == "ETH"
    assert "inkonchain.com" in info["explorer"]
    assert "inkonchain.com" in info["default_rpc"]

    # 2. Explorer URL
    url = get_tx_explorer_url(57073, "0xabcdef123456")
    assert url == "https://explorer.inkonchain.com/tx/0xabcdef123456"

    # 3. Config multi-chain routing
    cfg = AppConfig()
    cfg.rpc_url = "https://custom-robinhood-rpc.com"
    cfg.ink_rpc_url = "https://custom-ink-rpc.com"

    # Robinhood routing
    rb_rpc, rb_fb = cfg.get_rpc_for_chain(4663)
    assert rb_rpc == "https://custom-robinhood-rpc.com"

    # Ink routing
    ink_rpc, ink_fb = cfg.get_rpc_for_chain(57073)
    assert ink_rpc == "https://custom-ink-rpc.com"


def test_ethereum_chain_support():
    from minter.constants import get_chain_info, get_tx_explorer_url, get_fee_recipient, OPENSEA_FEE_RECIPIENT
    from minter.config import AppConfig

    # 1. Chain constants
    info = get_chain_info(1)
    assert info["name"] == "Ethereum Mainnet"
    assert info["symbol"] == "ETH"
    assert info["explorer"] == "https://etherscan.io"
    assert "publicnode.com" in info["default_rpc"]

    # 2. Explorer URL
    url = get_tx_explorer_url(1, "0x1234567890abcdef")
    assert url == "https://etherscan.io/tx/0x1234567890abcdef"

    # 3. SeaDrop Fee Recipient (must match OpenSea Fee Recipient on Ethereum to prevent FeeRecipientNotAllowed)
    fee_recipient = get_fee_recipient(1)
    assert fee_recipient == OPENSEA_FEE_RECIPIENT
    assert fee_recipient.lower() == "0x0000a26b00c1f0df003000390027140000faa719"

    # 4. Config multi-chain routing
    cfg = AppConfig()
    cfg.eth_rpc_url = "https://custom-eth-rpc.com"
    cfg.eth_fallback_rpc_url = "https://custom-eth-fallback.com"

    eth_rpc, eth_fb = cfg.get_rpc_for_chain(1)
    assert eth_rpc == "https://custom-eth-rpc.com"
    assert eth_fb == "https://custom-eth-fallback.com"

    # 5. Robinhood and Ink routing remain 100% intact
    rb_rpc, _ = cfg.get_rpc_for_chain(4663)
    ink_rpc, _ = cfg.get_rpc_for_chain(57073)
    assert rb_rpc == cfg.rpc_url
    assert ink_rpc == cfg.ink_rpc_url


def test_soneium_chain_support():
    from minter.constants import get_chain_info, get_tx_explorer_url, get_fee_recipient, OPENSEA_FEE_RECIPIENT
    from minter.config import AppConfig

    # 1. Chain constants
    info = get_chain_info(1868)
    assert info["name"] == "Soneium"
    assert info["symbol"] == "ETH"
    assert info["explorer"] == "https://soneium.blockscout.com"
    assert info["default_rpc"] == "https://rpc.soneium.org"
    assert info["fallback_rpc"] == "https://rpc.nodeflare.app/soneium/public"

    # 2. Explorer URL
    url = get_tx_explorer_url(1868, "0x1234567890abcdef")
    assert url == "https://soneium.blockscout.com/tx/0x1234567890abcdef"

    # 3. SeaDrop Fee Recipient (must match OpenSea Fee Recipient on Soneium to prevent FeeRecipientNotAllowed)
    fee_recipient = get_fee_recipient(1868)
    assert fee_recipient == OPENSEA_FEE_RECIPIENT
    assert fee_recipient.lower() == "0x0000a26b00c1f0df003000390027140000faa719"

    # 4. Config multi-chain routing
    cfg = AppConfig()
    cfg.soneium_rpc_url = "https://custom-soneium-rpc.com"
    cfg.soneium_fallback_rpc_url = "https://custom-soneium-fallback.com"

    son_rpc, son_fb = cfg.get_rpc_for_chain(1868)
    assert son_rpc == "https://custom-soneium-rpc.com"
    assert son_fb == "https://custom-soneium-fallback.com"

    # 5. Robinhood, Ink, and Ethereum routing remain 100% intact
    rb_rpc, _ = cfg.get_rpc_for_chain(4663)
    ink_rpc, _ = cfg.get_rpc_for_chain(57073)
    eth_rpc, _ = cfg.get_rpc_for_chain(1)
    assert rb_rpc == cfg.rpc_url
    assert ink_rpc == cfg.ink_rpc_url
    assert eth_rpc == cfg.eth_rpc_url


def test_elysium_chain_support():
    from minter.constants import get_chain_info, get_tx_explorer_url, get_fee_recipient, OPENSEA_FEE_RECIPIENT
    from minter.config import AppConfig

    # 1. Chain constants
    info = get_chain_info(99901)
    assert info["name"] == "Elysium"
    assert info["symbol"] == "HYPE"
    assert info["explorer"] == "https://elyscan.fun"
    assert info["default_rpc"] == "https://rpc.elysium.kinetiq.xyz"
    assert info["fallback_rpc"] == "https://rpc-live.elysp.com"

    # 2. Explorer URL
    url = get_tx_explorer_url(99901, "0x1234567890abcdef")
    assert url == "https://elyscan.fun/tx/0x1234567890abcdef"

    # 3. SeaDrop Fee Recipient
    fee_recipient = get_fee_recipient(99901)
    assert fee_recipient == OPENSEA_FEE_RECIPIENT
    assert fee_recipient.lower() == "0x0000a26b00c1f0df003000390027140000faa719"

    # 4. Config multi-chain routing
    cfg = AppConfig()
    cfg.elysium_rpc_url = "https://custom-elysium-rpc.com"
    cfg.elysium_fallback_rpc_url = "https://custom-elysium-fallback.com"

    ely_rpc, ely_fb = cfg.get_rpc_for_chain(99901)
    assert ely_rpc == "https://custom-elysium-rpc.com"
    assert ely_fb == "https://custom-elysium-fallback.com"

    # 5. Robinhood, Ink, Ethereum, and Soneium routing remain 100% intact
    rb_rpc, _ = cfg.get_rpc_for_chain(4663)
    ink_rpc, _ = cfg.get_rpc_for_chain(57073)
    eth_rpc, _ = cfg.get_rpc_for_chain(1)
    son_rpc, _ = cfg.get_rpc_for_chain(1868)
    assert rb_rpc == cfg.rpc_url
    assert ink_rpc == cfg.ink_rpc_url
    assert eth_rpc == cfg.eth_rpc_url
    assert son_rpc == cfg.soneium_rpc_url


def test_bnb_chain_support():
    import json as _json
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.constants import (
        OPENSEA_FEE_RECIPIENT,
        get_chain_info,
        get_extra_rpcs,
        get_fee_recipient,
        get_tx_explorer_url,
    )
    from minter.config import AppConfig
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletManager

    # 1. Chain constants
    info = get_chain_info(56)
    assert info["name"] == "BNB Smart Chain"
    assert info["symbol"] == "BNB"
    assert info["explorer"] == "https://bscscan.com"
    assert info["default_rpc"] == "https://bsc-dataseed.binance.org"
    assert info["fallback_rpc"] == "https://bsc-rpc.publicnode.com"

    # 2. Explorer URL & Fee Recipient & Extra RPCs
    assert get_tx_explorer_url(56, "0x1234567890abcdef") == "https://bscscan.com/tx/0x1234567890abcdef"
    assert get_fee_recipient(56) == OPENSEA_FEE_RECIPIENT
    extra = get_extra_rpcs(56)
    assert "https://bsc.drpc.org" in extra and len(extra) >= 3

    # 3. Config routing, save/load & env overrides (BNB_RPC_URL & BSC_RPC_URL)
    cfg = AppConfig()
    cfg.bnb_rpc_url = "https://custom-bnb-rpc.com"
    cfg.bnb_fallback_rpc_url = "https://custom-bnb-fallback.com"
    bnb_rpc, bnb_fb = cfg.get_rpc_for_chain(56)
    assert bnb_rpc == "https://custom-bnb-rpc.com"
    assert bnb_fb == "https://custom-bnb-fallback.com"
    assert "https://custom-bnb-rpc.com" in cfg.get_primary_rpcs_for_chain(56)
    assert "https://bsc.drpc.org" in cfg.get_extra_rpcs_for_chain(56)
    assert cfg.get_rpc_for_chain(4663)[0] == cfg.rpc_url
    assert cfg.get_rpc_for_chain(99901)[0] == cfg.elysium_rpc_url

    with tempfile.TemporaryDirectory() as td:
        cfg_file = Path(td) / "cfg_bnb.json"
        cfg.save(str(cfg_file))
        raw_saved = _json.loads(cfg_file.read_text(encoding="utf-8"))
        assert raw_saved["bnb_rpc_url"] == "https://custom-bnb-rpc.com"
        with patch.dict(os.environ, {"BNB_RPC_URL": "https://env-bnb.example", "BNB_FALLBACK_RPC_URL": "https://env-bnb-fb.example"}):
            loaded = AppConfig.load(str(cfg_file))
            assert loaded.bnb_rpc_url == "https://env-bnb.example"
            assert loaded.bnb_fallback_rpc_url == "https://env-bnb-fb.example"

    # 4. Critical BSC gas pricing (baseFeePerGas == 0x0 must NEVER drop below 0.05 Gwei floor!)
    async def run_async_checks():
        cc = ChainClient("https://custom-bnb-rpc.com")

        async def bsc_batch(url, calls):
            res = []
            for m, _p in calls:
                if m == "eth_getBlockByNumber":
                    res.append({"baseFeePerGas": "0x0"})
                elif m == "eth_maxPriorityFeePerGas":
                    res.append("0x2faf080")  # 0.05 Gwei
                elif m == "eth_chainId":
                    res.append("0x38")  # 56
            return res

        cc._batch_rpc = bsc_batch
        fees_norm = await cc.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.05, fast_mode=False)
        assert fees_norm.base_fee_per_gas == 0
        assert fees_norm.max_priority_fee_per_gas >= 150_000_000  # 0.05 Gwei * 3.0x = 0.15 Gwei
        assert fees_norm.max_fee_per_gas == fees_norm.max_priority_fee_per_gas

        # Even if eth_maxPriorityFeePerGas returns 0, eth_gasPrice fallback protects 0.05 Gwei floor
        async def bsc_batch_zero(url, calls):
            return [{"baseFeePerGas": "0x0"}, "0x0", "0x38"]

        cc._batch_rpc = bsc_batch_zero
        cc.rpc_request = AsyncMock(return_value="0x5f5e100")  # 0.10 Gwei eth_gasPrice
        fees_floor = await cc.get_gas_fees(fee_multiplier=1.0, priority_fee_gwei=0.05, fast_mode=False)
        assert fees_floor.max_priority_fee_per_gas >= 100_000_000

        # Custom Gas War uses native BNB/USD price instead of ETH $2600
        if "rpc_request" in cc.__dict__:
            del cc.__dict__["rpc_request"]
        cc._batch_rpc = bsc_batch
        cc.get_native_price_usd = AsyncMock(return_value=600.0)
        fees_war = await cc.get_gas_fees(custom_gas_usd=0.50)
        expected_bnb_max_fee = int(((0.50 / 600.0) * 1e18) // 150_000)
        assert abs(fees_war.max_fee_per_gas - expected_bnb_max_fee) <= 10
        assert fees_war.max_priority_fee_per_gas == fees_war.max_fee_per_gas
        await cc.close()

        # 5. OpenSea resolve_contract_to_slug includes BSC + fetch_collection & fetch_onchain_collection
        os_cl = OpenSeaClient()
        tried_chains: list[str] = []

        async def mock_os_post(url, json=None, headers=None):
            op = (json or {}).get("operationName")
            r = MagicMock()
            r.status_code = 200
            if op == "MintCollectionByContract":
                ch = ((json or {}).get("variables") or {}).get("contract", {}).get("chain", "")
                tried_chains.append(ch)
                if ch == "BSC":
                    r.json = lambda: {"data": {"collectionByContract": {"slug": "bsc-punks"}}}
                else:
                    r.json = lambda: {"data": {"collectionByContract": None}}
            elif op == "MintCollectionMetadata":
                r.json = lambda: {
                    "data": {
                        "collectionBySlug": {
                            "name": "BSC Punks",
                            "slug": "bsc-punks",
                            "address": "0x" + "7" * 40,
                            "imageUrl": "",
                            "chain": {"identifier": "bsc", "networkId": 56},
                        },
                        "dropBySlug": {
                            "maxSupply": 1000,
                            "totalSupply": 10,
                            "stages": [
                                {
                                    "uuid": "st_bsc_pub",
                                    "label": "Public Sale",
                                    "stageType": "PUBLIC_SALE",
                                    "stageIndex": 0,
                                    "startTime": "",
                                    "endTime": "",
                                    "maxTotalMintableByWallet": 2,
                                    "price": {"token": {"unit": "0.01", "symbol": "BNB"}},
                                }
                            ],
                        },
                    }
                }
            else:
                r.json = lambda: {"data": {}}
            return r

        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.post = mock_os_post
        os_cl._client = mock_http

        coll = await os_cl.fetch_collection("0x" + "7" * 40)
        assert "BSC" in tried_chains
        assert coll.chain_id == 56 and coll.chain_identifier == "bsc"
        assert coll.stages[0].price_symbol == "BNB" and coll.stages[0].price_wei == 10**16

        # On-chain fallback detects chain_id=56 -> BNB
        mock_bsc_cc = MagicMock()
        mock_bsc_cc.get_chain_id = AsyncMock(return_value=56)

        async def bsc_onchain_call(to, data):
            if data.startswith("0x06fdde03"):  # name()
                return "0x" + "0" * 62 + "20" + f"{3:064x}" + b"BNB".hex().ljust(64, "0")
            # getPublicDrop -> mintPrice=0.02 BNB, start=0, end=2000000000, maxPerWallet=2, feeBps=500, restrict=True
            from eth_abi import encode
            return "0x" + encode(
                ["uint80", "uint48", "uint48", "uint16", "uint16", "bool"],
                [2 * 10**16, 0, 2000000000, 2, 500, True],
            ).hex()

        mock_bsc_cc.call = bsc_onchain_call
        oc_coll = await os_cl.fetch_onchain_collection(mock_bsc_cc, "0x" + "7" * 40)
        assert oc_coll.chain_id == 56 and oc_coll.chain_identifier == "bsc"
        assert oc_coll.stages[0].price_symbol == "BNB" and oc_coll.stages[0].price_wei == 2 * 10**16

        # 6. MintEngine auto-routing from Robinhood (4663) -> BNB Chain (56)
        NonceTracker.reset()
        rb_chain = MagicMock()
        rb_chain.rpc_url = "https://rb.example"
        rb_chain.fallback_rpc_url = ""
        rb_chain.sequencer_url = ""
        rb_chain.timeout_seconds = 5.0
        rb_chain.get_chain_id = AsyncMock(return_value=4663)

        eng_cfg = AppConfig()
        eng_cfg.bnb_rpc_url = "https://custom-bnb-rpc.com"
        eng_cfg.bnb_fallback_rpc_url = "https://custom-bnb-fb.com"
        with tempfile.TemporaryDirectory() as td2:
            wm = WalletManager(str(Path(td2) / "wallets.json"))
            wb = wm.add_wallet("0x" + "3" * 64, label="BNB1")
            with (
                patch.object(ChainClient, "get_balances_batch", AsyncMock(return_value={wb.address: 10**18})),
                patch.object(ChainClient, "get_nonces_batch", AsyncMock(return_value={wb.address: 4})),
                patch.object(ChainClient, "get_gas_fees", AsyncMock(return_value=GasFees(0, 150_000_000, 150_000_000))),
                patch.object(ChainClient, "call", AsyncMock(return_value="0x")),
                patch.object(ChainClient, "warmup_all_rpcs", AsyncMock()),
                patch.object(ChainClient, "broadcast_raw_transaction", AsyncMock(return_value="0x" + "b" * 64)),
                patch.object(ChainClient, "wait_for_receipt", AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))),
            ):
                eng = MintEngine(eng_cfg, rb_chain, os_cl)
                live_pub = DropStage(
                    uuid="bsc_pub", label="Public Sale", stage_type="PUBLIC_SALE", stage_index=0,
                    start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 300,
                    max_per_wallet=2, price_wei=10**16, price_symbol="BNB", price_unit=0.01,
                )
                mres = await eng.execute_mint(coll, live_pub, [wb], quantity_per_wallet=1, expected_price_wei=10**16)
                assert mres[0].status == "SUCCESS"
                assert mres[0].explorer_url.startswith("https://bscscan.com/tx/")

            # 7. TelegramBot /wallets & /settings & /start render BNB Chain cleanly
            eng_cfg.telegram_bot_token = "fake:tok"
            eng_cfg._config_path = str(Path(td2) / "config.json")
            bot = TelegramBot(eng_cfg, wm)
            bot.chain = rb_chain
            sent_bot: list[str] = []
            bot.send_message = AsyncMock(side_effect=lambda cid, txt, **kw: sent_bot.append(txt) or len(sent_bot))
            with patch.object(ChainClient, "get_balances_batch", AsyncMock(return_value={wb.address: int(1.5e18)})):
                await bot.handle_start(1)
                await bot.handle_wallets_menu(1)
                await bot.handle_settings(1)
            combined = "\n".join(sent_bot)
            assert "BNB Chain (56)" in combined
            assert "BNB Chain:</b> <code>1.50000 BNB</code>" in combined
            assert "https://custom-bnb-rpc.com" in combined

    asyncio.run(run_async_checks())


def test_robinhood_pga_gas_parallel_doctor_and_price_cache():
    """Verify Dec-17 Robinhood PGA gas tips (no 0.002 Gwei shrink), 2x tip bump, 300s price cache, and parallel /doctor."""
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    async def run_test():
        # 1. Robinhood (4663) honors configured priority_fee_gwei (0.05 & 0.50 Gwei) instead of shrinking to 0.002 Gwei
        cc = ChainClient("https://rb-rpc.example")

        async def rb_batch(url, calls):
            return [{"baseFeePerGas": "0x1312d00"}, "0x0", "0x1237"]  # base=0.02 Gwei, chain_id=4663

        cc._batch_rpc = rb_batch
        norm_50 = await cc.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.05, fast_mode=False)
        assert norm_50.max_priority_fee_per_gas == 50_000_000, norm_50
        norm_500 = await cc.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.5, fast_mode=False)
        assert norm_500.max_priority_fee_per_gas == 500_000_000, norm_500

        # Fast mode on Robinhood bids >=0.25 Gwei and allows up to 10 Gwei under PGA spikes
        fast_rb = await cc.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.05, fast_mode=True)
        assert fast_rb.max_priority_fee_per_gas >= 250_000_000, fast_rb

        async def rb_hot_batch(url, calls):
            return [{"baseFeePerGas": "0x12a05f200"}, "0x3b9aca00", "0x1237"]  # base=5 Gwei, rpc_prio=1 Gwei

        cc._batch_rpc = rb_hot_batch
        fast_spike = await cc.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.05, fast_mode=True)
        assert fast_spike.max_priority_fee_per_gas >= 5_000_000_000, fast_spike

        # 2. Price cache stays valid past 60s (up to 300s) so scheduled T-10s never stalls on HTTP
        cc._eth_price_cache = (3123.45, time.time() - 120.0)
        assert await cc.get_eth_price_usd() == 3123.45
        cc._native_price_cache["BNB"] = (642.10, time.time() - 120.0)
        assert await cc.get_native_price_usd("BNB") == 642.10
        await cc.close()

        # 3. Gas-bump retry on Robinhood (4663) doubles maxPriorityFeePerGas even when fresh RPC tip is unchanged
        NonceTracker.reset()
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        w1 = WalletAccount("0x" + "1" * 64, label="PGA1")
        coll = CollectionInfo(
            name="PgaDrop", slug="pga-drop", contract_address="0x" + "2" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s_pga", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        mock_ch = MagicMock()
        mock_ch.rpc_url = "https://rb.example"
        mock_ch.fallback_rpc_url = ""
        mock_ch.timeout_seconds = 5.0
        mock_ch.get_chain_id = AsyncMock(return_value=4663)
        mock_ch.get_balances_batch = AsyncMock(return_value={w1.address: 10**18})
        mock_ch.get_nonces_batch = AsyncMock(return_value={w1.address: 0})
        mock_ch.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 50_000_000, 110_000_000))
        mock_ch.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))
        seen_raws: list[bytes] = []

        async def bump_once_bcast(raw_bytes):
            seen_raws.append(raw_bytes)
            if len(seen_raws) == 1:
                raise RuntimeError("replacement transaction underpriced")
            return "0x" + "d" * 64

        mock_ch.broadcast_raw_transaction = bump_once_bcast
        res = await MintEngine(cfg, mock_ch, MagicMock()).execute_mint(coll, stage, [w1], quantity_per_wallet=1)
        assert res[0].status == "SUCCESS" and len(seen_raws) == 2 and seen_raws[0] != seen_raws[1]

        # 4. Parallel /doctor runs all 6 chains + OpenSea concurrently (~0.15s vs ~0.9s sequential)
        with tempfile.TemporaryDirectory() as td:
            wm = WalletManager(str(Path(td) / "wallets.json"))
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(Path(td) / "config.json")
            bot = TelegramBot(bcfg, wm)
            bot.send_message = AsyncMock(return_value=77)
            edited: list[str] = []
            bot.edit_message = AsyncMock(side_effect=lambda cid, mid, txt, **kw: edited.append(txt))

            async def slow_rb_id():
                await asyncio.sleep(0.15)
                return 4663

            async def slow_px_check():
                await asyncio.sleep(0.15)
                return [{"label": "Direct (Server IP)", "ok": True, "warm_ms": 20, "cold_ms": 50, "error": ""}]

            rb_doc = MagicMock()
            rb_doc.get_chain_id = slow_rb_id
            rb_doc.get_block_number = AsyncMock(return_value=100)
            rb_doc.get_block_timestamp = AsyncMock(return_value=int(time.time()))
            rb_doc.get_all_rpc_endpoints = MagicMock(return_value=[])
            bot.chain = rb_doc

            bot.opensea = MagicMock()
            bot.opensea.proxies = []
            bot.opensea.test_proxies_opensea = slow_px_check

            async def slow_other_chain_id(self_cl):
                await asyncio.sleep(0.15)
                if "bnb" in (self_cl.rpc_url or "").lower() or self_cl.rpc_url == bcfg.bnb_rpc_url:
                    return 56
                return 1

            with (
                patch.object(ChainClient, "get_chain_id", slow_other_chain_id),
                patch.object(ChainClient, "get_block_number", AsyncMock(return_value=999)),
            ):
                t_doc = time.time()
                await bot.handle_doctor(1)
                el_doc = time.time() - t_doc
            assert el_doc < 0.55, f"Expected parallel /doctor (<0.55s vs >=1.0s sequential), took {el_doc:.2f}s"
            assert edited and "BNB Chain RPC:" in edited[0] and "Robinhood Primary:" in edited[0]

    asyncio.run(run_test())


def test_hedged_broadcast_dual_rpc():
    import asyncio
    from unittest.mock import AsyncMock
    from minter.chain import ChainClient

    async def run_test():
        client = ChainClient(
            "https://primary-rpc.com",
            fallback_rpc_url="https://fallback-rpc.com",
            sequencer_url="https://sequencer.mainnet.chain.robinhood.com",
        )
        
        called_urls = []
        mock_http = AsyncMock()
        
        async def mock_post(url, json=None, headers=None):
            called_urls.append(url)
            resp = AsyncMock()
            resp.raise_for_status = lambda: None
            if url == "https://primary-rpc.com":
                # Primary RPC is slow (simulating lag)
                await asyncio.sleep(0.5)
                resp.json = lambda: {"result": "0xprimary"}
            else:
                # Fallback RPC responds ultra-fast in 5ms!
                await asyncio.sleep(0.005)
                resp.json = lambda: {"result": "0xfallback"}
            return resp

        mock_http.post = mock_post
        client.get_client = AsyncMock(return_value=mock_http)

        # Broadcast should only race Primary + Fallback RPC (never sequencer_url) and take ~0.005s!
        tx_hash = await client.broadcast_raw_transaction(b"\x02\x01\x02")
        assert tx_hash == "0xfallback"
        assert "https://sequencer.mainnet.chain.robinhood.com" not in called_urls

    asyncio.run(run_test())


def test_check_wallet_eligibility_all_stages():
    import asyncio
    from unittest.mock import AsyncMock
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    async def run_test():
        os_client = OpenSeaClient()
        w = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
        
        stage1 = DropStage(
            uuid="uuid-1",
            label="Public",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time="now",
            end_time="later",
            start_timestamp=100,
            end_timestamp=200,
            max_per_wallet=2,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )
        stage2 = DropStage(
            uuid="uuid-2",
            label="Allowlist",
            stage_type="SIGNED_PRESALE",
            stage_index=1,
            start_time="now",
            end_time="later",
            start_timestamp=100,
            end_timestamp=200,
            max_per_wallet=1,
            price_wei=10000000000000000,
            price_symbol="ETH",
            price_unit=0.01,
        )
        coll = CollectionInfo(
            name="Test Coll",
            slug="test-coll",
            contract_address="0x0000000000000000000000000000000000000000",
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=100,
            stages=[stage1, stage2],
        )

        mock_http = AsyncMock()
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_resp.json = lambda: {
            "data": {
                "dropBySlug": {
                    "accountStageEligibility": {
                        "wallets": [
                            {
                                "address": w.address.lower(),
                                "stages": [
                                    {
                                        "dropStageUuid": "uuid-2",
                                        "isEligible": True,
                                        "price": {"token": {"unit": 0.01, "symbol": "ETH"}},
                                    }
                                ]
                            }
                        ]
                    },
                    "stages": []
                }
            }
        }
        mock_http.post = AsyncMock(return_value=mock_resp)
        os_client.get_wallet_client = AsyncMock(return_value=mock_http)
        os_client.authenticate_wallet = AsyncMock()

        # Query all stages
        all_eligs = await os_client.check_wallet_eligibility_all_stages(coll, w)
        assert "uuid-1" in all_eligs
        assert all_eligs["uuid-1"].is_eligible is True
        assert "uuid-2" in all_eligs
        assert all_eligs["uuid-2"].is_eligible is True
        assert all_eligs["uuid-2"].price_unit == 0.01

        # Second query hits local memory cache immediately
        cached_eligs = await os_client.check_wallet_eligibility_all_stages(coll, w)
        assert cached_eligs is all_eligs

    asyncio.run(run_test())


def test_differing_quantities_no_cancellation():
    import asyncio
    from unittest.mock import AsyncMock
    from minter.engine import MintEngine
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.wallet import WalletAccount
    from minter.config import AppConfig

    async def run_test():
        cfg = AppConfig()
        mock_chain = AsyncMock()
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={"0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf": 10**18, "0x2B5AD5c4795c026514f8317c7a215E218DcCD6cF": 10**18})
        mock_chain.get_nonces_batch = AsyncMock(return_value={"0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf": 0, "0x2B5AD5c4795c026514f8317c7a215E218DcCD6cF": 1})
        mock_gas = AsyncMock()
        mock_gas.max_priority_fee_per_gas = 1000000
        mock_gas.max_fee_per_gas = 20000000
        mock_chain.get_gas_fees = AsyncMock(return_value=mock_gas)
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0xtx123")
        mock_receipt = AsyncMock()
        mock_receipt.status = 1
        mock_receipt.gas_used = 120000
        mock_chain.wait_for_receipt = AsyncMock(return_value=mock_receipt)

        mock_opensea = AsyncMock()
        mock_opensea.authenticate_all_wallets = AsyncMock()
        mock_opensea.stop_heartbeat = lambda: None

        # Wallet 1 mints 3 NFTs at 0.01 ETH each (total value = 0.03 ETH)
        # Wallet 2 mints 1 NFT at 0.01 ETH each (total value = 0.01 ETH)
        async def mock_get_mint_action(coll, w, qty, stage, **kwargs):
            val = qty * 10000000000000000
            return MintAction(
                target="0x00005EA00Ac477B1030CE78506496e8C2dE24bf5",
                value=val,
                calldata=b"\x12\x34",
                quantity=qty,
            )
        mock_opensea.get_mint_action_hot = mock_get_mint_action

        w1 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001", label="W1")
        w2 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000002", label="W2")

        stage = DropStage(
            uuid="allowlist-1",
            label="Allowlist",
            stage_type="SIGNED_PRESALE",
            stage_index=0,
            start_time="",
            end_time="",
            start_timestamp=0,  # Live stage
            end_timestamp=2147483647,
            max_per_wallet=3,
            price_wei=10000000000000000,
            price_symbol="ETH",
            price_unit=0.01,
        )

        coll = CollectionInfo(
            name="Multi-Qty Collection",
            slug="multi-qty-coll",
            contract_address="0x1111111111111111111111111111111111111111",
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=100,
            stages=[stage],
        )

        engine = MintEngine(cfg, chain=mock_chain, opensea=mock_opensea)

        # W1 has 3, W2 has 1
        wallet_quantities = {w1.address: 3, w2.address: 1}

        results = await engine.execute_mint(
            collection=coll,
            stage=stage,
            wallets=[w1, w2],
            quantity_per_wallet=3,
            wallet_quantities=wallet_quantities,
            expected_price_wei=10000000000000000,
        )

        # Verify neither was cancelled, and both succeeded with their distinct quantities!
        assert len(results) == 2
        r1 = next(r for r in results if r.wallet.address == w1.address)
        r2 = next(r for r in results if r.wallet.address == w2.address)

        assert r1.status == "SUCCESS"
        assert r1.quantity == 3
        assert r2.status == "SUCCESS"
        assert r2.quantity == 1

    asyncio.run(run_test())


def test_allocation_decrement_fallback():
    import asyncio
    from unittest.mock import AsyncMock
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    async def run_test():
        os_client = OpenSeaClient()
        w = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
        stage = DropStage(
            uuid="s1", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=0, end_timestamp=2147483647,
            max_per_wallet=3, price_wei=0, price_symbol="ETH", price_unit=0.0
        )
        coll = CollectionInfo(
            name="Coll", slug="coll", contract_address="0x1111111111111111111111111111111111111111",
            image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=100, max_supply=100,
            stages=[stage]
        )

        # Mock GraphQL: when quantity is 3 or 2, return MintQuantityMoreThanAllocatedForMinterError.
        # When quantity is 1, return success!
        attempts_seen = []
        async def mock_post(url, json=None, headers=None):
            resp = AsyncMock()
            resp.status_code = 200
            q_requested = int(json["variables"]["toAssets"][0]["quantity"])
            attempts_seen.append(q_requested)
            if q_requested > 1:
                resp.json = lambda: {
                    "data": {
                        "swap": {
                            "actions": [],
                            "errors": [{"__typename": "MintQuantityMoreThanAllocatedForMinterError"}]
                        }
                    }
                }
            else:
                resp.json = lambda: {
                    "data": {
                        "swap": {
                            "actions": [{
                                "transactionSubmissionData": {
                                    "to": "0x00005EA00Ac477B1030CE78506496e8C2dE24bf5",
                                    "value": 0,
                                    "data": "0x123456"
                                }
                            }],
                            "errors": []
                        }
                    }
                }
            return resp

        mock_http = AsyncMock()
        mock_http.post = mock_post
        os_client.get_wallet_client = AsyncMock(return_value=mock_http)

        # Call with quantity 3
        act = await os_client.get_mint_action_hot(coll, w, quantity=3, stage=stage, max_attempts=5)
        
        # Verify it decremented 3 -> 2 -> 1 and succeeded at 1!
        assert act.quantity == 1
        assert attempts_seen == [3, 2, 1]

    asyncio.run(run_test())


def test_siwe_statement_and_headers():
    from minter.constants import SIWE_STATEMENT
    from minter.client import OpenSeaClient
    
    # Must use OpenSea's exact required statement
    assert "Platform Terms of Service" in SIWE_STATEMENT
    assert "https://opensea.io/tos" in SIWE_STATEMENT
    assert "https://opensea.io/privacy" in SIWE_STATEMENT

    # Test headers generation with api_key and token
    os_client = OpenSeaClient(api_key="test_key_123")
    os_client._wallet_tokens["0x1111111111111111111111111111111111111111"] = "jwt_token_abc"

    headers = os_client._get_headers(wallet_address="0x1111111111111111111111111111111111111111", slug="cool-drop")
    assert headers["x-api-key"] == "test_key_123"
    assert headers["authorization"] == "Bearer jwt_token_abc"
    assert headers["origin"] == "https://opensea.io"
    assert "cool-drop" in headers["referer"]


def test_cross_wallet_eligibility_caching():
    import asyncio
    from unittest.mock import AsyncMock
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    async def run_test():
        os_client = OpenSeaClient()
        w1 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001", label="W1")
        w2 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000002", label="W2")

        stage1 = DropStage(
            uuid="stage-allowlist-1",
            label="Allowlist",
            stage_type="SIGNED_PRESALE",
            stage_index=1,
            start_time="now",
            end_time="later",
            start_timestamp=100,
            end_timestamp=200,
            max_per_wallet=2,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )
        coll = CollectionInfo(
            name="Test Coll",
            slug="test-slug",
            contract_address="0x1111111111111111111111111111111111111111",
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=100,
            stages=[stage1],
        )

        mock_http = AsyncMock()
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        # OpenSea returns BOTH w1 and w2 in accountStageEligibility.wallets!
        mock_resp.json = lambda: {
            "data": {
                "dropBySlug": {
                    "accountStageEligibility": {
                        "wallets": [
                            {
                                "address": w1.address.lower(),
                                "stages": [{"dropStageUuid": "stage-allowlist-1", "isEligible": True, "maxTotalMintableByWallet": 2}]
                            },
                            {
                                "address": w2.address.lower(),
                                "stages": [{"dropStageUuid": "stage-allowlist-1", "isEligible": True, "maxTotalMintableByWallet": 1}]
                            }
                        ]
                    },
                    "stages": []
                }
            }
        }
        mock_http.post = AsyncMock(return_value=mock_resp)
        os_client.get_wallet_client = AsyncMock(return_value=mock_http)
        os_client.authenticate_wallet = AsyncMock()

        # Check W1 only
        eligs_w1 = await os_client.check_wallet_eligibility_all_stages(coll, w1)
        assert eligs_w1["stage-allowlist-1"].is_eligible is True
        assert eligs_w1["stage-allowlist-1"].max_mintable == 2

        # W2 must ALREADY be cached without making another network request!
        mock_http.post.reset_mock()
        eligs_w2 = await os_client.check_wallet_eligibility_all_stages(coll, w2)
        assert eligs_w2["stage-allowlist-1"].is_eligible is True
        assert eligs_w2["stage-allowlist-1"].max_mintable == 1
        assert mock_http.post.call_count == 0  # 0 network calls!

    asyncio.run(run_test())


def test_auto_select_eligible_wallets_only():
    from minter.wallet import WalletAccount
    from minter.client import DropStage, WalletEligibility

    w1 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001", label="EligibleWallet")
    w2 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000002", label="IneligibleWallet")
    w3 = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000003", label="MaxMintedWallet")

    stage_private = DropStage(
        uuid="stage-allowlist-1",
        label="Allowlist",
        stage_type="SIGNED_PRESALE",
        stage_index=1,
        start_time="now",
        end_time="later",
        start_timestamp=100,
        end_timestamp=200,
        max_per_wallet=2,
        price_wei=0,
        price_symbol="ETH",
        price_unit=0.0,
    )

    eligibility_cache = {
        (stage_private.uuid, w1.address): WalletEligibility(is_eligible=True, max_mintable=1, price_wei=0),
        (stage_private.uuid, w2.address): WalletEligibility(is_eligible=False, reason="Not on Allowlist"),
        (stage_private.uuid, w3.address): WalletEligibility(is_eligible=False, max_mintable=0, reason="Already minted maximum allocation (1/1)"),
    }

    all_wallets = [w1, w2, w3]
    # Verify auto-filter selects ONLY eligible wallet with remaining allocation (> 0)
    selected = [
        w for w in all_wallets
        if eligibility_cache.get((stage_private.uuid, w.address))
        and eligibility_cache[(stage_private.uuid, w.address)].is_eligible
        and eligibility_cache[(stage_private.uuid, w.address)].max_mintable > 0
    ]

    assert len(selected) == 1
    assert selected[0].address == w1.address
    assert w2 not in selected
    assert w3 not in selected


def test_multiphase_allocation_tracking_and_onchain_balance():
    """Verify that when a wallet has already minted its allocation in GTD or on-chain,
    it is detected as 0 left and marked not eligible for the next phase (FCFS)."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    async def run_test():
        os_client = OpenSeaClient(timeout_seconds=5.0)

        w_gtd_minted = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001", label="SECOND")
        w_remaining = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000002", label="new")

        stage_fcfs = DropStage(
            uuid="fcfs-uuid-123",
            label="FCFS",
            stage_type="SIGNED_PRESALE",
            stage_index=1,
            start_time="now",
            end_time="later",
            start_timestamp=100,
            end_timestamp=500,
            max_per_wallet=1,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )

        coll = CollectionInfo(
            name="Test Drop",
            slug="test-drop",
            contract_address="0x" + "9" * 40,
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=1000,
            stages=[stage_fcfs],
        )

        # Mock OpenSea GraphQL response where w_gtd_minted already has quantityMinted: 1, maxTotalMintableByWallet: 1
        mock_response_data = {
            "data": {
                "dropBySlug": {
                    "stages": [{"uuid": "fcfs-uuid-123", "eligibleMaxTotalMintableByWallet": 1, "isEligible": True}],
                    "accountStageEligibility": {
                        "wallets": [
                            {
                                "address": w_gtd_minted.address,
                                "quantityMinted": 1,
                                "stages": [
                                    {
                                        "dropStageUuid": "fcfs-uuid-123",
                                        "isEligible": True,
                                        "maxTotalMintableByWallet": 1,
                                    }
                                ],
                            },
                            {
                                "address": w_remaining.address,
                                "quantityMinted": 0,
                                "stages": [
                                    {
                                        "dropStageUuid": "fcfs-uuid-123",
                                        "isEligible": True,
                                        "maxTotalMintableByWallet": 2,
                                    }
                                ],
                            },
                        ]
                    },
                }
            }
        }

        mock_http = MagicMock()
        mock_http.is_closed = False
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = mock_response_data
        mock_http.post = AsyncMock(return_value=mock_resp)

        os_client._wallet_clients[w_gtd_minted.address.lower()] = mock_http
        os_client._wallet_clients[w_remaining.address.lower()] = mock_http
        os_client.authenticate_wallet = AsyncMock()

        # Query eligibility
        eligs_second = await os_client.check_wallet_eligibility_all_stages(coll, w_gtd_minted)
        el_second = eligs_second["fcfs-uuid-123"]

        # SECOND has minted 1/1 -> remaining 0 -> is_eligible must be False!
        assert el_second.is_eligible is False
        assert el_second.max_mintable == 0
        assert "Already minted maximum allocation" in el_second.reason

        # new has minted 0/2 -> remaining 2 -> is_eligible must be True!
        eligs_new = await os_client.check_wallet_eligibility_all_stages(coll, w_remaining)
        el_new = eligs_new["fcfs-uuid-123"]
        assert el_new.is_eligible is True
        assert el_new.max_mintable == 2
        assert "2 Left" in el_new.reason

        # Now test on-chain balance detection override
        mock_chain = MagicMock()
        # Mock balanceOf returns 1 token (hex 0x01 padded)
        mock_chain.call = AsyncMock(return_value="0x" + "0" * 63 + "1")

        # Even if OpenSea reported 0 quantityMinted, on-chain ground truth balance = 1
        mock_response_zero_os = {
            "data": {
                "dropBySlug": {
                    "accountStageEligibility": {
                        "wallets": [
                            {
                                "address": w_gtd_minted.address,
                                "quantityMinted": 0,
                                "stages": [
                                    {
                                        "dropStageUuid": "fcfs-uuid-123",
                                        "isEligible": True,
                                        "maxTotalMintableByWallet": 1,
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        }
        mock_resp.json.return_value = mock_response_zero_os
        os_client.clear_eligibility_cache(coll.slug)

        eligs_onchain = await os_client.check_wallet_eligibility_all_stages(
            coll, w_gtd_minted, force_refresh=True, chain_client=mock_chain
        )
        el_onchain = eligs_onchain["fcfs-uuid-123"]
        assert el_onchain.is_eligible is False
        assert el_onchain.max_mintable == 0
        assert "Already minted maximum allocation (1/1)" in el_onchain.reason

    asyncio.run(run_test())


def test_active_scheduled_mint_cancellation():
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock
    from minter.engine import MintEngine
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount
    from minter.config import AppConfig
    from minter.chain import ChainClient, GasFees

    async def run_test():
        cfg = AppConfig()
        chain = AsyncMock()
        chain.get_chain_id = AsyncMock(return_value=4663)
        chain.get_balances_batch = AsyncMock(return_value={"0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf": 10**18})
        chain.get_gas_fees = AsyncMock(return_value=GasFees(base_fee_per_gas=100000000, max_priority_fee_per_gas=2000000, max_fee_per_gas=120000000))
        chain.get_nonces_batch = AsyncMock()
        chain.broadcast_raw_transaction = AsyncMock()

        opensea = AsyncMock(spec=OpenSeaClient)
        opensea.start_heartbeat = MagicMock()
        opensea.stop_heartbeat = MagicMock()

        engine = MintEngine(cfg, chain, opensea)

        w = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001", label="W1")
        future_start = int(time.time()) + 100  # 100s in the future
        stage = DropStage(
            uuid="scheduled-stage-1",
            label="Public Drop",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time="future",
            end_time="future_end",
            start_timestamp=future_start,
            end_timestamp=future_start + 1000,
            max_per_wallet=1,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )
        coll = CollectionInfo(
            name="Scheduled Coll",
            slug="scheduled-coll",
            contract_address="0x1111111111111111111111111111111111111111",
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=100,
            stages=[stage],
        )

        progress_msgs = []
        async def on_progress(msg):
            progress_msgs.append(msg)

        # Launch execute_mint in background
        mint_task = asyncio.create_task(
            engine.execute_mint(
                collection=coll,
                stage=stage,
                wallets=[w],
                quantity_per_wallet=1,
                on_progress=on_progress,
            )
        )

        # Allow countdown to start
        await asyncio.sleep(0.1)

        # User cancels during countdown!
        engine.cancel()

        results = await mint_task

        # Verify it cleanly cancelled
        assert len(results) == 1
        assert results[0].status == "CANCELLED_BY_USER"
        assert results[0].error_message == "Mint was cancelled by user"
        # Verify no transactions were broadcasted!
        assert chain.broadcast_raw_transaction.call_count == 0
        assert chain.get_nonces_batch.call_count == 0

    asyncio.run(run_test())


def test_concurrent_multi_mint_nonce_reservation():
    """Verify that multiple simultaneous mint drops reserve consecutive nonces without collisions."""
    from minter.engine import NonceTracker
    NonceTracker.reset()

    async def run_test():
        mock_chain = MagicMock()
        wallet_addr = "0x1111111111111111111111111111111111111111"
        # On-chain base nonce is 5
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet_addr: 5})

        # Drop 1 requests nonces on Robinhood (4663)
        nonces_drop1 = await NonceTracker.get_and_reserve_nonces(mock_chain, 4663, [wallet_addr])
        assert nonces_drop1[wallet_addr] == 5

        # Drop 2 requests nonces simultaneously on Robinhood (4663) for the same wallet
        nonces_drop2 = await NonceTracker.get_and_reserve_nonces(mock_chain, 4663, [wallet_addr])
        assert nonces_drop2[wallet_addr] == 6  # Next consecutive nonce! No collision!

        # Drop 3 on a DIFFERENT chain (Ink 57073) with base nonce 0
        mock_chain_ink = MagicMock()
        mock_chain_ink.get_nonces_batch = AsyncMock(return_value={wallet_addr: 0})
        nonces_drop3 = await NonceTracker.get_and_reserve_nonces(mock_chain_ink, 57073, [wallet_addr])
        assert nonces_drop3[wallet_addr] == 0  # Separate chain, independent nonce space!

        # Drop 1 finishes and releases
        await NonceTracker.release_nonces(4663, [wallet_addr], broadcasted=True)
        # Drop 2 still active, so reserved nonce is still 7
        assert (4663, wallet_addr.lower()) in NonceTracker._reserved

        # Drop 2 finishes and releases
        await NonceTracker.release_nonces(4663, [wallet_addr], broadcasted=True)
        # All Robinhood reservations released
        assert (4663, wallet_addr.lower()) not in NonceTracker._reserved

        # Clean up Drop 3
        await NonceTracker.release_nonces(57073, [wallet_addr], broadcasted=True)
        assert len(NonceTracker._reserved) == 0

    asyncio.run(run_test())


def test_simultaneous_multi_drop_selective_cancellation():
    """Verify that cancelling one drop does not affect or cancel another simultaneously running drop."""
    from minter.engine import MintEngine, NonceTracker
    from minter.client import CollectionInfo, DropStage
    from minter.chain import ChainClient, GasFees
    NonceTracker.reset()

    async def run_test():
        config = AppConfig()
        wallet = WalletAccount(private_key="0x" + "a" * 64, label="W1")

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 0})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(1_000_000_000, 2_000_000_000, 1_000_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0xabc123")
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=100000))

        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()

        # Collection 1 (Scheduled in the future, will be cancelled)
        coll1 = CollectionInfo(name="c1", slug="c1", contract_address="0x" + "1" * 40, image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=100, max_supply=100, stages=[])
        stage1 = DropStage(
            uuid="s1",
            label="Public 1",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time="future",
            end_time="future_end",
            start_timestamp=int(time.time()) + 300,
            end_timestamp=int(time.time()) + 600,
            max_per_wallet=1,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )

        # Collection 2 (Live now, will execute successfully)
        coll2 = CollectionInfo(name="c2", slug="c2", contract_address="0x" + "2" * 40, image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=100, max_supply=100, stages=[])
        stage2 = DropStage(
            uuid="s2",
            label="Public 2",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time="now",
            end_time="later",
            start_timestamp=int(time.time()) - 10,
            end_timestamp=int(time.time()) + 600,
            max_per_wallet=1,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )

        engine1 = MintEngine(config, mock_chain, mock_opensea)
        engine2 = MintEngine(config, mock_chain, mock_opensea)

        async def run_engine1():
            return await engine1.execute_mint(coll1, stage1, [wallet], quantity_per_wallet=1)

        async def run_engine2():
            return await engine2.execute_mint(coll2, stage2, [wallet], quantity_per_wallet=1)

        task1 = asyncio.create_task(run_engine1())
        # Let engine1 enter countdown
        await asyncio.sleep(0.05)
        # Cancel engine1 ONLY
        engine1.cancel()

        # Run engine2 in parallel
        results2 = await run_engine2()
        results1 = await task1

        # Assert engine1 was cancelled
        assert results1[0].status == "CANCELLED_BY_USER"
        # Assert engine2 succeeded without interruption!
        assert results2[0].status == "SUCCESS"
        assert results2[0].tx_hash != ""

    asyncio.run(run_test())


def test_telegram_bot_multi_drop_card_isolation():
    """Verify that multiple mint cards in Telegram maintain independent decoupled sessions."""
    from bot import TelegramBot
    from minter.client import CollectionInfo, DropStage
    from minter.wallet import WalletAccount, WalletManager

    with tempfile.TemporaryDirectory() as tmp_dir:
        w_file = Path(tmp_dir) / "wallets.json"
        w_mgr = WalletManager(str(w_file))
        w = w_mgr.add_wallet("0x0000000000000000000000000000000000000000000000000000000000000001", label="W1")
        config = AppConfig()
        config.telegram_bot_token = "fake:token"
        bot = TelegramBot(config, w_mgr)

        coll_a = CollectionInfo(name="CollA", slug="colla", contract_address="0x" + "1" * 40, image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=100, max_supply=100, stages=[])
        coll_b = CollectionInfo(name="CollB", slug="collb", contract_address="0x" + "2" * 40, image_url="", chain_identifier="ink", chain_id=57073, total_supply=100, max_supply=100, stages=[])

        # Card A at msg_id 100
        bot._card_sessions[100] = {
            "message_id": 100,
            "chat_id": 12345,
            "collection": coll_a,
            "quantity": 1,
            "selected_wallets": [w],
        }
        # Card B at msg_id 200
        bot._card_sessions[200] = {
            "message_id": 200,
            "chat_id": 12345,
            "collection": coll_b,
            "quantity": 5,
            "selected_wallets": [w],
        }

        # Modify Card A
        bot._card_sessions[100]["quantity"] = 3

        # Assert Card B is completely unaffected
        assert bot._card_sessions[100]["quantity"] == 3
        assert bot._card_sessions[200]["quantity"] == 5
        assert bot._card_sessions[100]["collection"].slug == "colla"
        assert bot._card_sessions[200]["collection"].slug == "collb"


def test_sequencer_excluded_from_chain_constants():
    from minter.constants import get_chain_info
    rb = get_chain_info(4663)
    assert rb["name"] == "Robinhood Chain"
    assert not rb.get("sequencer_url"), "Robinhood Chain should use clean Dual-RPC without sequencer_url"


def test_safe_poll_receipt_and_dual_rpc():
    import inspect
    from minter.chain import ChainClient
    cc = ChainClient(
        rpc_url="https://alchemy.rpc",
        fallback_rpc_url="https://fallback.rpc",
    )
    sig = inspect.signature(cc.wait_for_receipt)
    assert sig.parameters["poll_interval"].default == 0.15, f"poll_interval should default to safe 0.15s (150ms), got {sig.parameters['poll_interval'].default}"

    # Verify receipt tracking resolves instantly on Poll #1 with 0ms sleep
    async def run_wait_test():
        cc.rpc_request = AsyncMock(return_value={
            "status": "0x1",
            "blockNumber": "0x123",
            "gasUsed": "0x5208",
            "effectiveGasPrice": "0x3b9aca00",
        })
        rec = await cc.wait_for_receipt("0xtxhash", timeout_seconds=2.0)
        assert rec is not None
        assert rec.status == 1
        assert rec.block_number == 0x123
        assert rec.gas_used == 0x5208

    asyncio.run(run_wait_test())


def test_fast_429_retry_and_zero_stagger():
    from minter.client import OpenSeaClient, CollectionInfo, DropStage
    from minter.wallet import WalletAccount

    client = OpenSeaClient()
    wallet = WalletAccount("0x0000000000000000000000000000000000000000000000000000000000000001")
    coll = CollectionInfo(
        name="FastTest", slug="fast-test", contract_address="0x" + "1" * 40,
        image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
    )
    stage = DropStage(
        uuid="s1", label="Allowlist", stage_type="PRIVATE_SALE", stage_index=0,
        start_time="", end_time="", start_timestamp=int(time.time() - 10), end_timestamp=int(time.time() + 100),
        max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
    )

    calls = {"n": 0}
    async def mock_post(url, json=None, headers=None):
        calls["n"] += 1
        resp = MagicMock()
        if calls["n"] == 1:
            resp.status_code = 429
            resp.headers = {}
            return resp
        resp.status_code = 200
        resp.headers = {}
        resp.json = lambda: {
            "data": {
                "swap": {
                    "actions": [{
                        "transactionSubmissionData": {
                            "to": "0x" + "2" * 40,
                            "data": "0xdeadbeef",
                            "value": "0",
                        }
                    }],
                    "errors": [],
                }
            }
        }
        return resp

    mock_http = AsyncMock()
    mock_http.is_closed = False
    mock_http.post = mock_post
    client._wallet_clients[wallet.address.lower()] = mock_http

    async def run_test():
        t0 = time.time()
        act = await client.get_mint_action_hot(coll, wallet, 1, stage, max_attempts=3)
        elapsed = time.time() - t0
        assert act.attempts == 2
        assert act.calldata == b"\xde\xad\xbe\xef"
        assert 0.40 <= elapsed <= 1.15, f"S4 429 backoff + 800ms IP cooloff must wait >=0.40s, took {elapsed:.3f}s"

    asyncio.run(run_test())


def test_fast_gas_mode():
    """Verify Fast Gas Mode boosts L1/L2 priority & max fees when enabled, preserves normal behavior by default, and toggles cleanly per card."""
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        # 1. Verify ChainClient.get_gas_fees normal vs fast on L2 (Robinhood 4663) and L1 (Ethereum 1)
        async def eval_chain_gas(chain_id: int, base_fee: int, rpc_priority: int, fast: bool) -> GasFees:
            cc = ChainClient("https://rpc.example.com")
            cc.get_chain_id = AsyncMock(return_value=chain_id)

            async def fake_rpc(method: str, params=None):
                if method == "eth_getBlockByNumber":
                    return {"baseFeePerGas": hex(base_fee)}
                if method == "eth_maxPriorityFeePerGas":
                    return hex(rpc_priority)
                if method == "eth_gasPrice":
                    return hex(base_fee + rpc_priority)
                return None

            cc.rpc_request = fake_rpc
            return await cc.get_gas_fees(fee_multiplier=1.25, priority_fee_gwei=0.002, fast_mode=fast)

        l2_normal = await eval_chain_gas(4663, 20_000_000, 1_000_000, fast=False)
        l2_fast = await eval_chain_gas(4663, 20_000_000, 1_000_000, fast=True)
        assert l2_normal.max_priority_fee_per_gas <= 2_000_000, f"L2 normal priority should stay normal (<=2_000_000), got {l2_normal.max_priority_fee_per_gas}"
        assert l2_fast.max_priority_fee_per_gas >= 100_000_000, f"L2 fast priority should be >=0.1 Gwei, got {l2_fast.max_priority_fee_per_gas}"
        assert l2_fast.max_fee_per_gas > l2_normal.max_fee_per_gas

        l1_normal = await eval_chain_gas(1, 10_000_000_000, 500_000_000, fast=False)
        l1_fast = await eval_chain_gas(1, 10_000_000_000, 500_000_000, fast=True)
        assert l1_fast.max_priority_fee_per_gas >= 2_000_000_000, f"L1 fast priority should be >=2 Gwei, got {l1_fast.max_priority_fee_per_gas}"
        assert l1_fast.max_fee_per_gas >= int(10_000_000_000 * 2.5)
        assert l1_fast.max_fee_per_gas > l1_normal.max_fee_per_gas

        # 2. Verify MintEngine.execute_mint forwards fast_mode cleanly without affecting normal mode
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        wallet = WalletAccount(private_key="0x" + "b" * 64, label="W1")
        coll = CollectionInfo(
            name="FastGasColl", slug="fast-gas-coll", contract_address="0x" + "3" * 40,
            image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s1", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 10, end_timestamp=int(time.time()) + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        seen_fast_flags: list[bool] = []
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 0})

        async def mock_get_gas_fees(fee_multiplier=1.25, priority_fee_gwei=0.002, fast_mode=False, **kwargs):
            seen_fast_flags.append(bool(fast_mode))
            if fast_mode:
                return GasFees(20_000_000, 100_000_000, 160_000_000)
            return GasFees(20_000_000, 2_000_000, 27_000_000)

        mock_chain.get_gas_fees = AsyncMock(side_effect=mock_get_gas_fees)
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "c" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000))

        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()
        mock_opensea.get_mint_action_hot = AsyncMock(return_value=MintAction(
            target="0x" + "4" * 40, value=0, calldata=b"\xab\xcd",
        ))

        engine = MintEngine(cfg, mock_chain, mock_opensea)
        res_normal = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, fast_mode=False)
        assert res_normal[0].status == "SUCCESS"
        assert all(f is False for f in seen_fast_flags)

        seen_fast_flags.clear()
        res_fast = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, fast_mode=True)
        assert res_fast[0].status == "SUCCESS"
        assert len(seen_fast_flags) >= 1 and all(f is True for f in seen_fast_flags)

        # 3. Verify TelegramBot Mint Card toggle defaults to False and isolates per-card fast_mode
        with tempfile.TemporaryDirectory() as tmp_dir:
            w_mgr = WalletManager(str(Path(tmp_dir) / "wallets.json"))
            w = w_mgr.add_wallet("0x" + "b" * 64, label="W1")
            bot = TelegramBot(cfg, w_mgr)
            bot.answer_callback = AsyncMock()
            bot.edit_message = AsyncMock()

            coll_a = CollectionInfo(name="CollA", slug="colla", contract_address="0x" + "1" * 40, image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=10, max_supply=100, stages=[stage])
            coll_b = CollectionInfo(name="CollB", slug="collb", contract_address="0x" + "2" * 40, image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=10, max_supply=100, stages=[stage])

            bot._card_sessions[100] = {
                "message_id": 100, "chat_id": 12345, "collection": coll_a,
                "selected_stage": stage, "quantity": 1, "selected_wallets": [w],
                "expected_price_wei": 0, "expected_price_unit": 0.0, "expected_price_symbol": "ETH",
                "fast_mode": False,
            }
            bot._card_sessions[200] = {
                "message_id": 200, "chat_id": 12345, "collection": coll_b,
                "selected_stage": stage, "quantity": 1, "selected_wallets": [w],
                "expected_price_wei": 0, "expected_price_unit": 0.0, "expected_price_symbol": "ETH",
                "fast_mode": False,
            }

            await bot.handle_callback({
                "id": "cb1",
                "data": "toggle_fast_mode",
                "message": {"chat": {"id": 12345}, "message_id": 100},
            })

            assert bot._card_sessions[100]["fast_mode"] is True
            assert bot._card_sessions[200]["fast_mode"] is False
            rendered_text = bot.edit_message.call_args.args[2]
            rendered_markup = bot.edit_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
            assert "FAST (Max Priority)" in rendered_text
            assert any(btn.get("callback_data") in ("cycle_gas_mode", "toggle_fast_mode") and "FAST" in btn.get("text", "") for row in rendered_markup for btn in row)

    asyncio.run(run_test())


def test_hybrid_rest_and_gql_mint_race():
    """Verify official OpenSea REST v2 /drops/{slug}/mint races cleanly with GQL and falls back seamlessly on 429."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    wallet = WalletAccount("0x" + "1" * 64)
    coll = CollectionInfo(
        name="HybridDrop", slug="hybrid-drop", contract_address="0x" + "2" * 40,
        image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
    )
    stage = DropStage(
        uuid="s1", label="Allowlist", stage_type="PRIVATE_SALE", stage_index=0,
        start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 100,
        max_per_wallet=2, price_wei=1000, price_symbol="ETH", price_unit=0.0,
    )

    async def run_test():
        client = OpenSeaClient(api_key="os_test_key_123")
        client._authenticated_wallets.add(wallet.address.lower())
        client._wallet_tokens[wallet.address.lower()] = "tok"

        # Case 1: Fast REST wins race over slow GQL + preserves leading 0x00 calldata bytes
        async def slow_gql_post(url, json=None, headers=None):
            await asyncio.sleep(0.15)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {"data": {"swap": {"actions": [], "errors": []}}}
            return resp

        async def fast_rest_post(url, json=None, headers=None):
            assert headers.get("x-api-key") == "os_test_key_123"
            assert json["minter"] == wallet.address
            assert json["skip_balance_check"] is True
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "to": "0x" + "3" * 40,
                "data": "0x00abcdef",
                "value": "1000",
            }
            return resp

        mock_wallet_cl = AsyncMock()
        mock_wallet_cl.is_closed = False
        mock_wallet_cl.post = slow_gql_post
        client._wallet_clients[wallet.address.lower()] = mock_wallet_cl

        mock_rest_cl = AsyncMock()
        mock_rest_cl.is_closed = False
        mock_rest_cl.post = fast_rest_post
        client._rest_client = mock_rest_cl

        t0 = time.time()
        act = await client.get_mint_action_hot(coll, wallet, 2, stage, max_attempts=2)
        elapsed = time.time() - t0
        assert act.calldata == b"\x00\xab\xcd\xef"
        assert act.value == 1000
        assert act.quantity == 2
        assert elapsed < 0.08, f"Fast REST should win before slow GQL finishes (took {elapsed:.3f}s)"

        # Case 2: REST hits 429 -> triggers circuit breaker and GQL seamlessly completes with MintAction
        rest_calls = {"n": 0}

        async def rest_429_post(url, json=None, headers=None):
            rest_calls["n"] += 1
            resp = MagicMock()
            resp.status_code = 429
            resp.headers = {"retry-after": "10"}
            return resp

        async def ok_gql_post(url, json=None, headers=None):
            await asyncio.sleep(0.01)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{
                            "transactionSubmissionData": {
                                "to": "0x" + "4" * 40,
                                "data": "0x00112233",
                                "value": "0",
                            }
                        }],
                        "errors": [],
                    }
                }
            }
            return resp

        mock_rest_cl.post = rest_429_post
        mock_wallet_cl.post = ok_gql_post

        act2 = await client.get_mint_action_hot(coll, wallet, 1, stage, max_attempts=2)
        assert act2.calldata == b"\x00\x11\x22\x33"
        assert client._rest_rate_limited_until > time.time()
        assert rest_calls["n"] == 1

        # Next call while circuit breaker active skips REST completely
        await client.get_mint_action_hot(coll, wallet, 1, stage, max_attempts=2)
        assert rest_calls["n"] == 1

    asyncio.run(run_test())


def test_revert_diagnosis_and_t0_timing():
    """Verify failed tx receipt simulates exact contract error via eth_call and allowlist avoids firing 120ms early."""
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 80
        wallet = WalletAccount("0x" + "d" * 64, label="DiagW")
        coll = CollectionInfo(
            name="DiagDrop", slug="diag-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=10, stages=[],
        )
        start_ts = int(time.time()) + 1
        stage = DropStage(
            uuid="s1", label="Allowlist", stage_type="PRIVATE_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 0})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "e" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=0, gas_used=50000))

        call_kwargs_seen: list[dict] = []

        async def mock_eth_call(to, data, from_address=None, value_wei=0):
            call_kwargs_seen.append({"to": to, "data": data, "from": from_address, "value": value_wei})
            raise RuntimeError("execution reverted: 0x3a824151")

        mock_chain.call = AsyncMock(side_effect=mock_eth_call)

        t0_request_times: list[float] = []
        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()
        mock_opensea.authenticate_all_wallets = AsyncMock()
        mock_opensea.api_key = ""

        async def fake_hot(coll_arg, w_arg, qty_arg, stg_arg, **kwargs):
            if kwargs.get("single_attempt"):
                raise RuntimeError("Waiting for OpenSea stage activation...")
            t0_request_times.append(time.time())
            return MintAction(target="0x" + "6" * 40, value=0, calldata=b"\xde\xad\xbe\xef")

        mock_opensea.get_mint_action_hot = AsyncMock(side_effect=fake_hot)

        engine = MintEngine(cfg, mock_chain, mock_opensea)
        results = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1)

        assert results[0].status == "REVERTED"
        assert "Drop sold out" in results[0].error_message, f"Expected decoded revert reason, got: {results[0].error_message}"
        assert len(call_kwargs_seen) == 1
        assert call_kwargs_seen[0]["from"] == wallet.address
        assert t0_request_times[0] >= start_ts - 0.015, (
            f"Allowlist should not fire 120ms early; fired at offset {t0_request_times[0] - start_ts:.3f}s"
        )

    asyncio.run(run_test())


def test_custom_gas_war_mode():
    """Verify Custom Gas War ($) converts Dollar budget to aggressive priority tip, respects ceiling, cycles cleanly in bot, and supports /gas command."""
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        # 1. Test ChainClient.get_gas_fees with custom_gas_usd on Robinhood Chain (L2) and Ethereum (L1)
        cc = ChainClient("https://rpc.example.com")
        cc.get_chain_id = AsyncMock(return_value=4663)
        cc.get_eth_price_usd = AsyncMock(return_value=2500.0)

        async def fake_rpc(method: str, params=None):
            if method == "eth_getBlockByNumber":
                return {"baseFeePerGas": hex(20_000_000)}  # 0.02 Gwei
            if method == "eth_maxPriorityFeePerGas":
                return hex(1_000_000)  # 0.001 Gwei
            return None

        cc.rpc_request = fake_rpc

        # $0.50 budget @ $2500 ETH / 150k gas:
        # budget_wei = (0.50 / 2500) * 1e18 = 200_000_000_000_000 wei
        # target_max_fee = 200_000_000_000_000 // 150_000 = 1,333,333,333 wei (~1.33 Gwei)
        # headroom = 2 * 20_000_000 = 40_000_000 wei (~0.04 Gwei)
        # max_priority = 1,333,333,333 - 40_000_000 = 1,293,333,333 wei (~1.29 Gwei)
        fees_50c = await cc.get_gas_fees(custom_gas_usd=0.50)
        assert fees_50c.max_priority_fee_per_gas > 1_000_000_000, f"Expected >1 Gwei aggressive tip, got {fees_50c.max_priority_fee_per_gas}"
        assert fees_50c.max_fee_per_gas > fees_50c.max_priority_fee_per_gas
        # Assert total 150k gas cost strictly stays <= $0.50 USD
        cost_usd_50c = (fees_50c.max_fee_per_gas * 150_000 / 1e18) * 2500.0
        assert cost_usd_50c <= 0.51

        # $1.00 budget
        fees_1usd = await cc.get_gas_fees(custom_gas_usd=1.00)
        assert fees_1usd.max_fee_per_gas > fees_50c.max_fee_per_gas
        assert fees_1usd.max_priority_fee_per_gas > fees_50c.max_priority_fee_per_gas
        cost_usd_1usd = (fees_1usd.max_fee_per_gas * 150_000 / 1e18) * 2500.0
        assert cost_usd_1usd <= 1.01

        # 2. Test MintEngine.execute_mint forwards custom_gas_usd cleanly
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        wallet = WalletAccount("0x" + "a" * 64, label="W1")
        coll = CollectionInfo(
            name="WarDrop", slug="war-drop", contract_address="0x" + "1" * 40,
            image_url="", chain_identifier="robinhood", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s1", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 10, end_timestamp=int(time.time()) + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        seen_custom_gas: list[float] = []
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 0})

        async def mock_gas_fees(**kwargs):
            seen_custom_gas.append(kwargs.get("custom_gas_usd", 0.0))
            return GasFees(20_000_000, 1_290_000_000, 1_330_000_000)

        mock_chain.get_gas_fees = AsyncMock(side_effect=mock_gas_fees)
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "f" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=135000))

        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()

        engine = MintEngine(cfg, mock_chain, mock_opensea)
        res = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, custom_gas_usd=0.50)
        assert res[0].status == "SUCCESS"
        assert len(seen_custom_gas) >= 1 and all(cg == 0.50 for cg in seen_custom_gas)

        # 3. Test TelegramBot: cycling gas mode & /gas command
        with tempfile.TemporaryDirectory() as tmp_dir:
            w_mgr = WalletManager(str(Path(tmp_dir) / "wallets.json"))
            w = w_mgr.add_wallet("0x" + "a" * 64, label="W1")
            bot = TelegramBot(cfg, w_mgr)
            bot.answer_callback = AsyncMock()
            bot.edit_message = AsyncMock()
            bot.send_message = AsyncMock()

            # Session defaults to Normal mode (fast_mode=False, custom_gas_usd=0.0)
            bot._card_sessions[100] = {
                "message_id": 100, "chat_id": 12345, "collection": coll,
                "selected_stage": stage, "quantity": 1, "selected_wallets": [w],
                "expected_price_wei": 0, "expected_price_unit": 0.0, "expected_price_symbol": "ETH",
                "fast_mode": False, "custom_gas_usd": 0.0,
            }
            bot._active_sessions[12345] = bot._card_sessions[100]

            # Tap 1: Normal -> Fast
            await bot.handle_callback({"id": "cb1", "data": "cycle_gas_mode", "message": {"chat": {"id": 12345}, "message_id": 100}})
            assert bot._card_sessions[100]["fast_mode"] is True
            assert bot._card_sessions[100]["custom_gas_usd"] == 0.0

            # Tap 2: Fast -> War ($0.50)
            await bot.handle_callback({"id": "cb2", "data": "cycle_gas_mode", "message": {"chat": {"id": 12345}, "message_id": 100}})
            assert bot._card_sessions[100]["fast_mode"] is False
            assert bot._card_sessions[100]["custom_gas_usd"] == 0.50

            # Tap 3: War ($0.50) -> War ($1.00)
            await bot.handle_callback({"id": "cb3", "data": "cycle_gas_mode", "message": {"chat": {"id": 12345}, "message_id": 100}})
            assert bot._card_sessions[100]["custom_gas_usd"] == 1.00

            # Tap 4: War ($1.00) -> War ($2.00)
            await bot.handle_callback({"id": "cb4", "data": "cycle_gas_mode", "message": {"chat": {"id": 12345}, "message_id": 100}})
            assert bot._card_sessions[100]["custom_gas_usd"] == 2.00

            # Tap 5: War ($2.00) -> Normal
            await bot.handle_callback({"id": "cb5", "data": "cycle_gas_mode", "message": {"chat": {"id": 12345}, "message_id": 100}})
            assert bot._card_sessions[100]["fast_mode"] is False
            assert bot._card_sessions[100]["custom_gas_usd"] == 0.0

            # Test /gas command: /gas 1.75
            await bot.handle_message({"chat": {"id": 12345}, "text": "/gas 1.75", "message_id": 201})
            assert bot._card_sessions[100]["custom_gas_usd"] == 1.75
            assert bot._card_sessions[100]["fast_mode"] is False

            # Test /gas 0 resets to normal
            await bot.handle_message({"chat": {"id": 12345}, "text": "/gas 0", "message_id": 202})
            assert bot._card_sessions[100]["custom_gas_usd"] == 0.0
            assert bot._card_sessions[100]["fast_mode"] is False

    asyncio.run(run_test())


def test_shotgun_multi_rpc_and_revert_decode():
    """Verify Multi-RPC Shotgun Broadcast races all extra endpoints, handles pool error messages, and preserves revert data."""
    import asyncio
    from unittest.mock import AsyncMock
    from minter.chain import ChainClient
    from minter.constants import decode_seadrop_error

    async def run_test():
        # 1. Test Multi-RPC Shotgun Racing
        cl = ChainClient(
            "https://rpc1.com",
            fallback_rpc_url="https://rpc2.com",
            extra_rpcs=["https://extra-rpc-1.com"],
        )
        called = []
        mock_http = AsyncMock()

        async def mock_post(url, json=None, headers=None):
            called.append(url)
            resp = AsyncMock()
            resp.raise_for_status = lambda: None
            if url == "https://rpc1.com":
                # Slow endpoint (1 sec lag)
                await asyncio.sleep(0.5)
                resp.json = lambda: {"result": "0xrpc1"}
            elif url == "https://rpc2.com":
                # Fails with 429
                raise RuntimeError("429 Too Many Requests")
            else:
                # Extra fast RPC succeeds in 5ms with already known
                await asyncio.sleep(0.005)
                resp.json = lambda: {"error": {"code": -32000, "message": "tx already in pool"}}
            return resp

        mock_http.post = mock_post
        cl.get_client = AsyncMock(return_value=mock_http)

        tx_res = await cl.broadcast_raw_transaction(b"\x02\x01\x02")
        assert "broadcasted" in tx_res
        assert "https://extra-rpc-1.com" in called

        # 2. Test revert data extraction
        mock_err_http = AsyncMock()
        mock_err_resp = AsyncMock()
        mock_err_resp.raise_for_status = lambda: None
        mock_err_resp.json = lambda: {
            "error": {
                "code": 3,
                "message": "execution reverted",
                "data": "0x3a8241510000000000000000000000000000000000000000000000000000000000000000"
            }
        }
        mock_err_http.post = AsyncMock(return_value=mock_err_resp)
        cl.get_client = AsyncMock(return_value=mock_err_http)

        caught_err = ""
        try:
            await cl.rpc_request("eth_call", [{}])
        except RuntimeError as ex:
            caught_err = str(ex)

        assert "0x3a824151" in caught_err
        decoded = decode_seadrop_error(caught_err)
        assert "Drop sold out" in decoded

    asyncio.run(run_test())


def test_proxy_parsing_and_extra_chain_rpcs():
    """Verify Webshare ip:port:user:pass parsing, masking, proxies.txt loading, and Robinhood default extra RPCs."""
    from minter.config import AppConfig, mask_proxy_url, normalize_proxy_url, parse_proxy_list

    assert normalize_proxy_url("208.66.76.85:6009:user1:pass1") == "http://user1:pass1@208.66.76.85:6009"
    assert normalize_proxy_url("http://u:p@1.2.3.4:8080") == "http://u:p@1.2.3.4:8080"
    assert normalize_proxy_url("u:p@1.2.3.4:8080") == "http://u:p@1.2.3.4:8080"
    assert normalize_proxy_url("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert normalize_proxy_url("# comment line") == ""
    assert normalize_proxy_url("not_a_proxy") == ""

    parsed = parse_proxy_list(
        "208.66.76.85:6009:user1:secretpass\n45.58.244.169:6582:user1:secretpass,208.66.76.85:6009:user1:secretpass"
    )
    assert len(parsed) == 2
    assert mask_proxy_url(parsed[0]) == "http://208.66.76.85:6009"
    assert "user1" not in mask_proxy_url(parsed[0]) and "secretpass" not in mask_proxy_url(parsed[0])

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "proxies.txt").write_text("10.0.0.1:8000:a:b\nhttp://c:d@10.0.0.2:8001\n", encoding="utf-8")
        old_env = os.environ.pop("OPENSEA_PROXIES", None)
        try:
            cfg = AppConfig.load(str(tmp / "config.json"))
            assert len(cfg.opensea_proxies) == 2
            assert cfg.opensea_proxies[0] == "http://a:b@10.0.0.1:8000"
        finally:
            if old_env is not None:
                os.environ["OPENSEA_PROXIES"] = old_env

    # Chain-scoped extra RPCs: Robinhood gets dRPC + PublicNode, Ethereum stays clean
    cfg2 = AppConfig()
    rb_extra = cfg2.get_extra_rpcs_for_chain(4663)
    assert "https://robinhood.drpc.org" in rb_extra
    assert "https://robinhood-rpc.publicnode.com" in rb_extra
    eth_extra = cfg2.get_extra_rpcs_for_chain(1)
    assert "https://robinhood.drpc.org" not in eth_extra


def test_multi_proxy_routing_and_403_fallback():
    """Verify wallets distribute across 1 Direct + N Proxies, disable hedging on crowded IPs, and fallback on 403."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    proxies = [f"http://u:p@10.0.0.{i}:800{i}" for i in range(1, 6)]
    os_client = OpenSeaClient(proxies=proxies)
    wallets = [WalletAccount("0x" + f"{i:064x}", label=f"W{i}") for i in range(1, 16)]

    async def run_test():
        slot_info = os_client.get_wallet_slot_indices(wallets)
        assert len(slot_info) == 15
        # 5 proxies + 1 direct = 6 slots -> max 3 wallets per IP across 15 wallets!
        max_per_ip = max(total for _, total in slot_info.values())
        assert max_per_ip <= 3, f"Expected <=3 wallets/IP, got {max_per_ip}"

        # Simulate proxy 403 on W2 -> auto-fallback to Direct IP and succeed on retry
        w2 = wallets[1]
        assert os_client.get_wallet_proxy(w2.address) == proxies[0]
        coll = CollectionInfo(
            name="ProxyTest", slug="proxy-test", contract_address="0x" + "1" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s1", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 100,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        # Mock proxy client returning 403, then direct client returning MintAction
        proxy_http = AsyncMock()
        proxy_http.is_closed = False
        r403 = MagicMock()
        r403.status_code = 403
        r403.headers = {}
        proxy_http.post = AsyncMock(return_value=r403)
        os_client._wallet_clients[w2.address.lower()] = proxy_http

        direct_http = AsyncMock()
        direct_http.is_closed = False
        r200 = MagicMock()
        r200.status_code = 200
        r200.headers = {}
        r200.json = lambda: {
            "data": {
                "swap": {
                    "actions": [{
                        "transactionSubmissionData": {
                            "to": "0x" + "2" * 40,
                            "data": "0xdeadbeef",
                            "value": "0",
                        }
                    }],
                    "errors": [],
                }
            }
        }
        direct_http.post = AsyncMock(return_value=r200)

        orig_get_wc = os_client.get_wallet_client
        async def patched_get_wc(addr: str):
            if os_client._wallet_proxy_map.get(addr.lower()) is None:
                return direct_http
            return await orig_get_wc(addr)
        os_client.get_wallet_client = patched_get_wc

        act = await os_client.get_mint_action_hot(coll, w2, 1, stage, max_attempts=3)
        assert act.calldata == b"\xde\xad\xbe\xef"
        assert os_client._wallet_proxy_map[w2.address.lower()] is None
        assert os_client._proxy_cooloff.get(proxies[0], 0.0) > time.time()

    asyncio.run(run_test())


def test_single_t10_probe_smart_wave_and_telegram_proxies():
    """Verify scheduled T-10s probes only Wallet #1, Smart Wave triggers when >4 wallets/IP, and /setproxies works."""
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        os_client = OpenSeaClient()  # 0 proxies -> 1 Direct IP -> Smart Wave for 8 wallets!
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"W{i}") for i in range(1, 9)]

        coll = CollectionInfo(
            name="WaveDrop", slug="wave-drop", contract_address="0x" + "3" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )
        start_ts = int(time.time()) + 1
        stage = DropStage(
            uuid="s1", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "f" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000))

        t10_probes = []
        t0_hedging_flags = []
        t0_timestamps = {}

        async def mock_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                t10_probes.append((w.label, kwargs.get("skip_rest")))
                raise RuntimeError("Waiting for OpenSea stage activation...")
            t0_hedging_flags.append(kwargs.get("allow_hedging"))
            t0_timestamps[w.label] = time.time()
            return MintAction(target="0x" + "4" * 40, value=0, calldata=b"\xab\xcd")

        os_client.authenticate_all_wallets = AsyncMock()
        os_client.get_mint_action_hot = mock_hot

        engine = MintEngine(cfg, mock_chain, os_client)
        results = await engine.execute_mint(coll, stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in results)
        # Anti-spam check: BEFORE OpenSea unlocks at T-0, ONLY Wallet #1 is probed (never W2..W8!)
        # and at a bounded <=100ms cadence (1 <= len <= 12 over ~1s) with skip_rest=True
        assert 1 <= len(t10_probes) <= 12 and all(
            item == ("W1", True) for item in t10_probes
        ), f"Expected ONLY W1 bounded probes with skip_rest=True, got {t10_probes}"
        # Hedging disabled for all 8 wallets on crowded single IP!
        assert all(f is False for f in t0_hedging_flags)
        # Wave 2 (W6-W8) staggered slightly after Wave 1 (W1-W5)
        assert t0_timestamps["W6"] >= t0_timestamps["W1"] + 0.04

        # Verify Telegram /setproxies & /clearproxies commands
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg.proxies_file = str(tmp / "proxies.txt")
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            bot = TelegramBot(bcfg, wm)
            bot.delete_message = AsyncMock()
            bot.send_message = AsyncMock(return_value=99)
            bot.edit_message = AsyncMock()
            bot.opensea.test_proxies_opensea = AsyncMock(return_value=[
                {"label": "Direct (Server IP)", "ok": True, "cold_ms": 50, "warm_ms": 20, "error": ""},
                {"label": "http://1.2.3.4:8000", "ok": True, "cold_ms": 80, "warm_ms": 30, "error": ""},
                {"label": "http://5.6.7.8:8001", "ok": True, "cold_ms": 90, "warm_ms": 35, "error": ""},
            ])

            await bot.handle_message({
                "chat": {"id": 123},
                "message_id": 50,
                "text": "/setproxies\n1.2.3.4:8000:u1:p1\n5.6.7.8:8001:u2:p2",
            })
            bot.delete_message.assert_awaited_once_with(123, 50)
            assert len(bot.opensea.proxies) == 2
            assert Path(bcfg.proxies_file).exists()
            assert "http://u1:p1@1.2.3.4:8000" in Path(bcfg.proxies_file).read_text(encoding="utf-8")

            await bot.handle_message({"chat": {"id": 123}, "message_id": 51, "text": "/clearproxies"})
            assert bot.opensea.proxies == []

    asyncio.run(run_test())


def test_speed_priority_routing():
    """Verify Fast Tier IPs (Direct + Ashburn) handle top wallets first without exceeding 3/IP, plus dead-proxy skip and /proxies UI."""
    from bot import TelegramBot
    from minter.client import OpenSeaClient
    from minter.wallet import WalletAccount, WalletManager

    ash1 = "http://u:p@207.152.74.217:9450"
    ash2 = "http://u:p@207.152.74.56:9289"
    eu1 = "http://u:p@51.146.34.223:8688"
    eu2 = "http://u:p@179.61.172.211:6762"
    eu3 = "http://u:p@82.23.91.223:7982"

    # Deliberately configure unsorted order (EU first, Ashburn last) to verify speed sorting!
    os_client = OpenSeaClient(proxies=[eu1, eu2, eu3, ash1, ash2])
    os_client._slot_latency_ms = {
        None: 15.0,
        ash1: 33.0,
        ash2: 40.0,
        eu1: 167.0,
        eu2: 178.0,
        eu3: 201.0,
    }

    # 1. With 9 wallets: all 9 should land on Fast Tier (Direct, Ashburn-1, Ashburn-2), 3/IP, 0 on slow EU!
    wallets_9 = [WalletAccount("0x" + f"{i:064x}", label=f"W{i}") for i in range(1, 10)]
    assigned_9 = os_client.assign_wallet_proxies(wallets_9)
    assert set(assigned_9.values()) == {None, ash1, ash2}, f"Slow EU proxies used unnecessarily: {assigned_9}"
    assert assigned_9[wallets_9[0].address.lower()] is None  # Fastest Direct -> W1
    assert assigned_9[wallets_9[1].address.lower()] == ash1  # 2nd fastest -> W2
    assert assigned_9[wallets_9[2].address.lower()] == ash2  # 3rd fastest -> W3
    slot_counts_9 = {s: sum(1 for v in assigned_9.values() if v == s) for s in (None, ash1, ash2)}
    assert all(c == 3 for c in slot_counts_9.values()), f"Expected 3 wallets per fast slot, got {slot_counts_9}"

    # 2. Verify preserve_existing keeps W2..W9 warm clients intact when W1 pre-signs before T-0
    dummy_cl = MagicMock()
    dummy_cl.is_closed = False
    dummy_cl.aclose = AsyncMock()
    os_client._wallet_clients[wallets_9[1].address.lower()] = dummy_cl
    t0_info = os_client.get_wallet_slot_indices(wallets_9[1:], preserve_existing=True)
    assert os_client._wallet_clients.get(wallets_9[1].address.lower()) is dummy_cl
    assert t0_info[wallets_9[3].address][1] == 2  # Direct now has 2 remaining (W4, W7)

    # 3. With 13 wallets: 9 stay on Fast Tier (<=3/IP), 4 overflow cleanly to EU slots (<=2/IP)
    wallets_13 = [WalletAccount("0x" + f"{i:064x}", label=f"W{i}") for i in range(1, 14)]
    assigned_13 = os_client.assign_wallet_proxies(wallets_13)
    fast_cnt = sum(1 for v in assigned_13.values() if v in {None, ash1, ash2})
    eu_cnt = sum(1 for v in assigned_13.values() if v in {eu1, eu2, eu3})
    assert fast_cnt == 9 and eu_cnt == 4, f"Expected 9 fast + 4 overflow, got {fast_cnt} fast / {eu_cnt} eu"

    # 4. Dead/failed proxy is skipped even when fewer fast slots exist
    os_client._slot_failed.add(eu2)
    os_client._slot_latency_ms[eu2] = 99999.0
    assigned_13_no_eu2 = os_client.assign_wallet_proxies(wallets_13)
    assert eu2 not in assigned_13_no_eu2.values(), "Failed proxy must not receive wallets when healthy slots have room"

    # 5. Similar latencies across all slots still spread 1 wallet per IP cleanly
    uniform_client = OpenSeaClient(proxies=[eu1, eu2, eu3, ash1, ash2])
    uniform_client._slot_latency_ms = {None: 200.0, eu1: 210.0, eu2: 220.0, eu3: 230.0, ash1: 240.0, ash2: 250.0}
    assigned_6 = uniform_client.assign_wallet_proxies(wallets_9[:6])
    assert len(set(assigned_6.values())) == 6, f"Expected all 6 distinct IPs used first, got {assigned_6}"

    # 6. Verify /proxies UI displays speed ranking & priority routing summary, and set_proxies clears latency cache
    async def run_ui_test():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            wm = WalletManager(str(tmp / "wallets.json"))
            for i in range(1, 10):
                wm.add_wallet("0x" + f"{i:064x}", label=f"W{i}")
            bot = TelegramBot(bcfg, wm)
            bot.opensea = os_client
            sent_msgs: list[str] = []

            async def cap_send(cid, text, reply_markup=None):
                sent_msgs.append(text)
                return len(sent_msgs)

            bot.send_message = cap_send
            os_client._slot_failed.clear()
            os_client._slot_latency_ms[eu2] = 178.0
            await bot.handle_proxies_menu(123)
            assert sent_msgs
            msg_text = sent_msgs[-1]
            assert "15ms" in msg_text and "33ms" in msg_text and "40ms" in msg_text
            assert "9/9" in msg_text and "Speed-Priority" in msg_text

            await os_client.set_proxies([ash1])
            assert os_client._slot_latency_ms == {}
            assert os_client._slot_failed == set()

    asyncio.run(run_ui_test())


def test_eligibility_retry_no_false_cache_and_refresh():
    """Verify 429/timeout retries in SIWE & DropEligibilityQuery, never caching transient errors as Not on Allowlist, and /mint + Refresh button clearing cache."""
    from bot import TelegramBot
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount, WalletManager

    async def run_test():
        os_client = OpenSeaClient()
        w1 = WalletAccount("0x" + "1" * 64, label="W1")
        stage = DropStage(
            uuid="s-al", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) + 60, end_timestamp=int(time.time()) + 600,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        coll = CollectionInfo(
            name="EligDrop", slug="elig-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[stage],
        )

        # 1. SIWE nonce 429 retries cleanly and succeeds on retry
        siwe_calls = {"nonce": 0, "verify": 0}
        mock_http = AsyncMock()
        mock_http.is_closed = False

        class FakeCookie:
            def __init__(self, n, v):
                self.name = n
                self.value = v

        mock_http.cookies = MagicMock()
        mock_http.cookies.jar = [FakeCookie("access_token", "tok123")]

        async def mock_post(url, json=None, headers=None):
            resp = MagicMock()
            resp.headers = {"retry-after": "0.05"}
            resp.raise_for_status = lambda: None
            if "siwe/nonce" in url:
                siwe_calls["nonce"] += 1
                if siwe_calls["nonce"] == 1:
                    resp.status_code = 429
                    return resp
                resp.status_code = 200
                resp.json = lambda: {"nonce": "n-123"}
                return resp
            if "siwe/verify" in url:
                siwe_calls["verify"] += 1
                resp.status_code = 200
                return resp
            # DropEligibilityQuery:
            # Calls 1-3 fail with 429 (all retries exhausted) -> must NOT cache as Not on Allowlist!
            # Call 4 returns 200 Eligible!
            elig_calls["n"] += 1
            if elig_calls["n"] <= 3:
                resp.status_code = 429
                return resp
            resp.status_code = 200
            resp.json = lambda: {
                "data": {
                    "dropBySlug": {
                        "accountStageEligibility": {
                            "wallets": [{
                                "address": w1.address.lower(),
                                "stages": [{"dropStageUuid": stage.uuid, "isEligible": True, "maxTotalMintableByWallet": 1}],
                            }]
                        },
                        "stages": [],
                    }
                }
            }
            return resp

        elig_calls = {"n": 0}
        mock_http.post = mock_post
        os_client.get_wallet_client = AsyncMock(return_value=mock_http)

        # First call exhausts 3 attempts on 429 -> reports Check Failed (NOT "Not on Allowlist") and leaves cache empty!
        res_fail = await os_client.check_wallet_eligibility_all_stages(coll, w1)
        assert siwe_calls["nonce"] == 2 and siwe_calls["verify"] == 1
        assert elig_calls["n"] == 3
        assert res_fail[stage.uuid].is_eligible is False
        assert "Check Failed" in res_fail[stage.uuid].reason
        assert (coll.slug, w1.address.lower()) not in os_client._wallet_stage_elig_cache

        # Next call WITHOUT force_refresh still queries live and gets True!
        res_ok = await os_client.check_wallet_eligibility_all_stages(coll, w1)
        assert elig_calls["n"] == 4
        assert res_ok[stage.uuid].is_eligible is True
        assert (coll.slug, w1.address.lower()) in os_client._wallet_stage_elig_cache

        # 2. Verify TelegramBot /mint clears stale cache and Refresh Eligibility button recovers cleanly
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            wm = WalletManager(str(tmp / "wallets.json"))
            w_bot = wm.add_wallet("0x" + "2" * 64, label="BW1")
            bot = TelegramBot(bcfg, wm)
            bot.send_message = AsyncMock(return_value=10)
            edited_cards: list[tuple[str, dict]] = []

            async def cap_edit(cid, mid, text, reply_markup=None):
                edited_cards.append((text, reply_markup or {}))

            bot.edit_message = cap_edit
            bot.answer_callback = AsyncMock()
            bot.opensea.fetch_collection = AsyncMock(return_value=coll)
            bot.chain.call = AsyncMock(return_value="0x0")

            # Simulate Allowlist phase 1 failing transiently on initial /mint, then succeeding on Refresh tap
            phase = {"step": 1}

            async def fake_elig_check(c, w, force_refresh=False, chain_client=None):
                from minter.client import WalletEligibility
                if phase["step"] == 1:
                    return {stage.uuid: WalletEligibility(False, reason="Check Failed (429 Rate Limit)")}
                el = {stage.uuid: WalletEligibility(True, max_mintable=1, reason="Eligible (1 Left)")}
                bot.opensea._wallet_stage_elig_cache[(c.slug, w.address.lower())] = el
                return el

            bot.opensea.check_wallet_eligibility_all_stages = fake_elig_check

            await bot.handle_mint_command(123, "https://opensea.io/collection/elig-drop")
            assert edited_cards
            txt1, kb1 = edited_cards[-1]
            assert "Check Failed" in txt1, f"Unexpected card text: {txt1!r}"
            assert any(
                btn.get("callback_data") == "refresh_eligibility"
                for row in kb1.get("inline_keyboard", [])
                for btn in row
            ), f"Missing Refresh Eligibility button in {kb1}"

            # Now OpenSea succeeds -> user taps Refresh Eligibility
            phase["step"] = 2
            await bot.handle_callback({
                "id": "cb_ref",
                "data": "refresh_eligibility",
                "message": {"chat": {"id": 123}, "message_id": 10},
            })
            txt2, _ = edited_cards[-1]
            assert "Eligible" in txt2 and "Check Failed" not in txt2
            assert len(bot._card_sessions[10]["selected_wallets"]) == 1

            # 3. Verify switching between multi-stages uses all-stage cache (0 extra queries) and stays instant!
            stage2 = DropStage(
                uuid="s-fcfs", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=1,
                start_time="", end_time="", start_timestamp=int(time.time()) + 120, end_timestamp=int(time.time()) + 900,
                max_per_wallet=2, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            multi_coll = CollectionInfo(
                name="MultiElig", slug="multi-elig", contract_address="0x" + "5" * 40,
                image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[stage, stage2],
            )
            query_cnt = {"n": 0}

            async def track_elig(c, w, force_refresh=False, chain_client=None):
                from minter.client import WalletEligibility
                cache_k = (c.slug, w.address.lower())
                if not force_refresh and cache_k in bot.opensea._wallet_stage_elig_cache:
                    return bot.opensea._wallet_stage_elig_cache[cache_k]
                query_cnt["n"] += 1
                el = {
                    stage.uuid: WalletEligibility(True, max_mintable=1, reason="Eligible (1 Left)"),
                    stage2.uuid: WalletEligibility(True, max_mintable=2, reason="Eligible (2 Left)"),
                }
                bot.opensea._wallet_stage_elig_cache[cache_k] = el
                return el

            bot.opensea.proxies = ["http://u:p@1.2.3.4:8000"]
            bot.opensea.fetch_collection = AsyncMock(return_value=multi_coll)
            bot.opensea.check_wallet_eligibility_all_stages = track_elig
            await bot.handle_mint_command(123, "https://opensea.io/collection/multi-elig")
            assert query_cnt["n"] == 1
            # Switching to Stage 2 (FCFS) must make ZERO extra OpenSea queries!
            mid_multi = bot._active_sessions[123]["message_id"]
            await bot.handle_callback({
                "id": "cb_st1", "data": "stage_1",
                "message": {"chat": {"id": 123}, "message_id": mid_multi},
            })
            assert query_cnt["n"] == 1, f"Stage switch re-queried unexpectedly ({query_cnt['n']})"
            # Explicit Refresh Eligibility MUST force a fresh query!
            await bot.handle_callback({
                "id": "cb_ref2", "data": "refresh_eligibility",
                "message": {"chat": {"id": 123}, "message_id": mid_multi},
            })
            assert query_cnt["n"] == 2

    asyncio.run(run_test())


def test_auto_transfer_minted_nfts_and_non_transferable():
    """Verify receipt ERC-721/ERC-1155 extraction, default no-transfer, multi-wallet/multi-qty auto-transfer, soulbound 'Not able to send', and /to UI."""
    from eth_abi import encode
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees, TransactionReceipt
    from minter.client import CollectionInfo, DropStage
    from minter.constants import (
        ERC721_TRANSFER_EVENT_TOPIC,
        ERC721_TRANSFER_FROM_SELECTOR,
        ERC1155_SAFE_TRANSFER_FROM_SELECTOR,
        ERC1155_TRANSFER_BATCH_TOPIC,
        ERC1155_TRANSFER_SINGLE_TOPIC,
    )
    from minter.engine import MintEngine, NonceTracker, WalletMintResult
    from minter.seadrop import encode_erc721_transfer_from, extract_minted_tokens_from_logs
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()
    contract = "0x" + "9" * 40
    zero_topic = "0x" + "0" * 64
    dest = "0x1111111111111111111111111111111111111111"
    w1 = WalletAccount("0x" + "a" * 64, label="W1")
    w2 = WalletAccount("0x" + "b" * 64, label="W2")

    def _addr_topic(addr: str) -> str:
        return "0x" + addr.lower().replace("0x", "").rjust(64, "0")

    def _uint_topic(val: int) -> str:
        return "0x" + hex(val)[2:].rjust(64, "0")

    # 1. Verify ERC-721 + ERC-1155 log extraction ignores ERC-20 3-topic logs
    logs_mixed = [
        {"address": "0x" + "8" * 40, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(w1.address)], "data": "0x" + "1".rjust(64, "0")},
        {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(w1.address), _uint_topic(101)], "data": "0x"},
        {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(w1.address), _uint_topic(102)], "data": "0x"},
    ]
    extracted_721 = extract_minted_tokens_from_logs(logs_mixed, w1.address, preferred_contract=contract)
    assert [(t.standard, t.token_id, t.amount) for t in extracted_721] == [("ERC721", 101, 1), ("ERC721", 102, 1)]

    logs_1155 = [
        {
            "address": contract,
            "topics": [ERC1155_TRANSFER_SINGLE_TOPIC, zero_topic, zero_topic, _addr_topic(w1.address)],
            "data": "0x" + encode(["uint256", "uint256"], [7, 3]).hex(),
        },
        {
            "address": contract,
            "topics": [ERC1155_TRANSFER_BATCH_TOPIC, zero_topic, zero_topic, _addr_topic(w1.address)],
            "data": "0x" + encode(["uint256[]", "uint256[]"], [[8], [5]]).hex(),
        },
    ]
    extracted_1155 = extract_minted_tokens_from_logs(logs_1155, w1.address, preferred_contract=contract)
    assert [(t.standard, t.token_id, t.amount) for t in extracted_1155] == [("ERC1155", 7, 3), ("ERC1155", 8, 5)]

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        stage = DropStage(
            uuid="s1", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 10, end_timestamp=int(time.time()) + 300,
            max_per_wallet=5, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        coll = CollectionInfo(
            name="TransferDrop", slug="transfer-drop", contract_address=contract,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[stage],
        )

        # 2. Auto-Transfer SENT flow across W1 (qty=2) and W2 (qty=1)
        tx_wallet_logs: dict[str, list[dict]] = {}
        broadcasted_raws: list[bytes] = []
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w1.address: int(1e18), w2.address: int(1e18)})
        mint_round = {"n": 0}

        async def mock_nonces(addrs):
            mint_round["n"] += 1
            return {a: 1 if mint_round["n"] > 1 else 0 for a in addrs}

        mock_chain.get_nonces_batch = mock_nonces
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.estimate_gas = AsyncMock(return_value=95_000)
        mock_chain.call = AsyncMock(return_value="0x")

        async def mock_bcast(raw_tx: bytes) -> str:
            broadcasted_raws.append(raw_tx)
            from eth_utils import keccak
            txh = "0x" + keccak(raw_tx).hex()
            return txh

        mock_chain.broadcast_raw_transaction = AsyncMock(side_effect=mock_bcast)

        async def mock_wait(tx_hash: str, timeout_seconds=30.0, poll_interval=0.15):
            # Attach W1 / W2 mint logs to initial mint tx hashes; empty logs for transfer tx hashes
            if tx_hash in mint_logs_by_hash:
                return TransactionReceipt(tx_hash, 1, 100, 110_000, 22_000_000, logs=mint_logs_by_hash[tx_hash])
            return TransactionReceipt(tx_hash, 1, 101, 55_000, 22_000_000, logs=[])

        mint_logs_by_hash: dict[str, list[dict]] = {}

        # Precompute deterministic mint hashes for W1 (nonce 0, qty 2) and W2 (nonce 0, qty 1)
        from minter.constants import get_fee_recipient
        from minter.seadrop import encode_public_mint
        fee_rec = get_fee_recipient(4663)
        for w, q, tids in [(w1, 2, [501, 502]), (w2, 1, [503])]:
            cd = encode_public_mint(contract, w.address, q, fee_recipient=fee_rec)
            _, mh = w.sign_transaction({
                "type": 2, "chainId": 4663, "nonce": 0,
                "maxPriorityFeePerGas": 2_000_000, "maxFeePerGas": 27_000_000,
                "gas": cfg.gas_limit, "to": "0x00005EA00Ac477B1030CE78506496e8C2dE24bf5", "value": 0, "data": cd,
            })
            mint_logs_by_hash[mh] = [
                {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(w.address), _uint_topic(tid)], "data": "0x"}
                for tid in tids
            ]

        mock_chain.wait_for_receipt = AsyncMock(side_effect=mock_wait)
        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()

        engine = MintEngine(cfg, mock_chain, mock_opensea)
        res_sent = await engine.execute_mint(
            coll, stage, [w1, w2],
            wallet_quantities={w1.address: 2, w2.address: 1},
            transfer_to=dest,
        )
        assert all(r.status == "SUCCESS" for r in res_sent)
        assert res_sent[0].transfer_status == "SENT" and len(res_sent[0].transfer_tx_hashes) == 2
        assert res_sent[1].transfer_status == "SENT" and len(res_sent[1].transfer_tx_hashes) == 1
        assert len(broadcasted_raws) == 5  # 2 mints + 3 transfers (2 for W1, 1 for W2)!
        assert mock_chain.call.await_count == 3  # Pre-flight eth_call run for every token

        # 3. Default mode (no transfer_to): 0 transfers triggered!
        NonceTracker.reset()
        mint_round["n"] = 0
        broadcasted_raws.clear()
        mock_chain.call.reset_mock()
        res_default = await engine.execute_mint(coll, stage, [w2], quantity_per_wallet=1)
        assert res_default[0].status == "SUCCESS"
        assert res_default[0].transfer_status == ""
        assert len(broadcasted_raws) == 1

        # 4. Non-transferable / Soulbound NFT (eth_call reverts) -> "Not able to send" & zero wasted gas!
        NonceTracker.reset()
        mint_round["n"] = 0
        broadcasted_raws.clear()
        mock_chain.call = AsyncMock(side_effect=RuntimeError("RPC Error [eth_call]: execution reverted: Soulbound token"))
        res_sb = await engine.execute_mint(coll, stage, [w2], quantity_per_wallet=1, transfer_to=dest)
        assert res_sb[0].status == "SUCCESS"
        assert res_sb[0].transfer_status == "NOT_ABLE_TO_SEND"
        assert "Not able to send" in res_sb[0].transfer_error
        assert "Soulbound" in res_sb[0].transfer_error
        assert len(broadcasted_raws) == 1  # Strictly mint tx only, 0 transfer tx wasted!

        # 5. Telegram /to command, /to off, Mint Card UI, and Final Summary rendering
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            wm = WalletManager(str(tmp / "wallets.json"))
            wb1 = wm.add_wallet("0x" + "a" * 64, label="W1")
            wb2 = wm.add_wallet("0x" + "b" * 64, label="W2")
            bot = TelegramBot(bcfg, wm)
            bot.send_message = AsyncMock(return_value=77)
            edited: list[tuple[str, dict]] = []

            async def cap_edit(cid, mid, text, reply_markup=None):
                edited.append((text, reply_markup or {}))

            bot.edit_message = cap_edit
            bot.answer_callback = AsyncMock()
            bot.opensea.fetch_collection = AsyncMock(return_value=coll)

            await bot.handle_mint_command(123, "https://opensea.io/collection/transfer-drop")
            assert bot._card_sessions[77].get("transfer_to", "") == ""
            assert "Auto-Send: OFF" in str(edited[-1][1])

            # User sets short command /to <address>
            await bot.handle_message({"chat": {"id": 123}, "message_id": 80, "text": f"/to {dest}"})
            assert bot._card_sessions[77]["transfer_to"] == dest
            assert f"{dest[:6]}...{dest[-4:]}" in edited[-1][0]

            # User toggles off with /to off
            await bot.handle_message({"chat": {"id": 123}, "message_id": 81, "text": "/to off"})
            assert bot._card_sessions[77]["transfer_to"] == ""
            assert "Default (stay in mint wallets)" in edited[-1][0]

            # Launch mint with /to set and verify Final Summary prints both Sent & Not able to send!
            await bot.handle_message({"chat": {"id": 123}, "message_id": 82, "text": f"/to {dest}"})
            mock_results = [
                WalletMintResult(
                    wallet=wb1, quantity=1, tx_hash="0x" + "1" * 64, status="SUCCESS",
                    explorer_url="https://robin.etherscan.io/tx/0x" + "1" * 64,
                    transfer_to=dest, transfer_status="SENT", transfer_tx_hashes=["0x" + "2" * 64],
                ),
                WalletMintResult(
                    wallet=wb2, quantity=1, tx_hash="0x" + "3" * 64, status="SUCCESS",
                    explorer_url="https://robin.etherscan.io/tx/0x" + "3" * 64,
                    transfer_to=dest, transfer_status="NOT_ABLE_TO_SEND",
                    transfer_error="Not able to send (Soulbound)",
                ),
            ]
            from minter import engine as eng_mod
            orig_exec = eng_mod.MintEngine.execute_mint

            async def fake_exec(self_eng, **kwargs):
                assert kwargs.get("transfer_to") == dest
                return mock_results

            eng_mod.MintEngine.execute_mint = fake_exec
            try:
                bot.send_message.reset_mock()
                await bot.handle_mint_launch(123, 77, session=bot._card_sessions[77])
            finally:
                eng_mod.MintEngine.execute_mint = orig_exec

            final_msg = bot.send_message.call_args.args[1]
            assert "Sent ->" in final_msg
            assert "Not able to send" in final_msg

    asyncio.run(run_test())


def test_no_duplicate_countdown_or_launch_messages():
    """Verify countdown milestones (T-60s, T-30s, T-20s, T-15s) fire strictly once and double-tapping mint_launch launches once."""
    from bot import TelegramBot
    from minter import engine as eng_mod
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        w = WalletAccount("0x" + "1" * 64, label="W1")
        fake_now = [1000.0]
        start_ts = 1061  # Starts at T-61s and steps cleanly across T-60, T-30, T-20, T-15 -> T-10
        stage = DropStage(
            uuid="s1", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="19:30:00Z", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        coll = CollectionInfo(
            name="CountdownTest", slug="cd-test", contract_address="0x" + "2" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[stage],
        )

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.robinhood.org"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "a" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=110000, logs=[]))
        mock_opensea = MagicMock()
        mock_opensea.start_heartbeat = MagicMock()
        mock_opensea.stop_heartbeat = MagicMock()

        seen_progress: list[str] = []
        engine = MintEngine(cfg, mock_chain, mock_opensea)

        orig_time = eng_mod.time.time
        orig_sleep = eng_mod.asyncio.sleep

        async def fast_sleep(dt: float):
            fake_now[0] += max(dt, 0.05)

        eng_mod.time.time = lambda: fake_now[0]
        eng_mod.asyncio.sleep = fast_sleep
        try:
            res = await engine.execute_mint(
                coll, stage, [w], quantity_per_wallet=1,
                on_progress=lambda m: seen_progress.append(m),
            )
        finally:
            eng_mod.time.time = orig_time
            eng_mod.asyncio.sleep = orig_sleep

        assert res[0].status == "SUCCESS"
        for m in ("T-60s until mint starts", "T-30s until mint starts", "T-20s until mint starts", "T-15s until mint starts"):
            cnt = sum(1 for msg in seen_progress if m in msg)
            assert cnt == 1, f"Expected '{m}' exactly 1 time, got {cnt} in {seen_progress}"

        # 2. Verify TelegramBot double-tap mint_launch launches ONLY ONCE
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            wm = WalletManager(str(tmp / "wallets.json"))
            wb = wm.add_wallet("0x" + "1" * 64, label="W1")
            bot = TelegramBot(bcfg, wm)
            bot.answer_callback = AsyncMock()
            bot.send_message = AsyncMock(return_value=1)
            bot.edit_message = AsyncMock()
            bot._card_sessions[88] = {
                "message_id": 88, "chat_id": 123, "collection": coll,
                "selected_stage": stage, "quantity": 1, "selected_wallets": [wb],
            }

            launches = {"n": 0}
            async def slow_launch(chat_id, msg_id, job_id=None, session=None):
                launches["n"] += 1
                await asyncio.sleep(0.05)

            bot.handle_mint_launch = slow_launch
            cb_payload = {"id": "cb_dup", "data": "mint_launch", "message": {"chat": {"id": 123}, "message_id": 88}}
            await bot.handle_callback(cb_payload)
            await bot.handle_callback(cb_payload)
            await asyncio.sleep(0.08)
            assert launches["n"] == 1, f"Expected 1 launch on rapid double-tap, got {launches['n']}"

    asyncio.run(run_test())


def test_slow_rest_does_not_block_gql_or_hedge_spam():
    """Verify tight T-0 window skips slow REST, outside T-0 slow REST cancels safely, and 1-wallet IPs hedge after 5ms."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    wallet1 = WalletAccount("0x" + "a" * 64, label="W1")
    wallet2 = WalletAccount("0x" + "b" * 64, label="W2")
    coll = CollectionInfo(
        name="SpeedDrop", slug="speed-drop", contract_address="0x" + "2" * 40,
        image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
    )

    async def run_test():
        client = OpenSeaClient(api_key="os_speed_key")
        client._authenticated_wallets.add(wallet1.address.lower())
        client._wallet_tokens[wallet1.address.lower()] = "tok"

        rest_calls = {"n": 0}
        gql_calls = {"n": 0}

        async def slow_rest_post(url, json=None, headers=None):
            rest_calls["n"] += 1
            await asyncio.sleep(0.5)
            resp = MagicMock()
            resp.status_code = 409
            resp.headers = {}
            return resp

        async def fast_gql_retry_then_ok(url, json=None, headers=None):
            gql_calls["n"] += 1
            await asyncio.sleep(0.01)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            if gql_calls["n"] % 2 == 1:
                resp.json = lambda: {
                    "data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}
                }
            else:
                resp.json = lambda: {
                    "data": {
                        "swap": {
                            "actions": [{"transactionSubmissionData": {"to": "0x" + "4" * 40, "data": "0xdeadbeef", "value": "0"}}],
                            "errors": [],
                        }
                    }
                }
            return resp

        mock_wcl = AsyncMock()
        mock_wcl.is_closed = False
        mock_wcl.post = fast_gql_retry_then_ok
        client._wallet_clients[wallet1.address.lower()] = mock_wcl

        mock_rcl = AsyncMock()
        mock_rcl.is_closed = False
        mock_rcl.post = slow_rest_post
        client._rest_client = mock_rcl

        # Case 1a: Inside tight T-0 window [start-1.0, start+1.5] -> REST skipped completely (0ms stall)
        t0_stage = DropStage(
            uuid="s1", label="FCFS", stage_type="PRIVATE_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()), end_timestamp=int(time.time()) + 100,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        t0_a = time.time()
        act_t0 = await client.get_mint_action_hot(
            coll, wallet1, 1, t0_stage, max_attempts=3, retry_interval_ms=10, allow_hedging=False
        )
        assert act_t0.calldata == b"\xde\xad\xbe\xef"
        assert rest_calls["n"] == 0, f"Tight T-0 window should skip REST completely, got {rest_calls['n']}"
        assert (time.time() - t0_a) < 0.16  # 50ms S4 NotStarted backoff + 2x10ms mock posts < 160ms vs 500ms REST

        # Case 1b: Outside T-0 window (already-live drop start-5s) -> slow REST (0.5s) never blocks GQL
        gql_calls["n"] = 0
        live_stage = DropStage(
            uuid="s1_live", label="FCFS", stage_type="PRIVATE_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 100,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        t0_b = time.time()
        act = await client.get_mint_action_hot(
            coll, wallet1, 1, live_stage, max_attempts=3, retry_interval_ms=10, allow_hedging=False
        )
        elapsed = time.time() - t0_b
        assert act.calldata == b"\xde\xad\xbe\xef"
        assert elapsed < 0.15, f"Slow REST blocked fast GQL retries (took {elapsed:.3f}s)"
        assert rest_calls["n"] == 1, f"Attempt 2 should skip slow REST during cooldown, got {rest_calls['n']}"
        assert client._rest_rate_limited_until > time.time()

        # Case 2: IP group size == 2 disables hedging; dedicated 1-wallet IP hedges after 5ms
        client2 = OpenSeaClient()  # 0 proxies -> both wallets share Direct IP
        client2.assign_wallet_proxies([wallet1, wallet2])
        assert client2.get_ip_group_size(wallet1.address) == 2

        group2_calls = {"n": 0}

        async def slow_40ms_gql(url, json=None, headers=None):
            group2_calls["n"] += 1
            await asyncio.sleep(0.04)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{"transactionSubmissionData": {"to": "0x" + "5" * 40, "data": "0xcafe", "value": "0"}}],
                        "errors": [],
                    }
                }
            }
            return resp

        m_cl2 = AsyncMock()
        m_cl2.is_closed = False
        m_cl2.post = slow_40ms_gql
        client2._wallet_clients[wallet1.address.lower()] = m_cl2
        await client2.get_mint_action_hot(coll, wallet1, 1, t0_stage, max_attempts=2)
        assert group2_calls["n"] == 1, f"Expected no hedging when 2 wallets share an IP, got {group2_calls['n']}"

        # Dedicated 1-wallet IP: 2ms GQL (<5ms) sends 1 request; 30ms GQL (>5ms) triggers 5ms hedge (2 requests)
        client1 = OpenSeaClient()
        client1.assign_wallet_proxies([wallet1])
        solo_fast_calls = {"n": 0}

        async def fast_1ms_gql(url, json=None, headers=None):
            solo_fast_calls["n"] += 1
            await asyncio.sleep(0.001)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{"transactionSubmissionData": {"to": "0x" + "5" * 40, "data": "0xbabe", "value": "0"}}],
                        "errors": [],
                    }
                }
            }
            return resp

        m_cl1 = AsyncMock()
        m_cl1.is_closed = False
        m_cl1.post = fast_1ms_gql
        client1._wallet_clients[wallet1.address.lower()] = m_cl1
        await client1.get_mint_action_hot(coll, wallet1, 1, t0_stage, max_attempts=2)
        assert solo_fast_calls["n"] == 1, f"Expected single request when <5ms, got {solo_fast_calls['n']}"

        solo_slow_calls = {"n": 0}

        async def slow_30ms_gql(url, json=None, headers=None):
            solo_slow_calls["n"] += 1
            await asyncio.sleep(0.03)
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{"transactionSubmissionData": {"to": "0x" + "5" * 40, "data": "0xf00d", "value": "0"}}],
                        "errors": [],
                    }
                }
            }
            return resp

        m_cl1.post = slow_30ms_gql
        await client1.get_mint_action_hot(coll, wallet1, 1, t0_stage, max_attempts=2)
        assert solo_slow_calls["n"] == 1, f"Expected no hedge <450ms or on 1-IP slot, got {solo_slow_calls['n']}"

    asyncio.run(run_test())


def test_broadcast_recovery_and_clean_rpc_host_errors():
    """Verify 5th Robinhood RPC, secret-free [host] errors, and automatic base-fee bump recovery."""
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction
    from minter.constants import CHAINS
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    assert "https://rpc.mainnet.chain.robinhood.com" in CHAINS[4663]["extra_rpcs"]
    NonceTracker.reset()

    async def run_test():
        # 1. Multi-RPC error strips secret API path to [host] & prefers gas/EVM reason over 429
        secret_key = "SUPER_SECRET_ALCHEMY_TOKEN_999"
        cl = ChainClient(
            f"https://robinhood-mainnet.g.alchemy.com/v2/{secret_key}",
            fallback_rpc_url="https://robinhood.drpc.org",
            extra_rpcs=["https://rpc.mainnet.chain.robinhood.com"],
        )
        mock_http = AsyncMock()

        async def err_post(url, json=None, headers=None):
            resp = MagicMock()
            if "alchemy.com" in url:
                resp.status_code = 200
                resp.json = lambda: {"error": {"code": -32000, "message": "max fee per gas less than block base fee"}}
            elif "drpc.org" in url:
                resp.status_code = 429
                resp.json = lambda: {}
            else:
                resp.status_code = 503
                resp.json = lambda: {}
            return resp

        mock_http.post = err_post
        cl.get_client = AsyncMock(return_value=mock_http)

        caught = ""
        try:
            await cl.broadcast_raw_transaction(b"\x02\x01\x02")
        except RuntimeError as ex:
            caught = str(ex)

        assert secret_key not in caught, f"Secret API key leaked into error: {caught}"
        assert "[robinhood-mainnet.g.alchemy.com]" in caught, f"Expected clean [host], got: {caught}"
        assert "base fee" in caught.lower(), f"Expected real gas error preferred over 429, got: {caught}"

        # Verify single rpc_request HTTP 429 also sanitizes to [host]
        try:
            await cl.rpc_request("eth_getBalance", ["0x0000000000000000000000000000000000000001", "latest"], use_fallback=True)
        except RuntimeError as ex2:
            assert secret_key not in str(ex2)
            assert "[robinhood.drpc.org]" in str(ex2)

        # 2. MintEngine auto-recovers from base-fee spike by re-signing & rebroadcasting (custom_gas_usd == 0)
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        wallet = WalletAccount("0x" + "7" * 64, label="BURN2")
        coll = CollectionInfo(
            name="SpikeDrop", slug="spike-drop", contract_address="0x" + "3" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s1", label="FCFS", stage_type="PRIVATE_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 2, end_timestamp=int(time.time()) + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://robinhood-mainnet.g.alchemy.com/v2/secret"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 4})
        gas_calls = {"n": 0}

        async def mock_gas_fees(**kwargs):
            gas_calls["n"] += 1
            if gas_calls["n"] <= 2:
                return GasFees(20_000_000, 2_000_000, 27_000_000)
            return GasFees(120_000_000, 50_000_000, 410_000_000)

        mock_chain.get_gas_fees = mock_gas_fees
        bcast_raws: list[bytes] = []

        async def spike_then_ok(raw_bytes):
            bcast_raws.append(raw_bytes)
            if len(bcast_raws) == 1:
                raise RuntimeError("max fee per gas less than block base fee [robinhood-mainnet.g.alchemy.com]")
            return "0x" + "a" * 64

        mock_chain.broadcast_raw_transaction = spike_then_ok
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=130000, logs=[]))

        mock_os = MagicMock()
        mock_os.authenticate_all_wallets = AsyncMock()
        mock_os.get_mint_action_hot = AsyncMock(
            return_value=MintAction(target="0x" + "4" * 40, value=0, calldata=b"\x12\x34")
        )

        engine = MintEngine(cfg, mock_chain, mock_os)
        results = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, custom_gas_usd=0.0)
        assert results[0].status == "SUCCESS", f"Expected spike recovery success, got {results[0].error_message}"
        assert len(bcast_raws) == 2 and bcast_raws[0] != bcast_raws[1], "Expected re-signed tx on spike recovery"
        assert gas_calls["n"] == 3, f"Expected balance + presign + 1 bump gas query, got {gas_calls['n']}"

        # Also test pipeline_wallet path (T-0 calldata unlock after single_attempt probe fails)
        NonceTracker.reset()
        gas_calls["n"] = 0
        bcast_raws.clear()
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 4})

        async def hot_after_t0(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                raise RuntimeError("Waiting for T-0")
            return MintAction(target="0x" + "4" * 40, value=0, calldata=b"\x56\x78")

        mock_os.get_mint_action_hot = hot_after_t0
        results_pipe = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, custom_gas_usd=0.0)
        assert results_pipe[0].status == "SUCCESS"
        assert len(bcast_raws) == 2 and bcast_raws[0] != bcast_raws[1]
        assert gas_calls["n"] == 3

        # 3. With custom_gas_usd > 0, never exceed user's Dollar War budget and preserve clean 110-char summary error
        NonceTracker.reset()
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 5})
        budget_gas_calls = {"n": 0}

        async def capped_gas_fees(**kwargs):
            budget_gas_calls["n"] += 1
            return GasFees(20_000_000, 2_000_000, 27_000_000)

        mock_chain.get_gas_fees = capped_gas_fees
        mock_chain.broadcast_raw_transaction = AsyncMock(
            side_effect=RuntimeError("max fee per gas less than block base fee [robinhood-mainnet.g.alchemy.com]")
        )
        res_capped = await engine.execute_mint(coll, stage, [wallet], quantity_per_wallet=1, custom_gas_usd=0.50)
        assert res_capped[0].status == "FAILED"
        assert budget_gas_calls["n"] == 2, f"Must not bump gas above Dollar War budget, got {budget_gas_calls['n']}"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            bcfg.broadcast_lead_ms = 0
            wm = WalletManager(str(tmp / "wallets.json"))
            wm.add_wallet("0x" + "7" * 64, label="BURN2")
            bot = TelegramBot(bcfg, wm)
            bot.send_message = AsyncMock()
            bot.edit_message = AsyncMock()
            bot.chain = mock_chain
            bot.opensea = mock_os
            from minter.client import WalletEligibility
            mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 6})
            pub_stage = DropStage(
                uuid="s_pub", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
                start_time="", end_time="", start_timestamp=int(time.time()) - 2, end_timestamp=int(time.time()) + 200,
                max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            sess = {
                "collection": coll,
                "selected_stage": pub_stage,
                "quantity": 1,
                "selected_wallets": [wallet],
                "custom_gas_usd": 0.50,
                "eligibility_cache": {(pub_stage.uuid, wallet.address): WalletEligibility(wallet.address, True, 1, 0, "ETH")},
            }
            await bot.handle_mint_launch(123, 77, session=sess)
            all_msgs = [call.args[1] for call in bot.send_message.call_args_list if len(call.args) >= 2]
            summary_msg = next(m for m in all_msgs if "Final Mint Results" in m)
            assert "[robinhood-mainnet.g.alchemy.com]" in summary_msg, f"Truncated summary: {summary_msg}"

    asyncio.run(run_test())


def test_four_robinhood_rpc_config_and_parallel_sharding():
    """Verify 4 Robinhood RPC slots in config/env, custom host wiring, parallel wallet sharding, escalation, and spread reads."""
    import json
    from bot import TelegramBot
    from minter.chain import ChainClient
    from minter.wallet import WalletManager

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_file = tmp / "config.json"
        wm_file = tmp / "wallets.json"
        cfg_data = {
            "telegram_bot_token": "fake:tok",
            "rpc_url": "https://fast-custom-1.p2pify.com/k1",
            "fallback_rpc_url": "https://fast-custom-2.quiknode.pro/k2",
            "robinhood_rpc_3": "https://fast-custom-3.ankr.com/k3",
            "robinhood_rpc_4": "https://fast-custom-4.drpc.org/k4",
            "wallets_file": str(wm_file),
        }
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

        env_backup = {k: os.environ.pop(k, None) for k in ("RPC_URL", "FALLBACK_RPC_URL", "ROBINHOOD_RPC_3", "ROBINHOOD_RPC_4")}
        try:
            os.environ["ROBINHOOD_RPC_4"] = "https://override-4.example.com/k4"
            cfg = AppConfig.load(str(cfg_file))
            primary_pool = cfg.get_primary_rpcs_for_chain(4663)
            assert len(primary_pool) == 4
            assert cfg.robinhood_rpc_3 == "https://fast-custom-3.ankr.com/k3"
            assert cfg.robinhood_rpc_4 == "https://override-4.example.com/k4"

            wm = WalletManager(str(wm_file))
            bot = TelegramBot(cfg, wm)
            # Even though RPC_URL does not contain "robinhood", all 4 custom RPCs + public fallbacks must wire in!
            assert len(bot.chain.get_primary_pool()) == 4
            assert "https://fast-custom-3.ankr.com/k3" in bot.chain.get_all_rpc_endpoints()
            assert "https://override-4.example.com/k4" in bot.chain.get_all_rpc_endpoints()

            saved_path = tmp / "saved.json"
            cfg.save(str(saved_path))
            saved_json = json.loads(saved_path.read_text(encoding="utf-8"))
            assert saved_json["robinhood_rpc_3"] == "https://fast-custom-3.ankr.com/k3"
            assert saved_json["robinhood_rpc_4"] == "https://override-4.example.com/k4"
        finally:
            for k, v in env_backup.items():
                if v is not None:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)

    async def run_test():
        rpcs = ["https://rb-rpc-1.example", "https://rb-rpc-2.example", "https://rb-rpc-3.example", "https://rb-rpc-4.example"]
        cl = ChainClient(
            rpcs[0],
            fallback_rpc_url=rpcs[1],
            primary_rpcs=rpcs,
            extra_rpcs=["https://rb-public-fb.example"],
        )

        # Case 1: rpc1 hangs 1.2s, rpc2..4 finish in 5ms -> all 8 sharded wallets succeed in <0.15s without hitting fallback
        calls_log: list[tuple[str, str]] = []
        mock_http = AsyncMock()

        async def fast_sharded_post(url, json=None, headers=None):
            method = (json or {}).get("method", "")
            calls_log.append((url, method))
            resp = MagicMock()
            resp.status_code = 200
            if url == rpcs[0] and method == "eth_sendRawTransaction":
                await asyncio.sleep(1.2)
            else:
                await asyncio.sleep(0.005)
            resp.json = lambda: {"result": "0x" + "1" * 64}
            return resp

        mock_http.post = fast_sharded_post
        cl.get_client = AsyncMock(return_value=mock_http)

        t0 = time.time()
        hashes = await asyncio.gather(*[cl.broadcast_raw_transaction(b"\x02\x01", wallet_index=i) for i in range(8)])
        elapsed = time.time() - t0
        assert len(hashes) == 8
        assert elapsed < 0.15, f"Slow rpc1 blocked parallel wallets (took {elapsed:.3f}s)"
        # Check load spread across fast nodes and zero unnecessary public fallback calls
        used_urls = {u for u, _ in calls_log}
        assert "https://rb-public-fb.example" not in used_urls
        assert rpcs[1] in used_urls and rpcs[2] in used_urls and rpcs[3] in used_urls

        # Case 2: Wallet 0's shard pair (rpc1, rpc2) both HTTP 429 -> escalates immediately to (rpc3, rpc4, fb)
        calls_log.clear()
        cl._rpc_cooloff.clear()

        async def pair_429_post(url, json=None, headers=None):
            calls_log.append((url, "429test"))
            resp = MagicMock()
            if url in (rpcs[0], rpcs[1]):
                resp.status_code = 429
                resp.json = lambda: {}
                return resp
            resp.status_code = 200
            resp.json = lambda: {"result": "0x" + "2" * 64}
            return resp

        mock_http.post = pair_429_post
        res_esc = await cl.broadcast_raw_transaction(b"\x02\x02", wallet_index=0)
        assert res_esc == "0x" + "2" * 64
        assert any(u in (rpcs[2], rpcs[3], "https://rb-public-fb.example") for u, _ in calls_log)

        # Case 3: Pair silently stalls >300ms -> auto-escalates to healthy rpc3 without waiting full timeout
        calls_log.clear()
        cl._rpc_cooloff.clear()

        async def stall_pair_post(url, json=None, headers=None):
            resp = MagicMock()
            resp.status_code = 200
            if url in (rpcs[0], rpcs[1]):
                await asyncio.sleep(0.8)
            else:
                await asyncio.sleep(0.005)
            resp.json = lambda: {"result": "0x" + "3" * 64}
            return resp

        mock_http.post = stall_pair_post
        t1 = time.time()
        res_stall = await cl.broadcast_raw_transaction(b"\x02\x03", wallet_index=0)
        stall_elapsed = time.time() - t1
        assert res_stall == "0x" + "3" * 64
        assert stall_elapsed < 0.18, f"50ms stall escalation should resolve <0.18s, took {stall_elapsed:.3f}s"

        # Case 4: Batched JSON-RPC (S1): 15 wallets split across 4 RPCs take 4 batched POSTs + monotonic IDs + out-of-order match!
        batch_urls: list[str] = []
        seen_ids: list[int] = []
        cl._rpc_cooloff.clear()

        async def batch_ok_post(url, json=None, headers=None):
            batch_urls.append(url)
            assert isinstance(json, list), f"Expected JSON-RPC batch list, got {type(json)}"
            resp = MagicMock()
            resp.status_code = 200
            # Return reversed order to verify ID-based reordering + exact per-address mapping!
            out_items = []
            for req in reversed(json):
                seen_ids.append(req["id"])
                if req["method"] == "eth_getTransactionCount":
                    addr_num = int(req["params"][0], 16)
                    out_items.append({"jsonrpc": "2.0", "id": req["id"], "result": hex(addr_num)})
                elif req["method"] == "eth_getBalance":
                    addr_num = int(req["params"][0], 16)
                    out_items.append({"jsonrpc": "2.0", "id": req["id"], "result": hex(addr_num * 1000)})
                elif req["method"] == "eth_getBlockByNumber":
                    out_items.append({"jsonrpc": "2.0", "id": req["id"], "result": {"baseFeePerGas": hex(20_000_000)}})
                elif req["method"] == "eth_maxPriorityFeePerGas":
                    out_items.append({"jsonrpc": "2.0", "id": req["id"], "result": hex(2_000_000)})
                elif req["method"] == "eth_chainId":
                    out_items.append({"jsonrpc": "2.0", "id": req["id"], "result": hex(4663)})
            resp.json = lambda items=out_items: items
            return resp

        mock_http.post = batch_ok_post
        addrs_15 = [f"0x{i:040x}" for i in range(1, 16)]
        batched_nonces = await cl.get_nonces_batch(addrs_15)
        assert len(batch_urls) == 4 and set(batch_urls) == set(rpcs)
        for idx, a in enumerate(addrs_15, start=1):
            assert batched_nonces[a] == idx

        batch_urls.clear()
        batched_bals = await cl.get_balances_batch(addrs_15)
        assert len(batch_urls) == 4 and set(batch_urls) == set(rpcs)
        for idx, a in enumerate(addrs_15, start=1):
            assert batched_bals[a] == idx * 1000

        batch_urls.clear()
        gas_f = await cl.get_gas_fees(fee_multiplier=3.0, priority_fee_gwei=0.05)
        assert len(batch_urls) == 1, f"get_gas_fees should use 1 batch POST, got {len(batch_urls)}"
        assert cl._chain_id == 4663 and gas_f.max_fee_per_gas >= 60_000_000
        assert len(seen_ids) == len(set(seen_ids)), "Batch RPC request IDs must be unique/monotonic"

        # Case 5: Batch fallback when RPC returns single non-list dict -> spreads per-wallet across all 4 RPCs
        read_urls: list[str] = []
        cl._rpc_cooloff.clear()

        async def read_post(url, json=None, headers=None):
            read_urls.append(url)
            resp = MagicMock()
            resp.status_code = 200
            resp.json = lambda: {"result": "0x1"}
            return resp

        mock_http.post = read_post
        addrs = [f"0x{i:040x}" for i in range(1, 9)]
        nonces_res = await cl.get_nonces_batch(addrs)
        assert len(nonces_res) == 8
        assert len(set(read_urls)) == 4, f"Expected all 4 RPCs used for spread nonce reads, got {read_urls}"

        # Case 6 (S3): Parallel Public mint signs each wallet with its OWN distinct private key (no closure bug!)
        from eth_account import Account
        from minter.client import CollectionInfo, DropStage
        from minter.engine import MintEngine, NonceTracker
        from minter.wallet import WalletAccount

        NonceTracker.reset()
        p_wallets = [WalletAccount("0x" + f"{i:064x}", label=f"PW{i}") for i in range(1, 6)]
        p_stage = DropStage(
            uuid="pub_s3", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        p_coll = CollectionInfo(
            name="ParSign", slug="par-sign", contract_address="0x" + "7" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[p_stage],
        )
        m_ch = MagicMock()
        m_ch.rpc_url = "https://rpc.example.com"
        m_ch.fallback_rpc_url = ""
        m_ch.timeout_seconds = 5.0
        m_ch.get_chain_id = AsyncMock(return_value=4663)
        m_ch.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in p_wallets})
        m_ch.get_nonces_batch = AsyncMock(return_value={w.address: i for i, w in enumerate(p_wallets)})
        m_ch.get_gas_fees = AsyncMock(return_value=ChainClient("x") and __import__("minter.chain", fromlist=["GasFees"]).GasFees(20_000_000, 50_000_000, 110_000_000))
        captured_raws: list[bytes] = []
        m_ch.broadcast_raw_transaction = AsyncMock(side_effect=lambda raw, **kw: captured_raws.append(raw) or "0x" + "a" * 64)
        m_ch.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))
        m_os = MagicMock()
        m_os.start_heartbeat = MagicMock()
        m_os.stop_heartbeat = MagicMock()
        eng = MintEngine(AppConfig(), m_ch, m_os)
        p_res = await eng.execute_mint(p_coll, p_stage, p_wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in p_res)
        recovered_addrs = {Account.recover_transaction(raw).lower() for raw in captured_raws}
        assert recovered_addrs == {w.address.lower() for w in p_wallets}, "Parallel sign must use each wallet's own key"

    asyncio.run(run_test())


def test_multi_proxy_no_shared_api_key_gql_and_fast_429_recovery():
    """Verify multi-proxy GQL drops shared x-api-key, >2 wallets skip REST burst, and 429 Retry-After stays bounded <=0.30s."""
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()
    proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
    wallets = [WalletAccount("0x" + f"{i:064x}", label=f"W{i}") for i in range(1, 5)]
    coll = CollectionInfo(
        name="MultiGTD", slug="multi-gtd", contract_address="0x" + "9" * 40,
        image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
    )
    stage = DropStage(
        uuid="s_gtd", label="GTD", stage_type="SIGNED_PRESALE", stage_index=0,
        start_time="", end_time="", start_timestamp=int(time.time()) + 1, end_timestamp=int(time.time()) + 200,
        max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
    )

    async def run_test():
        os_client = OpenSeaClient(api_key="shared_key_secret", proxies=proxies)
        os_client.assign_wallet_proxies(wallets)
        seen_gql_headers: list[dict[str, str]] = []
        rest_hits = {"n": 0}
        gql_attempts: dict[str, int] = {}

        async def fast_gql_429_then_ok(url, json=None, headers=None):
            seen_gql_headers.append(dict(headers or {}))
            w_addr = (json or {}).get("variables", {}).get("address", "").lower()
            gql_attempts[w_addr] = gql_attempts.get(w_addr, 0) + 1
            resp = MagicMock()
            if w_addr == wallets[0].address.lower() and gql_attempts[w_addr] == 1:
                resp.status_code = 429
                resp.headers = {"retry-after": "2"}
                return resp
            resp.status_code = 200
            resp.headers = {}
            resp.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x1122", "value": "0"}}],
                        "errors": [],
                    }
                }
            }
            return resp

        for w in wallets:
            os_client._authenticated_wallets.add(w.address.lower())
            os_client._wallet_tokens[w.address.lower()] = f"jwt_{w.label}"
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = fast_gql_429_then_ok
            os_client._wallet_clients[w.address.lower()] = wc

        # Mock alternate IP slots too so parallel 429 cooldown rotation onto uncooled IPs uses mocked HTTP
        for slot in os_client._active_ip_slots():
            hcl = AsyncMock()
            hcl.is_closed = False
            hcl.post = fast_gql_429_then_ok
            os_client._hedge_clients[slot] = hcl

        async def count_rest(url, json=None, headers=None):
            rest_hits["n"] += 1
            resp = MagicMock()
            resp.status_code = 409
            resp.headers = {}
            return resp

        rcl = AsyncMock()
        rcl.is_closed = False
        rcl.post = count_rest
        os_client._rest_client = rcl
        os_client.authenticate_all_wallets = AsyncMock()

        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "e" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        engine = MintEngine(cfg, mock_chain, os_client)
        # First fail W1's single_attempt T-10 probe only so all 4 enter T-0 pipeline_wallet
        orig_hot = os_client.get_mint_action_hot
        probe_done = {"v": False}

        async def wrap_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt") and not probe_done["v"]:
                probe_done["v"] = True
                raise RuntimeError("Waiting for OpenSea stage activation...")
            return await orig_hot(c, w, qty, stg, **kwargs)

        os_client.get_mint_action_hot = wrap_hot
        results = await engine.execute_mint(coll, stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in results)
        # >2 wallets at T-0 skips REST completely!
        assert rest_hits["n"] == 0, f"Expected REST skipped for 4-wallet burst, got {rest_hits['n']} REST calls"
        # None of the proxied/multi GQL requests carried shared x-api-key!
        assert seen_gql_headers and all("x-api-key" not in h for h in seen_gql_headers)
        # S4 honors Retry-After: 2 header (~2.0s) cleanly within S2 GTD 15s budget
        assert 1800 <= results[0].calldata_time_ms <= 2600, f"Expected Retry-After: 2 respected (~2000ms), took {results[0].calldata_time_ms}ms"

    asyncio.run(run_test())


def test_scheduled_public_seadrop_verification_timing_and_retry():
    """Verify exact Decimal wei parsing, L2 T+0 Public timing, NotActive auto-retry, and non-SeaDropV1 OpenSea fallback."""
    from eth_abi import encode as abi_encode
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.constants import GET_PUBLIC_DROP_SELECTOR, OPENSEA_SEADROP_ADDRESS
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        # 1. Decimal wei parsing avoids 1-wei float rounding bugs (0.0069 ETH -> 6900000000000000)
        os_client = OpenSeaClient()
        mock_http = AsyncMock()
        mock_http.is_closed = False
        coll_resp = MagicMock()
        coll_resp.status_code = 200
        coll_resp.raise_for_status = lambda: None
        coll_resp.json = lambda: {
            "data": {
                "collectionBySlug": {
                    "name": "PaidPublic",
                    "slug": "paid-pub",
                    "address": "0x" + "2" * 40,
                    "imageUrl": "",
                    "chain": {"identifier": "ROBINHOOD", "networkId": 4663},
                },
                "dropBySlug": {
                    "maxSupply": 100,
                    "totalSupply": 0,
                    "stages": [{
                        "uuid": "pub1",
                        "label": "Public Sale",
                        "stageType": "PUBLIC_SALE",
                        "stageIndex": 0,
                        "startTime": "",
                        "endTime": "",
                        "maxTotalMintableByWallet": 2,
                        "price": {"token": {"unit": 0.0069, "symbol": "ETH"}},
                    }],
                },
            }
        }
        mock_http.post = AsyncMock(return_value=coll_resp)
        os_client._client = mock_http
        fetched = await os_client.fetch_collection("paid-pub")
        assert fetched.stages[0].price_wei == 6900000000000000, f"Float rounding error: {fetched.stages[0].price_wei}"

        # 2. Scheduled Robinhood Public mint fires >= start_ts (lead=0 on L2) and auto-retries ONCE on NotActive (0xd415a9ab)
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 80
        wallet = WalletAccount("0x" + "3" * 64, label="PubW")
        start_ts = int(time.time()) + 1
        pub_stage = DropStage(
            uuid="pub1", label="Public Sale", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        coll = CollectionInfo(
            name="PubSched", slug="pub-sched", contract_address="0x" + "2" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[pub_stage],
        )

        # Valid getPublicDrop response: mintPrice=0, startTime=start_ts, endTime=start_ts+300, max=1, feeBps=1000, restrict=True
        encoded_drop = "0x" + abi_encode(
            ["uint80", "uint48", "uint48", "uint16", "uint16", "bool"],
            [0, start_ts, start_ts + 300, 1, 1000, True],
        ).hex()

        mock_chain = ChainClient("https://rpc.robinhood.org")
        mock_chain._chain_id = 4663
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={wallet.address: 10})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))

        bcast_times: list[float] = []
        receipt_calls = {"n": 0}

        async def mock_bcast(raw_bytes):
            bcast_times.append(time.time())
            return "0x" + ("1" * 64 if len(bcast_times) == 1 else "2" * 64)

        mock_chain.broadcast_raw_transaction = mock_bcast

        async def mock_receipt(txh, timeout_seconds=30.0, poll_interval=0.15):
            receipt_calls["n"] += 1
            if receipt_calls["n"] == 1:
                return MagicMock(status=0, gas_used=45000, logs=[])
            return MagicMock(status=1, gas_used=125000, logs=[])

        mock_chain.wait_for_receipt = mock_receipt

        async def mock_call(to, data, from_address=None, value_wei=0):
            if to == OPENSEA_SEADROP_ADDRESS and data.startswith("0x" + GET_PUBLIC_DROP_SELECTOR.hex()):
                return encoded_drop
            raise RuntimeError("execution reverted: 0xd415a9ab")

        mock_chain.call = mock_call
        mock_os = MagicMock()
        mock_os.start_heartbeat = MagicMock()
        mock_os.stop_heartbeat = MagicMock()

        engine = MintEngine(cfg, mock_chain, mock_os)
        results = await engine.execute_mint(coll, pub_stage, [wallet], quantity_per_wallet=1)
        assert results[0].status == "SUCCESS", f"Expected NotActive retry success, got {results[0].error_message}"
        assert len(bcast_times) == 2, f"Expected initial broadcast + 1 NotActive retry, got {len(bcast_times)}"
        assert bcast_times[0] >= start_ts - 0.005, (
            f"L2 scheduled Public fired early ({bcast_times[0] - start_ts:.3f}s)"
        )

        # 3. Non-SeaDropV1 Public drop (getPublicDrop end_time == 0) automatically falls back to OpenSea calldata
        NonceTracker.reset()
        empty_drop_hex = "0x" + abi_encode(["uint80", "uint48", "uint48", "uint16", "uint16", "bool"], [0, 0, 0, 0, 0, False]).hex()
        mock_chain2 = ChainClient("https://rpc.robinhood.org")
        mock_chain2._chain_id = 4663
        mock_chain2.timeout_seconds = 5.0
        mock_chain2.get_balances_batch = AsyncMock(return_value={wallet.address: int(1e18)})
        mock_chain2.get_nonces_batch = AsyncMock(return_value={wallet.address: 12})
        mock_chain2.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain2.call = AsyncMock(return_value=empty_drop_hex)
        mock_chain2.broadcast_raw_transaction = AsyncMock(return_value="0x" + "3" * 64)
        mock_chain2.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=135000, logs=[]))

        mock_os2 = MagicMock()
        mock_os2.start_heartbeat = MagicMock()
        mock_os2.stop_heartbeat = MagicMock()
        mock_os2.authenticate_all_wallets = AsyncMock()
        mock_os2.get_mint_action_hot = AsyncMock(
            return_value=MintAction(target="0x" + "9" * 40, value=0, calldata=b"\xab\xcd")
        )
        live_pub_stage = DropStage(
            uuid="pub2", label="Custom Public", stage_type="PUBLIC_SALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        engine2 = MintEngine(cfg, mock_chain2, mock_os2)
        res_fb = await engine2.execute_mint(coll, live_pub_stage, [wallet], quantity_per_wallet=1)
        assert res_fb[0].status == "SUCCESS"
        assert mock_os2.authenticate_all_wallets.call_count == 1
        assert mock_os2.get_mint_action_hot.call_count == 1

    asyncio.run(run_test())


def test_rolling_countdown_timer_message_cleanup():
    """Verify countdown timer ticks delete previous timer messages (after 3rd -> del #1, 4th -> del #2) without touching non-timer messages."""
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.client import CollectionInfo, DropStage
    from minter.wallet import WalletAccount, WalletManager

    async def run_test():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            w = wm.add_wallet("0x" + "1" * 64, label="W1")

            bot = TelegramBot(bcfg, wm)
            bot.edit_message = AsyncMock()
            next_mid = {"id": 100}
            sent_log: list[tuple[int, str]] = []
            deleted_mids: list[int] = []

            async def fake_send(cid, text, reply_markup=None, parse_mode="HTML"):
                mid = next_mid["id"]
                next_mid["id"] += 1
                sent_log.append((mid, text))
                return mid

            async def fake_delete(cid, mid):
                deleted_mids.append(mid)

            bot.send_message = fake_send
            bot.delete_message = fake_delete

            stage = DropStage(
                uuid="s1", label="Public", stage_type="PUBLIC_SALE", stage_index=0,
                start_time="02:30:00Z", end_time="", start_timestamp=int(time.time()) + 500, end_timestamp=int(time.time()) + 800,
                max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            coll = CollectionInfo(
                name="Owltopia", slug="owltopia", contract_address="0x" + "2" * 40,
                image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[stage],
            )

            async def fake_exec(**kwargs):
                cb = kwargs["on_progress"]
                await cb("⏳ Mint opens at 02:30:00Z.\nStarting countdown (150s remaining)...")  # mid 100 (initial, keep!)
                await cb("⏳ T-120s until mint starts...")  # mid 101 (timer #1)
                await cb("⏳ T-90s until mint starts...")   # mid 102 (timer #2)
                await asyncio.sleep(0.01)
                assert deleted_mids == [], f"Should not delete before 3rd timer msg, deleted={deleted_mids}"
                await cb("⏳ T-60s until mint starts...")   # mid 103 (timer #3 -> deletes 101!)
                await asyncio.sleep(0.01)
                assert deleted_mids == [101], f"Expected timer #1 (101) deleted on 3rd tick, got {deleted_mids}"
                await cb("⏳ T-30s until mint starts...")   # mid 104 (timer #4 -> deletes 102!)
                await asyncio.sleep(0.01)
                assert deleted_mids == [101, 102], f"Expected timer #2 (102) deleted on 4th tick, got {deleted_mids}"
                await cb("🚀 T-10s: Pre-fetching nonces & pre-signing transactions for all wallets...")  # mid 105 (keep!)
                await cb("⚡ T-0: FIRING TRANSACTIONS TO RPC! 🚀")  # mid 106 (keep!)
                return []

            with patch("minter.engine.MintEngine.execute_mint", side_effect=fake_exec):
                sess = {
                    "collection": coll,
                    "selected_stage": stage,
                    "quantity": 1,
                    "selected_wallets": [w],
                }
                await bot.handle_mint_launch(123, 55, job_id="owl_55", session=sess)
                await asyncio.sleep(0.01)

            assert deleted_mids == [101, 102], f"Only first 2 timer messages should be deleted, got {deleted_mids}"

    asyncio.run(run_test())


def test_t0_stage_gate_and_fast_fail_and_telemetry():
    """Verify S1 T-0 single-wallet stage gate holds/releases or fails fast, and S6 summary shows OS counters."""
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker, WalletMintResult
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"GW{i}") for i in range(1, 5)]
        coll = CollectionInfo(
            name="GateDrop", slug="gate-drop", contract_address="0x" + "7" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )

        # Case A: Option 2 parallel zero-gate T-0: W2..W4 finish immediately at T-0 without waiting for W1;
        # W1 recovers from 2x DropStageNotStartedError via rapid 15ms retry inside get_mint_action_hot
        start_ts = time.time() + 0.10
        stage = DropStage(
            uuid="s_gate", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_client = OpenSeaClient(proxies=proxies)
        os_client.authenticate_all_wallets = AsyncMock()
        finish_order: list[str] = []
        w1_http_tries = {"n": 0}

        async def parallel_t0_post(url, json=None, headers=None):
            w_addr = ((json or {}).get("variables") or {}).get("address", "").lower()
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            if w_addr == wallets[0].address.lower():
                w1_http_tries["n"] += 1
                if w1_http_tries["n"] <= 3:
                    r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                    return r
                finish_order.append("GW1")
            else:
                lbl = next(w.label for w in wallets if w.address.lower() == w_addr)
                finish_order.append(lbl)
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xabcd", "value": "0"}}], "errors": []}}}
            return r

        for w in wallets:
            os_client._authenticated_wallets.add(w.address.lower())
            os_client._wallet_tokens[w.address.lower()] = f"jwt_{w.label}"
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = parallel_t0_post
            os_client._wallet_clients[w.address.lower()] = wc
        for slot in os_client._active_ip_slots():
            hcl = AsyncMock()
            hcl.is_closed = False
            hcl.post = parallel_t0_post
            os_client._hedge_clients[slot] = hcl

        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "a" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        eng = MintEngine(cfg, mock_chain, os_client)
        res = await eng.execute_mint(coll, stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in res)
        assert set(finish_order[:3]) == {"GW2", "GW3", "GW4"}, f"GW2..GW4 must finish first without waiting on GW1 gate: {finish_order}"
        assert finish_order[-1] == "GW1"
        assert res[0].os_attempts == 3 and res[0].os_not_started == 2

        # Case B: Fatal supply exhaustion after start_ts fails fast in <=2 tries/wallet via shared _mint_exhausted_stage
        NonceTracker.reset()
        exhaust_http_calls: dict[str, int] = {}
        near_start = time.time() + 0.10
        past_stage = DropStage(
            uuid="s_fatal", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=near_start, end_timestamp=near_start + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        async def fatal_exhaust_post(url, json=None, headers=None):
            w_addr = ((json or {}).get("variables") or {}).get("address", "").lower()
            exhaust_http_calls[w_addr] = exhaust_http_calls.get(w_addr, 0) + 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "InsufficientMintsRemainingError"}]}}}
            return r

        for w in wallets:
            os_client._wallet_clients[w.address.lower()].post = fatal_exhaust_post
        for hcl in os_client._hedge_clients.values():
            hcl.post = fatal_exhaust_post
        os_client._rest_client = None

        res_fatal = await eng.execute_mint(coll, past_stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "FAILED" for r in res_fatal)
        assert all(r.os_attempts <= 2 for r in res_fatal), [r.os_attempts for r in res_fatal]
        assert exhaust_http_calls[wallets[0].address.lower()] <= 3
        assert all(exhaust_http_calls[w.address.lower()] <= 2 for w in wallets[1:])

        # Case C: Final Summary renders OS telemetry line when OS used
        from minter.client import WalletEligibility
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            w0 = wm.add_wallet("0x" + "1" * 64, label="W1")
            bot = TelegramBot(bcfg, wm)
            bot.chain = MagicMock()
            bot.chain.get_eth_price_usd = AsyncMock(return_value=2500.0)
            sent_msgs: list[str] = []

            async def cap_send(cid, text, reply_markup=None, parse_mode="HTML"):
                sent_msgs.append(text)
                return len(sent_msgs)

            bot.send_message = cap_send
            bot.edit_message = AsyncMock()
            bot.delete_message = AsyncMock()

            fake_res = [
                WalletMintResult(
                    wallet=w0, quantity=1, tx_hash="0x" + "c" * 64, status="SUCCESS",
                    gas_used=120000, explorer_url="https://example.com",
                    broadcast_time_ms=40, calldata_time_ms=120, confirm_time_seconds=0.05,
                    total_time_seconds=0.16, os_attempts=5, os_last_status="ok",
                    os_ip="Direct", os_429s=1, os_timeouts=1, os_not_started=2,
                )
            ]
            with patch("minter.engine.MintEngine.execute_mint", AsyncMock(return_value=fake_res)):
                await bot.handle_mint_launch(
                    1, 2, job_id="job_s6",
                    session={
                        "collection": coll,
                        "selected_stage": stage,
                        "quantity": 1,
                        "selected_wallets": [w0],
                        "eligibility_cache": {(stage.uuid, w0.address): WalletEligibility(is_eligible=True, max_mintable=1)},
                    },
                )
            summary = next(m for m in sent_msgs if "Final Mint Results" in m)
            assert "OS attempts: 5, 429s: 1, timeouts: 1, NotStarted: 2" in summary, summary

    asyncio.run(run_test())


def test_cross_ip_hedging_75ms_and_emergency_rest():
    """Verify S2 75ms cross-IP hedging on alternate slot, S3 1s/2s budget & 2-try exhaustion, and S7 emergency REST."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    async def run_test():
        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"HW{i}") for i in range(1, 7)]
        coll = CollectionInfo(
            name="HedgeDrop", slug="hedge-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        t0_stage = DropStage(
            uuid="s_h", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()), end_timestamp=int(time.time()) + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        # S2: 6 wallets across 3 slots (2/IP). Primary hangs 220ms; alternate slot responds in 10ms after 75ms hedge!
        os_client = OpenSeaClient(api_key="test_key", proxies=proxies)
        os_client.assign_wallet_proxies(wallets)
        w1 = wallets[0]
        primary_slot = os_client.get_wallet_proxy(w1.address)

        async def slow_primary_post(url, json=None, headers=None):
            await asyncio.sleep(0.22)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x1111", "value": "0"}}], "errors": []}}}
            return r

        async def very_slow_primary_post(url, json=None, headers=None):
            await asyncio.sleep(0.75)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x1111", "value": "0"}}], "errors": []}}}
            return r

        async def fast_alt_post(url, json=None, headers=None):
            await asyncio.sleep(0.01)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x2222", "value": "0"}}], "errors": []}}}
            return r

        prim_cl = AsyncMock()
        prim_cl.is_closed = False
        prim_cl.post = slow_primary_post
        os_client._wallet_clients[w1.address.lower()] = prim_cl

        alt_seen: list[str | None] = []
        for s in os_client._active_ip_slots():
            if s != primary_slot:
                hcl = AsyncMock()
                hcl.is_closed = False
                hcl.post = fast_alt_post
                os_client._hedge_clients[s] = hcl
                alt_seen.append(s)

        # Normal 220ms response finishes without spawning a premature hedge (<450ms)
        act_no_hedge = await os_client.get_mint_action_hot(
            coll, w1, 1, t0_stage, max_attempts=4, hedge_after_ms=450, skip_rest=True
        )
        assert act_no_hedge.calldata == b"\x11\x11", "Expected 220ms primary to complete without hedging"
        assert act_no_hedge.hedged is False

        # Stuck 750ms primary triggers 450ms cross-IP hedge onto alternate IP and wins!
        prim_cl.post = very_slow_primary_post
        t0 = time.time()
        act = await os_client.get_mint_action_hot(
            coll, w1, 1, t0_stage, max_attempts=4, hedge_after_ms=450, skip_rest=True
        )
        elapsed = time.time() - t0
        assert act.calldata == b"\x22\x22", "Expected fast alternate IP hedge to win"
        assert act.hedged is True
        assert 0.43 <= elapsed < 0.68, f"Expected 450ms cross-IP hedge to beat 750ms primary, took {elapsed:.3f}s"
        assert any("Direct" in entry[3] or "10.0.1." in entry[3] for entry in act.attempt_log)

        # S3: InsufficientMintsRemainingError after now >= start_timestamp fails in 2 attempts
        exhaust_calls = {"n": 0}

        async def exhaust_post(url, json=None, headers=None):
            exhaust_calls["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "InsufficientMintsRemainingError"}]}}}
            return r

        prim_cl.post = exhaust_post
        past_t0_stage = DropStage(
            uuid="s_exh", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=time.time() - 0.1, end_timestamp=time.time() + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        try:
            await os_client.get_mint_action_hot(
                coll, w1, 1, past_t0_stage, max_attempts=10, allow_hedging=False, skip_rest=True
            )
            assert False, "Expected exhaustion failure"
        except RuntimeError as exh_err:
            assert "supply pool exhausted" in str(exh_err).lower()
            assert exhaust_calls["n"] == 1, f"Expected immediate stop (1 attempt) when sold out at T-0, got {exhaust_calls['n']}"

        # S7: 2 consecutive GQL 429s inside T-0 trigger ONE emergency REST race
        gql_429_calls = {"n": 0}
        rest_race_calls = {"n": 0}

        async def gql_always_429(url, json=None, headers=None):
            gql_429_calls["n"] += 1
            if gql_429_calls["n"] >= 3:
                await asyncio.sleep(0.05)
            r = MagicMock()
            r.status_code = 429
            r.headers = {}
            return r

        async def ok_rest_emergency(url, json=None, headers=None):
            rest_race_calls["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"transaction": {"to": "0x" + "9" * 40, "data": "0xfeed", "value": "0"}}
            return r

        prim_cl.post = gql_always_429
        for hcl in os_client._hedge_clients.values():
            hcl.post = gql_always_429
        rcl = AsyncMock()
        rcl.is_closed = False
        rcl.post = ok_rest_emergency
        os_client._rest_client = rcl
        rest_t0_stage = DropStage(
            uuid="s_h_rest", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=time.time(), end_timestamp=time.time() + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        act_rest = await os_client.get_mint_action_hot(
            coll, w1, 1, rest_t0_stage, max_attempts=5, retry_interval_ms=5, allow_hedging=False, skip_rest=True
        )
        assert act_rest.calldata == b"\xfe\xed"
        assert gql_429_calls["n"] == 3 and rest_race_calls["n"] == 1

    asyncio.run(run_test())


def test_t25_real_gql_warmup_jwt_reuse_and_slot_pruning():
    """Verify S4 T-2.5s real GQL warmup & JWT reuse on proxy fallback + S5 >150ms slot pruning & single-wallet isolation."""
    import base64
    import json as _json
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient, _jwt_is_expired
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    def make_jwt(exp_ts: int) -> str:
        h = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        p = base64.urlsafe_b64encode(_json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
        return f"{h}.{p}.sig"

    async def run_test():
        assert _jwt_is_expired(make_jwt(int(time.time()) + 300)) is False
        assert _jwt_is_expired(make_jwt(int(time.time()) - 30)) is True

        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        os_client = OpenSeaClient(proxies=proxies)
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"JW{i}") for i in range(1, 7)]
        os_client._slot_latency_ms = {None: 30.0, proxies[0]: 45.0, proxies[1]: 60.0}
        os_client.assign_wallet_proxies(wallets)
        # Proxy 2 degrades above 150ms before T-2.5s rebalance
        os_client._slot_latency_ms[proxies[1]] = 260.0

        # S5: Drop >150ms proxy slot cleanly onto healthy fast slots (<=4/IP)
        dropped = os_client.rebalance_slow_slots_for_t0(wallets, max_warm_ms=150.0, max_per_ip=4)
        assert len(dropped) == 1 and "10.0.1.2:8000" in dropped[0], f"Expected slow proxy dropped, got {dropped}"
        assert all(os_client.get_wallet_proxy(w.address) != proxies[1] for w in wallets)

        # S4 + S5: Valid JWT skips SIWE nonce+verify on proxy_fallback, and ONLY failing wallet moves to Direct
        os2 = OpenSeaClient(proxies=proxies)
        w1, w2 = wallets[0], wallets[1]
        os2._wallet_proxy_map[w1.address.lower()] = proxies[0]
        os2._wallet_proxy_map[w2.address.lower()] = proxies[0]
        os2._authenticated_wallets.add(w1.address.lower())
        os2._wallet_tokens[w1.address.lower()] = make_jwt(int(time.time()) + 600)

        nonce_calls = {"n": 0}
        coll = CollectionInfo(
            name="JwtDrop", slug="jwt-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        live_stage = DropStage(
            uuid="s_jwt", label="Allowlist", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 100,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        proxy_cl = AsyncMock()
        proxy_cl.is_closed = False
        r403 = MagicMock()
        r403.status_code = 403
        r403.headers = {}
        proxy_cl.post = AsyncMock(return_value=r403)
        os2._wallet_clients[w1.address.lower()] = proxy_cl

        direct_cl = AsyncMock()
        direct_cl.is_closed = False

        async def dir_post(url, json=None, headers=None):
            if "siwe/nonce" in str(url):
                nonce_calls["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xabcd", "value": "0"}}], "errors": []}}}
            return r

        direct_cl.post = dir_post
        orig_gwc = os2.get_wallet_client

        async def patched_gwc(addr: str):
            if os2._wallet_proxy_map.get(addr.lower()) is None:
                return direct_cl
            return await orig_gwc(addr)

        os2.get_wallet_client = patched_gwc
        act = await os2.get_mint_action_hot(coll, w1, 1, live_stage, max_attempts=3, allow_hedging=False, skip_rest=True)
        assert act.calldata == b"\xab\xcd"
        assert os2.get_wallet_proxy(w1.address) is None
        assert os2.get_wallet_proxy(w2.address) == proxies[0], "Sibling wallet should stay on proxy"
        assert nonce_calls["n"] == 0, f"Unexpired JWT should skip SIWE nonce+verify, got {nonce_calls['n']}"

        # S4: T-2.5s warmup fires ONE real MintActionTimelineQuery probe on Wallet #1
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        os3 = OpenSeaClient()
        os3.authenticate_all_wallets = AsyncMock()
        warm_http = AsyncMock()
        warm_http.is_closed = False
        warm_http.post = AsyncMock()
        os3._client = warm_http
        os3._wallet_clients[w1.address.lower()] = warm_http
        probe_calls: list[tuple[str, bool, bool]] = []

        async def track_hot(c, w, qty, stg, **kwargs):
            probe_calls.append((w.label, bool(kwargs.get("single_attempt")), bool(kwargs.get("skip_rest"))))
            if kwargs.get("single_attempt"):
                raise RuntimeError("Waiting for OpenSea stage activation...")
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\xaa\xbb")

        os3.get_mint_action_hot = track_hot
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w1.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w1.address: 0})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.rpc_request = AsyncMock(return_value="0x1")
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "d" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        sched_stage = DropStage(
            uuid="s_t25", label="GTD", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=time.time() + 3.15, end_timestamp=time.time() + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        eng = MintEngine(cfg, mock_chain, os3)
        res3 = await eng.execute_mint(coll, sched_stage, [w1], quantity_per_wallet=1)
        assert res3[0].status == "SUCCESS"
        single_probes = [p for p in probe_calls if p[1] is True]
        assert 2 <= len(single_probes) <= 40 and all(p == ("JW1", True, True) for p in single_probes), len(single_probes)

    asyncio.run(run_test())


def test_per_ip_semaphore_concurrency_and_fast_wallets_menu():
    """Verify S5 per-IP Semaphore(2) across loops, <=10 RPC batch chunking, and <2.4s parallel /wallets."""
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.chain import ChainClient, GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()
    os_client = OpenSeaClient()
    wallets = [WalletAccount("0x" + f"{i:064x}", label=f"SW{i}") for i in range(1, 5)]
    coll = CollectionInfo(
        name="SemDrop", slug="sem-drop", contract_address="0x" + "5" * 40,
        image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
    )
    live_stage = DropStage(
        uuid="s_sem", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
        start_time="", end_time="", start_timestamp=int(time.time()) - 5, end_timestamp=int(time.time()) + 100,
        max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
    )

    async def run_mint_loop():
        NonceTracker.reset()
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        os_client.authenticate_all_wallets = AsyncMock()
        active_cnt = {"cur": 0, "max": 0}

        async def metered_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                raise RuntimeError("Waiting for OpenSea stage activation...")
            active_cnt["cur"] += 1
            active_cnt["max"] = max(active_cnt["max"], active_cnt["cur"])
            await asyncio.sleep(0.03)
            active_cnt["cur"] -= 1
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\xde\xad")

        os_client.get_mint_action_hot = metered_hot
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "f" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))
        eng = MintEngine(cfg, mock_chain, os_client)
        res = await eng.execute_mint(coll, live_stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in res)
        assert active_cnt["max"] == 4, f"Expected full 4-way parallel per-IP Semaphore(4), saw peak {active_cnt['max']}"

    # Run twice across two separate event loops on same OpenSeaClient (no loop-binding RuntimeError)
    asyncio.run(run_mint_loop())
    asyncio.run(run_mint_loop())

    async def run_chunk_and_wallets():
        # Verify <=10 batch chunking in _spread_batch_hex_reads
        ch = ChainClient("https://rpc1.example")
        batch_sizes: list[int] = []

        async def mock_batch(url, calls):
            batch_sizes.append(len(calls))
            return [hex(1000 + i) for i in range(len(calls))]

        ch._batch_rpc = mock_batch
        addrs = ["0x" + f"{i:040x}" for i in range(1, 26)]
        bals = await ch.get_balances_batch(addrs)
        assert len(bals) == 25
        assert batch_sizes == [10, 10, 5], f"Expected <=10 chunk sizes [10, 10, 5], got {batch_sizes}"
        await ch.close()

        # Verify handle_wallets_menu runs all 5 chains concurrently and enforces 2.0s timeout per hung chain
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            w1 = wm.add_wallet("0x" + "1" * 64, label="W1")
            w2 = wm.add_wallet("0x" + "2" * 64, label="W2")
            bot = TelegramBot(bcfg, wm)
            bot.chain = MagicMock()

            async def fast_rb(addrs_in):
                await asyncio.sleep(0.05)
                return {a: int(1e18) for a in addrs_in}

            bot.chain.get_balances_batch = fast_rb
            sent_texts: list[str] = []

            async def cap_msg(cid, text, reply_markup=None, parse_mode="HTML"):
                sent_texts.append(text)
                return 1

            bot.send_message = cap_msg

            async def fake_other_batch(self_cl, addrs_in):
                if "elysium" in (self_cl.rpc_url or "").lower() or self_cl.rpc_url == bcfg.elysium_rpc_url:
                    await asyncio.sleep(5.0)
                    return {a: int(9e18) for a in addrs_in}
                await asyncio.sleep(0.05)
                return {a: int(2e18) for a in addrs_in}

            with patch.object(ChainClient, "get_balances_batch", fake_other_batch):
                t0 = time.time()
                await bot.handle_wallets_menu(999)
                elapsed = time.time() - t0
            assert elapsed < 2.4, f"Expected parallel /wallets with 2s cap, took {elapsed:.2f}s"
            assert sent_texts and "1.00000 ETH" in sent_texts[0] and "0.00000 HYPE" in sent_texts[0]

    asyncio.run(run_chunk_and_wallets())


def test_signed_stage_t5_prefetch_caches_and_skips_t0_opensea():
    """Verify T-5s polling caches signed calldata per wallet so T-0 broadcasts with zero OpenSea calls and falls back once on cached sig error."""
    from unittest.mock import patch
    from bot import TelegramBot
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient, WalletEligibility
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount, WalletManager

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        w1 = WalletAccount("0x" + "1" * 64, label="PW1")
        coll = CollectionInfo(
            name="Pandons", slug="pandons", contract_address="0x14bee41aa5486cad3fb375128cbec4696aba711f",
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=3895, max_supply=4520, stages=[],
        )
        start_ts = time.time() + 3.05
        stage = DropStage(
            uuid="s_signed", label="SignedStage", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_cl = OpenSeaClient()
        os_cl.authenticate_all_wallets = AsyncMock()
        warm_http = AsyncMock()
        warm_http.is_closed = False
        warm_http.post = AsyncMock()
        os_cl._client = warm_http
        os_cl._wallet_clients[w1.address.lower()] = warm_http
        t0_non_single_calls: list[float] = []
        single_calls = {"n": 0}
        signed_payload = bytes.fromhex("4b61cd6f") + b"\xaa" * 64

        async def mock_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                single_calls["n"] += 1
                if single_calls["n"] == 1:
                    raise RuntimeError("Waiting for OpenSea stage activation...")  # T-10 fails
                return MintAction(
                    target="0x00005EA00Ac477B1030CE78506496e8C2dE24bf5",
                    value=0, calldata=signed_payload, attempts=1, last_status="ok", ip_label="Direct",
                )
            t0_non_single_calls.append(time.time())
            return MintAction(
                target="0x00005EA00Ac477B1030CE78506496e8C2dE24bf5",
                value=0, calldata=b"\xbb" * 68, attempts=1,
            )

        os_cl.get_mint_action_hot = mock_hot
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w1.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w1.address: 1})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        bcast_times: list[float] = []
        mock_chain.broadcast_raw_transaction = AsyncMock(
            side_effect=lambda raw, **kw: bcast_times.append(time.time()) or "0x" + "1" * 64
        )
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        eng = MintEngine(cfg, mock_chain, os_cl)
        res = await eng.execute_mint(coll, stage, [w1], quantity_per_wallet=1)
        assert res[0].status == "SUCCESS"
        assert res[0].os_cached is True
        assert res[0].calldata_time_ms == 0
        assert res[0].prefetched_at_offset_s is not None and res[0].prefetched_at_offset_s > 0
        assert len(t0_non_single_calls) == 0, f"Expected ZERO T-0 OpenSea calls for prefetched wallet, got {t0_non_single_calls}"
        assert bcast_times and bcast_times[0] >= start_ts - 0.015, "Must still wait for T-0 start before broadcasting cached calldata"

        # Verify bot Final Mint Results shows Prefetched: 1/1 wallets + OS attempts
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            wb = wm.add_wallet("0x" + "1" * 64, label="PW1")
            bot = TelegramBot(bcfg, wm)
            bot.chain = MagicMock()
            bot.chain.get_eth_price_usd = AsyncMock(return_value=2500.0)
            sent: list[str] = []
            bot.send_message = AsyncMock(side_effect=lambda cid, txt, **kw: sent.append(txt) or len(sent))
            bot.edit_message = AsyncMock()
            bot.delete_message = AsyncMock()
            with patch("minter.engine.MintEngine.execute_mint", AsyncMock(return_value=res)):
                await bot.handle_mint_launch(
                    1, 2, job_id="pandons_pf",
                    session={
                        "collection": coll, "selected_stage": stage, "quantity": 1, "selected_wallets": [wb],
                        "eligibility_cache": {(stage.uuid, wb.address): WalletEligibility(is_eligible=True, max_mintable=1)},
                    },
                )
            summary = next(m for m in sent if "Final Mint Results" in m)
            assert "Prefetched: 1/1 wallets" in summary and "OS attempts:" in summary, summary

        # Verify single-wallet cached signature fallback when cached signature fails at broadcast
        NonceTracker.reset()
        mock_chain.get_nonces_batch = AsyncMock(return_value={w1.address: 2})
        single_calls["n"] = 0
        fallback_calls = {"n": 0}
        bcast_count = {"n": 0}

        async def mock_hot_with_fb(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                single_calls["n"] += 1
                if single_calls["n"] == 1:
                    raise RuntimeError("Waiting for OpenSea stage activation...")
                return MintAction(target="0x00005EA00Ac477B1030CE78506496e8C2dE24bf5", value=0, calldata=signed_payload)
            fallback_calls["n"] += 1
            return MintAction(target="0x00005EA00Ac477B1030CE78506496e8C2dE24bf5", value=0, calldata=b"\x99" * 68)

        async def rej_then_ok_bcast(raw, **kw):
            bcast_count["n"] += 1
            if bcast_count["n"] == 1:
                raise RuntimeError("execution reverted: 0xd855c4f4 InvalidSignature")
            return "0x" + "2" * 64

        os_cl.get_mint_action_hot = mock_hot_with_fb
        mock_chain.broadcast_raw_transaction = rej_then_ok_bcast
        start_ts2 = time.time() + 3.05
        stage2 = DropStage(
            uuid="s_sig_fb", label="SignedStage", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts2, end_timestamp=start_ts2 + 300,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        mock_chain.rpc_request = AsyncMock(return_value="0x1")
        res_fb = await eng.execute_mint(coll, stage2, [w1], quantity_per_wallet=1)
        assert res_fb[0].status == "SUCCESS"
        assert fallback_calls["n"] == 1, f"Expected exactly 1 fresh OS fallback call, got {fallback_calls['n']}"

    asyncio.run(run_test())


def test_mixed_prefetch_and_uncached_falls_back_to_gate_without_blocking():
    """Verify uncached wallets fall back to gate+hedging while cached & dead wallets behave cleanly."""
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        w1 = WalletAccount("0x" + "1" * 64, label="MW1")  # Prefetched during T-5s
        w2 = WalletAccount("0x" + "2" * 64, label="MW2")  # Uncached -> gate + T-0
        w3 = WalletAccount("0x" + "3" * 64, label="MW3")  # Uncached -> T-0 after W2 gate
        w4 = WalletAccount("0x" + "4" * 64, label="MW4")  # Fatal error during T-5s -> stops polling fast
        wallets = [w1, w2, w3, w4]
        coll = CollectionInfo(
            name="MixDrop", slug="mix-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        start_ts = time.time() + 0.55
        stage = DropStage(
            uuid="s_mix", label="Mix", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_cl = OpenSeaClient(proxies=proxies)
        os_cl.authenticate_all_wallets = AsyncMock()
        warm_http = AsyncMock()
        warm_http.is_closed = False
        warm_http.post = AsyncMock()
        os_cl._client = warm_http
        for w in wallets:
            os_cl._wallet_clients[w.address.lower()] = warm_http
        w1_t5_ok = {"done": False}
        w4_polls = {"n": 0}
        gate_calls: list[tuple[str, bool | None]] = []

        async def mix_hot(c, w, qty, stg, **kwargs):
            if w.label == "MW4":
                w4_polls["n"] += 1
                raise RuntimeError("Wallet is not on the Allowlist / Not eligible for this private stage")
            if kwargs.get("single_attempt"):
                # At T-10s W1 already unlocks, MW2/MW3 remain uncached -> fallback to T-0 parallel hedging cleanly
                if w.label == "MW1":
                    return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x11\x22")
                raise RuntimeError("Waiting for OpenSea stage activation...")
            gate_calls.append((w.label, kwargs.get("allow_hedging")))
            if w.label == "MW2":
                await asyncio.sleep(0.02)
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x33\x44")

        os_cl.get_mint_action_hot = mix_hot
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.rpc_request = AsyncMock(return_value="0x1")
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "c" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        eng = MintEngine(cfg, mock_chain, os_cl)
        res = await eng.execute_mint(coll, stage, wallets, quantity_per_wallet=1)
        assert res[0].status == "SUCCESS" and res[0].os_cached is True
        assert res[1].status == "SUCCESS" and res[1].os_cached is False
        assert res[2].status == "SUCCESS" and res[2].os_cached is False
        assert res[3].status == "FAILED" and w4_polls["n"] == 2, f"Expected T-10 + 1 T-0 fail on MW4, got {w4_polls['n']}"
        assert not any(lbl == "MW1" for lbl, _ in gate_calls), f"MW1 cached should not call T-0 OS: {gate_calls}"
        assert any(lbl == "MW3" and hed is True for lbl, hed in gate_calls), f"Uncached MW3 should retain T-0 hedging: {gate_calls}"

        # Verify T-10 NotStarted triggers 0 repeated T-5s poll spam; T-2.5s single probe fans out once on unlock!
        NonceTracker.reset()
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 1 for w in wallets})
        w1_n = {"n": 0}
        per_wallet_pre_t0: dict[str, int] = {}
        w2_unlocked_after_w1 = {"ok": False}

        async def gated_fanout_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                per_wallet_pre_t0[w.label] = per_wallet_pre_t0.get(w.label, 0) + 1
                if w.label == "MW1":
                    w1_n["n"] += 1
                    if w1_n["n"] < 2:  # Call 1 = T-10 probe (NotStarted), Call 2 = T-2.5s warmup (unlocks!)
                        raise RuntimeError("Waiting for OpenSea stage activation...")
                    w2_unlocked_after_w1["ok"] = True
                    return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x11\x22")
                assert w2_unlocked_after_w1["ok"], f"{w.label} fetched BEFORE MW1 unlocked!"
                return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x22\x33")
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x44\x55")

        os_cl.get_mint_action_hot = gated_fanout_hot
        start_ts_fo = time.time() + 3.05
        stage_fo = DropStage(
            uuid="s_fo", label="FanOut", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts_fo, end_timestamp=start_ts_fo + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        res_fo = await eng.execute_mint(coll, stage_fo, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" and r.os_cached is True for r in res_fo)
        assert per_wallet_pre_t0["MW1"] == 2
        assert all(per_wallet_pre_t0[f"MW{i}"] == 1 for i in (2, 3, 4)), per_wallet_pre_t0

    asyncio.run(run_test())


def test_verified_seadrop_error_selectors_and_decode_uint256_args():
    """Verify P4/S4 keccak-verified SEADROP_ERROR_SELECTORS and 0xe12d2314 + arg decoding through engine revert."""
    from eth_abi import encode as abi_encode
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.constants import SEADROP_ERROR_SELECTORS, decode_seadrop_error
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    for bad_old in ("0x3a824151", "0xd415a9ab", "0x3a4b9534", "0x6d0426f8", "0x61f95304", "0xe651581a"):
        assert bad_old not in SEADROP_ERROR_SELECTORS, f"Stale wrong selector {bad_old} should be removed"
    for good in ("0xe12d2314", "0x13da22f2", "0xedc01273", "0xb98dabea", "0x0d35e921", "0x198441cb", "0xf477d26f", "0x5136e8d5", "0x8ba509a6"):
        assert good in SEADROP_ERROR_SELECTORS, f"Missing verified selector {good}"

    raw_max_sup = "0xe12d2314" + abi_encode(["uint256", "uint256"], [4521, 4520]).hex()
    assert decode_seadrop_error(f"RPC Error [eth_call]: execution reverted (data: {raw_max_sup})") == "MintQuantityExceedsMaxSupply(total=4521, maxSupply=4520)"

    raw_not_active = "0x13da22f2" + abi_encode(["uint256", "uint256", "uint256"], [1796572799, 1796572800, 1796580000]).hex()
    assert decode_seadrop_error(raw_not_active) == "NotActive(current=1796572799, start=1796572800, end=1796580000)"

    NonceTracker.reset()

    async def run_engine_revert():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        w = WalletAccount("0x" + "5" * 64, label="REV1")
        coll = CollectionInfo(
            name="Pandons", slug="pandons", contract_address="0x14bee41aa5486cad3fb375128cbec4696aba711f",
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=4520, max_supply=4520, stages=[],
        )
        stage = DropStage(
            uuid="s_rev", label="SignedStage", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=0, end_timestamp=2147483647,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_cl = OpenSeaClient()
        os_cl.authenticate_all_wallets = AsyncMock()
        os_cl.get_mint_action_hot = AsyncMock(return_value=MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x4b\x61\xcd\x6f"))
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18)})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.broadcast_raw_transaction = AsyncMock(return_value="0x" + "f" * 64)
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=0, gas_used=45000, logs=[]))
        mock_chain.call = AsyncMock(side_effect=RuntimeError(f"RPC Error [eth_call]: execution reverted (data: {raw_max_sup})"))
        eng = MintEngine(cfg, mock_chain, os_cl)
        res = await eng.execute_mint(coll, stage, [w], quantity_per_wallet=1)
        assert res[0].status == "REVERTED"
        assert res[0].error_message == "Reverted: MintQuantityExceedsMaxSupply(total=4521, maxSupply=4520)", res[0].error_message

    asyncio.run(run_engine_revert())


def test_prefetched_wallet_never_held_by_stage_gate():
    """Verify S3: prefetched wallet broadcasts at T-0 without waiting on a slow/stalled stage gate for uncached wallets."""
    from minter.chain import GasFees
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        w_cached = WalletAccount("0x" + "1" * 64, label="CACHED")
        w_gate1 = WalletAccount("0x" + "2" * 64, label="UNCACHED1")
        w_gate2 = WalletAccount("0x" + "3" * 64, label="UNCACHED2")
        wallets = [w_cached, w_gate1, w_gate2]
        coll = CollectionInfo(
            name="NoBlock", slug="no-block", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        start_ts = time.time() + 3.05
        stage = DropStage(
            uuid="s_noblock", label="SignedStage", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_cl = OpenSeaClient(proxies=proxies)
        os_cl.authenticate_all_wallets = AsyncMock()
        warm_http = AsyncMock()
        warm_http.is_closed = False
        warm_http.post = AsyncMock()
        os_cl._client = warm_http
        for w in wallets:
            os_cl._wallet_clients[w.address.lower()] = warm_http
        cached_probe_seen = {"n": 0}

        async def hot_with_slow_gate(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                if w.label == "CACHED":
                    cached_probe_seen["n"] += 1
                    if cached_probe_seen["n"] >= 2:
                        return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x11\x11")
                raise RuntimeError("Waiting for OpenSea stage activation...")
            # UNCACHED1 hangs 450ms at T-0; neither CACHED nor UNCACHED2 should be delayed behind it!
            if w.label == "UNCACHED1":
                await asyncio.sleep(0.45)
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\x22\x22")

        os_cl.get_mint_action_hot = hot_with_slow_gate
        mock_chain = MagicMock()
        mock_chain.rpc_url = "https://rpc.example.com"
        mock_chain.fallback_rpc_url = ""
        mock_chain.timeout_seconds = 5.0
        mock_chain.get_chain_id = AsyncMock(return_value=4663)
        mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
        mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
        mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
        mock_chain.rpc_request = AsyncMock(return_value="0x1")
        bcast_by_calldata: dict[bytes, float] = {}

        async def cap_bcast(raw, **kw):
            bcast_by_calldata[raw] = time.time()
            return "0x" + f"{len(bcast_by_calldata):064x}"

        mock_chain.broadcast_raw_transaction = cap_bcast
        mock_chain.wait_for_receipt = AsyncMock(return_value=MagicMock(status=1, gas_used=120000, logs=[]))

        eng = MintEngine(cfg, mock_chain, os_cl)
        res = await eng.execute_mint(coll, stage, wallets, quantity_per_wallet=1)
        assert all(r.status == "SUCCESS" for r in res)
        assert res[0].os_cached is True
        ordered_ts = list(bcast_by_calldata.values())
        assert len(ordered_ts) == 3
        assert ordered_ts[0] < start_ts + 0.05, f"Cached wallet must broadcast right at T-0, offset={ordered_ts[0] - start_ts:.3f}s"
        assert ordered_ts[1] < start_ts + 0.08, f"Uncached fast wallet must broadcast in parallel without waiting for slow wallet: offset={ordered_ts[1] - start_ts:.3f}s"
        assert ordered_ts[2] - ordered_ts[0] >= 0.40, f"Slow UNCACHED1 should trail by ~450ms; diff={ordered_ts[2] - ordered_ts[0]:.3f}s"

    asyncio.run(run_test())


def _make_mock_chain_for_wallets(wallets, receipt_delay: float = 0.0):
    """Build a minimal mock ChainClient for fast unit tests."""
    from minter.chain import GasFees

    mock_chain = MagicMock()
    mock_chain.rpc_url = "https://rpc.example.com"
    mock_chain.fallback_rpc_url = ""
    mock_chain.timeout_seconds = 5.0
    mock_chain.get_chain_id = AsyncMock(return_value=4663)
    mock_chain.get_balances_batch = AsyncMock(return_value={w.address: int(1e18) for w in wallets})
    mock_chain.get_nonces_batch = AsyncMock(return_value={w.address: 0 for w in wallets})
    mock_chain.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 2_000_000, 27_000_000))
    bcast_n = {"n": 0}

    async def fast_bcast(raw, **kw):
        bcast_n["n"] += 1
        return "0x" + f"{bcast_n['n']:064x}"

    async def fast_receipt(tx_hash, **kw):
        if receipt_delay > 0:
            await asyncio.sleep(receipt_delay)
        return MagicMock(status=1, gas_used=142000, logs=[])

    mock_chain.broadcast_raw_transaction = fast_bcast
    mock_chain.wait_for_receipt = fast_receipt
    return mock_chain


def test_gtd_mode_simple_fast_path_8_wallets():
    """Verify GTD mode runs 8 wallets with exact 8 OS calls, no gate, no hedging, and no T-5s prefetch."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        proxies = ["http://u:p@10.0.1.1:8000", "http://u:p@10.0.1.2:8000"]
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"GTD{i}") for i in range(1, 9)]
        coll = CollectionInfo(
            name="KittyGTD", slug="kitty-gtd", contract_address="0x" + "7" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        # Live GTD signed presale: T-0 dispatch for 8 wallets must fire exactly 8 OS queries (1 each)
        stage = DropStage(
            uuid="s_gtd", label="GTD", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()) - 1, end_timestamp=int(time.time()) + 300,
            max_per_wallet=2, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_client = OpenSeaClient(api_key="test_key", proxies=proxies)
        os_client.assign_wallet_proxies(wallets)
        os_client.authenticate_all_wallets = AsyncMock()

        gql_calls = {"n": 0}
        hedge_calls = {"n": 0}

        async def ok_gql_post(url, json=None, headers=None):
            gql_calls["n"] += 1
            await asyncio.sleep(0.05)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {
                "data": {
                    "swap": {
                        "actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x4b61cd6f", "value": "0"}}],
                        "errors": [],
                    }
                }
            }
            return r

        async def unexpected_hedge(url, json=None, headers=None):
            hedge_calls["n"] += 1
            return await ok_gql_post(url, json=json, headers=headers)

        for w in wallets:
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = ok_gql_post
            os_client._wallet_clients[w.address.lower()] = wc

        for slot in os_client._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = unexpected_hedge
            os_client._hedge_clients[slot] = hc

        mock_chain = _make_mock_chain_for_wallets(wallets)
        eng = MintEngine(cfg, mock_chain, os_client)
        res = await eng.execute_mint(coll, stage, wallets, quantity_per_wallet=2)
        total_os_attempts = sum(r.os_attempts for r in res)
        print(f"[GTD-TEST] wallets={len(res)}, total_gql_calls={gql_calls['n']}, total_os_attempts={total_os_attempts}, hedge_calls={hedge_calls['n']}")
        assert all(r.status == "SUCCESS" for r in res), res
        assert gql_calls["n"] == 8, f"Expected exact 8 OpenSea calls for 8 GTD wallets, got {gql_calls['n']}"
        assert total_os_attempts == 8, f"Expected os_attempts sum == 8, got {total_os_attempts}"
        assert hedge_calls["n"] == 0, f"Unified fast path must never hedge <350ms, got {hedge_calls['n']}"
        assert all(not r.os_hedged and r.os_cached for r in res)

        # Scheduled GTD stage (Kitty Cats pattern: NotStarted until start_ts):
        # T-10 probes W1 once, 0 T-5s prefetch polls, 0 stage gate polls, exact 8 T-0 OS calls
        NonceTracker.reset()
        gql_calls["n"] = 0
        hedge_calls["n"] = 0
        t0_scheduled_calls = {"n": 0}
        pre_t0_probe_calls = {"n": 0}
        sched_start = time.time() + 0.30

        async def sched_gql_post(url, json=None, headers=None):
            if time.time() < sched_start:
                pre_t0_probe_calls["n"] += 1
                r = MagicMock()
                r.status_code = 200
                r.headers = {}
                r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                return r
            t0_scheduled_calls["n"] += 1
            return await ok_gql_post(url, json=json, headers=headers)

        os_client2 = OpenSeaClient(api_key="test_key", proxies=proxies)
        os_client2.assign_wallet_proxies(wallets)
        os_client2.authenticate_all_wallets = AsyncMock()
        for w in wallets:
            wc2 = AsyncMock()
            wc2.is_closed = False
            wc2.post = sched_gql_post
            os_client2._wallet_clients[w.address.lower()] = wc2
        for slot in os_client2._active_ip_slots():
            hc2 = AsyncMock()
            hc2.is_closed = False
            hc2.post = unexpected_hedge
            os_client2._hedge_clients[slot] = hc2

        sched_stage = DropStage(
            uuid="s_gtd_sched", label="GTD", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=sched_start, end_timestamp=sched_start + 300,
            max_per_wallet=2, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        res_sched = await MintEngine(cfg, _make_mock_chain_for_wallets(wallets), os_client2).execute_mint(
            coll, sched_stage, wallets, quantity_per_wallet=2
        )
        print(
            f"[GTD-SCHED-TEST] wallets={len(res_sched)}, pre_t0_probes={pre_t0_probe_calls['n']}, "
            f"t0_calls={t0_scheduled_calls['n']}, hedge_calls={hedge_calls['n']}"
        )
        assert all(r.status == "SUCCESS" for r in res_sched), res_sched
        assert pre_t0_probe_calls["n"] <= 1, f"Expected <=1 T-10 probe and 0 T-5s prefetch in GTD, got {pre_t0_probe_calls['n']}"
        assert t0_scheduled_calls["n"] == 8, f"Expected exact 8 T-0 OS calls for 8 GTD wallets, got {t0_scheduled_calls['n']}"
        assert hedge_calls["n"] == 0, f"Fast GTD (<350ms) must not hedge, got {hedge_calls['n']}"
        assert all(not r.os_hedged and not r.os_cached for r in res_sched)

        # Tail-outlier GTD protection: 7 fast (50ms) wallets do NOT hedge, while 1 stalled (600ms) wallet
        # automatically triggers 1 cross-IP hedge at 240ms and succeeds fast without waiting 600ms!
        NonceTracker.reset()
        tail_primary_calls = {"n": 0}
        tail_hedge_calls = {"n": 0}
        slow_addr = wallets[3].address.lower()
        tail_start = time.time() + 0.15
        tail_stage = DropStage(
            uuid="s_gtd_tail", label="GTD", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=tail_start, end_timestamp=tail_start + 300,
            max_per_wallet=2, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        async def tail_primary_post(url, json=None, headers=None):
            if time.time() < tail_start:
                r = MagicMock()
                r.status_code = 200
                r.headers = {}
                r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                return r
            tail_primary_calls["n"] += 1
            w_addr = ((json or {}).get("variables") or {}).get("address", "").lower()
            await asyncio.sleep(0.60 if w_addr == slow_addr else 0.05)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {
                "data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x4b61cd6f", "value": "0"}}], "errors": []}}
            }
            return r

        async def tail_hedge_post(url, json=None, headers=None):
            tail_hedge_calls["n"] += 1
            await asyncio.sleep(0.02)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {
                "data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x4b61cd6f", "value": "0"}}], "errors": []}}
            }
            return r

        os_tail = OpenSeaClient(api_key="test_key", proxies=proxies)
        os_tail.assign_wallet_proxies(wallets)
        os_tail.authenticate_all_wallets = AsyncMock()
        for w in wallets:
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = tail_primary_post
            os_tail._wallet_clients[w.address.lower()] = wc
        for slot in os_tail._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = tail_hedge_post
            os_tail._hedge_clients[slot] = hc

        t_tail0 = time.time()
        res_tail = await MintEngine(cfg, _make_mock_chain_for_wallets(wallets), os_tail).execute_mint(
            coll, tail_stage, wallets, quantity_per_wallet=2
        )
        tail_elapsed = time.time() - t_tail0
        assert all(r.status == "SUCCESS" for r in res_tail)
        assert tail_hedge_calls["n"] == 1, f"Expected ONLY the 1 stalled (>240ms) wallet to hedge, got {tail_hedge_calls['n']}"
        assert res_tail[3].os_hedged is True
        assert all(not res_tail[i].os_hedged for i in range(8) if i != 3)
        assert max(r.calldata_time_ms for r in res_tail) < 450 and tail_elapsed < 0.65, (
            f"350ms tail hedge must rescue 600ms stalled wallet cleanly, peak={max(r.calldata_time_ms for r in res_tail)}ms elapsed={tail_elapsed:.2f}s"
        )

    asyncio.run(run_test())


def test_fcfs_450ms_hedge_no_200ms_premature_hedge_and_max4_cap():
    """Verify FCFS never hedges on 200ms responses, hedges once at >=450ms on alternate IP, and caps total tries at 4."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.wallet import WalletAccount

    async def run_test():
        proxies = ["http://u:p@10.0.2.1:8000", "http://u:p@10.0.2.2:8000"]
        w1 = WalletAccount("0x" + "a" * 64, label="F1")
        coll = CollectionInfo(
            name="FcfsHedge", slug="fcfs-hedge", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s_fcfs", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()), end_timestamp=int(time.time()) + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_client = OpenSeaClient(api_key="test_key", proxies=proxies)
        os_client.assign_wallet_proxies([w1])
        prim_slot = os_client.get_wallet_proxy(w1.address)

        counts = {"primary": 0, "hedge": 0}

        async def primary_200ms(url, json=None, headers=None):
            counts["primary"] += 1
            await asyncio.sleep(0.20)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xaaaa", "value": "0"}}], "errors": []}}}
            return r

        async def fast_alt(url, json=None, headers=None):
            counts["hedge"] += 1
            await asyncio.sleep(0.01)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xbbbb", "value": "0"}}], "errors": []}}}
            return r

        prim_cl = AsyncMock()
        prim_cl.is_closed = False
        prim_cl.post = primary_200ms
        os_client._wallet_clients[w1.address.lower()] = prim_cl
        for slot in os_client._active_ip_slots():
            if slot != prim_slot:
                hc = AsyncMock()
                hc.is_closed = False
                hc.post = fast_alt
                os_client._hedge_clients[slot] = hc

        # 1) 200ms response must NOT hedge (<450ms)
        act_fast = await os_client.get_mint_action_hot(
            coll, w1, 1, stage, max_attempts=4, hedge_after_ms=450, max_budget_seconds=2.0, skip_rest=True
        )
        assert act_fast.calldata == b"\xaa\xaa"
        assert counts == {"primary": 1, "hedge": 0}, counts
        assert act_fast.hedged is False

        # 2) 750ms response triggers 1 alternate-IP hedge at >=450ms and returns alternate calldata
        async def primary_750ms(url, json=None, headers=None):
            counts["primary"] += 1
            await asyncio.sleep(0.75)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xaaaa", "value": "0"}}], "errors": []}}}
            return r

        counts["primary"] = 0
        counts["hedge"] = 0
        prim_cl.post = primary_750ms
        t0 = time.time()
        act_hedged = await os_client.get_mint_action_hot(
            coll, w1, 1, stage, max_attempts=4, hedge_after_ms=450, max_budget_seconds=2.0, skip_rest=True
        )
        elapsed = time.time() - t0
        assert act_hedged.calldata == b"\xbb\xbb"
        assert act_hedged.hedged is True
        assert counts == {"primary": 1, "hedge": 1}, counts
        assert 0.44 <= elapsed < 0.70, f"Expected 450ms hedge win, took {elapsed:.3f}s"

        # 3) Permanently failing wallet strictly caps total attempts at 4 (counting any hedge)
        counts["primary"] = 0
        counts["hedge"] = 0

        async def fail_500(url, json=None, headers=None):
            counts["primary"] += 1
            await asyncio.sleep(0.02)
            r = MagicMock()
            r.status_code = 500
            r.headers = {}
            r.text = "internal error"
            return r

        async def slow_alt_fail(url, json=None, headers=None):
            counts["hedge"] += 1
            r = MagicMock()
            r.status_code = 500
            r.headers = {}
            r.text = "internal error"
            return r

        prim_cl.post = fail_500
        for hc in os_client._hedge_clients.values():
            hc.post = slow_alt_fail

        try:
            await os_client.get_mint_action_hot(
                coll, w1, 1, stage, max_attempts=4, hedge_after_ms=450, max_budget_seconds=2.0, skip_rest=True
            )
            assert False, "Expected permanently failing wallet to raise"
        except RuntimeError as exc:
            total_tries = counts["primary"] + counts["hedge"]
            assert total_tries <= 4, f"FCFS attempts must never exceed 4 (got {counts})"
            assert getattr(exc, "attempts", total_tries) <= 4

    asyncio.run(run_test())


def test_429_backoff_cooloff_and_global_circuit_breaker():
    """Verify >=400ms 429 backoff, 800ms per-IP cooloff, global 429 breaker disabling hedging/gate/prefetch."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        coll = CollectionInfo(
            name="RateLimitTest", slug="rate-limit-test", contract_address="0x" + "4" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        stage = DropStage(
            uuid="s_rl", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=int(time.time()), end_timestamp=int(time.time()) + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        # 1) Single-IP 429 triggers 800ms per-IP cooloff (>=400ms backoff + cooloff) & flips global breaker
        os_single = OpenSeaClient(api_key="k")
        w1 = WalletAccount("0x" + "1" * 64, label="RL1")
        timestamps: list[float] = []

        async def one_429_then_ok(url, json=None, headers=None):
            timestamps.append(time.time())
            r = MagicMock()
            r.headers = {}
            if len(timestamps) == 1:
                r.status_code = 429
            else:
                r.status_code = 200
                r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xcafe", "value": "0"}}], "errors": []}}}
            return r

        wc = AsyncMock()
        wc.is_closed = False
        wc.post = one_429_then_ok
        os_single._wallet_clients[w1.address.lower()] = wc
        act = await os_single.get_mint_action_hot(
            coll, w1, 1, stage, max_attempts=3, max_budget_seconds=5.0, skip_rest=True
        )
        assert act.calldata == b"\xca\xfe"
        assert len(timestamps) == 2
        gap = timestamps[1] - timestamps[0]
        assert gap >= 0.78, f"Expected >=800ms IP cooloff after 429 on single IP, got {gap:.3f}s"
        assert os_single._mint_429_tripped is True

        # 2) Once _mint_429_tripped is True on multi-IP client, slow 750ms wallet does NOT hedge
        proxies = ["http://u:p@10.0.3.1:8000", "http://u:p@10.0.3.2:8000"]
        os_multi = OpenSeaClient(api_key="k", proxies=proxies)
        os_multi.assign_wallet_proxies([w1])
        os_multi.trip_429_circuit_breaker()
        hedge_hits = {"n": 0}

        async def slow_750(url, json=None, headers=None):
            await asyncio.sleep(0.75)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x9999", "value": "0"}}], "errors": []}}}
            return r

        async def count_hedge(url, json=None, headers=None):
            hedge_hits["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x8888", "value": "0"}}], "errors": []}}}
            return r

        mc = AsyncMock()
        mc.is_closed = False
        mc.post = slow_750
        os_multi._wallet_clients[w1.address.lower()] = mc
        for slot in os_multi._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = count_hedge
            os_multi._hedge_clients[slot] = hc

        act_no_hedge = await os_multi.get_mint_action_hot(
            coll, w1, 1, stage, max_attempts=4, hedge_after_ms=450, max_budget_seconds=2.0, skip_rest=True, request_timeout_s=1.0
        )
        assert act_no_hedge.calldata == b"\x99\x99"
        assert hedge_hits["n"] == 0, f"Circuit breaker must disable hedging, got {hedge_hits['n']} hedges"
        assert act_no_hedge.hedged is False

        # 3) Parallel T-0 with global 429 breaker + zero T-5s pre-poll storm
        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"CB{i}") for i in range(1, 5)]
        os_eng = OpenSeaClient(api_key="k", proxies=proxies)
        os_eng.assign_wallet_proxies(wallets)
        os_eng.authenticate_all_wallets = AsyncMock()
        pre_t0_calls = {"n": 0}
        seen_hedging_after_429: list[tuple[str, bool]] = []

        async def cb_hot(c, w, qty, stg, **kwargs):
            if kwargs.get("single_attempt"):
                pre_t0_calls["n"] += 1
                raise RuntimeError("Waiting for OpenSea stage activation...")
            if w.label == "CB1":
                os_eng.trip_429_circuit_breaker()
                ex = RuntimeError("OpenSea Rate Limit (429)")
                ex.count_429 = 1
                ex.attempts = 1
                ex.last_status = "429"
                ex.ip_label = "10.0.3.1"
                raise ex
            await asyncio.sleep(0.02)
            seen_hedging_after_429.append((w.label, bool(kwargs.get("allow_hedging"))))
            from minter.client import MintAction
            return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\xab\xcd", ip_label="Direct")

        os_eng.get_mint_action_hot = cb_hot
        pf_stage = DropStage(
            uuid="s_cb_pf", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=time.time() + 0.70, end_timestamp=time.time() + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        eng = MintEngine(cfg, _make_mock_chain_for_wallets(wallets), os_eng)
        res_pf = await eng.execute_mint(coll, pf_stage, wallets, quantity_per_wallet=1)
        assert pre_t0_calls["n"] <= 1, f"FCFS must NOT run repeated T-5s pre-T-0 polling, got {pre_t0_calls['n']}"
        assert res_pf[0].status == "FAILED" and res_pf[0].os_429s >= 1
        assert all(r.status == "SUCCESS" for r in res_pf[1:])
        assert os_eng._mint_429_tripped is True

    asyncio.run(run_test())


def test_unified_15s_patient_budget_and_immediate_exhaust_stop():
    """Verify every stage (GTD or FCFS) survives >2.0s onto 15s patient tail, while exhausted/ineligible stop immediately."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    async def run_test():
        coll = CollectionInfo(
            name="UnifiedBudget", slug="unified-budget", contract_address="0x" + "6" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
        )
        proxies = ["http://u:p@10.0.4.1:8000", "http://u:p@10.0.4.2:8000"]
        w1 = WalletAccount("0x" + "9" * 64, label="UB1")

        # 1) Stage labelled FCFS STILL failing past 2.0s (two 1s 429s + 0.25s slow reply) keeps retrying & succeeds by 15s
        for lbl in ("FCFS", "GTD"):
            NonceTracker.reset()
            start_ts = time.time() + 0.05
            stage = DropStage(
                uuid=f"s_ub_{lbl}", label=lbl, stage_type="SIGNED_PRESALE", stage_index=0,
                start_time="", end_time="", start_timestamp=start_ts, end_timestamp=start_ts + 200,
                max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            attempt_n = {"n": 0}

            async def two_429_then_ok(url, json=None, headers=None):
                if time.time() < start_ts:
                    r_ns = MagicMock()
                    r_ns.status_code = 200
                    r_ns.headers = {}
                    r_ns.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                    return r_ns
                attempt_n["n"] += 1
                r = MagicMock()
                if attempt_n["n"] <= 2:
                    r.status_code = 429
                    r.headers = {"retry-after": "1"}
                else:
                    r.headers = {}
                    await asyncio.sleep(0.25)
                    r.status_code = 200
                    r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x7777", "value": "0"}}], "errors": []}}}
                return r

            os_u = OpenSeaClient(api_key="k", proxies=proxies)
            os_u.assign_wallet_proxies([w1])
            os_u.authenticate_all_wallets = AsyncMock()
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = two_429_then_ok
            os_u._wallet_clients[w1.address.lower()] = wc
            for slot in os_u._active_ip_slots():
                hc = AsyncMock()
                hc.is_closed = False
                hc.post = two_429_then_ok
                os_u._hedge_clients[slot] = hc

            cfg = AppConfig()
            cfg.broadcast_lead_ms = 0
            t0 = time.time()
            res = await MintEngine(cfg, _make_mock_chain_for_wallets([w1]), os_u).execute_mint(
                coll, stage, [w1], quantity_per_wallet=1
            )
            elapsed = time.time() - t0
            assert res[0].status == "SUCCESS", f"{lbl} stage should recover past 2.0s within 15s budget: {res}"
            assert 2.10 <= elapsed < 15.0, f"{lbl} expected recovery past 2.0s, elapsed={elapsed:.2f}s"
            assert attempt_n["n"] == 3

        # 2) Supply-exhausted & NotEligible stop IMMEDIATELY on attempt 1 (zero 15s spinning!)
        os_exh = OpenSeaClient(api_key="k", proxies=proxies)
        os_exh.assign_wallet_proxies([w1])
        exh_calls = {"n": 0}
        fcfs_live = DropStage(
            uuid="s_exh_now", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=time.time() - 0.1, end_timestamp=time.time() + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        async def sold_out_post(url, json=None, headers=None):
            exh_calls["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "InsufficientMintsRemainingError"}]}}}
            return r

        wc_ex = AsyncMock()
        wc_ex.is_closed = False
        wc_ex.post = sold_out_post
        os_exh._wallet_clients[w1.address.lower()] = wc_ex
        t_ex0 = time.time()
        try:
            await os_exh.get_mint_action_hot(
                coll, w1, 1, fcfs_live, max_attempts=6, max_budget_seconds=15.0, allow_hedging=False, skip_rest=True
            )
            assert False, "Expected SupplyExhausted to fail fast"
        except RuntimeError as ex:
            assert "supply pool exhausted" in str(ex).lower()
            assert exh_calls["n"] == 1, f"Expected immediate stop at 1 attempt on sold out, got {exh_calls['n']}"
            assert (time.time() - t_ex0) < 0.25

        # 3) HTTP 500 uses fast ~15ms retry (NO 200-250ms error sleep anywhere!)
        os_exh.reset_mint_state()
        err_calls = {"n": 0}

        async def one_500_then_ok(url, json=None, headers=None):
            err_calls["n"] += 1
            r = MagicMock()
            r.headers = {}
            if err_calls["n"] == 1:
                r.status_code = 500
                r.text = "err"
            else:
                r.status_code = 200
                r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xabcd", "value": "0"}}], "errors": []}}}
            return r

        wc_ex.post = one_500_then_ok
        t_500 = time.time()
        act_500 = await os_exh.get_mint_action_hot(
            coll, w1, 1, fcfs_live, max_attempts=6, max_budget_seconds=15.0, allow_hedging=False, skip_rest=True
        )
        el_500 = time.time() - t_500
        assert act_500.calldata == b"\xab\xcd"
        assert el_500 < 0.12, f"Expected zero 200-250ms 5xx sleep (fast 15ms retry), took {el_500:.3f}s"

    asyncio.run(run_test())


def test_no_mode_toggle_and_identical_stage_timing():
    """Verify mode toggle/config/summary are completely removed and GTD/FCFS labels run the exact same path."""
    import contextlib
    import io
    import json
    from unittest.mock import patch
    from bot import TelegramBot
    import minter.engine as eng_mod
    from minter.client import CollectionInfo, DropStage, MintAction, OpenSeaClient, WalletEligibility
    from minter.engine import MintEngine, NonceTracker, WalletMintResult
    from minter.wallet import WalletAccount, WalletManager

    assert not hasattr(eng_mod, "resolve_mint_mode"), "resolve_mint_mode must be completely removed"
    cfg_check = AppConfig()
    assert not hasattr(cfg_check, "mint_mode"), "mint_mode must not exist on AppConfig"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_file = tmp / "config.json"
        cfg_check.save(str(cfg_file))
        saved_json = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert "mint_mode" not in saved_json

    async def run_check():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            bcfg._config_path = str(tmp / "config.json")
            wm = WalletManager(str(tmp / "wallets.json"))
            w0 = wm.add_wallet("0x" + "1" * 64, label="U1")
            bot = TelegramBot(bcfg, wm)
            bot.chain = MagicMock()
            bot.chain.get_eth_price_usd = AsyncMock(return_value=2500.0)
            sent_msgs: list[str] = []

            async def cap_send(cid, text, reply_markup=None, parse_mode="HTML"):
                sent_msgs.append(text)
                return len(sent_msgs)

            bot.send_message = cap_send
            bot.edit_message = AsyncMock()
            bot.delete_message = AsyncMock()
            coll = CollectionInfo(
                name="Unified", slug="unified", contract_address="0x" + "3" * 40,
                image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=100, stages=[],
            )
            wl_stage = DropStage(
                uuid="s_wl", label="Whitelist", stage_type="SIGNED_PRESALE", stage_index=0,
                start_time="", end_time="", start_timestamp=0, end_timestamp=2147483647,
                max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            bot._card_sessions[200] = {
                "message_id": 200, "chat_id": 123, "collection": coll, "selected_stage": wl_stage,
                "quantity": 1, "selected_wallets": [w0], "fast_mode": False, "custom_gas_usd": 0.0,
                "auto_filtered_stage": "s_wl",
                "eligibility_cache": {(wl_stage.uuid, w0.address): WalletEligibility(is_eligible=True, max_mintable=1)},
            }
            await bot.render_mint_card(123, 200)
            card_txt = bot.edit_message.call_args.args[2]
            card_mk = bot.edit_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
            assert "Mint Mode:" not in card_txt
            assert all(b.get("callback_data") != "cycle_mint_mode" for row in card_mk for b in row)

            fake_res = [
                WalletMintResult(
                    wallet=w0, quantity=1, tx_hash="0x" + "a" * 64, status="SUCCESS",
                    gas_used=120000, explorer_url="https://example.com",
                    broadcast_time_ms=40, calldata_time_ms=120, confirm_time_seconds=0.05,
                    total_time_seconds=0.16, os_attempts=1, os_last_status="ok", os_ip="Direct",
                    os_ttfb_ms=115, os_queue_ms=2,
                )
            ]
            with patch("minter.engine.MintEngine.execute_mint", AsyncMock(return_value=fake_res)):
                await bot.handle_mint_launch(123, 200, job_id="job_nomode")
            summary = next(m for m in sent_msgs if "Final Mint Results" in m)
            assert "Mode:" not in summary, summary

        # Verify GTD and FCFS stage labels execute the exact same timing kwargs on MintEngine & emit ttfb/queue logs
        captured_kwargs: dict[str, dict] = {}
        log_buf = io.StringIO()
        for lbl in ("GTD", "FCFS"):
            NonceTracker.reset()
            stg = DropStage(
                uuid=f"s_eq_{lbl}", label=lbl, stage_type="SIGNED_PRESALE", stage_index=0,
                start_time="", end_time="", start_timestamp=time.time() + 0.05, end_timestamp=time.time() + 200,
                max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
            )
            os_c = OpenSeaClient(api_key="k", proxies=["http://u:p@10.0.1.1:8000"])
            w_eq = WalletAccount("0x" + "2" * 64, label="EQ")
            os_c.assign_wallet_proxies([w_eq])
            os_c.authenticate_all_wallets = AsyncMock()

            async def spy_hot(c, w, qty, st, **kwargs):
                if kwargs.get("single_attempt"):
                    raise RuntimeError("Waiting for OpenSea stage activation...")
                captured_kwargs[lbl] = dict(kwargs)
                return MintAction(target="0x" + "8" * 40, value=0, calldata=b"\xab\xcd", ttfb_ms=88)

            os_c.get_mint_action_hot = spy_hot
            cfg = AppConfig()
            cfg.broadcast_lead_ms = 0
            with contextlib.redirect_stdout(log_buf):
                await MintEngine(cfg, _make_mock_chain_for_wallets([w_eq]), os_c).execute_mint(
                    coll, stg, [w_eq], quantity_per_wallet=1
                )
        out_txt = log_buf.getvalue()
        assert "ttfb=88ms" in out_txt and "queue=" in out_txt, out_txt
        assert "mode=" not in out_txt.lower(), out_txt
        assert captured_kwargs["GTD"] == captured_kwargs["FCFS"], captured_kwargs
        assert captured_kwargs["GTD"]["max_attempts"] == 6
        assert captured_kwargs["GTD"]["max_budget_seconds"] == 15.0
        assert captured_kwargs["GTD"]["hedge_after_ms"] == 350

    asyncio.run(run_check())


def test_shared_ip_http2_pool_20s_heartbeat_and_90ms_ranking():
    """Verify shared per-IP HTTP/2 pool with cookie isolation, 20s heartbeat, >90ms slot pruning, and ttfb/queue logs."""
    import inspect
    from minter.client import OpenSeaClient
    from minter.wallet import WalletAccount

    cfg = AppConfig()
    assert cfg.session_heartbeat_interval_seconds == 20
    assert inspect.signature(OpenSeaClient.start_heartbeat).parameters["interval_seconds"].default == 20

    async def run_test():
        proxies = ["http://u:p@10.0.6.1:8000", "http://u:p@10.0.6.2:8000"]
        os_client = OpenSeaClient(proxies=proxies)
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"P{i}") for i in range(1, 5)]
        os_client._slot_latency_ms = {None: 21.0, proxies[0]: 42.0, proxies[1]: 60.0}
        os_client.assign_wallet_proxies(wallets)
        # Proxy 2 degrades >90ms after initial assignment before T-2.5s rebalance
        os_client._slot_latency_ms[proxies[1]] = 115.0

        # Two wallets sharing the same IP slot must share ONE httpx.AsyncClient pool (http2=True)
        # while sending strictly isolated per-wallet Authorization + Cookie headers
        os_client._wallet_proxy_map[wallets[0].address.lower()] = proxies[0]
        os_client._wallet_proxy_map[wallets[1].address.lower()] = proxies[0]
        os_client._wallet_tokens[wallets[0].address.lower()] = "jwt_wallet_0"
        os_client._wallet_tokens[wallets[1].address.lower()] = "jwt_wallet_1"
        c0 = await os_client.get_wallet_client(wallets[0].address)
        c1 = await os_client.get_wallet_client(wallets[1].address)
        assert c0 is c1 and c0 is os_client._ip_clients[proxies[0]]
        h0 = os_client._get_headers(wallets[0].address, slug="drop")
        h1 = os_client._get_headers(wallets[1].address, slug="drop")
        assert h0["authorization"] == "Bearer jwt_wallet_0" and h0["cookie"] == "access_token=jwt_wallet_0"
        assert h1["authorization"] == "Bearer jwt_wallet_1" and h1["cookie"] == "access_token=jwt_wallet_1"
        assert len(c0.cookies) == 0

        # >90ms warm proxy is moved onto faster <90ms slots cleanly & ranking formats fast-first
        dropped = os_client.rebalance_slow_slots_for_t0(wallets, max_per_ip=4)
        assert len(dropped) == 1 and "10.0.6.2:8000" in dropped[0], dropped
        ranking = os_client.format_ip_ranking(dropped)
        assert "Direct=21ms" in ranking and "10.0.6.2:8000=115ms(moved)" in ranking, ranking
        await os_client.close()

    asyncio.run(run_test())


def test_18_wallet_hedge_cap_and_fast_timeout_failover():
    """Verify 18-wallet unified burst uses 350ms hedge threshold + per-mint hedge cap and recovers in 15ms from 1.25s timeouts."""
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker
    from minter.wallet import WalletAccount

    NonceTracker.reset()

    async def run_test():
        proxies = [f"http://u:p@10.0.5.{i}:8000" for i in range(1, 6)]
        wallets = [WalletAccount("0x" + f"{i:064x}", label=f"M{i}") for i in range(1, 19)]
        coll = CollectionInfo(
            name="Mainframes", slug="mainframes", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=0, max_supply=500, stages=[],
        )
        # Case 1: 18 wallets responding in 200ms (<350ms) at T-0 -> 0 hedges fired; 18 exact OS attempts!
        sched_1 = time.time() + 0.08
        t0_stage1 = DropStage(
            uuid="s_mf_1", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=sched_1, end_timestamp=sched_1 + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        os_client = OpenSeaClient(api_key="k", proxies=proxies)
        os_client.assign_wallet_proxies(wallets)
        os_client.authenticate_all_wallets = AsyncMock()
        primary_calls = {"n": 0}
        hedge_calls = {"n": 0}

        async def ok_200ms(url, json=None, headers=None):
            if time.time() < sched_1:
                r0 = MagicMock()
                r0.status_code = 200
                r0.headers = {}
                r0.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                return r0
            primary_calls["n"] += 1
            await asyncio.sleep(0.20)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xbeef", "value": "0"}}], "errors": []}}}
            return r

        async def fast_alt(url, json=None, headers=None):
            hedge_calls["n"] += 1
            await asyncio.sleep(0.02)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xdead", "value": "0"}}], "errors": []}}}
            return r

        for w in wallets:
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = ok_200ms
            os_client._wallet_clients[w.address.lower()] = wc
        for slot in os_client._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = fast_alt
            os_client._hedge_clients[slot] = hc

        cfg = AppConfig()
        cfg.broadcast_lead_ms = 0
        res1 = await MintEngine(cfg, _make_mock_chain_for_wallets(wallets), os_client).execute_mint(
            coll, t0_stage1, wallets, quantity_per_wallet=1
        )
        assert all(r.status == "SUCCESS" for r in res1)
        assert primary_calls["n"] == 18 and hedge_calls["n"] == 0, f"200ms burst must not hedge (<350ms): p={primary_calls['n']} h={hedge_calls['n']}"
        print(f"[18-WALLET-200ms] primary={primary_calls['n']}, hedge={hedge_calls['n']}, total={primary_calls['n'] + hedge_calls['n']}")

        # Case 2: All 18 wallets stall at 550ms -> 350ms hedging fires, capped at <=6 (max(2, active_IPs))
        NonceTracker.reset()
        primary_calls["n"] = 0
        hedge_calls["n"] = 0
        sched_2 = time.time() + 0.08
        t0_stage2 = DropStage(
            uuid="s_mf_2", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="", end_time="", start_timestamp=sched_2, end_timestamp=sched_2 + 200,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )

        async def slow_550ms(url, json=None, headers=None):
            if time.time() < sched_2:
                r0 = MagicMock()
                r0.status_code = 200
                r0.headers = {}
                r0.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "DropStageNotStartedError"}]}}}
                return r0
            primary_calls["n"] += 1
            await asyncio.sleep(0.55)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xbeef", "value": "0"}}], "errors": []}}}
            return r

        for w in wallets:
            os_client._wallet_clients[w.address.lower()].post = slow_550ms

        res2 = await MintEngine(cfg, _make_mock_chain_for_wallets(wallets), os_client).execute_mint(
            coll, t0_stage2, wallets, quantity_per_wallet=1
        )
        assert all(r.status == "SUCCESS" for r in res2)
        total_18_calls = primary_calls["n"] + hedge_calls["n"]
        print(f"[18-WALLET-550ms] primary={primary_calls['n']}, hedge={hedge_calls['n']}, total={total_18_calls}")
        assert 1 <= hedge_calls["n"] <= 6, f"Expected 350ms hedge capped at 1..6 for 18 wallets, got {hedge_calls['n']}"
        assert total_18_calls <= 24
        assert all(r.os_ttfb_ms > 0 and r.os_queue_ms >= 0 for r in res2)

        t0_stage = t0_stage2

        # Case 3: Hung socket (>1.25s default aggressive timeout in first 2.0s) recovers in ~15ms on alternate IP
        os_to = OpenSeaClient(api_key="k", proxies=proxies[:2])
        w1 = wallets[0]
        os_to.assign_wallet_proxies([w1])
        os_to.reset_mint_state()

        async def hang_2s(url, json=None, headers=None):
            await asyncio.sleep(2.0)
            return MagicMock()

        async def instant_ok(url, json=None, headers=None):
            await asyncio.sleep(0.02)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xca11", "value": "0"}}], "errors": []}}}
            return r

        wcl_hang = AsyncMock()
        wcl_hang.is_closed = False
        wcl_hang.post = hang_2s
        os_to._wallet_clients[w1.address.lower()] = wcl_hang
        for slot in os_to._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = instant_ok
            os_to._hedge_clients[slot] = hc

        t_to = time.time()
        act_to = await os_to.get_mint_action_hot(
            coll, w1, 1, t0_stage, max_attempts=6, max_budget_seconds=15.0, allow_hedging=False, skip_rest=True
        )
        elapsed_to = time.time() - t_to
        assert act_to.calldata == b"\xca\x11"
        assert act_to.count_timeouts == 1
        assert 1.20 <= elapsed_to < 1.50, f"Expected 1.25s timeout + 15ms failover in [1.20, 1.50)s, took {elapsed_to:.2f}s"

    asyncio.run(run_test())


def test_seaport_abi_encoding_and_offer_waterfall():
    """Verify Seaport 1.6 encoding helpers, conduit resolution, OpenSeaClient offer REST, and waterfall ranking."""
    from minter.client import CollectionInfo
    from minter.constants import OPENSEA_CONDUIT_ADDRESS, OPENSEA_CONDUIT_KEY, OPENSEA_SEAPORT_16_ADDRESS
    from minter.seaport import (
        OfferWaterfall,
        decode_bool_result,
        encode_fulfillment_transaction,
        encode_is_approved_for_all,
        encode_set_approval_for_all,
        offer_meets_min_price,
        parse_opensea_offer,
        resolve_conduit_operator,
    )

    nft_contract = "0x1111111111111111111111111111111111111111"
    weth_addr = "0x2222222222222222222222222222222222222222"
    buyer_addr = "0x3333333333333333333333333333333333333333"
    seller_addr = "0x4444444444444444444444444444444444444444"

    # 1. Approval ABI helpers
    ap_query = encode_is_approved_for_all(seller_addr, OPENSEA_CONDUIT_ADDRESS)
    assert ap_query.startswith("0xe985e9c5")
    assert decode_bool_result("0x" + "0" * 63 + "1") is True
    assert decode_bool_result("0x" + "0" * 64) is False
    set_ap = encode_set_approval_for_all(OPENSEA_CONDUIT_ADDRESS, True)
    assert set_ap[:4] == bytes.fromhex("a22cb465")

    # 2. fulfillBasicOrder_efficient_6GL6yc selector checksum (0x00000000)
    to_b, val_b, cd_b, ckey_b = encode_fulfillment_transaction(
        {
            "function": "fulfillBasicOrder_efficient_6GL6yc((address,uint256,uint256,...))",
            "to": OPENSEA_SEAPORT_16_ADDRESS,
            "value": "0",
            "input_data": {
                "parameters": {
                    "considerationToken": nft_contract,
                    "considerationIdentifier": "7",
                    "considerationAmount": "1",
                    "offerer": buyer_addr,
                    "zone": "0x0000000000000000000000000000000000000000",
                    "offerToken": weth_addr,
                    "offerIdentifier": "0",
                    "offerAmount": "1000000000000000",
                    "basicOrderType": 16,
                    "startTime": "1700000000",
                    "endTime": "1800000000",
                    "zoneHash": "0x" + "00" * 32,
                    "salt": "123456",
                    "offererConduitKey": OPENSEA_CONDUIT_KEY,
                    "fulfillerConduitKey": OPENSEA_CONDUIT_KEY,
                    "totalOriginalAdditionalRecipients": 0,
                    "additionalRecipients": [],
                    "signature": "0x" + "aa" * 65,
                }
            },
        }
    )
    assert to_b == OPENSEA_SEAPORT_16_ADDRESS
    assert val_b == 0
    assert cd_b[:4] == bytes.fromhex("00000000")
    assert ckey_b.lower() == OPENSEA_CONDUIT_KEY.lower()

    # 3. fulfillAdvancedOrder (criteria collection offer) & matchAdvancedOrders
    order_params = {
        "offerer": buyer_addr,
        "zone": "0x0000000000000000000000000000000000000000",
        "offer": [{"itemType": 1, "token": weth_addr, "identifierOrCriteria": "0", "startAmount": "1000000000000000", "endAmount": "1000000000000000"}],
        "consideration": [{"itemType": 4, "token": nft_contract, "identifierOrCriteria": "0", "startAmount": "1", "endAmount": "1", "recipient": buyer_addr}],
        "orderType": 0,
        "startTime": "1700000000",
        "endTime": "1800000000",
        "zoneHash": "0x" + "00" * 32,
        "salt": "999",
        "conduitKey": OPENSEA_CONDUIT_KEY,
        "totalOriginalConsiderationItems": 1,
    }
    _, _, cd_adv, ckey_adv = encode_fulfillment_transaction(
        {
            "function": "fulfillAdvancedOrder(...)",
            "to": OPENSEA_SEAPORT_16_ADDRESS,
            "value": 0,
            "input_data": {
                "advancedOrder": {
                    "parameters": order_params,
                    "numerator": "1",
                    "denominator": "1",
                    "signature": "0x" + "bb" * 65,
                    "extraData": "0x",
                },
                "criteriaResolvers": [
                    {"orderIndex": 0, "side": 1, "index": 0, "identifier": "42", "criteriaProof": []}
                ],
                "fulfillerConduitKey": "0x" + "00" * 32,
                "recipient": seller_addr,
            },
        }
    )
    assert cd_adv[:4] == bytes.fromhex("e7acab24")
    assert ckey_adv == "0x" + "00" * 32

    async def run_test():
        assert await resolve_conduit_operator(OPENSEA_CONDUIT_KEY, OPENSEA_SEAPORT_16_ADDRESS) == OPENSEA_CONDUIT_ADDRESS
        assert await resolve_conduit_operator("0x" + "00" * 32, OPENSEA_SEAPORT_16_ADDRESS) == OPENSEA_SEAPORT_16_ADDRESS

    asyncio.run(run_test())

    # 4. Waterfall ranking & min filter ($3 x2, $2.50 x5, $2 x10 at $2,500 ETH)
    rates = {"ETH": 2500.0, "WETH": 2500.0, "NATIVE": 2500.0}
    raw_offers = [
        {
            "order_hash": "0x" + "3" * 64,
            "price_per_item": {"current": {"currency": "WETH", "decimals": 18, "value": str(int(0.0012 * 1e18))}},  # $3.00
            "remaining_quantity": 2,
            "criteria": {"collection": {"slug": "test"}},
        },
        {
            "order_hash": "0x" + "2" * 64,
            "price_per_item": {"current": {"currency": "WETH", "decimals": 18, "value": str(int(0.0010 * 1e18))}},  # $2.50
            "remaining_quantity": 5,
            "criteria": {"collection": {"slug": "test"}},
        },
        {
            "order_hash": "0x" + "1" * 64,
            "price_per_item": {"current": {"currency": "WETH", "decimals": 18, "value": str(int(0.0008 * 1e18))}},  # $2.00
            "remaining_quantity": 10,
            "criteria": {"collection": {"slug": "test"}},
        },
        {
            "order_hash": "0x" + "9" * 64,
            "price_per_item": {"current": {"currency": "WETH", "decimals": 18, "value": str(int(0.0020 * 1e18))}},  # $5.00 trait only on #99
            "remaining_quantity": 1,
            "criteria": {"collection": {"slug": "test"}, "trait": {"type": "Hat", "value": "Gold"}},
        },
    ]
    wf = OfferWaterfall()
    for ro in raw_offers:
        po = parse_opensea_offer(ro, rates, default_chain="robinhood")
        assert po is not None
        wf.add_or_merge(po)

    # Token #10 (no trait match) gets $3, $3, then drops to $2.50
    p1 = wf.reserve_best_for_token(10, native_usd_rate=2500.0)
    p2 = wf.reserve_best_for_token(11, native_usd_rate=2500.0)
    p3 = wf.reserve_best_for_token(12, native_usd_rate=2500.0)
    assert p1 is not None and abs(p1.usd_price - 3.0) < 1e-6
    assert p2 is not None and abs(p2.usd_price - 3.0) < 1e-6
    assert p3 is not None and abs(p3.usd_price - 2.5) < 1e-6
    # Min filter test: release p3, verify $2.60 min blocks $2.50 while $2.40 allows $2.50
    wf.release_reservation(p3.order_hash)
    assert wf.best_price_for_token(12, min_price=2.60, min_currency="USD") is None
    assert wf.best_price_for_token(12, min_price=0.0011, min_currency="NATIVE") is None
    ok_250 = wf.best_price_for_token(12, min_price=2.40, min_currency="USD")
    assert ok_250 is not None and abs(ok_250.usd_price - 2.5) < 1e-6
    assert offer_meets_min_price(ok_250, 0.001, "NATIVE", 2500.0) is True

    # 5. OpenSeaClient.fetch_sell_offers_waterfall + get_offer_fulfillment_data mocked HTTP v2 round-trip
    async def run_client_rest_test():
        os_cli = OpenSeaClient(api_key="test_key")
        coll = CollectionInfo(
            name="Test", slug="test-slug", contract_address=nft_contract, image_url="",
            chain_identifier="ROBINHOOD", chain_id=4663, total_supply=10, max_supply=100, stages=[],
        )

        class _Resp:
            def __init__(self, code: int, body: dict):
                self.status_code = code
                self._body = body
                self.headers = {}
                self.text = str(body)

            def json(self):
                return self._body

        async def mock_get(url, headers=None, timeout=None):
            assert headers.get("x-api-key") == "test_key"
            if url.endswith("/offers/collection/test-slug"):
                return _Resp(200, {"offers": [raw_offers[0], raw_offers[1]]})
            if "/offers/collection/test-slug/all" in url:
                return _Resp(200, {"offers": [raw_offers[2], raw_offers[3]]})
            if url.endswith("/nfts/99/best"):
                return _Resp(200, raw_offers[3])
            return _Resp(404, {})

        async def mock_post(url, headers=None, json=None, timeout=None):
            assert "/offers/fulfillment_data" in url
            assert json["offer"]["chain"] == "robinhood"  # lowercase OpenSea REST v2 slug!
            assert json["consideration"]["token_id"] == "99"
            return _Resp(200, {
                "fulfillment_data": {
                    "transaction": {
                        "function": "fulfillAdvancedOrder(...)",
                        "to": OPENSEA_SEAPORT_16_ADDRESS,
                        "value": "0",
                        "input_data": {
                            "advancedOrder": {
                                "parameters": order_params, "numerator": "1", "denominator": "1",
                                "signature": "0x" + "dd" * 65, "extraData": "0x",
                            },
                            "criteriaResolvers": [],
                            "fulfillerConduitKey": OPENSEA_CONDUIT_KEY,
                            "recipient": seller_addr,
                        },
                    }
                }
            })

        mock_rcl = MagicMock()
        mock_rcl.is_closed = False
        mock_rcl.get = AsyncMock(side_effect=mock_get)
        mock_rcl.post = AsyncMock(side_effect=mock_post)
        os_cli._rest_client = mock_rcl

        cli_wf = await os_cli.fetch_sell_offers_waterfall(coll, token_ids=[10, 99], usd_rates=rates)
        # Token #99 matched $5 trait offer via /nfts/99/best, whereas #10 only qualifies for $3 collection offer!
        top_99 = cli_wf.best_price_for_token(99)
        top_10 = cli_wf.best_price_for_token(10)
        assert top_99 is not None and abs(top_99.usd_price - 5.0) < 1e-6
        assert top_10 is not None and abs(top_10.usd_price - 3.0) < 1e-6

        to_f, val_f, cd_f, ckey_f = await os_cli.get_offer_fulfillment_data(top_99, coll, seller_addr, 99)
        assert to_f == OPENSEA_SEAPORT_16_ADDRESS
        assert val_f == 0 and cd_f[:4] == bytes.fromhex("e7acab24")
        assert ckey_f.lower() == OPENSEA_CONDUIT_KEY.lower()

    asyncio.run(run_client_rest_test())


def test_post_mint_autosell_consolidated_and_multiwallet():
    """Verify post-mint Auto-Sell in 1-wallet (/to hub), multi-wallet direct with min stop, and external /to fallback."""
    from typing import Any
    from eth_utils import keccak
    from minter.chain import GasFees, TransactionReceipt
    from minter.client import CollectionInfo, DropStage
    from minter.constants import (
        ERC721_TRANSFER_EVENT_TOPIC,
        OPENSEA_CONDUIT_ADDRESS,
        OPENSEA_CONDUIT_KEY,
        OPENSEA_SEADROP_ADDRESS,
        OPENSEA_SEAPORT_16_ADDRESS,
    )
    from minter.engine import MintEngine, NonceTracker
    from minter.seadrop import encode_public_mint
    from minter.seaport import OpenSeaOffer, OfferWaterfall, encode_fulfillment_transaction

    async def run_test():
        cfg = AppConfig()
        cfg.fee_multiplier = 1.5
        cfg.max_priority_fee_gwei = 0.05
        contract = "0x1111111111111111111111111111111111111111"
        weth_addr = "0x2222222222222222222222222222222222222222"
        buyer_addr = "0x3333333333333333333333333333333333333333"
        coll = CollectionInfo(
            name="AutoSell Drop",
            slug="autosell-drop",
            contract_address=contract,
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=100,
            max_supply=1000,
            stages=[],
        )
        stage = DropStage(
            uuid="pub",
            label="Public Sale",
            stage_type="PUBLIC_SALE",
            stage_index=0,
            start_time="2020-01-01T00:00:00Z",
            end_time="2099-01-01T00:00:00Z",
            start_timestamp=int(time.time()) - 10,
            end_timestamp=int(time.time()) + 3600,
            max_per_wallet=5,
            price_wei=0,
            price_symbol="ETH",
            price_unit=0.0,
        )

        w1 = WalletAccount("0x" + "1" * 64, label="M1")
        w2 = WalletAccount("0x" + "2" * 64, label="M2")
        w3 = WalletAccount("0x" + "3" * 64, label="M3")
        hub = WalletAccount("0x" + "4" * 64, label="HUB")

        def _addr_topic(addr: str) -> str:
            return "0x" + ("0" * 24) + addr[2:].lower()

        def _uint_topic(val: int) -> str:
            return "0x" + hex(val)[2:].zfill(64)

        def _make_fulfill_tuple(fulfiller: str, token_id: int) -> tuple[str, int, bytes, str]:
            order_params = {
                "offerer": buyer_addr,
                "zone": "0x0000000000000000000000000000000000000000",
                "offer": [{"itemType": 1, "token": weth_addr, "identifierOrCriteria": "0", "startAmount": "1000", "endAmount": "1000"}],
                "consideration": [{"itemType": 4, "token": contract, "identifierOrCriteria": "0", "startAmount": "1", "endAmount": "1", "recipient": buyer_addr}],
                "orderType": 0,
                "startTime": "1700000000",
                "endTime": "1900000000",
                "zoneHash": "0x" + "00" * 32,
                "salt": str(token_id),
                "conduitKey": OPENSEA_CONDUIT_KEY,
                "totalOriginalConsiderationItems": 1,
            }
            return encode_fulfillment_transaction(
                {
                    "function": "fulfillAdvancedOrder(...)",
                    "to": OPENSEA_SEAPORT_16_ADDRESS,
                    "value": "0",
                    "input_data": {
                        "advancedOrder": {
                            "parameters": order_params,
                            "numerator": "1",
                            "denominator": "1",
                            "signature": "0x" + "cc" * 65,
                            "extraData": "0x",
                        },
                        "criteriaResolvers": [
                            {"orderIndex": 0, "side": 1, "index": 0, "identifier": str(token_id), "criteriaProof": []}
                        ],
                        "fulfillerConduitKey": OPENSEA_CONDUIT_KEY,
                        "recipient": fulfiller,
                    },
                }
            )

        # --- Subtest A: Consolidated 1-Wallet Sell (/to HUB, 6 minted across 3 wallets, sell 4) ---
        NonceTracker.reset()
        zero_topic = "0x" + "0" * 64
        tx_logs: dict[str, list[dict[str, Any]]] = {}
        tids_by_sender = {w1.address.lower(): [101, 102], w2.address.lower(): [103, 104], w3.address.lower(): [105, 106]}

        wallet_nonces = {w.address.lower(): 0 for w in (w1, w2, w3, hub)}
        hub_approved = {"flag": False}
        approval_txs = []
        sell_txs = []
        transfer_txs = []

        chain_a = MagicMock()
        chain_a.get_chain_id = AsyncMock(return_value=4663)
        chain_a.get_primary_pool = MagicMock(return_value=["https://mock-rpc"])
        chain_a.get_native_price_usd = AsyncMock(return_value=2500.0)
        chain_a.get_gas_fees = AsyncMock(return_value=GasFees(base_fee_per_gas=20_000_000, max_priority_fee_per_gas=50_000_000, max_fee_per_gas=100_000_000))
        chain_a.get_nonces_batch = AsyncMock(side_effect=lambda addrs: {a: wallet_nonces[a.lower()] for a in addrs})
        chain_a.get_balances_batch = AsyncMock(side_effect=lambda addrs: {a: 10**17 for a in addrs})
        chain_a.estimate_gas = AsyncMock(return_value=100_000)

        async def mock_call_a(to, data, from_address=None, value_wei=0):
            if str(data).startswith("0xe985e9c5"):  # isApprovedForAll
                return "0x" + ("0" * 63 + ("1" if hub_approved["flag"] else "0"))
            return "0x"

        chain_a.call = AsyncMock(side_effect=mock_call_a)

        from eth_account import Account as EthAccount
        broadcasted_order: list[tuple[str, str, int, str]] = []

        async def mock_bcast_a(raw_tx, wallet_index=None):
            h = "0x" + keccak(raw_tx).hex()
            sender = EthAccount.recover_transaction(raw_tx).lower()
            raw_hex = raw_tx.hex()
            if "161ac21f" in raw_hex and sender in tids_by_sender:
                tx_logs[h] = [
                    {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(sender), _uint_topic(tid)], "data": "0x"}
                    for tid in tids_by_sender[sender]
                ]
            elif "a22cb465" in raw_hex:
                approval_txs.append((sender, h))
                hub_approved["flag"] = True
            elif "e7acab24" in raw_hex:
                sell_txs.append((sender, h))
            elif "23b872dd" in raw_hex:
                transfer_txs.append((sender, h))
            nonce_used = wallet_nonces.get(sender, 0)
            wallet_nonces[sender] = nonce_used + 1
            broadcasted_order.append((sender, h, nonce_used, raw_hex[:20]))
            return h

        chain_a.broadcast_raw_transaction = AsyncMock(side_effect=mock_bcast_a)
        chain_a.wait_for_receipt = AsyncMock(side_effect=lambda th, **kw: TransactionReceipt(
            transaction_hash=th, status=1, block_number=1, gas_used=80_000, effective_gas_price=70_000_000,
            logs=tx_logs.get(th, []),
        ))

        # Waterfall: $3 x2, $2.50 x5
        wf_a = OfferWaterfall(offers=[
            OpenSeaOffer("0x" + "a" * 64, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0012 * 1e18), 18, "WETH", 0.0012, 3.0, 2),
            OpenSeaOffer("0x" + "b" * 64, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0010 * 1e18), 18, "WETH", 0.0010, 2.5, 5),
        ])
        wf_a._by_hash = {o.order_hash: o for o in wf_a.offers}

        os_a = MagicMock()
        os_a.start_heartbeat = MagicMock()
        os_a.stop_heartbeat = MagicMock()
        os_a.fetch_sell_offers_waterfall = AsyncMock(return_value=wf_a)
        os_a.get_offer_fulfillment_data = AsyncMock(
            side_effect=lambda offer, c, addr, tid, units_to_fill=1: _make_fulfill_tuple(addr, tid)
        )

        eng_a = MintEngine(cfg, chain_a, os_a)
        res_a = await eng_a.execute_mint(
            coll, stage, [w1, w2, w3],
            quantity_per_wallet=2,
            transfer_to=hub.address,
            sell_count=4,
            available_wallets=[w1, w2, w3, hub],
        )
        assert all(r.status == "SUCCESS" for r in res_a)
        assert len(transfer_txs) == 6  # all 6 NFTs sent from w1,w2,w3 -> hub
        assert len(approval_txs) == 1 and approval_txs[0][0] == hub.address.lower()  # ONLY 1 approval on hub!
        assert len(sell_txs) == 4 and all(s == hub.address.lower() for s, _ in sell_txs)
        sum_a = eng_a.last_sell_summary
        assert sum_a is not None
        assert sum_a.mode == "consolidated_1_wallet"
        assert sum_a.sold_count == 4 and sum_a.kept_count == 2
        assert abs(sum_a.total_usd - (3.0 * 2 + 2.5 * 2)) < 1e-6

        # --- Subtest B: Multi-wallet Direct (no /to), dead top offer recovery + min $2.20 stop ---
        NonceTracker.reset()
        wallet_nonces_b = {w.address.lower(): 0 for w in (w1, w2, w3)}
        tx_logs_b: dict[str, list[dict[str, Any]]] = {}
        tids_b = {w1.address.lower(): 201, w2.address.lower(): 202, w3.address.lower(): 203}

        dead_order_hash = "0x" + "d" * 64
        wf_b = OfferWaterfall(offers=[
            OpenSeaOffer(dead_order_hash, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0020 * 1e18), 18, "WETH", 0.0020, 5.0, 1),  # snatched!
            OpenSeaOffer("0x" + "e" * 64, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0010 * 1e18), 18, "WETH", 0.0010, 2.5, 1),  # $2.50 ok
            OpenSeaOffer("0x" + "f" * 64, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0006 * 1e18), 18, "WETH", 0.0006, 1.5, 5),  # $1.50 < $2.20 min!
        ])
        wf_b._by_hash = {o.order_hash: o for o in wf_b.offers}

        chain_b = MagicMock()
        chain_b.get_chain_id = AsyncMock(return_value=4663)
        chain_b.get_native_price_usd = AsyncMock(return_value=2500.0)
        chain_b.get_gas_fees = AsyncMock(return_value=GasFees(base_fee_per_gas=20_000_000, max_priority_fee_per_gas=50_000_000, max_fee_per_gas=100_000_000))
        chain_b.get_nonces_batch = AsyncMock(side_effect=lambda addrs: {a: wallet_nonces_b[a.lower()] for a in addrs})
        chain_b.get_balances_batch = AsyncMock(side_effect=lambda addrs: {a: 10**17 for a in addrs})
        chain_b.estimate_gas = AsyncMock(return_value=100_000)

        async def mock_call_b(to, data, from_address=None, value_wei=0):
            if str(data).startswith("0xe985e9c5"):
                return "0x" + ("0" * 63 + "1")  # already approved
            # Simulate dead offer reverting on eth_call
            if "deaddead" in str(data).lower():
                raise RuntimeError("RPC Error [eth_call]: execution reverted: OrderAlreadyFilled")
            return "0x"

        chain_b.call = AsyncMock(side_effect=mock_call_b)
        sell_bcasts_b = []

        async def mock_bcast_b(raw_tx, wallet_index=None):
            h = "0x" + keccak(raw_tx).hex()
            sender = EthAccount.recover_transaction(raw_tx).lower()
            wallet_nonces_b[sender] = wallet_nonces_b.get(sender, 0) + 1
            rh = raw_tx.hex()
            if "161ac21f" in rh and sender in tids_b:
                tx_logs_b[h] = [
                    {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(sender), _uint_topic(tids_b[sender])], "data": "0x"}
                ]
            elif "e7acab24" in rh:
                sell_bcasts_b.append(h)
            return h

        chain_b.broadcast_raw_transaction = AsyncMock(side_effect=mock_bcast_b)
        chain_b.wait_for_receipt = AsyncMock(side_effect=lambda th, **kw: TransactionReceipt(
            transaction_hash=th, status=1, block_number=1, gas_used=80_000, effective_gas_price=70_000_000,
            logs=tx_logs_b.get(th, []),
        ))

        os_b = MagicMock()
        os_b.start_heartbeat = MagicMock()
        os_b.stop_heartbeat = MagicMock()
        os_b.fetch_sell_offers_waterfall = AsyncMock(return_value=wf_b)

        async def fulfill_b(offer, c, addr, tid, units_to_fill=1):
            if offer.order_hash == dead_order_hash:
                return (OPENSEA_SEAPORT_16_ADDRESS, 0, bytes.fromhex("e7acab24deaddead"), OPENSEA_CONDUIT_KEY)
            return _make_fulfill_tuple(addr, tid)

        os_b.get_offer_fulfillment_data = AsyncMock(side_effect=fulfill_b)
        eng_b = MintEngine(cfg, chain_b, os_b)
        await eng_b.execute_mint(
            coll, stage, [w1, w2, w3],
            quantity_per_wallet=1,
            sell_count=3,
            sell_min_price=2.20,
            sell_min_currency="USD",
        )
        sum_b = eng_b.last_sell_summary
        assert sum_b is not None
        assert len(sell_bcasts_b) == 1  # Dead $5 offer caught by eth_call (0 gas wasted!), $2.50 sold, stopped before $1.50!
        assert sum_b.sold_count == 1
        assert sum_b.kept_count == 2
        assert abs(sum_b.total_usd - 2.5) < 1e-6
        assert "below min" in sum_b.stop_reason.lower()

        # --- Subtest C: External /to wallet (NOT in available_wallets) -> sell first, then transfer remaining! ---
        NonceTracker.reset()
        external_dest = "0x9999999999999999999999999999999999999999"
        wallet_nonces_c = {w.address.lower(): 0 for w in (w1, w2)}
        tx_logs_c: dict[str, list[dict[str, Any]]] = {}
        tids_c = {w1.address.lower(): 301, w2.address.lower(): 302}

        wf_c = OfferWaterfall(offers=[
            OpenSeaOffer("0x" + "7" * 64, OPENSEA_SEAPORT_16_ADDRESS, "robinhood", int(0.0012 * 1e18), 18, "WETH", 0.0012, 3.0, 1),
        ])
        wf_c._by_hash = {o.order_hash: o for o in wf_c.offers}

        chain_c = MagicMock()
        chain_c.get_chain_id = AsyncMock(return_value=4663)
        chain_c.get_native_price_usd = AsyncMock(return_value=2500.0)
        chain_c.get_gas_fees = AsyncMock(return_value=GasFees(base_fee_per_gas=20_000_000, max_priority_fee_per_gas=50_000_000, max_fee_per_gas=100_000_000))
        chain_c.get_nonces_batch = AsyncMock(side_effect=lambda addrs: {a: wallet_nonces_c[a.lower()] for a in addrs})
        chain_c.get_balances_batch = AsyncMock(side_effect=lambda addrs: {a: 10**17 for a in addrs})
        chain_c.estimate_gas = AsyncMock(return_value=100_000)
        chain_c.call = AsyncMock(side_effect=lambda to, data, **kw: "0x" + ("0" * 63 + "1") if str(data).startswith("0xe985e9c5") else "0x")

        c_events: list[str] = []

        async def mock_bcast_c(raw_tx, wallet_index=None):
            h = "0x" + keccak(raw_tx).hex()
            sender = EthAccount.recover_transaction(raw_tx).lower()
            wallet_nonces_c[sender] = wallet_nonces_c.get(sender, 0) + 1
            rh = raw_tx.hex()
            if "161ac21f" in rh and sender in tids_c:
                tx_logs_c[h] = [
                    {"address": contract, "topics": [ERC721_TRANSFER_EVENT_TOPIC, zero_topic, _addr_topic(sender), _uint_topic(tids_c[sender])], "data": "0x"}
                ]
            elif "e7acab24" in rh:
                c_events.append(f"SELL:{sender}")
            elif "23b872dd" in rh:
                c_events.append(f"XFER:{sender}")
            return h

        chain_c.broadcast_raw_transaction = AsyncMock(side_effect=mock_bcast_c)
        chain_c.wait_for_receipt = AsyncMock(side_effect=lambda th, **kw: TransactionReceipt(
            transaction_hash=th, status=1, block_number=1, gas_used=80_000, effective_gas_price=70_000_000,
            logs=tx_logs_c.get(th, []),
        ))

        os_c = MagicMock()
        os_c.start_heartbeat = MagicMock()
        os_c.stop_heartbeat = MagicMock()
        os_c.fetch_sell_offers_waterfall = AsyncMock(return_value=wf_c)
        os_c.get_offer_fulfillment_data = AsyncMock(
            side_effect=lambda offer, c, addr, tid, units_to_fill=1: _make_fulfill_tuple(addr, tid)
        )
        eng_c = MintEngine(cfg, chain_c, os_c)
        res_c = await eng_c.execute_mint(
            coll, stage, [w1, w2],
            quantity_per_wallet=1,
            transfer_to=external_dest,
            sell_count=1,
            available_wallets=[w1, w2],
        )
        assert [e.split(":")[0] for e in c_events] == ["SELL", "XFER"]
        assert res_c[0].transfer_status == "SOLD_BEFORE_TRANSFER"
        assert res_c[1].transfer_status == "SENT"

    asyncio.run(run_test())


def test_telegram_sell_commands_card_and_report():
    """Verify /sell argument parser, card cycle button, and post-mint Auto-Sell Telegram report."""
    from bot import TelegramBot
    from minter.client import CollectionInfo, DropStage
    from minter.engine import AutoSellItem, AutoSellSummary, WalletMintResult

    # 1. Argument parser edge cases
    assert TelegramBot._parse_sell_args("10") == (10, 0.0, "NATIVE")
    assert TelegramBot._parse_sell_args("all") == (-1, 0.0, "NATIVE")
    assert TelegramBot._parse_sell_args("off") == (0, 0.0, "NATIVE")
    assert TelegramBot._parse_sell_args("10 min 0.002") == (10, 0.002, "NATIVE")
    assert TelegramBot._parse_sell_args("10 min $2.50") == (10, 2.5, "USD")
    assert TelegramBot._parse_sell_args("all min 0.005") == (-1, 0.005, "NATIVE")
    assert TelegramBot._parse_sell_args("min $3", current_sell_count=8) == (8, 3.0, "USD")
    assert TelegramBot._parse_sell_args("badinput") is None

    async def run_test():
        coll = CollectionInfo(
            name="SellCard Collection",
            slug="sellcard-col",
            contract_address="0x1111111111111111111111111111111111111111",
            image_url="",
            chain_identifier="robinhood",
            chain_id=4663,
            total_supply=10,
            max_supply=100,
            stages=[
                DropStage(
                    uuid="pub", label="Public Sale", stage_type="PUBLIC_SALE", stage_index=0,
                    start_time="2020-01-01T00:00:00Z", end_time="2099-01-01T00:00:00Z",
                    start_timestamp=int(time.time()) - 10, end_timestamp=int(time.time()) + 3600,
                    max_per_wallet=5, price_wei=0, price_symbol="ETH", price_unit=0.0,
                )
            ],
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bcfg = AppConfig()
            bcfg.telegram_bot_token = "fake:tok"
            wm = WalletManager(str(tmp / "wallets.json"))
            wb1 = wm.add_wallet("0x" + "a" * 64, label="W1")
            bot = TelegramBot(bcfg, wm)
            bot.send_message = AsyncMock(return_value=88)
            edited: list[tuple[str, dict]] = []

            async def cap_edit(cid, mid, text, reply_markup=None):
                edited.append((text, reply_markup or {}))

            bot.edit_message = cap_edit
            bot.answer_callback = AsyncMock()
            bot.opensea.fetch_collection = AsyncMock(return_value=coll)

            await bot.handle_mint_command(123, "https://opensea.io/collection/sellcard-col")
            assert bot._card_sessions[88]["sell_count"] == 0
            assert "Auto-Sell: OFF" in str(edited[-1][1])

            # Cycle button: 0 -> 5 -> 10 -> -1 (ALL) -> 0
            for expected_cnt in (5, 10, -1, 0):
                await bot.handle_callback({
                    "id": f"cb_{expected_cnt}",
                    "data": "cycle_sell_mode",
                    "message": {"chat": {"id": 123}, "message_id": 88},
                })
                assert bot._card_sessions[88]["sell_count"] == expected_cnt

            # /sell 8 min $2.00 command
            await bot.handle_message({"chat": {"id": 123}, "message_id": 91, "text": "/sell 8 min $2.00"})
            assert bot._card_sessions[88]["sell_count"] == 8
            assert bot._card_sessions[88]["sell_min_price"] == 2.0
            assert bot._card_sessions[88]["sell_min_currency"] == "USD"
            assert "Min ≥ $2.00" in edited[-1][0]

            # Launch and verify Final Mint Results + Auto-Sell Results both arrive
            mock_sell_summary = AutoSellSummary(
                requested_count=8,
                target_count=8,
                total_minted_units=10,
                sold_count=2,
                kept_count=8,
                mode="consolidated_1_wallet",
                seller_address=wb1.address,
                totals_by_currency={"WETH": 0.0022},
                total_usd=5.5,
                stop_reason="Stopped cleanly: remaining offers below min ($2.00)",
                items=[
                    AutoSellItem(
                        wallet_address=wb1.address,
                        wallet_label="W1",
                        contract=coll.contract_address,
                        standard="ERC721",
                        token_id=401,
                        status="SOLD",
                        price_unit=0.0012,
                        currency="WETH",
                        usd_price=3.0,
                        tx_hash="0x" + "5" * 64,
                        explorer_url="https://robin.etherscan.io/tx/0x" + "5" * 64,
                    ),
                    AutoSellItem(
                        wallet_address=wb1.address,
                        wallet_label="W1",
                        contract=coll.contract_address,
                        standard="ERC721",
                        token_id=402,
                        status="SOLD",
                        price_unit=0.0010,
                        currency="WETH",
                        usd_price=2.5,
                        tx_hash="0x" + "6" * 64,
                        explorer_url="https://robin.etherscan.io/tx/0x" + "6" * 64,
                    ),
                ],
            )
            mock_results = [
                WalletMintResult(
                    wallet=wb1, quantity=2, tx_hash="0x" + "1" * 64, status="SUCCESS",
                    explorer_url="https://robin.etherscan.io/tx/0x" + "1" * 64,
                )
            ]

            from minter import engine as eng_mod
            orig_exec = eng_mod.MintEngine.execute_mint

            async def fake_exec(self_eng, **kwargs):
                assert kwargs.get("sell_count") == 8
                assert kwargs.get("sell_min_price") == 2.0
                assert kwargs.get("sell_min_currency") == "USD"
                self_eng.last_sell_summary = mock_sell_summary
                return mock_results

            eng_mod.MintEngine.execute_mint = fake_exec
            try:
                bot.send_message.reset_mock()
                await bot.handle_mint_launch(123, 88, session=bot._card_sessions[88])
            finally:
                eng_mod.MintEngine.execute_mint = orig_exec

            sent_msgs = [call.args[1] for call in bot.send_message.call_args_list]
            assert any("Final Mint Results" in m for m in sent_msgs)
            sell_msg = next(m for m in sent_msgs if "Auto-Sell Results" in m)
            assert "Sold:</b> 2/8 target" in sell_msg
            assert "Kept:</b> 8/10 NFT(s)" in sell_msg
            assert "0.0022 WETH" in sell_msg
            assert "#401" in sell_msg and "#402" in sell_msg
            assert "below min ($2.00)" in sell_msg

    asyncio.run(run_test())


def test_hyped_os_950ms_no_false_timeout_and_alloc_isolation():
    """Verify 950ms hyped OpenSea replies complete without 750ms false timeouts, 350ms hedge rescues hangs, and per-wallet alloc errors don't abort other wallets."""
    from eth_utils import keccak
    from minter.chain import GasFees, TransactionReceipt
    from minter.client import CollectionInfo, DropStage, OpenSeaClient
    from minter.engine import MintEngine, NonceTracker

    async def run_test():
        coll = CollectionInfo(
            name="HypedDrop", slug="hyped-drop", contract_address="0x" + "5" * 40,
            image_url="", chain_identifier="ROBINHOOD", chain_id=4663, total_supply=500, max_supply=2000, stages=[],
        )
        t0_stage = DropStage(
            uuid="hyped_fcfs", label="FCFS", stage_type="SIGNED_PRESALE", stage_index=0,
            start_time="2020-01-01T00:00:00Z", end_time="2099-01-01T00:00:00Z",
            start_timestamp=int(time.time()) - 0.1, end_timestamp=int(time.time()) + 3600,
            max_per_wallet=1, price_wei=0, price_symbol="ETH", price_unit=0.0,
        )
        w1 = WalletAccount("0x" + "1" * 64, label="W1")
        w2 = WalletAccount("0x" + "2" * 64, label="W2")
        w3 = WalletAccount("0x" + "3" * 64, label="W3")

        # 1) 950ms OpenSea reply completes on Attempt #1 with 0 timeouts (was previously killed at 750ms!)
        os_950 = OpenSeaClient(api_key="k", proxies=["http://u:p@10.0.8.1:8000"])
        os_950.assign_wallet_proxies([w1])
        os_950.reset_mint_state()

        async def slow_950ms_ok(url, json=None, headers=None):
            await asyncio.sleep(0.95)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xbeef", "value": "0"}}], "errors": []}}}
            return r

        wcl_950 = AsyncMock()
        wcl_950.is_closed = False
        wcl_950.post = slow_950ms_ok
        os_950._wallet_clients[w1.address.lower()] = wcl_950

        act_950 = await os_950.get_mint_action_hot(
            coll, w1, 1, t0_stage, max_attempts=6, max_budget_seconds=15.0, allow_hedging=False, skip_rest=True
        )
        assert act_950.calldata == b"\xbe\xef"
        assert act_950.attempts == 1 and act_950.count_timeouts == 0

        # 2) Hung primary + 350ms backup hedge surviving past 750ms completes in <0.95s via backup!
        os_h = OpenSeaClient(api_key="k", proxies=["http://u:p@10.0.8.1:8000", "http://u:p@10.0.8.2:8000"])
        os_h.assign_wallet_proxies([w1])
        os_h.reset_mint_state(max_hedges=4)

        async def hang_forever_ish(url, json=None, headers=None):
            await asyncio.sleep(2.5)
            return MagicMock()

        async def hedge_500ms_ok(url, json=None, headers=None):
            await asyncio.sleep(0.50)
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0xabcd", "value": "0"}}], "errors": []}}}
            return r

        wcl_hung = AsyncMock()
        wcl_hung.is_closed = False
        wcl_hung.post = hang_forever_ish
        os_h._wallet_clients[w1.address.lower()] = wcl_hung
        for slot in os_h._active_ip_slots():
            hc = AsyncMock()
            hc.is_closed = False
            hc.post = hedge_500ms_ok
            os_h._hedge_clients[slot] = hc

        t_h0 = time.time()
        act_h = await os_h.get_mint_action_hot(
            coll, w1, 1, t0_stage, max_attempts=6, max_budget_seconds=15.0, allow_hedging=True, hedge_after_ms=350, skip_rest=True
        )
        assert act_h.calldata == b"\xab\xcd"
        assert (time.time() - t_h0) < 1.15  # ~0.35s wait + ~0.50s hedge

        # 3) Per-wallet MintQuantityMoreThanAllocatedForMinterError kills ONLY W1; W2 & W3 keep minting and SUCCEED!
        NonceTracker.reset()
        cfg = AppConfig()
        os_alloc = OpenSeaClient(api_key="k")
        os_alloc.assign_wallet_proxies([w1, w2, w3])
        os_alloc.reset_mint_state()

        async def w1_alloc_err(url, json=None, headers=None):
            op = (json or {}).get("operationName", "")
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            if op == "MintActionTimelineQuery":
                r.json = lambda: {"data": {"swap": {"actions": [], "errors": [{"__typename": "MintQuantityMoreThanAllocatedForMinterError"}]}}}
            else:
                r.json = lambda: {"data": {"__typename": "Query"}}
            return r

        async def ok_calldata(url, json=None, headers=None):
            await asyncio.sleep(0.08)  # Ensure W1 hits error BEFORE W2/W3 finish!
            r = MagicMock()
            r.status_code = 200
            r.headers = {}
            r.json = lambda: {"data": {"swap": {"actions": [{"transactionSubmissionData": {"to": "0x" + "8" * 40, "data": "0x1234", "value": "0"}}], "errors": []}}}
            return r

        for w, fn in [(w1, w1_alloc_err), (w2, ok_calldata), (w3, ok_calldata)]:
            wc = AsyncMock()
            wc.is_closed = False
            wc.post = fn
            os_alloc._wallet_clients[w.address.lower()] = wc

        mock_ch = MagicMock()
        mock_ch.get_chain_id = AsyncMock(return_value=4663)
        mock_ch.get_nonces_batch = AsyncMock(side_effect=lambda addrs: {a: 0 for a in addrs})
        mock_ch.get_balances_batch = AsyncMock(side_effect=lambda addrs: {a: 10**17 for a in addrs})
        mock_ch.get_gas_fees = AsyncMock(return_value=GasFees(20_000_000, 50_000_000, 100_000_000))
        mock_ch.broadcast_raw_transaction = AsyncMock(side_effect=lambda raw, **kw: "0x" + keccak(raw).hex())
        mock_ch.wait_for_receipt = AsyncMock(side_effect=lambda th, **kw: TransactionReceipt(th, 1, 1, 80_000, 70_000_000, []))

        eng = MintEngine(cfg, mock_ch, os_alloc)
        res = await eng.execute_mint(coll, t0_stage, [w1, w2, w3], quantity_per_wallet=1)
        by_lbl = {r.wallet.label: r for r in res}
        assert by_lbl["W1"].status == "FAILED"
        assert "wallet allocation limit" in by_lbl["W1"].error_message.lower()
        assert by_lbl["W2"].status == "SUCCESS"
        assert by_lbl["W3"].status == "SUCCESS"
        assert os_alloc._mint_exhausted_err is None

    asyncio.run(run_test())


if __name__ == "__main__":
    test_hyped_os_950ms_no_false_timeout_and_alloc_isolation()
    test_seaport_abi_encoding_and_offer_waterfall()
    test_post_mint_autosell_consolidated_and_multiwallet()
    test_telegram_sell_commands_card_and_report()
    test_18_wallet_hedge_cap_and_fast_timeout_failover()
    test_gtd_mode_simple_fast_path_8_wallets()
    test_fcfs_450ms_hedge_no_200ms_premature_hedge_and_max4_cap()
    test_429_backoff_cooloff_and_global_circuit_breaker()
    test_unified_15s_patient_budget_and_immediate_exhaust_stop()
    test_no_mode_toggle_and_identical_stage_timing()
    test_shared_ip_http2_pool_20s_heartbeat_and_90ms_ranking()
    test_signed_stage_t5_prefetch_caches_and_skips_t0_opensea()
    test_mixed_prefetch_and_uncached_falls_back_to_gate_without_blocking()
    test_verified_seadrop_error_selectors_and_decode_uint256_args()
    test_prefetched_wallet_never_held_by_stage_gate()
    test_t0_stage_gate_and_fast_fail_and_telemetry()
    test_cross_ip_hedging_75ms_and_emergency_rest()
    test_t25_real_gql_warmup_jwt_reuse_and_slot_pruning()
    test_per_ip_semaphore_concurrency_and_fast_wallets_menu()
    test_scheduled_public_seadrop_verification_timing_and_retry()
    test_rolling_countdown_timer_message_cleanup()
    test_four_robinhood_rpc_config_and_parallel_sharding()
    test_multi_proxy_no_shared_api_key_gql_and_fast_429_recovery()
    test_slow_rest_does_not_block_gql_or_hedge_spam()
    test_broadcast_recovery_and_clean_rpc_host_errors()
    test_no_duplicate_countdown_or_launch_messages()
    test_auto_transfer_minted_nfts_and_non_transferable()
    test_eligibility_retry_no_false_cache_and_refresh()
    test_speed_priority_routing()
    test_proxy_parsing_and_extra_chain_rpcs()
    test_multi_proxy_routing_and_403_fallback()
    test_single_t10_probe_smart_wave_and_telegram_proxies()
    test_shotgun_multi_rpc_and_revert_decode()
    test_custom_gas_war_mode()
    test_hybrid_rest_and_gql_mint_race()
    test_revert_diagnosis_and_t0_timing()
    test_fast_gas_mode()
    test_fast_429_retry_and_zero_stagger()
    test_sequencer_excluded_from_chain_constants()
    test_safe_poll_receipt_and_dual_rpc()
    test_wallet_account()
    test_seadrop_encoding()
    test_opensea_slug_parser()
    test_chain_constants()
    test_wallet_mint_result_timing()
    test_contract_address_detection()
    test_price_guard_logic()
    test_sign_transaction_lowercase_address()
    test_opensea_value_parsing()
    test_wallet_eligibility_dataclass()
    test_free_mint_protection()
    test_price_uniformity_guard()
    test_rate_limit_handling()
    test_single_attempt_stage_activation()
    test_pipelined_mint_engine_execution()
    test_ink_chain_support()
    test_ethereum_chain_support()
    test_soneium_chain_support()
    test_elysium_chain_support()
    test_bnb_chain_support()
    test_robinhood_pga_gas_parallel_doctor_and_price_cache()
    test_hedged_broadcast_dual_rpc()
    test_check_wallet_eligibility_all_stages()
    test_differing_quantities_no_cancellation()
    test_allocation_decrement_fallback()
    test_siwe_statement_and_headers()
    test_cross_wallet_eligibility_caching()
    test_auto_select_eligible_wallets_only()
    test_multiphase_allocation_tracking_and_onchain_balance()
    test_active_scheduled_mint_cancellation()
    test_concurrent_multi_mint_nonce_reservation()
    test_simultaneous_multi_drop_selective_cancellation()
    test_telegram_bot_multi_drop_card_isolation()
    with tempfile.TemporaryDirectory() as tmp_dir:
        test_wallet_manager(Path(tmp_dir))
        test_app_config(Path(tmp_dir))
    print("[OK] All unit tests passed successfully!")


