"""A Ponte: costura o estado da Task A2A com o ciclo MRTR (input_required + requestState) do MCP."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from typing import Any, Protocol

from agente.mcp_host import McpCompleteResult, McpInputRequired
from agente.parser import parse_escolha, parse_pedido_reserva

STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
STATE_WORKING = "TASK_STATE_WORKING"
STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
STATE_COMPLETED = "TASK_STATE_COMPLETED"
STATE_CANCELED = "TASK_STATE_CANCELED"
STATE_FAILED = "TASK_STATE_FAILED"

TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_CANCELED, STATE_FAILED})


class A2AProtocolError(Exception):
    """Erro de protocolo JSON-RPC 2.0 devolvido pelo servidor A2A."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class McpHostProtocol(Protocol):
    @property
    def versao_politica(self) -> str: ...

    @property
    def tool_reserva(self) -> str: ...

    async def call_reservar(
        self,
        arguments: dict[str, Any],
        *,
        traceparent: str | None = None,
    ) -> McpCompleteResult | McpInputRequired: ...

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
    ) -> McpCompleteResult | McpInputRequired: ...


@dataclass
class PausedMrtrState:
    """Estado interno privado ligado a uma Task pausada. Nunca exposto em respostas A2A."""

    tool_name: str
    arguments: dict[str, Any]
    input_key: str
    alternativas: list[str]
    request_state: str  # opaco: guardado e ecoado sem interpretacao


@dataclass
class TaskRecord:
    """Representacao publica de uma Task A2A v1.0."""

    id: str
    context_id: str
    state: str = STATE_SUBMITTED
    status_message: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.state}
        if self.status_message is not None:
            status["message"] = self.status_message
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": list(self.history),
            "artifacts": list(self.artifacts),
        }


def _novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


def _extrair_texto_mensagem(message: dict[str, Any]) -> str:
    partes = message.get("parts") or []
    return " ".join(str(p.get("text", "")) for p in partes if isinstance(p, dict)).strip()


def _mensagem_agente(texto: str, task_id: str, context_id: str) -> dict[str, Any]:
    return {
        "messageId": _novo_id("msg"),
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task_id,
        "contextId": context_id,
    }


def _formatar_alternativas(alternativas: list[str]) -> str:
    return f"alternativas: {', '.join(alternativas)}"


