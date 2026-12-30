"""Ponto de entrada do servidor MCP (porta padrao 7301, endpoint /mcp)."""

from __future__ import annotations

import os
import sys

import uvicorn

from servidor_mcp.server import criar_app_asgi


def main() -> None:
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "7301"))
    mcp_path = os.environ.get("MCP_PATH", "/mcp")

    try:
        app = criar_app_asgi(mcp_path=mcp_path, host=host)
    except ValueError as exc:
        print(f"Erro de configuracao: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc

    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
