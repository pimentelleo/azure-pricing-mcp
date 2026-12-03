"""Unit and MCP protocol integration tests for azure_pricing_mcp.server."""

from __future__ import annotations

import re
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.types import TextContent

from azure_pricing_mcp import __version__, server
from azure_pricing_mcp.azure_api import AzurePricingClient


def _text(result: Any) -> str:
    parts = [block.text for block in result.content if isinstance(block, TextContent)]
    return "\n".join(parts)


def _patch_client(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> None:
    monkeypatch.setattr(
        server,
        "_create_client",
        lambda: AzurePricingClient(
            transport=httpx.MockTransport(handler),
            max_retries=0,
            backoff_base=0.0,
            cache_ttl=0.0,
        ),
    )


def test_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"), re.M)
    assert match is not None
    assert __version__ == match.group(1) == pkg_version("azure-pricing-mcp")


def test_cli_version_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["azure-pricing-mcp", "--version"])
    server.main()
    assert capsys.readouterr().out.strip() == f"azure-pricing-mcp {__version__}"


@pytest.mark.parametrize(
    ("price", "unit", "qty", "hours", "price_type", "term", "expected"),
    [
        (0.096, "1 Hour", 1.0, 730.0, "Consumption", None, 70.08),
        (2.0, "100 Hours", 1.0, 730.0, "Consumption", None, 14.6),
        (0.10, "1 GiB/Hour", 2.0, 730.0, "Consumption", None, 146.0),
        (1.0, "10 GiB/Hour", 1.0, 730.0, "Consumption", None, 730.0),
        (1.2, "1/Day", 1.0, 720.0, "Consumption", None, 36.0),
        (0.5, "1 GB/Day", 10.0, 720.0, "Consumption", None, 150.0),
        (120.0, "1/Year", 1.0, 730.0, "Consumption", None, 10.0),
        (0.015, "1 GB/Month", 100.0, 730.0, "Consumption", None, 1.5),
        (0.05, "10K/Month", 4.0, 730.0, "Consumption", None, 0.2),
        (0.01, "100 Seconds", 1.0, 1.0, "Consumption", None, 0.36),
        (519.0, "1 Hour", 1.0, 730.0, "Reservation", "1 Year", 43.25),
        (997.0, "1 Hour", 2.0, 730.0, "Reservation", "3 Years", (997.0 / 36.0) * 2.0),
    ],
)
def test_calculate_monthly_cost_units(
    price: float,
    unit: str,
    qty: float,
    hours: float,
    price_type: str,
    term: str | None,
    expected: float,
) -> None:
    cost, _basis = server._calculate_monthly_cost(
        retail_price=price,
        unit_of_measure=unit,
        quantity=qty,
        hours_per_month=hours,
        price_type=price_type,
        reservation_term=term,
    )
    assert cost == pytest.approx(expected, rel=1e-6)


async def test_mcp_protocol_tools_list_and_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_client(monkeypatch, lambda _req: httpx.Response(200, json={"Items": []}))

    async with Client(server.mcp) as client:
        listed = await client.list_tools()

    names = {t.name for t in listed.tools}
    assert names == {
        "search_prices",
        "estimate_cost",
        "compare_regions",
        "list_services",
        "list_regions",
    }
    for tool in listed.tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


async def test_search_prices_formats_reservation_and_validates_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "armSkuName": "Standard_D2s_v5",
                        "meterName": "D2s v5",
                        "armRegionName": "eastus",
                        "retailPrice": 519.0,
                        "currencyCode": "USD",
                        "unitOfMeasure": "1 Hour",
                        "type": "Reservation",
                        "reservationTerm": "1 Year",
                    }
                ]
            },
        )

    _patch_client(monkeypatch, handler)

    async with Client(server.mcp) as client:
        no_filter = await client.call_tool("search_prices", {})
        assert no_filter.is_error is True
        assert "at least one filter" in _text(no_filter)

        bad_type = await client.call_tool(
            "search_prices", {"service_name": "Virtual Machines", "price_type": "Invalid"}
        )
        assert bad_type.is_error is True
        assert "Invalid price_type" in _text(bad_type)

        ok = await client.call_tool(
            "search_prices",
            {
                "service_name": "Virtual Machines",
                "arm_sku_name": "Standard_D2s_v5",
                "price_type": "Reservation",
            },
        )
        assert ok.is_error is False
        body = _text(ok)
        assert "Reservation Term: 1 Year" in body
        assert "519.0 USD" in body


