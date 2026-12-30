"""Testes unitarios e de integracao ponta a ponta do servidor A2A e da ponte MRTR."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from agente.a2a_server import criar_app_a2a
from agente.mcp_host import McpCompleteResult, McpInputRequired

DIA = "2026-11-03"


def h(hora: str) -> str:
    return f"{DIA}T{hora}:00-03:00"


class FakeMcpHost:
    """Host MCP falso para testar a maquina de estados da ponte de forma isolada."""

    def __init__(self) -> None:
        self._politica = "2026-11-01"
        self.chamadas: list[tuple[str, dict[str, Any]]] = []
        self.retries: list[dict[str, Any]] = []
        self._contador = 2

    @property
    def versao_politica(self) -> str:
        return self._politica

    @property
    def tool_reserva(self) -> str:
        return "reservar_sala"

    async def call_reservar(
        self, arguments: dict[str, Any], *, traceparent: str | None = None
    ) -> McpCompleteResult | McpInputRequired:
        self.chamadas.append(("call", {**arguments, "_trace": traceparent}))
        if arguments["sala"] == "sala-delorean":
            return McpCompleteResult(
                is_error=True,
                text="Error executing tool reservar_sala: Sala inexistente: sala-delorean",
                structured_content=None,
            )
        if arguments["sala"] == "sala-garagem":
            return McpInputRequired(
                input_key="mod:escolha_de_sala",
                alternativas=["sala-fusca", "sala-mirante"],
                request_state=f"SECRET_STATE_{arguments['responsavel']}_{secrets.token_hex(8)}",
            )
        self._contador += 1
        return McpCompleteResult(
            is_error=False,
            text="ok",
            structured_content={
                "reserva": f"res-{self._contador:04d}",
                "reservado": True,
                "sala": arguments["sala"],
                "inicio": arguments["inicio"],
                "fim": arguments["fim"],
                "responsavel": arguments["responsavel"],
                "politica": self._politica,
                "motivo": None,
            },
        )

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
        self.retries.append(
            {
                "tool_name": tool_name,
                "arguments": arguments,
                "input_key": input_key,
                "action": action,
                "content": content,
                "request_state": request_state,
                "traceparent": traceparent,
            }
        )
        if action in ("decline", "cancel"):
            return McpCompleteResult(
                is_error=False,
                text="recusado",
                structured_content={"reservado": False, "motivo": "recusado"},
            )
        self._contador += 1
        assert content is not None
        return McpCompleteResult(
            is_error=False,
            text="ok",
            structured_content={
                "reserva": f"res-{self._contador:04d}",
                "reservado": True,
                "sala": content["sala"],
                "inicio": arguments["inicio"],
                "fim": arguments["fim"],
                "responsavel": arguments["responsavel"],
                "politica": self._politica,
                "motivo": None,
            },
        )


async def send_a2a(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any],
    *,
    traceparent: str | None = None,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if traceparent:
        headers["traceparent"] = traceparent
    resp = await client.post(
        "/a2a",
        headers=headers,
        json={"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": method, "params": params},
    )
    assert resp.status_code == 200
    return resp.json()


def msg_user(texto: str, task_id: str | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {
        "messageId": f"msg-{secrets.token_hex(4)}",
        "role": "ROLE_USER",
        "parts": [{"text": texto}],
    }
    if task_id:
        m["taskId"] = task_id
    return m


async def test_agent_card_e_fluxos_a2a_isolados() -> None:
    fake = FakeMcpHost()
    app = criar_app_a2a(mcp_host=fake)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7300") as client:
        # Agent Card v1.0
        r_card = await client.get("/.well-known/agent-card.json")
        assert r_card.status_code == 200
        card = r_card.json()
        assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
        assert card["supportedInterfaces"][0]["protocolVersion"] == "1.0"
        assert any(s["id"] == "reservar-sala" for s in card["skills"])

        # Sala livre -> COMPLETED + artifact reserva + GetTask
        r_livre = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user(f"reservar sala=sala-porao inicio={h('09:00')} fim={h('10:00')} responsavel=Doc")},
        )
        task_livre = r_livre["result"]["task"]
        assert task_livre["status"]["state"] == "TASK_STATE_COMPLETED"
        art = task_livre["artifacts"][0]
        assert art["name"] == "reserva"
        art_json = json.loads(art["parts"][0]["text"])
        assert art_json["sala"] == "sala-porao"
        assert art_json["politica"] == "2026-11-01"

        r_get = await send_a2a(client, "GetTask", {"id": task_livre["id"]})
        assert r_get["result"]["task"]["id"] == task_livre["id"]
        assert r_get["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"

        # SendMessage em Task terminal -> erro
        r_term = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user("escolha=sala-mirante", task_id=task_livre["id"])},
        )
        assert "error" in r_term

        # Sala ocupada -> INPUT_REQUIRED, escolha fora do enum, depois aceite
        r_pausa = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user(f"reservar sala=sala-garagem inicio={h('14:00')} fim={h('15:00')} responsavel=Marty")},
        )
        pausada = r_pausa["result"]["task"]
        assert pausada["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert pausada["status"]["message"]["parts"][0]["text"] == "alternativas: sala-fusca, sala-mirante"
        assert "SECRET_STATE_" not in json.dumps(r_pausa)

        r_invalida = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user("escolha=sala-aquario", task_id=pausada["id"])},
        )
        assert r_invalida["result"]["task"]["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert (
            r_invalida["result"]["task"]["status"]["message"]["parts"][0]["text"]
            == "alternativas: sala-fusca, sala-mirante"
        )

        r_ok = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user("escolha=sala-fusca", task_id=pausada["id"])},
        )
        assert r_ok["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        assert json.loads(r_ok["result"]["task"]["artifacts"][0]["parts"][0]["text"])["sala"] == "sala-fusca"

        # Recusa -> CANCELED
        r_p2 = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user(f"reservar sala=sala-garagem inicio={h('14:00')} fim={h('15:00')} responsavel=Biff")},
        )
        r_recusa = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user("escolha=recusar", task_id=r_p2["result"]["task"]["id"])},
        )
        assert r_recusa["result"]["task"]["status"]["state"] == "TASK_STATE_CANCELED"

        # Duas Tasks pausadas simultaneamente nao trocam de requestState
        t_a = (
            await send_a2a(
                client,
                "SendMessage",
                {"message": msg_user(f"reservar sala=sala-garagem inicio={h('14:00')} fim={h('15:00')} responsavel=Lorraine")},
            )
        )["result"]["task"]
        t_b = (
            await send_a2a(
                client,
                "SendMessage",
                {"message": msg_user(f"reservar sala=sala-garagem inicio={h('16:00')} fim={h('17:00')} responsavel=George")},
            )
        )["result"]["task"]
        await send_a2a(client, "SendMessage", {"message": msg_user("escolha=sala-mirante", task_id=t_a["id"])})
        await send_a2a(client, "SendMessage", {"message": msg_user("escolha=sala-fusca", task_id=t_b["id"])})
        assert fake.retries[-2]["request_state"].startswith("SECRET_STATE_Lorraine_")
        assert fake.retries[-1]["request_state"].startswith("SECRET_STATE_George_")

        # Erro da tool -> FAILED com mensagem exata no historico
        r_err = await send_a2a(
            client,
            "SendMessage",
            {"message": msg_user(f"reservar sala=sala-delorean inicio={h('09:00')} fim={h('10:00')} responsavel=Doc")},
        )
        t_err = r_err["result"]["task"]
        assert t_err["status"]["state"] == "TASK_STATE_FAILED"
        assert "Sala inexistente: sala-delorean" in t_err["status"]["message"]["parts"][0]["text"]


def _porta_livre() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _aguardar_mcp(url: str, timeout: float = 10.0) -> None:
    fim = time.monotonic() + timeout
    while time.monotonic() < fim:
        try:
            r = httpx.post(
                url,
                json={
                    "jsonrpc": "2.0",
                    "id": "ready",
                    "method": "tools/list",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
                        }
                    },
                },
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/list",
                },
                timeout=1.0,
            )
            if r.status_code == 200:
                return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"Servidor MCP nao subiu em {url}")


async def test_integracao_real_agente_com_servidor_mcp_e_stderr() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    servidor_dir = repo_root / "servidor-mcp"
    servidor_python = servidor_dir / ".venv" / "bin" / "python"
    if not servidor_python.exists():
        pytest.skip("venv de servidor-mcp nao encontrado")

    porta_mcp = _porta_livre()
    mcp_url = f"http://127.0.0.1:{porta_mcp}/mcp"
    env = {
        **os.environ,
        "REQUEST_STATE_SECRET": secrets.token_hex(32),
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(porta_mcp),
    }

    proc = subprocess.Popen(
        [str(servidor_python), "-m", "servidor_mcp"],
        cwd=servidor_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _aguardar_mcp(mcp_url)
        trace_id = secrets.token_hex(16)
        traceparent = f"00-{trace_id}-{secrets.token_hex(8)}-01"

        app = criar_app_a2a(mcp_url=mcp_url)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7300") as client:
                r1 = await send_a2a(
                    client,
                    "SendMessage",
                    {"message": msg_user(f"reservar sala=sala-garagem inicio={h('14:00')} fim={h('15:00')} responsavel=Marty")},
                    traceparent=traceparent,
                )
                task = r1["result"]["task"]
                assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
                assert task["status"]["message"]["parts"][0]["text"] == "alternativas: sala-fusca, sala-mirante"

                r2 = await send_a2a(
                    client,
                    "SendMessage",
                    {"message": msg_user("escolha=sala-mirante", task_id=task["id"])},
                    traceparent=traceparent,
                )
                task2 = r2["result"]["task"]
                assert task2["status"]["state"] == "TASK_STATE_COMPLETED"
                art = json.loads(task2["artifacts"][0]["parts"][0]["text"])
                assert art["sala"] == "sala-mirante"
                assert art["politica"] == "2026-11-01"
    finally:
        proc.terminate()
        _, stderr_output = proc.communicate(timeout=5)

    # Confere no stderr do servidor MCP:
    # 1) tools/list com nosso trace_id ANTES do primeiro tools/call
    # 2) dois tools/call com ids JSON-RPC distintos
    linhas_trace = [ln for ln in stderr_output.splitlines() if trace_id in ln]
    metodos = [re.search(r"method=(\S+)", ln).group(1) for ln in linhas_trace if re.search(r"method=(\S+)", ln)]
    assert "tools/list" in metodos
    assert "resources/read" in metodos
    assert metodos.index("tools/list") < metodos.index("tools/call")

    ids_call = [
        re.search(r"id=(\S+)", ln).group(1)
        for ln in linhas_trace
        if "method=tools/call" in ln and re.search(r"id=(\S+)", ln)
    ]
    assert len(ids_call) == 2
    assert ids_call[0] != ids_call[1]
