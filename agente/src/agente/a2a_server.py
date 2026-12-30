"""Servidor HTTP A2A v1.0 (Agent Card well-known + JSON-RPC 2.0 em /a2a)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agente.bridge import A2ABridge, A2AProtocolError, McpHostProtocol
from agente.mcp_host import McpHost


def construir_agent_card(a2a_url: str) -> dict[str, Any]:
    """Devolve o Agent Card no formato A2A v1.0 (exemplos/wire/07-a2a-agent-card.json)."""
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {
            "organization": "Hill Valley Tech",
            "url": "https://hillvalley.example",
        },
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": a2a_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result}, status_code=200)


def _jsonrpc_erro(req_id: Any, code: int, message: str, http_status: int = 200) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status_code=http_status,
    )


def criar_app_a2a(
    *,
    mcp_url: str = "http://127.0.0.1:7301/mcp",
    a2a_url: str = "http://127.0.0.1:7300/a2a",
    mcp_host: McpHostProtocol | None = None,
) -> Starlette:
    """Cria o app Starlette do agente A2A v1.0 com Host MCP integrado."""
    managed_host: McpHost | None = None
    host: McpHostProtocol
    if mcp_host is None:
        managed_host = McpHost(mcp_url)
        host = managed_host
    else:
        host = mcp_host

    bridge = A2ABridge(host)
    card = construir_agent_card(a2a_url)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        if managed_host is not None:
            await managed_host.start()
        try:
            yield
        finally:
            if managed_host is not None:
                await managed_host.close()

    async def agent_card(_request: Request) -> JSONResponse:
        return JSONResponse(card, status_code=200)

    async def a2a_rpc(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            return _jsonrpc_erro(None, -32700, "Parse error", http_status=400)

        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return _jsonrpc_erro(
                payload.get("id") if isinstance(payload, dict) else None,
                -32600,
                "Invalid Request",
                http_status=400,
            )

        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return _jsonrpc_erro(req_id, -32602, "Invalid params", http_status=400)

        traceparent = request.headers.get("traceparent")

        try:
            if method == "SendMessage":
                message = params.get("message")
                if not isinstance(message, dict):
                    return _jsonrpc_erro(req_id, -32602, "Campo params.message obrigatorio")
                task = await bridge.send_message(message, traceparent=traceparent)
                return _jsonrpc_ok(req_id, {"task": task})

            if method == "GetTask":
                task_id = params.get("id")
                if not task_id:
                    return _jsonrpc_erro(req_id, -32602, "Campo params.id obrigatorio")
                task = bridge.get_task(str(task_id))
                return _jsonrpc_ok(req_id, {"task": task})

            return _jsonrpc_erro(req_id, -32601, f"Metodo nao suportado: {method}")
        except A2AProtocolError as exc:
            return _jsonrpc_erro(req_id, exc.code, exc.message)

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
            Route("/a2a", a2a_rpc, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
