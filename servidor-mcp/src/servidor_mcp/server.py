"""Servidor MCP stateless (Streamable HTTP, revisao 2026-07-28) com MRTR."""

import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer, RequestStateSecurity
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from servidor_mcp.domain import (
    ERRO_SEM_ALTERNATIVA,
    RegraDeNegocioError,
    RepositorioSalas,
)
from servidor_mcp.models import (
    ConflitoOut,
    Disponibilidade,
    ListaDeSalas,
    ReservaOut,
    SalaOut,
)

SERVER_NAME = "central-de-salas"
SERVER_VERSION = "1.0.0"
REQUEST_STATE_TTL_SECONDS = 600.0  # 10 minutos (faixa exigida: 5 a 30 min)
MIN_SECRET_BYTES = 32
ELICITATION_KEY = "escolha_de_sala"


def carregar_request_state_secret(secret_raw: str | None = None) -> bytes:
    """Carrega e valida a chave de integridade a partir de REQUEST_STATE_SECRET.

    Aceita hex valido (ex: output de `secrets.token_hex(32)` -> 64 chars = 32 bytes)
    ou string UTF-8 com pelo menos 32 bytes. Nunca usa fallback hardcoded.
    """
    valor = os.environ.get("REQUEST_STATE_SECRET") if secret_raw is None else secret_raw
    if not valor or not valor.strip():
        raise ValueError(
            "Variavel de ambiente REQUEST_STATE_SECRET obrigatoria e ausente. "
            'Gere uma chave com: python3 -c "import secrets; print(secrets.token_hex(32))"'
        )
    valor = valor.strip()
    try:
        chave = bytes.fromhex(valor)
    except ValueError:
        chave = valor.encode("utf-8")

    if len(chave) < MIN_SECRET_BYTES:
        raise ValueError(
            f"REQUEST_STATE_SECRET precisa ter no minimo {MIN_SECRET_BYTES} bytes de aleatoriedade "
            f"(recebido: {len(chave)} bytes)."
        )
    return chave


class StderrRequestLoggerMiddleware:
    """Middleware ASGI que registra no stderr metodo, id e traceparent de cada request MCP."""

    def __init__(self, app: ASGIApp, mcp_path: str = "/mcp") -> None:
        self.app = app
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") != self.mcp_path or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        body_chunks: list[bytes] = []
        while True:
            message = await receive()
            body_chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        raw_body = b"".join(body_chunks)

        method = "-"
        req_id: Any = "-"
        traceparent = "-"
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict):
                method = str(payload.get("method", "-"))
                if "id" in payload:
                    req_id = payload["id"]
                params = payload.get("params")
                if isinstance(params, dict):
                    meta = params.get("_meta")
                    if isinstance(meta, dict) and meta.get("traceparent"):
                        traceparent = str(meta["traceparent"])
        except Exception:
            pass

        sent_body = False

        async def replay_receive() -> Message:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        http_status: int | None = None

        async def capture_send(message: Message) -> None:
            nonlocal http_status
            if message["type"] == "http.response.start":
                http_status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, replay_receive, capture_send)
        finally:
            print(
                f"[mcp] method={method} id={req_id} traceparent={traceparent} status={http_status}",
                file=sys.stderr,
                flush=True,
            )


def _construir_requested_schema(alternativas: list[str]) -> dict[str, Any]:
    """Constroi um JSON Schema plano restringindo `sala` as alternativas na ordem calculada."""
    campo_sala: dict[str, Any] = {
        "type": "string",
        "title": "Sala",
        "description": "Sala alternativa escolhida",
        "enum": alternativas,
    }
    return {
        "type": "object",
        "properties": {"sala": campo_sala},
        "required": ["sala"],
    }


def _verificar_capability_elicitation_form(ctx: Context) -> None:
    """Garante que o cliente declarou elicitation em form mode; senao retorna -32021."""
    caps = ctx.client_capabilities
    if caps is not None and caps.elicitation is not None and caps.elicitation.form is not None:
        return
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message="Client did not declare the form elicitation capability required for room selection",
        data={"requiredCapabilities": {"elicitation": {"form": {}}}},
    )


