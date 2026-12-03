# azure-pricing-mcp

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server that lets LLMs query Azure service pricing using the public [Azure Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices).

No Azure credentials required — the API is free and public.

## Quick Start

Run directly with [`uvx`](https://docs.astral.sh/uv/):

```bash
uvx azure-pricing-mcp
```

Or install and run:

```bash
uv pip install azure-pricing-mcp
azure-pricing-mcp
```

## Tools

| Tool | Description |
|---|---|
| `search_prices` | Search Azure retail prices by service, region, SKU, product name, or price type (`Consumption`, `Reservation`, `DevTestConsumption`) |
| `estimate_cost` | Estimate monthly cost for a service (handles hourly, multi-hour, daily, monthly, annual, and amortized Reservation rates; excludes Spot/Low Priority by default) |
| `compare_regions` | Compare prices for a service/SKU across Azure regions sorted cheapest first (excludes Spot/Low Priority and `$0` free meters by default) |
| `list_services` | Discover available Azure services (with case-insensitive OData search and TTL caching) |
| `list_regions` | List Azure regions (optionally filtered by service, with TTL caching) |

All tools support a `currency_code` parameter (default: `USD`). Examples: `EUR`, `BRL`, `GBP`, `JPY`.

## Usage Examples

Once connected to an MCP client (Claude Desktop, Cursor, Claude Code, etc.), you can ask:

- *"What's the price of a D2s v5 VM in East US?"*
- *"Estimate the monthly cost for 500 GB of Cool LRS Blob Storage in West Europe"*
- *"Compare Virtual Machines Standard_D4s_v5 pricing across East US, West Europe, and Brazil South"*
- *"Estimate the amortized monthly cost of a 1-year and 3-year Reservation for Standard_D8s_v5"*
- *"List all Azure services related to 'database'"*
- *"What regions offer Azure Cosmos DB?"*

## Configuration

### Using `mcp.json` (VS Code / GitHub Copilot)

Create an `mcp.json` file in your project's `.vscode` folder (`.vscode/mcp.json`) to share the server with your team:

```json
{
  "servers": {
    "azure-pricing": {
      "command": "uvx",
      "args": ["azure-pricing-mcp"]
    }
  }
}
```

Or add it at the user level (`~/.vscode/mcp.json`) to make it available across all projects.

> **Tip:** When opening a project with an `mcp.json`, VS Code will prompt you to start the MCP server automatically.

### Claude Desktop

Add to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "azure-pricing": {
      "command": "uvx",
      "args": ["azure-pricing-mcp"]
    }
  }
}
```

### Claude Code

```bash
claude mcp add azure-pricing -- uvx azure-pricing-mcp
```

### Cursor

Add to your Cursor MCP settings (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "azure-pricing": {
      "command": "uvx",
      "args": ["azure-pricing-mcp"]
    }
  }
}
```

### Windsurf

Add to your Windsurf MCP config (`~/.windsurf/mcp.json`):

```json
{
  "mcpServers": {
    "azure-pricing": {
      "command": "uvx",
      "args": ["azure-pricing-mcp"]
    }
  }
}
```

## Development

```bash
# Clone and install (including dev tools: pytest, ruff, mypy)
git clone https://github.com/pimentelleo/azure-pricing-mcp.git
cd azure-pricing-mcp
uv sync

# Run tests, linter, and type checker
uv run pytest
uv run ruff check src tests
uv run mypy src

# Run locally
uv run azure-pricing-mcp

# Test with MCP Inspector
npx -y @modelcontextprotocol/inspector uv run azure-pricing-mcp
```

## How It Works

This server uses the [Azure Retail Prices REST API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices) to fetch real-time public pricing data for Azure services. Key characteristics:

- **No authentication required** — the API is publicly accessible
- **Real-time data** — prices are updated regularly by Microsoft
- **Public retail prices only** — does not include enterprise agreements or negotiated rates
- **Supports all Azure services** — VMs, Storage, Databases, Networking, AI/ML, and more

## License

MIT
