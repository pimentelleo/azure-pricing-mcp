"""Azure Pricing MCP Server — tools for querying Azure retail prices."""

from __future__ import annotations

import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from azure_pricing_mcp import __version__
from azure_pricing_mcp.azure_api import (
    VALID_PRICE_TYPES,
    AzurePricingAPIError,
    AzurePricingClient,
)

# Hours in a typical month (24 * 365 / 12 ~= 730)
DEFAULT_HOURS_PER_MONTH = 730.0

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

_UNIT_NUM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:/\s*|\s+)(.+)$")
_RESERVATION_YEARS_RE = re.compile(r"^(\d+)\s+years?$", re.IGNORECASE)


def _create_client() -> AzurePricingClient:
    """Create the AzurePricingClient used by the server lifespan."""
    return AzurePricingClient()


@asynccontextmanager
async def _lifespan(
    _server: MCPServer[AzurePricingClient],
) -> AsyncIterator[AzurePricingClient]:
    async with _create_client() as client:
        yield client


# ── Server setup ─────────────────────────────────────────────────────

mcp: MCPServer[AzurePricingClient] = MCPServer(
    "Azure Pricing",
    version=__version__,
    instructions=(
        "MCP server for querying Azure service pricing using the public "
        "Azure Retail Prices API. Use these tools to search prices, estimate "
        "monthly costs, compare regions, and discover available services/regions."
    ),
    lifespan=_lifespan,
)


def _get_client(ctx: Context[AzurePricingClient, Any]) -> AzurePricingClient:
    return ctx.request_context.lifespan_context


# ── Formatting & pricing helpers ─────────────────────────────────────


def _validate_price_type(price_type: str | None) -> None:
    if price_type is not None and price_type not in VALID_PRICE_TYPES:
        valid = ", ".join(sorted(VALID_PRICE_TYPES))
        raise ToolError(f"Invalid price_type '{price_type}'. Must be one of: {valid}.")


def _is_spot_or_low_priority(item: dict[str, Any]) -> bool:
    """Return True if a pricing item represents Spot or Low Priority capacity."""
    sku = str(item.get("skuName", "")).lower()
    meter = str(item.get("meterName", "")).lower()
    return (
        "spot" in sku
        or "low priority" in sku
        or "spot" in meter
        or "low priority" in meter
    )


def _sku_explicitly_requests_spot(sku_name: str | None) -> bool:
    if not sku_name:
        return False
    lower = sku_name.lower()
    return "spot" in lower or "low priority" in lower


def _format_price_item(item: dict[str, Any]) -> str:
    """Format a single price item into a readable string."""
    lines = [
        f"  Product: {item.get('productName', 'N/A')}",
        f"  SKU: {item.get('skuName', 'N/A')}",
        f"  ARM SKU: {item.get('armSkuName', 'N/A')}",
        f"  Meter: {item.get('meterName', 'N/A')}",
        f"  Region: {item.get('armRegionName', 'N/A')}",
        f"  Retail Price: {item.get('retailPrice', 'N/A')} {item.get('currencyCode', '')}",
        f"  Unit: {item.get('unitOfMeasure', 'N/A')}",
        f"  Price Type: {item.get('type', 'N/A')}",
    ]
    reservation_term = item.get("reservationTerm")
    if reservation_term:
        lines.append(f"  Reservation Term: {reservation_term}")

    tier_min = item.get("tierMinimumUnits")
    if isinstance(tier_min, (int, float)) and tier_min > 0:
        lines.append(f"  Tier Minimum Units: {tier_min:g}")

    return "\n".join(lines)


