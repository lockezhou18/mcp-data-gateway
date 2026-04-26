"""read_signals_direct — gateway-down fallback MCP server.

Independent of the main data-gateway-mcp process. Reads ``signals.jsonl``
on NAS directly. No CredBox, no source registry, no domain imports —
just a thin reader over the append-only log so agents can keep working
when the main gateway is offline.

See HLD §Resilience layer 4.
"""

__version__ = "0.0.1"