class A2ABridge:
    """Orquestrador A2A <-> MCP: mantem Tasks e o mapa privado de estados MRTR pausados."""

    def __init__(self, mcp_host: McpHostProtocol) -> None:
        self._mcp = mcp_host
        self._tasks: dict[str, TaskRecord] = {}
        # Mapa estritamente privado por taskId: nunca serializado em respostas A2A.
        self._paused: dict[str, PausedMrtrState] = {}

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise A2AProtocolError(-32001, f"Task nao encontrada: {task_id}")
        return task.to_dict()

    async def send_message(
        self, message: dict[str, Any], *, traceparent: str | None = None
    ) -> dict[str, Any]:
        task_id = message.get("taskId")
        if task_id:
            return await self._continuar_task(str(task_id), message, traceparent=traceparent)
        return await self._abrir_nova_task(message, traceparent=traceparent)

    def _transitar(self, task: TaskRecord, novo_estado: str, texto_agente: str | None = None) -> None:
        task.state = novo_estado
        if texto_agente is not None:
            msg = _mensagem_agente(texto_agente, task.id, task.context_id)
            task.status_message = msg
            task.history.append(msg)

    async def _abrir_nova_task(
        self, message: dict[str, Any], *, traceparent: str | None
    ) -> dict[str, Any]:
        task = TaskRecord(
            id=_novo_id("task"),
            context_id=str(message.get("contextId") or _novo_id("ctx")),
            state=STATE_SUBMITTED,
        )
        task.history.append(message)
        self._tasks[task.id] = task

        # Transicao explicita: SUBMITTED -> WORKING
        self._transitar(task, STATE_WORKING)

        texto = _extrair_texto_mensagem(message)
        pedido = parse_pedido_reserva(texto)
        if pedido is None:
            self._transitar(
                task,
                STATE_FAILED,
                "Formato invalido. Use: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>",
            )
            return task.to_dict()

        arguments = {
            "sala": pedido.sala,
            "inicio": pedido.inicio,
            "fim": pedido.fim,
            "responsavel": pedido.responsavel,
        }

        try:
            resultado = await self._mcp.call_reservar(arguments, traceparent=traceparent)
        except Exception as exc:
            self._transitar(task, STATE_FAILED, f"Erro ao chamar servidor MCP: {exc}")
            return task.to_dict()

        self._aplicar_resultado_mcp(task, self._mcp.tool_reserva, arguments, resultado)
        return task.to_dict()

    async def _continuar_task(
        self, task_id: str, message: dict[str, Any], *, traceparent: str | None
    ) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise A2AProtocolError(-32001, f"Task nao encontrada: {task_id}")

        if task.state in TERMINAL_STATES:
            raise A2AProtocolError(
                -32002,
                f"Task {task_id} esta em estado terminal ({task.state}) e nao aceita novas mensagens.",
            )

        if task.state != STATE_INPUT_REQUIRED or task_id not in self._paused:
            raise A2AProtocolError(
                -32002,
                f"Task {task_id} nao esta aguardando entrada (estado atual: {task.state}).",
            )

        task.history.append(message)
        pausado = self._paused[task_id]
        escolha = parse_escolha(_extrair_texto_mensagem(message))

        if escolha != "recusar" and escolha not in pausado.alternativas:
            # Escolha fora do enum mantem a Task pausada e repete a lista exata
            self._transitar(task, STATE_INPUT_REQUIRED, _formatar_alternativas(pausado.alternativas))
            return task.to_dict()

        # Transicao de retomada: INPUT_REQUIRED -> WORKING
        self._transitar(task, STATE_WORKING)

        # PONTE (volta): reenvia tools/call com novo id JSON-RPC, inputResponses e requestState ecoado
        if escolha == "recusar":
            action = "decline"
            content = None
        else:
            action = "accept"
            content = {"sala": escolha}

        try:
            resultado = await self._mcp.retry_reservar(
                pausado.tool_name,
                pausado.arguments,
                input_key=pausado.input_key,
                action=action,
                content=content,
                request_state=pausado.request_state,
                traceparent=traceparent,
            )
        except Exception as exc:
            self._paused.pop(task_id, None)
            self._transitar(task, STATE_FAILED, f"Erro no retry MCP: {exc}")
            return task.to_dict()

        self._paused.pop(task_id, None)
        self._aplicar_resultado_mcp(task, pausado.tool_name, pausado.arguments, resultado)
        return task.to_dict()

    def _aplicar_resultado_mcp(
        self,
        task: TaskRecord,
        tool_name: str,
        arguments: dict[str, Any],
        resultado: McpCompleteResult | McpInputRequired,
    ) -> None:
        # PONTE (ida): input_required do MCP -> TASK_STATE_INPUT_REQUIRED da Task A2A
        if isinstance(resultado, McpInputRequired):
            self._paused[task.id] = PausedMrtrState(
                tool_name=tool_name,
                arguments=dict(arguments),
                input_key=resultado.input_key,
                alternativas=list(resultado.alternativas),
                request_state=resultado.request_state,
            )
            self._transitar(
                task,
                STATE_INPUT_REQUIRED,
                _formatar_alternativas(resultado.alternativas),
            )
            return

        if resultado.is_error:
            self._transitar(task, STATE_FAILED, resultado.text)
            return

        dados = dict(resultado.structured_content or {})
        if dados.get("reservado") is False:
            self._transitar(task, STATE_CANCELED, "Reserva recusada pelo usuario.")
            return

        artifact_payload = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": self._mcp.versao_politica or dados.get("politica"),
        }
        task.artifacts.append(
            {
                "artifactId": _novo_id("art"),
                "name": "reserva",
                "parts": [{"text": json.dumps(artifact_payload, ensure_ascii=False)}],
            }
        )
        self._transitar(
            task,
            STATE_COMPLETED,
            f"Reserva {artifact_payload['reserva']} confirmada na {artifact_payload['sala']}.",
        )