def _calculate_monthly_cost(
    retail_price: float,
    unit_of_measure: str,
    quantity: float,
    hours_per_month: float,
    *,
    price_type: str | None = None,
    reservation_term: str | None = None,
) -> tuple[float, str]:
    """Calculate estimated monthly cost and a human-readable basis note.

    Handles Reservations (amortized across the term), time-based units with
    numeric multipliers (e.g. ``1 Hour``, ``100 Hours``, ``1/Day``, ``1/Year``,
    ``100 Seconds``), and flat/monthly/transaction units.
    """
    if price_type == "Reservation" and reservation_term:
        match = _RESERVATION_YEARS_RE.match(reservation_term.strip())
        if match:
            months = int(match.group(1)) * 12
            return (
                (retail_price / months) * quantity,
                f"amortized over {months} months ({reservation_term} reservation)",
            )

    unit = unit_of_measure.strip()
    divisor = 1.0
    unit_kind = unit.lower()

    num_match = _UNIT_NUM_RE.match(unit)
    if num_match:
        parsed_divisor = float(num_match.group(1))
        if parsed_divisor > 0:
            divisor = parsed_divisor
        unit_kind = num_match.group(2).strip().lower()

    if unit_kind in {"hour", "hours"}:
        cost = retail_price * (hours_per_month / divisor) * quantity
        return cost, f"{hours_per_month:g} hrs/month"
    if unit_kind.endswith("/hour"):
        cost = retail_price * hours_per_month * quantity
        return cost, f"{hours_per_month:g} hrs/month (per {unit})"

    if unit_kind in {"minute", "minutes"}:
        cost = retail_price * ((hours_per_month * 60.0) / divisor) * quantity
        return cost, f"{hours_per_month:g} hrs/month (per-minute rate)"
    if unit_kind.endswith("/minute"):
        cost = retail_price * (hours_per_month * 60.0) * quantity
        return cost, f"{hours_per_month:g} hrs/month (per {unit})"

    if unit_kind in {"second", "seconds"}:
        cost = retail_price * ((hours_per_month * 3600.0) / divisor) * quantity
        return cost, f"{hours_per_month:g} hrs/month (per-second rate)"
    if unit_kind.endswith("/second"):
        cost = retail_price * (hours_per_month * 3600.0) * quantity
        return cost, f"{hours_per_month:g} hrs/month (per {unit})"

    if unit_kind in {"day", "days"}:
        days_per_month = hours_per_month / 24.0
        cost = retail_price * (days_per_month / divisor) * quantity
        return cost, f"{days_per_month:.2f} days/month"
    if unit_kind.endswith("/day"):
        days_per_month = hours_per_month / 24.0
        cost = retail_price * days_per_month * quantity
        return cost, f"{days_per_month:.2f} days/month (per {unit})"

    if unit_kind in {"year", "years"}:
        cost = retail_price * (1.0 / (12.0 * divisor)) * quantity
        return cost, "amortized monthly from annual rate"
    if unit_kind.endswith("/year"):
        cost = retail_price * (1.0 / 12.0) * quantity
        return cost, f"amortized monthly from annual rate (per {unit})"

    if unit_kind in {"month", "months"} or unit_kind.endswith("/month"):
        return retail_price * quantity, f"monthly rate ({unit})"

    return retail_price * quantity, f"flat / per-unit rate ({unit or 'N/A'})"


