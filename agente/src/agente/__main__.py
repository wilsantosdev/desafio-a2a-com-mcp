"""Ponto de entrada do agente A2A (porta padrao 7300, /a2a e /.well-known/agent-card.json)."""

from __future__ import annotations

import os

import uvicorn

from agente.a2a_server import criar_app_a2a


def main() -> None:
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENTE_PORT", "7300"))
    mcp_url = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
    a2a_url = os.environ.get("AGENTE_PUBLIC_URL", f"http://{host}:{port}/a2a")

    app = criar_app_a2a(mcp_url=mcp_url, a2a_url=a2a_url)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
