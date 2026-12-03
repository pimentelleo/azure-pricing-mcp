"""Async client for the Azure Retail Prices REST API."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any

import httpx

BASE_URL = "https://prices.azure.com/api/retail/prices"

REQUEST_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 1.0
MAX_RETRY_AFTER = 30.0
DEFAULT_CACHE_TTL = 600.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
VALID_PRICE_TYPES = frozenset({"Consumption", "Reservation", "DevTestConsumption"})


class AzurePricingAPIError(Exception):
    """Raised when the Azure Retail Prices API returns an error or cannot be reached."""


class AzurePricingClient:
    """Async client that wraps the Azure Retail Prices API.

    The API is public and requires no authentication.
    Docs: https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
    """

    def __init__(
        self,
        *,
        timeout: float = REQUEST_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
            self._owns_client = True

        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._cache_ttl = cache_ttl
        self._services_cache: dict[str, tuple[float, list[str]]] = {}
        self._regions_cache: dict[str, tuple[float, list[str]]] = {}

    async def __aenter__(self) -> AzurePricingClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    # ── Core HTTP & query methods ────────────────────────────────────

    async def _get_json(
        self, url: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Perform a GET request with retries on transient errors and rate limits."""
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt < self._max_retries:
                    await asyncio.sleep(self._backoff_base * (2**attempt))
                    continue
                raise AzurePricingAPIError(
                    f"Network error contacting Azure Retail Prices API: {exc}"
                ) from exc

            if resp.status_code in RETRYABLE_STATUS_CODES:
                if attempt < self._max_retries:
                    delay = _parse_retry_after(resp.headers.get("Retry-After"))
                    if delay is None:
                        delay = self._backoff_base * (2**attempt)
                    await asyncio.sleep(delay)
                    continue
                raise AzurePricingAPIError(
                    f"Azure Retail Prices API returned HTTP {resp.status_code} "
                    f"after {self._max_retries + 1} attempts."
                )

            if resp.status_code >= 400:
                detail = resp.text.strip()[:200]
                raise AzurePricingAPIError(
                    f"Azure Retail Prices API returned HTTP {resp.status_code}: {detail}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise AzurePricingAPIError(
                    f"Invalid JSON response from Azure Retail Prices API: {exc}"
                ) from exc

            if not isinstance(data, dict):
                raise AzurePricingAPIError(
                    "Unexpected response format from Azure Retail Prices API."
                )
            return data

        raise AzurePricingAPIError("Failed to query Azure Retail Prices API.")

    async def query_prices(
        self,
        *,
        service_name: str | None = None,
        arm_region_name: str | None = None,
        arm_sku_name: str | None = None,
        sku_name: str | None = None,
        product_name: str | None = None,
        meter_name: str | None = None,
        price_type: str | None = None,
        service_name_contains: str | None = None,
        currency_code: str = "USD",
        max_results: int = 100,
        max_pages: int = 10,
        api_version: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query retail prices with optional OData filters.

        Returns up to *max_results* items across at most *max_pages* pages.
        """
        if max_results <= 0 or max_pages <= 0:
            return []

        filters = _build_filter(
            service_name=service_name,
            arm_region_name=arm_region_name,
            arm_sku_name=arm_sku_name,
            sku_name=sku_name,
            product_name=product_name,
            meter_name=meter_name,
            price_type=price_type,
            service_name_contains=service_name_contains,
        )
        params: dict[str, str] = {"currencyCode": currency_code}
        if api_version:
            params["api-version"] = api_version
        if filters:
            params["$filter"] = filters

        items: list[dict[str, Any]] = []
        url: str | None = BASE_URL
        pages = 0

        while url and len(items) < max_results and pages < max_pages:
            data = await self._get_json(url, params=params if pages == 0 else None)

            raw_items = data.get("Items", [])
            if isinstance(raw_items, list):
                for item in raw_items:
                    if isinstance(item, dict):
                        items.append(item)
                        if len(items) >= max_results:
                            break

            next_link = data.get("NextPageLink")
            url = next_link if isinstance(next_link, str) and next_link else None
            pages += 1

        return items

    # ── Convenience helpers ──────────────────────────────────────────

    async def list_services(
        self, search: str | None = None, *, max_pages: int = 5
    ) -> list[str]:
        """Return distinct service names, optionally filtered by case-insensitive substring."""
        cleaned = search.strip() if search else ""
        cache_key = cleaned.lower()

        cached = self._get_cached(self._services_cache, cache_key)
        if cached is not None:
            return list(cached)

        if cleaned:
            items = await self.query_prices(
                service_name_contains=cleaned,
                price_type="Consumption",
                max_results=max_pages * 1000,
                max_pages=max_pages,
            )
            services = sorted(
                {
                    str(item["serviceName"])
                    for item in items
                    if item.get("serviceName") and cache_key in str(item["serviceName"]).lower()
                }
            )
        else:
            # Query a major reference region to avoid repeating every service across ~70 regions.
            items = await self.query_prices(
                arm_region_name="eastus",
                price_type="Consumption",
                max_results=max_pages * 1000,
                max_pages=max_pages,
            )
            services = sorted(
                {str(item["serviceName"]) for item in items if item.get("serviceName")}
            )

        self._set_cached(self._services_cache, cache_key, services)
        return list(services)

    async def list_regions(
        self, service_name: str | None = None, *, max_pages: int = 5
    ) -> list[str]:
        """Return distinct ARM region names, optionally scoped to a service."""
        cleaned = service_name.strip() if service_name else ""
        cache_key = cleaned.lower()

        cached = self._get_cached(self._regions_cache, cache_key)
        if cached is not None:
            return list(cached)

        if cleaned:
            items = await self.query_prices(
                service_name=cleaned,
                price_type="Consumption",
                max_results=max_pages * 1000,
                max_pages=max_pages,
            )
        else:
            pages = min(max_pages, 3)
            items = await self.query_prices(
                price_type="Consumption",
                max_results=pages * 1000,
                max_pages=pages,
            )

        regions = sorted(
            {str(item["armRegionName"]) for item in items if item.get("armRegionName")}
        )
        self._set_cached(self._regions_cache, cache_key, regions)
        return list(regions)

    def _get_cached(
        self, cache: dict[str, tuple[float, list[str]]], key: str
    ) -> list[str] | None:
        if self._cache_ttl <= 0:
            return None
        entry = cache.get(key)
        if entry is None:
            return None
        expires_at, values = entry
        if time.monotonic() >= expires_at:
            del cache[key]
            return None
        return values

    def _set_cached(
        self, cache: dict[str, tuple[float, list[str]]], key: str, values: list[str]
    ) -> None:
        if self._cache_ttl > 0:
            cache[key] = (time.monotonic() + self._cache_ttl, list(values))


# ── Private helpers ──────────────────────────────────────────────────


def _parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP Retry-After header into a bounded delay in seconds."""
    if not value:
        return None
    stripped = value.strip()
    try:
        return max(0.0, min(float(stripped), MAX_RETRY_AFTER))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(delta, MAX_RETRY_AFTER))
    except (TypeError, ValueError):
        return None


