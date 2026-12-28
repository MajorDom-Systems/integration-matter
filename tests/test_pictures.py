"""The picture lookup over answers recorded from the DCL and Matter Alpha, cut to what is read of them."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiohttp import ClientError, web
from aiohttp.test_utils import TestServer
from majordom_integration_sdk.schemas.device import CredentialsType, Discovery, ProductIdentity

from majordom_matter import pictures
from majordom_matter.model import MatterDevice
from majordom_matter.pictures import Pictures, find_picture
from tests.test_controller_stub import _commission, _wait, controller  # noqa: F401  # a fixture

BULB = ProductIdentity(
    namespace="matter",
    vendor_id="4442",
    product_id="67",
    model="NL67",
    manufacturer="Nanoleaf",
    product_url="https://nanoleaf.me/",
)
PICTURE = "https://www.matteralpha.com/media/cache/resolve/square_image_300/essentials-a19.webp"
PAGE = "https://www.matteralpha.com/nanoleaf/nanoleaf-matter-a19-e26-smart-bulb-p107"
FOUND = {"image_url": PICTURE, "product_url": PAGE}


class Sites:
    """Both sites; what they were asked."""

    def __init__(self):
        self.model: dict[str, Any] | None = {"productName": "Essentials A19-A60", "partNumber": "NL67"}
        self.products: list[dict[str, Any]] = [{"id": 107, "name": "Nanoleaf Matter A19 E26 Smart Bulb"}]
        self.record: dict[str, Any] = {"id": 107, "url": PAGE, "imageUrl": PICTURE, "dcl": {"vid": 4442, "pid": 67}}
        self.status = 200
        self.asked: list[Any] = []

    async def dcl(self, request: web.Request) -> web.Response:
        if self.model is None:
            return web.json_response({"code": 5, "message": "not found", "details": []}, status=404)
        return web.json_response({"model": self.model})

    async def matter_alpha(self, request: web.Request) -> web.Response:
        call = (await request.json())["params"]
        self.asked.append((call["name"], call["arguments"]))
        answer = {"products": self.products} if call["name"] == "search_products" else self.record
        return web.json_response({"result": {"structuredContent": answer}}, status=self.status)


@pytest.fixture
async def sites(monkeypatch):
    sites = Sites()
    app = web.Application()
    app.add_routes([web.get("/dcl/{vid}/{pid}", sites.dcl), web.post("/mcp", sites.matter_alpha)])
    async with TestServer(app) as server:
        monkeypatch.setattr(pictures, "_DCL_MODEL", f"{server.make_url('/dcl')}/{{vendor_id}}/{{product_id}}")
        monkeypatch.setattr(pictures, "_MATTER_ALPHA", str(server.make_url("/mcp")))
        yield sites


async def test_a_product_gets_its_picture_and_page(sites):
    assert await find_picture(BULB) == FOUND
    assert sites.asked == [("search_products", {"query": "NL67", "limit": 2}), ("get_product", {"id": 107})]


async def test_a_record_with_other_ids_is_not_taken(sites):
    sites.record["dcl"]["pid"] = 68
    assert await find_picture(BULB) is None


async def test_a_product_nobody_lists_has_none(sites):
    sites.products = []
    assert await find_picture(BULB) is None


async def test_without_a_dcl_entry_matter_alpha_is_not_asked(sites):
    sites.model = None
    with pytest.raises(ClientError):
        await find_picture(BULB)
    assert sites.asked == []


async def test_a_refusal_ends_the_lookup(sites):
    sites.status = 429
    with pytest.raises(ClientError):
        await find_picture(BULB)
    assert len(sites.asked) == 1


async def test_what_was_found_and_missed_is_remembered(tmp_path, monkeypatch):
    find = AsyncMock(return_value=FOUND)
    monkeypatch.setattr(pictures, "find_picture", find)
    known = Pictures(tmp_path / "pictures.json")
    assert known.add_to(BULB) == BULB
    await known.look_up(BULB)

    known = Pictures(tmp_path / "pictures.json")  # after a restart
    assert known.add_to(BULB) == BULB.model_copy(update=FOUND)
    assert not known.is_due(BULB)

    plug = BULB.model_copy(update={"product_id": "68"})
    find.return_value = None
    await known.look_up(plug)
    assert known.add_to(plug) == plug
    assert not known.is_due(plug)
    monkeypatch.setattr(pictures.time, "time", lambda: float("inf"))
    assert known.is_due(plug) and not known.is_due(BULB)
    assert not known.is_due(ProductIdentity(namespace="matter", vendor_id="4442"))  # announced without its product


@pytest.mark.parametrize("error", [ClientError(), TimeoutError(), KeyError("result")])
async def test_a_failed_lookup_waits_before_the_next(tmp_path, monkeypatch, error):
    monkeypatch.setattr(pictures, "find_picture", AsyncMock(side_effect=error))
    known = Pictures(tmp_path / "pictures.json")
    await known.look_up(BULB)
    assert known.add_to(BULB) == BULB
    assert not known.is_due(BULB)


async def test_a_picture_reaches_the_discovery_and_the_paired_device(controller, monkeypatch):  # noqa: F811
    ctrl, output = controller
    release = asyncio.Event()

    async def find(product: ProductIdentity) -> dict[str, str]:
        await release.wait()
        return FOUND

    ctrl._pictures._entries.clear()
    monkeypatch.setattr(pictures, "find_picture", find)
    offered = Discovery(
        id=uuid4(),
        integration="matter",
        expected_credentials_options=[CredentialsType.code],
        transport="BLE",
        device_name="Bulb",
        device_manufacturer=None,
        device_category=None,
        device_icon=None,
        product=BULB,
    )
    ctrl._majordom_descoveries[offered.id] = offered
    ctrl._with_picture(BULB)
    device_id = await _commission(ctrl)  # done, though both lookups aren't
    assert ctrl.discoveries[offered.id].product == BULB

    release.set()
    await _wait(lambda: ctrl.discoveries[offered.id].product.image_url == PICTURE)
    assert output.updated_discoveries[-1].product.image_url == PICTURE

    async with ctrl.platform.device_repository(ctrl) as repo:

        async def has_picture() -> bool:
            device = await repo.get(physical_id=device_id, as_=MatterDevice)
            return device is not None and device.product is not None and device.product.image_url == PICTURE

        async with asyncio.timeout(5):
            while not await has_picture():
                await asyncio.sleep(0.02)
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    read = await ctrl.fetch(device)
    assert read.product.image_url == PICTURE