async def test_estimate_cost_excludes_spot_by_default_and_handles_reservations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        flt = req.url.params.get("$filter", "")
        if "Reservation" in flt:
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "productName": "Virtual Machines Dsv5 Series",
                            "skuName": "Standard_D2s_v5",
                            "meterName": "D2s v5",
                            "armRegionName": "eastus",
                            "retailPrice": 519.0,
                            "unitOfMeasure": "1 Hour",
                            "type": "Reservation",
                            "reservationTerm": "1 Year",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5 Spot",
                        "meterName": "D2s v5 Spot",
                        "armRegionName": "eastus",
                        "retailPrice": 0.02,
                        "unitOfMeasure": "1 Hour",
                        "type": "Consumption",
                    },
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "meterName": "D2s v5",
                        "armRegionName": "eastus",
                        "retailPrice": 0.096,
                        "unitOfMeasure": "1 Hour",
                        "type": "Consumption",
                    },
                ]
            },
        )

    _patch_client(monkeypatch, handler)

    async with Client(server.mcp) as client:
        default_res = await client.call_tool(
            "estimate_cost",
            {"service_name": "Virtual Machines", "arm_sku_name": "Standard_D2s_v5"},
        )
        default_text = _text(default_res)
        assert "Spot" not in default_text
        assert "70.0800 USD" in default_text

        spot_res = await client.call_tool(
            "estimate_cost",
            {
                "service_name": "Virtual Machines",
                "arm_sku_name": "Standard_D2s_v5",
                "include_spot": True,
            },
        )
        assert "Spot" in _text(spot_res)

        ri_res = await client.call_tool(
            "estimate_cost",
            {
                "service_name": "Virtual Machines",
                "arm_sku_name": "Standard_D2s_v5",
                "price_type": "Reservation",
            },
        )
        ri_text = _text(ri_res)
        assert "Reservation Term: 1 Year" in ri_text
        assert "43.2500 USD" in ri_text
        assert "amortized over 12 months" in ri_text


async def test_compare_regions_excludes_spot_and_zero_meters_and_matches_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5 Low Priority",
                        "meterName": "D2s v5 Low Priority",
                        "armRegionName": "eastus",
                        "retailPrice": 0.019,
                        "unitOfMeasure": "1 Hour",
                    },
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "meterName": "Free Tier",
                        "armRegionName": "eastus",
                        "retailPrice": 0.0,
                        "unitOfMeasure": "1 Hour",
                    },
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "meterName": "D2s v5",
                        "armRegionName": "eastus",
                        "retailPrice": 0.096,
                        "unitOfMeasure": "1 Hour",
                    },
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "meterName": "D2s v5",
                        "armRegionName": "brazilsouth",
                        "retailPrice": 0.140,
                        "unitOfMeasure": "1 Hour",
                    },
                    {
                        "productName": "Virtual Machines Dsv5 Series",
                        "skuName": "Standard_D2s_v5",
                        "meterName": "D2s v5",
                        "armRegionName": "westeurope",
                        "retailPrice": 0.112,
                        "unitOfMeasure": "1 Hour",
                    },
                ]
            },
        )

    _patch_client(monkeypatch, handler)

    async with Client(server.mcp) as client:
        res = await client.call_tool(
            "compare_regions",
            {
                "service_name": "Virtual Machines",
                "arm_sku_name": "Standard_D2s_v5",
                "regions": ["BrazilSouth", "EastUS"],
            },
        )
        text = _text(res)
        assert "(Standard_D2s_v5)" in text
        assert "Low Priority" not in text
        assert "0.096000" in text
        assert "0.140000" in text
        assert "westeurope" not in text
        assert text.index("eastus") < text.index("brazilsouth")


async def test_api_error_becomes_tool_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client(monkeypatch, lambda _req: httpx.Response(503, text="Service unavailable"))

    async with Client(server.mcp) as client:
        res = await client.call_tool("list_services", {"search": "sql"})

    assert res.is_error is True
    assert "HTTP 503" in _text(res)