def _build_filter(
    *,
    service_name: str | None = None,
    arm_region_name: str | None = None,
    arm_sku_name: str | None = None,
    sku_name: str | None = None,
    product_name: str | None = None,
    meter_name: str | None = None,
    price_type: str | None = None,
    service_name_contains: str | None = None,
) -> str:
    """Build an OData $filter string from keyword arguments."""
    clauses: list[str] = []

    if service_name:
        clauses.append(f"serviceName eq '{_escape(service_name)}'")
    if service_name_contains:
        clauses.append(
            f"contains(tolower(serviceName), '{_escape(service_name_contains.lower())}')"
        )
    if arm_region_name:
        clauses.append(f"armRegionName eq '{_escape(arm_region_name)}'")
    if arm_sku_name:
        clauses.append(f"armSkuName eq '{_escape(arm_sku_name)}'")
    if sku_name:
        clauses.append(f"skuName eq '{_escape(sku_name)}'")
    if product_name:
        clauses.append(f"productName eq '{_escape(product_name)}'")
    if meter_name:
        clauses.append(f"meterName eq '{_escape(meter_name)}'")
    if price_type:
        clauses.append(f"priceType eq '{_escape(price_type)}'")

    return " and ".join(clauses)


def _escape(value: str) -> str:
    """Escape single quotes for OData filter values."""
    return value.replace("'", "''")