def criar_servidor_mcp(
    *,
    secret: bytes | None = None,
    dados_dir: Path | str | None = None,
    ttl_seconds: float = REQUEST_STATE_TTL_SECONDS,
) -> tuple[MCPServer, RepositorioSalas]:
    """Constroi a instancia configurada do MCPServer v2 e seu repositorio em memoria."""
    chave = carregar_request_state_secret() if secret is None else secret
    repo = RepositorioSalas(dados_dir=dados_dir)

    async def normalizar_erro_recurso_inexistente(ctx: Any, call_next: Any) -> Any:
        try:
            return await call_next(ctx)
        except MCPError as exc:
            if ctx.method == "resources/read" and exc.error.code != INVALID_PARAMS:
                raise MCPError(code=INVALID_PARAMS, message=exc.error.message) from exc
            raise

    mcp = MCPServer(
        SERVER_NAME,
        version=SERVER_VERSION,
        request_state_security=RequestStateSecurity(
            keys=[chave],
            ttl=ttl_seconds,
            audience=SERVER_NAME,
        ),
        middleware=[normalizar_erro_recurso_inexistente],
    )

    @mcp.tool(description="Lista todas as salas com capacidade e recursos.")
    def listar_salas() -> ListaDeSalas:
        salas = [
            SalaOut(id=s.id, nome=s.nome, capacidade=s.capacidade, recursos=s.recursos)
            for s in repo.listar_salas()
        ]
        return ListaDeSalas(salas=salas)

    @mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        try:
            conflitos = repo.consultar_disponibilidade(sala, inicio, fim)
        except RegraDeNegocioError as exc:
            raise ToolError(str(exc)) from exc

        return Disponibilidade(
            sala=sala,
            livre=len(conflitos) == 0,
            conflitos=[
                ConflitoOut(id=r.id, inicio=r.inicio, fim=r.fim, responsavel=r.responsavel)
                for r in conflitos
            ],
        )

    @mcp.tool(
        description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."
    )
    def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        ctx: Context,
    ) -> ReservaOut | InputRequiredResult:
        # Round 2 (retry): reconstroi o pedido integralmente a partir do requestState selado
        # (ja autenticado e verificado pelo RequestStateBoundary antes de entrar neste handler).
        if ctx.request_state is not None:
            try:
                estado = json.loads(ctx.request_state)
            except json.JSONDecodeError as exc:
                raise MCPError(code=INVALID_PARAMS, message="Invalid requestState payload") from exc

            respostas = ctx.input_responses or {}
            resposta = respostas.get(ELICITATION_KEY)
            if resposta is None:
                raise MCPError(
                    code=INVALID_PARAMS,
                    message=f"Missing inputResponses entry for '{ELICITATION_KEY}'",
                )

            resp_dict = (
                resposta.model_dump(by_alias=True, exclude_none=True)
                if hasattr(resposta, "model_dump")
                else dict(resposta)
            )
            action = resp_dict.get("action")
            if action in ("decline", "cancel"):
                return ReservaOut(
                    reserva=None,
                    reservado=False,
                    sala=None,
                    inicio=None,
                    fim=None,
                    responsavel=None,
                    politica=None,
                    motivo="recusado",
                )

            if action != "accept":
                raise MCPError(code=INVALID_PARAMS, message=f"Unsupported elicitation action: {action}")

            content = resp_dict.get("content") or {}
            sala_escolhida = content.get("sala")
            alternativas_seladas: list[str] = list(estado.get("alternativas") or [])
            if not isinstance(sala_escolhida, str) or sala_escolhida not in alternativas_seladas:
                raise MCPError(
                    code=INVALID_PARAMS,
                    message=f"Escolha fora das alternativas permitidas: {sala_escolhida}",
                )

            try:
                reserva = repo.criar_reserva(
                    sala_escolhida,
                    str(estado["inicio"]),
                    str(estado["fim"]),
                    str(estado["responsavel"]),
                )
            except RegraDeNegocioError as exc:
                raise ToolError(str(exc)) from exc

            return ReservaOut(
                reserva=reserva.id,
                reservado=True,
                sala=reserva.sala,
                inicio=reserva.inicio,
                fim=reserva.fim,
                responsavel=reserva.responsavel,
                politica=repo.versao_politica,
                motivo=None,
            )

        # Round 1: valida politica, tenta reservar direto ou responde input_required (MRTR)
        try:
            sala_obj, inicio_dt, fim_dt = repo.validar_pedido(sala, inicio, fim)
        except RegraDeNegocioError as exc:
            raise ToolError(str(exc)) from exc

        if not repo.conflitos(sala_obj.id, inicio_dt, fim_dt):
            reserva = repo.criar_reserva(sala_obj.id, inicio, fim, responsavel)
            return ReservaOut(
                reserva=reserva.id,
                reservado=True,
                sala=reserva.sala,
                inicio=reserva.inicio,
                fim=reserva.fim,
                responsavel=reserva.responsavel,
                politica=repo.versao_politica,
                motivo=None,
            )

        alternativas = repo.calcular_alternativas(sala_obj, inicio_dt, fim_dt)
        if not alternativas:
            raise ToolError(ERRO_SEM_ALTERNATIVA)

        _verificar_capability_elicitation_form(ctx)

        alternativas_ids = [s.id for s in alternativas]
        estado_selado = json.dumps(
            {
                "sala": sala,
                "inicio": inicio,
                "fim": fim,
                "responsavel": responsavel,
                "alternativas": alternativas_ids,
            },
            separators=(",", ":"),
        )
        return InputRequiredResult(
            input_requests={
                ELICITATION_KEY: ElicitRequest(
                    params=ElicitRequestFormParams(
                        mode="form",
                        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
                        requested_schema=_construir_requested_schema(alternativas_ids),
                    )
                )
            },
            request_state=estado_selado,
        )

    @mcp.resource("politica://uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        return repo.politica_texto

    return mcp, repo


def criar_app_asgi(
    *,
    secret: bytes | None = None,
    dados_dir: Path | str | None = None,
    ttl_seconds: float = REQUEST_STATE_TTL_SECONDS,
    mcp_path: str = "/mcp",
    host: str = "127.0.0.1",
) -> ASGIApp:
    """Cria o app ASGI Streamable HTTP stateless com logging em stderr."""
    mcp, _ = criar_servidor_mcp(secret=secret, dados_dir=dados_dir, ttl_seconds=ttl_seconds)
    starlette_app = mcp.streamable_http_app(
        streamable_http_path=mcp_path,
        json_response=True,
        stateless_http=True,
        host=host,
    )
    return StderrRequestLoggerMiddleware(starlette_app, mcp_path=mcp_path)