# ── MCP Tools ────────────────────────────────────────────────────────


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def search_prices(
    ctx: Context[AzurePricingClient, Any],
    service_name: str | None = None,
    arm_region_name: str | None = None,
    arm_sku_name: str | None = None,
    sku_name: str | None = None,
    product_name: str | None = None,
    price_type: str | None = None,
    currency_code: str = "USD",
    max_results: int = 10,
) -> str:
    """Search Azure retail prices by service, region, SKU, or product name.

    Args:
        service_name: Azure service name (e.g. "Virtual Machines", "Storage")
        arm_region_name: Azure region (e.g. "eastus", "westeurope", "brazilsouth")
        arm_sku_name: ARM SKU name for exact match (e.g. "Standard_D8s_v5", "Standard_B2s")
        sku_name: SKU display name (e.g. "D2 v3", "Cool LRS").
            Use arm_sku_name for exact VM matching.
        product_name: Product name (e.g. "Virtual Machines Dv3 Series")
        price_type: Price type filter: "Consumption", "Reservation", or "DevTestConsumption"
        currency_code: Currency code (default: USD). Examples: USD, EUR, BRL, GBP
        max_results: Maximum number of results to return (default: 10, range: 1-50)
    """
    if not any([service_name, arm_region_name, arm_sku_name, sku_name, product_name]):
        raise ToolError(
            "Please provide at least one filter (service_name, arm_region_name, "
            "arm_sku_name, sku_name, or product_name)."
        )

    _validate_price_type(price_type)
    clamped_max = max(1, min(max_results, 50))
    client = _get_client(ctx)

    try:
        items = await client.query_prices(
            service_name=service_name,
            arm_region_name=arm_region_name,
            arm_sku_name=arm_sku_name,
            sku_name=sku_name,
            product_name=product_name,
            price_type=price_type,
            currency_code=currency_code,
            max_results=clamped_max,
        )
    except AzurePricingAPIError as exc:
        raise ToolError(str(exc)) from exc

    if not items:
        return "No pricing data found for the specified filters."

    results = [f"Found {len(items)} result(s):\n"]
    for i, item in enumerate(items, 1):
        results.append(f"[{i}]")
        results.append(_format_price_item(item))
        results.append("")

    return "\n".join(results)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def estimate_cost(
    ctx: Context[AzurePricingClient, Any],
    service_name: str,
    arm_sku_name: str | None = None,
    sku_name: str | None = None,
    arm_region_name: str | None = None,
    quantity: float = 1.0,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    currency_code: str = "USD",
    price_type: str = "Consumption",
    include_spot: bool = False,
) -> str:
    """Estimate monthly cost for an Azure service based on quantity and usage hours.

    Handles hourly, multi-hour (e.g. 100 Hours), daily, monthly, annual, and
    Reservation pricing automatically. Spot and Low Priority SKUs are excluded
    by default unless ``include_spot=True`` or explicitly named in ``sku_name``.

    Args:
        service_name: Azure service name (e.g. "Virtual Machines")
        arm_sku_name: ARM SKU name for exact match (e.g. "Standard_D8s_v5")
        sku_name: SKU display name to narrow down (e.g. "D2 v3", "Cool LRS")
        arm_region_name: Azure region (e.g. "eastus")
        quantity: Number of units (e.g. VM instances, GB of storage). Default: 1
        hours_per_month: Usage hours per month (default: 730 = 24/7).
        currency_code: Currency code (default: USD)
        price_type: "Consumption" (default), "Reservation", or "DevTestConsumption"
        include_spot: Include Spot and Low Priority SKUs (default: False)
    """
    if quantity <= 0:
        raise ToolError("quantity must be greater than 0.")
    if hours_per_month < 0:
        raise ToolError("hours_per_month cannot be negative.")
    _validate_price_type(price_type)

    client = _get_client(ctx)
    try:
        items = await client.query_prices(
            service_name=service_name,
            arm_sku_name=arm_sku_name,
            sku_name=sku_name,
            arm_region_name=arm_region_name,
            currency_code=currency_code,
            price_type=price_type,
            max_results=50,
        )
    except AzurePricingAPIError as exc:
        raise ToolError(str(exc)) from exc

    if not include_spot and not _sku_explicitly_requests_spot(sku_name):
        items = [item for item in items if not _is_spot_or_low_priority(item)]

    items = items[:20]

    if not items:
        return "No pricing data found. Try adjusting service_name, sku_name, or arm_region_name."

    results = [
        f"Cost estimate for {service_name} "
        f"(type={price_type}, qty={quantity:g}, {hours_per_month:g} hrs/month):\n"
    ]

    for item in items:
        retail_price = float(item.get("retailPrice", 0) or 0)
        unit = str(item.get("unitOfMeasure", ""))
        item_type = str(item.get("type", price_type))
        reservation_term = item.get("reservationTerm")
        reservation_str = str(reservation_term) if reservation_term else None

        monthly_cost, basis = _calculate_monthly_cost(
            retail_price=retail_price,
            unit_of_measure=unit,
            quantity=quantity,
            hours_per_month=hours_per_month,
            price_type=item_type,
            reservation_term=reservation_str,
        )

        term_line = f"    Reservation Term: {reservation_str}\n" if reservation_str else ""
        results.append(
            f"  {item.get('productName', 'N/A')} | {item.get('skuName', 'N/A')} | "
            f"{item.get('meterName', 'N/A')}\n"
            f"    Region: {item.get('armRegionName', 'N/A')}\n"
            f"{term_line}"
            f"    Unit Price: {retail_price} {currency_code} / {unit or 'N/A'}\n"
            f"    Est. Monthly Cost: {monthly_cost:.4f} {currency_code} ({basis})\n"
        )

    return "\n".join(results)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def compare_regions(
    ctx: Context[AzurePricingClient, Any],
    service_name: str,
    arm_sku_name: str | None = None,
    sku_name: str | None = None,
    product_name: str | None = None,
    regions: list[str] | None = None,
    currency_code: str = "USD",
    price_type: str = "Consumption",
    include_spot: bool = False,
) -> str:
    """Compare prices for an Azure service/SKU across multiple regions.

    Results are sorted by price (cheapest first). Excludes Spot and Low
    Priority SKUs by default so pay-as-you-go rates are compared fairly.

    Args:
        service_name: Azure service name (e.g. "Virtual Machines")
        arm_sku_name: ARM SKU name for exact match (e.g. "Standard_D8s_v5")
        sku_name: SKU display name (e.g. "D2 v3")
        product_name: Product name for more specific filtering
        regions: List of region names to compare. If omitted, shows all available regions.
        currency_code: Currency code (default: USD)
        price_type: "Consumption" (default), "Reservation", or "DevTestConsumption"
        include_spot: Include Spot and Low Priority SKUs (default: False)
    """
    _validate_price_type(price_type)
    client = _get_client(ctx)

    try:
        items = await client.query_prices(
            service_name=service_name,
            arm_sku_name=arm_sku_name,
            sku_name=sku_name,
            product_name=product_name,
            currency_code=currency_code,
            price_type=price_type,
            max_results=500,
        )
    except AzurePricingAPIError as exc:
        raise ToolError(str(exc)) from exc

    if not items:
        return "No pricing data found. Try adjusting filters."

    allow_spot = include_spot or _sku_explicitly_requests_spot(sku_name)
    allowed_regions = {r.strip().lower() for r in regions} if regions else None

    # Group by region, keeping the lowest positive price (falling back to 0 only if no paid meter).
    region_prices: dict[str, dict[str, Any]] = {}
    for item in items:
        region = str(item.get("armRegionName", ""))
        if not region:
            continue
        if allowed_regions is not None and region.lower() not in allowed_regions:
            continue
        if not allow_spot and _is_spot_or_low_priority(item):
            continue

        price = float(item.get("retailPrice", 0) or 0)
        existing = region_prices.get(region)
        if existing is None:
            region_prices[region] = item
            continue

        existing_price = float(existing.get("retailPrice", 0) or 0)
        if (existing_price <= 0 < price) or (price > 0 and price < existing_price):
            region_prices[region] = item

    if not region_prices:
        return "No regional pricing data found for the specified filters."

    sorted_regions = sorted(
        region_prices.items(),
        key=lambda x: float(x[1].get("retailPrice", 0) or 0),
    )

    sku_label = arm_sku_name or sku_name
    results = [
        f"Price comparison across {len(sorted_regions)} region(s) for {service_name}"
        + (f" ({sku_label})" if sku_label else "")
        + f" [{price_type}] in {currency_code}:\n"
    ]
    results.append(f"{'Region':<22} {'Unit Price':>12} {'Unit':<16} {'SKU':<24} {'Product'}")
    results.append("-" * 100)

    for region, item in sorted_regions:
        price_val = float(item.get("retailPrice", 0) or 0)
        unit_display = str(item.get("unitOfMeasure", "N/A"))
        if item.get("reservationTerm"):
            unit_display = str(item["reservationTerm"])
        results.append(
            f"{region:<22} {price_val:>12.6f} "
            f"{unit_display:<16} "
            f"{str(item.get('skuName', 'N/A')):<24} "
            f"{item.get('productName', 'N/A')}"
        )

    return "\n".join(results)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def list_services(
    ctx: Context[AzurePricingClient, Any],
    search: str | None = None,
) -> str:
    """List available Azure services in the pricing API.

    Args:
        search: Optional text to filter service names (case-insensitive substring match)
    """
    client = _get_client(ctx)
    try:
        services = await client.list_services(search=search)
    except AzurePricingAPIError as exc:
        raise ToolError(str(exc)) from exc

    if not services:
        return "No services found" + (f" matching '{search}'" if search else "") + "."

    header = f"Found {len(services)} Azure service(s)"
    if search:
        header += f" matching '{search}'"
    header += ":\n"

    return header + "\n".join(f"  • {s}" for s in services)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def list_regions(
    ctx: Context[AzurePricingClient, Any],
    service_name: str | None = None,
) -> str:
    """List available Azure regions.

    Args:
        service_name: If provided, only show regions where this service is available
    """
    client = _get_client(ctx)
    try:
        regions = await client.list_regions(service_name=service_name)
    except AzurePricingAPIError as exc:
        raise ToolError(str(exc)) from exc

    if not regions:
        return "No regions found" + (f" for '{service_name}'" if service_name else "") + "."

    header = f"Found {len(regions)} Azure region(s)"
    if service_name:
        header += f" for '{service_name}'"
    header += ":\n"

    return header + "\n".join(f"  • {r}" for r in regions)


# ── Entry point ──────────────────────────────────────────────────────


def main() -> None:
    """Run the Azure Pricing MCP server (stdio transport)."""
    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"azure-pricing-mcp {__version__}")
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
