"""Client for FOLIO mod-inventory-storage's ``inventory-hierarchy`` API.

We only use the read-only ``items-and-holdings`` endpoint: given a batch of instance
ids it returns each instance's items and holdings, keyed by instance id. It is the
source of the stable item UUIDs that the OAI-PMH feed does not carry.

The endpoint is distinct from the OAI-PMH feed (different base URL and credentials),
so it has its own SSM-backed configuration in ``folio.config``.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import batched

import httpx
import structlog
from folio_inventory.decode import decode_records

from adapters.extractors.oai_pmh.folio.enrichment.models import (
    InventoryFetch,
    parse_inventory_records,
)

logger = structlog.get_logger(__name__)

ITEMS_AND_HOLDINGS_PATH = "inventory-hierarchy/items-and-holdings"


class FolioInventoryClient:
    """Read-only client for mod-inventory-storage enrichment lookups.

    Args:
        base_url: Base URL of the inventory-storage API (OKAPI gateway or edge).
        client: An ``httpx.Client`` carrying auth (tenant/token) headers. Injected
            so it can be mocked in tests.
        batch_size: Maximum number of instance ids per request.
        skip_suppressed: Whether to ask the API to omit discovery-suppressed records.
    """

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.Client,
        batch_size: int = 1000,
        skip_suppressed: bool = False,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._batch_size = batch_size
        self._skip_suppressed = skip_suppressed

    def items_and_holdings(self, instance_ids: Iterable[str]) -> InventoryFetch:
        """Fetch the items-and-holdings records for the given instance ids.

        Instance ids missing from the response (e.g. deleted instances) are simply
        absent from the result; callers should treat that as "no items". Records
        that fail validation are returned as rejected rather than raised.
        """
        unique_ids = list(dict.fromkeys(i for i in instance_ids if i))
        result = InventoryFetch()

        for batch in batched(unique_ids, self._batch_size):
            fetched = self._fetch_batch(list(batch))
            result.records.extend(fetched.records)
            result.rejected.extend(fetched.rejected)

        logger.info(
            "Fetched items and holdings",
            requested=len(unique_ids),
            returned=len(result.records),
            rejected=len(result.rejected),
        )
        return result

    def _fetch_batch(self, instance_ids: list[str]) -> InventoryFetch:
        response = self._client.post(
            f"{self._base_url}/{ITEMS_AND_HOLDINGS_PATH}",
            json={
                "instanceIds": instance_ids,
                "skipSuppressedFromDiscoveryRecords": self._skip_suppressed,
            },
        )
        response.raise_for_status()
        return parse_inventory_records(decode_records(response.text))
