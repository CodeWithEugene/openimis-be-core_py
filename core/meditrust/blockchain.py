import hashlib
import json
import logging
import sys
from typing import Any
from django.db import transaction
from core.models import TrustAnchor
from .conf import meditrust_setting

logger = logging.getLogger(__name__)

GENESIS_HASH = "0" * 64

# Do not let a slow public RPC hang a request: past this, the anchor is
# recorded in local-chain mode and the tx (if mined later) is simply unused.
RECEIPT_TIMEOUT_SECONDS = 45

WEB3_AVAILABLE = False
try:
    from web3 import Web3
    try:
        # web3 >= 7
        from web3.middleware import ExtraDataToPOAMiddleware
    except ImportError:
        # web3 v6 (used in the Docker stack: no pydantic-v2 dependency, so it
        # coexists with openIMIS api_fhir_r4 which needs pydantic v1)
        from web3.middleware import geth_poa_middleware as ExtraDataToPOAMiddleware
    WEB3_AVAILABLE = True
except ImportError:
    Web3 = None

class BlockchainLedgerService:
    def __init__(self) -> None:
        self.network = meditrust_setting("BLOCKCHAIN_NETWORK", "Base Sepolia")
        self.rpc_url = meditrust_setting("RPC_URL")
        self.contract_address = meditrust_setting("ANCHOR_CONTRACT_ADDRESS")
        self.web3 = None

        if WEB3_AVAILABLE and self.rpc_url:
            try:
                self.web3 = Web3(Web3.HTTPProvider(self.rpc_url))
                if self.web3 and hasattr(self.web3, "middleware_onion"):
                    self.web3.middleware_onion.inject(
                        ExtraDataToPOAMiddleware, layer=0
                    )
            except Exception as e:
                logger.error("Web3 initialization failed: %s", e)

    def is_connected(self) -> bool:
        if not self.web3:
            return False
        try:
            return self.web3.is_connected()
        except Exception as e:
            logger.error("Blockchain connection check failed: %s", e)
            return False

    @staticmethod
    def _raw_tx(signed_tx: Any) -> bytes:
        # web3 v7 exposes .raw_transaction, v6 .rawTransaction
        raw = getattr(signed_tx, "raw_transaction", None)
        return raw if raw is not None else signed_tx.rawTransaction

    @staticmethod
    def generate_content_hash(payload: dict[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def anchor_contribution(
        self,
        contribution_id: str,
        contribution_data: dict[str, Any],
    ) -> dict[str, Any]:
        content_hash = self.generate_content_hash(contribution_data)

        result = {
            "content_hash": content_hash,
            "network": self.network,
            "transaction_hash": "",
            "block_number": None,
            "anchor_payload": contribution_data,
        }

        if self.web3 and self.is_connected() and "test" not in sys.argv:
            try:
                private_key = meditrust_setting("BLOCKCHAIN_PRIVATE_KEY")
                if private_key:
                    account = self.web3.eth.account.from_key(private_key)
                    nonce = self.web3.eth.get_transaction_count(account.address)

                    if self.contract_address:
                        contract = self._get_contract()
                        if contract:
                            tx = contract.functions.logHash(content_hash).build_transaction({
                                'chainId': self.web3.eth.chain_id,
                                'gas': 200000,
                                'gasPrice': self.web3.eth.gas_price,
                                'nonce': nonce,
                            })
                            signed_tx = self.web3.eth.account.sign_transaction(tx, private_key=private_key)
                            tx_hash_bytes = self.web3.eth.send_raw_transaction(self._raw_tx(signed_tx))
                            receipt = self.web3.eth.wait_for_transaction_receipt(
                                tx_hash_bytes, timeout=RECEIPT_TIMEOUT_SECONDS
                            )
                            result["transaction_hash"] = receipt.transactionHash.hex()
                            result["block_number"] = receipt.blockNumber
                    else:
                        tx = {
                            'chainId': self.web3.eth.chain_id,
                            'nonce': nonce,
                            'to': account.address,
                            'value': 0,
                            'gas': 50000,
                            'gasPrice': self.web3.eth.gas_price,
                            'data': f"0x{content_hash}"
                        }
                        signed_tx = self.web3.eth.account.sign_transaction(tx, private_key=private_key)
                        tx_hash_bytes = self.web3.eth.send_raw_transaction(self._raw_tx(signed_tx))
                        receipt = self.web3.eth.wait_for_transaction_receipt(
                            tx_hash_bytes, timeout=RECEIPT_TIMEOUT_SECONDS
                        )
                        result["transaction_hash"] = receipt.transactionHash.hex()
                        result["block_number"] = receipt.blockNumber
                else:
                    logger.warning("No BLOCKCHAIN_PRIVATE_KEY configured. Simulating anchor.")
                    result["transaction_hash"] = f"simulated_{content_hash[:16]}"

                logger.info(
                    "Anchored contribution=%s hash=%s tx=%s block=%s",
                    contribution_id,
                    content_hash,
                    result["transaction_hash"],
                    result["block_number"],
                )
            except Exception as e:
                logger.error(
                    "Failed to anchor contribution=%s: %s", contribution_id, e
                )
                result["transaction_hash"] = f"simulated_{content_hash[:16]}"
        else:
            logger.warning(
                "Blockchain not connected or disabled. Simulated anchor for contribution=%s",
                contribution_id,
            )
            result["transaction_hash"] = f"simulated_{content_hash[:16]}"

        return result

    def _get_contract(self) -> Any:
        if not self.web3 or not self.contract_address:
            return None
        abi = [
            {
                "inputs": [{"name": "contentHash", "type": "string"}],
                "name": "logHash",
                "outputs": [],
                "stateMutability": "nonpayable",
                "type": "function",
            },
            {
                "inputs": [{"name": "contentHash", "type": "string"}],
                "name": "verifyHash",
                "outputs": [{"name": "exists", "type": "bool"}],
                "stateMutability": "view",
                "type": "function",
            },
        ]
        return self.web3.eth.contract(
            address=self.web3.to_checksum_address(self.contract_address),
            abi=abi,
        )

    def verify_on_chain(self, content_hash: str) -> bool:
        if self.web3 and self.is_connected() and self.contract_address:
            try:
                contract = self._get_contract()
                if contract:
                    return contract.functions.verifyHash(content_hash).call()
            except Exception as e:
                logger.error("On-chain verification failed: %s", e)
                return False
        return False


@transaction.atomic
def append_anchor(record_type: str, record_id: str, payload: dict[str, Any]) -> TrustAnchor:
    """Hash the payload, chain it to the ledger tip, and (when a public
    chain is reachable) serialize the hash on-chain."""
    service = BlockchainLedgerService()
    content_hash = service.generate_content_hash(payload)

    tip = TrustAnchor.objects.select_for_update().order_by("-chain_index").first()
    previous_hash = tip.chained_hash if tip else GENESIS_HASH
    chain_index = (tip.chain_index + 1) if tip else 1

    tx_hash = ""
    block_number = None
    mode = "local-chain"

    # Never hit the network from the test runner, even with a key configured
    private_key = meditrust_setting("BLOCKCHAIN_PRIVATE_KEY")
    if private_key and "test" not in sys.argv and service.is_connected():
        result = service.anchor_contribution(record_id, payload)
        onchain_tx = result.get("transaction_hash", "")
        if onchain_tx and not onchain_tx.startswith("simulated_"):
            tx_hash = onchain_tx
            block_number = result.get("block_number")
            mode = "on-chain"

    if not tx_hash:
        tx_hash = f"simulated_{content_hash[:16]}"

    return TrustAnchor.objects.create(
        chain_index=chain_index,
        record_type=record_type,
        record_id=record_id,
        content_hash=content_hash,
        previous_hash=previous_hash,
        chained_hash=TrustAnchor.compute_chained_hash(previous_hash, content_hash),
        tx_hash=tx_hash,
        block_number=block_number,
        network=service.network if mode == "on-chain" else "meditrust-local",
        mode=mode,
    )


def verify_chain_to(anchor: TrustAnchor) -> bool:
    """Recompute the hash chain from genesis up to the given anchor."""
    expected_previous = GENESIS_HASH
    rows = TrustAnchor.objects.filter(chain_index__lte=anchor.chain_index).order_by(
        "chain_index"
    )
    for index, row in enumerate(rows, start=1):
        if row.chain_index != index:
            return False
        if row.previous_hash != expected_previous:
            return False
        recomputed = TrustAnchor.compute_chained_hash(row.previous_hash, row.content_hash)
        if recomputed != row.chained_hash:
            return False
        expected_previous = row.chained_hash
    return True
