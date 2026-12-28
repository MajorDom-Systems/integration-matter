"""Pictures of products, which Matter itself has none of: the DCL tells the model behind a product's ids, Matter Alpha
has a picture and a page of most certified ones."""

import json
import logging
import time
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout
from majordom_integration_sdk.schemas.device import ProductIdentity

log = logging.getLogger(__name__)

_DCL_MODEL = "https://on.dcl.csa-iot.org/dcl/model/models/{vendor_id}/{product_id}"
_MATTER_ALPHA = "https://www.matteralpha.com/mcp"
_CANDIDATES = 2  # each costs one of the 20 calls a day it allows an address
_MISS_TTL = 7 * 24 * 3600  # seconds until a product without a picture is looked up again
_ERROR_TTL = 3600


class Pictures:
    """What was found by a product's ids, misses too, kept in ``file``: a device heard again costs no request."""

    def __init__(self, file: Path):
        self._file = file
        self._looking_up: set[str] = set()
        try:
            self._entries: dict[str, dict[str, Any]] = json.loads(file.read_text())
        except (OSError, ValueError):
            self._entries = {}

    def add_to(self, product: ProductIdentity) -> ProductIdentity:
        """The product with the picture found and its page, which Matter Alpha asks to link as the source."""
        found = self._entries.get(_key(product), {})
        return product.model_copy(update=found) if "image_url" in found else product

    def is_due(self, product: ProductIdentity) -> bool:
        if not product.vendor_id or not product.product_id or _key(product) in self._looking_up:
            return False
        entry = self._entries.get(_key(product))
        return entry is None or ("retry_at" in entry and entry["retry_at"] <= time.time())

    async def look_up(self, product: ProductIdentity):
        if not self.is_due(product):
            return
        self._looking_up.add(key := _key(product))
        try:
            entry = await find_picture(product) or {"retry_at": time.time() + _MISS_TTL}
        except (ClientError, TimeoutError, LookupError, TypeError, ValueError) as error:
            log.info(f"No picture for Matter product {key} for now: {error!r}")
            is_unknown = isinstance(error, ClientResponseError) and error.status == 404
            entry = {"retry_at": time.time() + (_MISS_TTL if is_unknown else _ERROR_TTL)}
        finally:
            self._looking_up.discard(key)
        self._entries[key] = entry
        self._file.write_text(json.dumps(self._entries))


async def find_picture(product: ProductIdentity) -> dict[str, str] | None:
    """Only the ids and the model are sent. None when Matter Alpha doesn't have that very product; a site that refuses
    or can't be read raises."""
    async with ClientSession(timeout=ClientTimeout(total=10), raise_for_status=True) as session:
        url = _DCL_MODEL.format(vendor_id=product.vendor_id, product_id=product.product_id)
        async with session.get(url) as response:
            model = (await response.json())["model"]
        name = model["partNumber"] or model["productName"]
        found = await _ask_matter_alpha(session, "search_products", query=name, limit=_CANDIDATES)
        for candidate in found["products"]:
            record = await _ask_matter_alpha(session, "get_product", id=candidate["id"])
            if f"{record['dcl']['vid']}/{record['dcl']['pid']}" == _key(product) and record["imageUrl"]:
                return {"image_url": record["imageUrl"], "product_url": record["url"]}
    return None


def _key(product: ProductIdentity) -> str:
    return f"{product.vendor_id}/{product.product_id}"


async def _ask_matter_alpha(session: ClientSession, tool: str, **arguments: Any) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    headers = {"Accept": "application/json, text/event-stream"}
    async with session.post(_MATTER_ALPHA, json=call, headers=headers) as response:
        return (await response.json())["result"]["structuredContent"]
