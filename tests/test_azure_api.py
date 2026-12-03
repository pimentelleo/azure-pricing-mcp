"""Unit tests for AzurePricingClient and OData helpers."""

from __future__ import annotations

import httpx
import pytest

from azure_pricing_mcp.azure_api import (
    AzurePricingAPIError,
    AzurePricingClient,
    _build_filter,
    _parse_retry_after,
)


def test_build_filter_escapes_single_quotes_and_supports_contains() -> None:
    result = _build_filter(
        service_name="Bob's Service",
        arm_region_name="eastus",
        arm_sku_name="Standard_D2s_v5",
        price_type="Consumption",
        service_name_contains="SQL's",
    )
    assert result == (
        "serviceName eq 'Bob''s Service' "
        "and contains(tolower(serviceName), 'sql''s') "
        "and armRegionName eq 'eastus' "
        "and armSkuName eq 'Standard_D2s_v5' "
        "and priceType eq 'Consumption'"
    )


def test_parse_retry_after_bounds_and_invalid() -> None:
    assert _parse_retry_after("2.5") == 2.5
    assert _parse_retry_after("999") == 30.0
    assert _parse_retry_after("-5") == 0.0
    assert _parse_retry_after("not-a-date") is None
    assert _parse_retry_after(None) is None


async def test_query_prices_paginates_and_respects_max_results() -> None:
    requests_seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request.url)
        if len(requests_seen) == 1:
            return httpx.Response(
                200,
                json={
                    "Items": [{"skuName": "A"}, {"skuName": "B"}],
                    "NextPageLink": "https://prices.azure.com/api/retail/prices?$skip=2",
                },
            )
        return httpx.Response(
            200,
            json={
                "Items": [{"skuName": "C"}, {"skuName": "D"}],
                "NextPageLink": None,
            },
        )

    async with AzurePricingClient(transport=httpx.MockTransport(handler)) as client:
        items = await client.query_prices(service_name="Virtual Machines", max_results=3)

    assert [item["skuName"] for item in items] == ["A", "B", "C"]
    assert len(requests_seen) == 2
    assert requests_seen[0].params.get("$filter") == "serviceName eq 'Virtual Machines'"
    assert requests_seen[1].params.get("$skip") == "2"


async def test_query_prices_retries_on_429_and_succeeds() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="Too many requests")
        return httpx.Response(200, json={"Items": [{"skuName": "Standard_D2s_v5"}]})

    async with AzurePricingClient(
        transport=httpx.MockTransport(handler),
        max_retries=2,
        backoff_base=0.0,
    ) as client:
        items = await client.query_prices(service_name="Virtual Machines")

    assert calls == 2
    assert len(items) == 1


async def test_query_prices_retries_transport_error_then_raises() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("timed out")

    async with AzurePricingClient(
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_base=0.0,
    ) as client:
        with pytest.raises(AzurePricingAPIError, match="Network error"):
            await client.query_prices(service_name="Virtual Machines")

    assert calls == 2


async def test_query_prices_does_not_retry_400() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="Invalid OData filter")

    async with AzurePricingClient(
        transport=httpx.MockTransport(handler),
        max_retries=3,
        backoff_base=0.0,
    ) as client:
        with pytest.raises(AzurePricingAPIError, match="HTTP 400"):
            await client.query_prices(service_name="Virtual Machines")

    assert calls == 1


async def test_list_services_uses_odata_contains_and_caches() -> None:
    calls = 0
    seen_filters: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_filters.append(request.url.params.get("$filter", ""))
        return httpx.Response(
            200,
            json={
                "Items": [
                    {"serviceName": "SQL Database"},
                    {"serviceName": "Azure Database for PostgreSQL"},
                    {"serviceName": "Virtual Machines"},
                ]
            },
        )

    async with AzurePricingClient(
        transport=httpx.MockTransport(handler),
        cache_ttl=60.0,
    ) as client:
        first = await client.list_services(search="Database")
        second = await client.list_services(search="database")

    assert first == ["Azure Database for PostgreSQL", "SQL Database"]
    assert second == first
    assert calls == 1
    assert "contains(tolower(serviceName), 'database')" in seen_filters[0]


async def test_list_regions_caches_by_service() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "Items": [
                    {"armRegionName": "westeurope"},
                    {"armRegionName": "eastus"},
                    {"armRegionName": ""},
                    {"armRegionName": "eastus"},
                ]
            },
        )

    async with AzurePricingClient(
        transport=httpx.MockTransport(handler),
        cache_ttl=60.0,
    ) as client:
        first = await client.list_regions(service_name="Storage")
        second = await client.list_regions(service_name="storage")

    assert first == ["eastus", "westeurope"]
    assert second == first
    assert calls == 1
