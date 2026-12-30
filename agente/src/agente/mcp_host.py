"""Host MCP v2 (revisao 2026-07-28) usado internamente pelo agente."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from mcp.client import Client
from mcp_types import (
    CallToolResult,
    ElicitationCapability,
    ElicitResult,
    FormElicitationCapability,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
    TextContent,
    TextResourceContents,
    Tool,
)

from agente.tracing import derivar_traceparent

PROTOCOL_VERSION = "2026-07-28"
CLIENT_NAME = "agente-central-de-salas"
CLIENT_VERSION = "1.0.0"
POLITICA_URI = "politica://uso"


@dataclass(frozen=True)
class McpCompleteResult:
    is_error: bool
    text: str
    structured_content: dict[str, Any] | None


@dataclass(frozen=True)
class McpInputRequired:
    input_key: str
    alternativas: list[str]
    request_state: str  # estritamente opaco para o agente


def _extrair_versao_politica(texto: str) -> str:
    primeira = texto.splitlines()[0].strip() if texto.splitlines() else ""
    if ":" in primeira:
        return primeira.split(":", 1)[1].strip()
    return primeira


def _extrair_alternativas(input_requests: dict[str, Any]) -> tuple[str, list[str]]:
    if not input_requests:
        raise ValueError("Servidor MCP devolveu input_required sem inputRequests")
    chave = next(iter(input_requests))
    req = input_requests[chave]
    req_dict = req.model_dump(by_alias=True, exclude_none=True) if hasattr(req, "model_dump") else dict(req)
    params = req_dict.get("params") or {}
    requested_schema = params.get("requestedSchema") or {}
    props = requested_schema.get("properties") or {}
    campo_sala = props.get("sala") or {}
    if "enum" in campo_sala and isinstance(campo_sala["enum"], list):
        alternativas = [str(x) for x in campo_sala["enum"]]
    elif "const" in campo_sala:
        alternativas = [str(campo_sala["const"])]
    else:
        alternativas = []
    return chave, alternativas


def _extrair_texto_tool(result: CallToolResult) -> str:
    partes: list[str] = []
    for bloco in result.content:
        if isinstance(bloco, TextContent):
            partes.append(bloco.text)
        elif hasattr(bloco, "text"):
            partes.append(str(getattr(bloco, "text")))
    return " ".join(partes)


def _selecionar_tool_de_reserva(tools: list[Tool]) -> str:
    """Seleciona a tool de reserva em runtime inspecionando o inputSchema descoberto."""
    campos_esperados = {"sala", "inicio", "fim", "responsavel"}
    for tool in tools:
        schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
        props = set((schema.get("properties") or {}).keys())
        if campos_esperados <= props:
            return tool.name
    raise RuntimeError(
        f"Nenhuma tool compativel com reserva foi descoberta em tools/list: {[t.name for t in tools]}"
    )


async def _recusar_auto_fulfill(*_args: Any, **_kwargs: Any) -> Any:
    """Callback sentinela para declarar elicitation.form sem jamais auto-responder.

    Como o host usa `session.call_tool(..., allow_input_required=True)`, o SDK
    entrega o InputRequiredResult cru para a ponte A2A em vez de chamar este callback.
    """
    raise RuntimeError("Auto-fulfill de elicitation nao deve ser invocado pela ponte")


class McpHost:
    """Cliente MCP stateless (2026-07-28) mantido vivo pelo agente."""

    def __init__(self, mcp_url: str) -> None:
        self._mcp_url = mcp_url
        self._client: Client | None = None
        self._discovery_lock = asyncio.Lock()
        self._discovered = False
        self._tools: dict[str, Tool] = {}
        self._tool_reserva: str | None = None
        self._versao_politica: str | None = None

    async def start(self) -> None:
        if self._client is not None:
            return
        client = Client(
            self._mcp_url,
            client_info=Implementation(name=CLIENT_NAME, version=CLIENT_VERSION),
            elicitation_callback=_recusar_auto_fulfill,
            elicitation_capabilities=ElicitationCapability(form=FormElicitationCapability()),
            mode=PROTOCOL_VERSION,
        )
        await client.__aenter__()
        self._client = client

    async def close(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            await client.__aexit__(None, None, None)

    @property
    def versao_politica(self) -> str:
        return self._versao_politica or ""

    @property
    def tool_reserva(self) -> str:
        if not self._tool_reserva:
            raise RuntimeError("Descoberta MCP ainda nao foi executada")
        return self._tool_reserva

    def _meta_para(self, traceparent: str | None) -> dict[str, Any] | None:
        filho = derivar_traceparent(traceparent)
        if not filho:
            return None
        return {"traceparent": filho}

    async def _session(self) -> Any:
        if self._client is None:
            await self.start()
        assert self._client is not None
        return self._client.session

    async def ensure_discovered(self, traceparent: str | None = None) -> None:
        """Executa tools/list e resources/read (politica://uso) antes do primeiro tools/call."""
        if self._discovered:
            return
        async with self._discovery_lock:
            if self._discovered:
                return
            session = await self._session()

            meta_list = self._meta_para(traceparent)
            list_params = (
                PaginatedRequestParams.model_validate({"_meta": meta_list})
                if meta_list
                else None
            )
            list_result = await session.list_tools(params=list_params)
            self._tools = {t.name: t for t in list_result.tools}
            self._tool_reserva = _selecionar_tool_de_reserva(list_result.tools)

            meta_res = self._meta_para(traceparent)
            res_result = await session.read_resource(POLITICA_URI, meta=meta_res)
            texto_politica = ""
            if hasattr(res_result, "contents"):
                for item in res_result.contents:
                    if isinstance(item, TextResourceContents):
                        texto_politica = item.text
                        break
                    if hasattr(item, "text") and getattr(item, "text"):
                        texto_politica = str(getattr(item, "text"))
                        break
            self._versao_politica = _extrair_versao_politica(texto_politica)
            self._discovered = True

    async def call_reservar(
        self,
        arguments: dict[str, Any],
        *,
        traceparent: str | None = None,
    ) -> McpCompleteResult | McpInputRequired:
        """Executa o primeiro tools/call permitindo retorno cru de input_required."""
        await self.ensure_discovered(traceparent=traceparent)
        session = await self._session()
        meta = self._meta_para(traceparent)
        result = await session.call_tool(
            self.tool_reserva,
            arguments=arguments,
            meta=meta,
            allow_input_required=True,
        )
        return self._converter_resultado(result)

    async def retry_reservar(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        input_key: str,
        action: str,
        content: dict[str, Any] | None = None,
        request_state: str,
        traceparent: str | None = None,
    ) -> McpCompleteResult | McpInputRequired:
        """Reenvia o tools/call com novo JSON-RPC id, inputResponses e requestState ecoado."""
        session = await self._session()
        meta = self._meta_para(traceparent)
        elicit_response = ElicitResult(action=action, content=content)  # type: ignore[arg-type]
        result = await session.call_tool(
            tool_name,
            arguments=arguments,
            input_responses={input_key: elicit_response},
            request_state=request_state,
            meta=meta,
            allow_input_required=True,
        )
        return self._converter_resultado(result)

    def _converter_resultado(self, result: Any) -> McpCompleteResult | McpInputRequired:
        if isinstance(result, InputRequiredResult):
            if not result.request_state:
                raise ValueError("Servidor MCP devolveu input_required sem requestState")
            chave, alternativas = _extrair_alternativas(result.input_requests)
            return McpInputRequired(
                input_key=chave,
                alternativas=alternativas,
                request_state=result.request_state,
            )

        assert isinstance(result, CallToolResult)
        texto = _extrair_texto_tool(result)
        estruturado = result.structured_content
        if estruturado is None and texto and not result.is_error:
            try:
                parsed = json.loads(texto)
                if isinstance(parsed, dict):
                    estruturado = parsed
            except json.JSONDecodeError:
                estruturado = None
        return McpCompleteResult(
            is_error=bool(result.is_error),
            text=texto,
            structured_content=estruturado,
        )
