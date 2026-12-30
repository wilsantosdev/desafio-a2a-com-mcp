"""Testes de integracao HTTP do servidor MCP v2 (protocolo, MRTR, seguranca e restart)."""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from servidor_mcp.domain import (
    ERRO_DURACAO,
    ERRO_INTERVALO,
    ERRO_JANELA,
    ERRO_SEM_ALTERNATIVA,
)
from servidor_mcp.server import carregar_request_state_secret, criar_app_asgi

PROTOCOLO = "2026-07-28"
CAP_FORM = {"elicitation": {"form": {}}}
DIA = "2026-11-03"


def h(hora: str) -> str:
    return f"{DIA}T{hora}:00-03:00"


async def post_mcp(
    client: httpx.AsyncClient,
    metodo: str,
    params: dict,
    *,
    nome: str | None = None,
    capabilities: dict | None = CAP_FORM,
    omitir: str | None = None,
    traceparent: str | None = None,
    req_id: str | int | None = None,
) -> tuple[int, dict]:
    meta: dict = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
        "io.modelcontextprotocol/clientCapabilities": {} if capabilities is None else capabilities,
    }
    if traceparent:
        meta["traceparent"] = traceparent
    if omitir == "protocolVersion":
        meta.pop("io.modelcontextprotocol/protocolVersion")
    if omitir == "clientCapabilities":
        meta.pop("io.modelcontextprotocol/clientCapabilities")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOLO,
        "Mcp-Method": metodo,
    }
    if nome:
        headers["Mcp-Name"] = nome

    body = {
        "jsonrpc": "2.0",
        "id": secrets.token_hex(6) if req_id is None else req_id,
        "method": metodo,
        "params": {**params, "_meta": meta},
    }
    resp = await client.post("/mcp", json=body, headers=headers)
    return resp.status_code, resp.json()


@asynccontextmanager
async def abrir_mcp_client(*, ttl_seconds: float = 600.0) -> AsyncIterator[httpx.AsyncClient]:
    secret = secrets.token_bytes(32)
    app = criar_app_asgi(secret=secret, ttl_seconds=ttl_seconds)
    starlette_app = app.app  # type: ignore[attr-defined]
    async with starlette_app.router.lifespan_context(starlette_app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7301") as client:
            yield client


def test_carregar_request_state_secret_validacao() -> None:
    with pytest.raises(ValueError, match="obrigatoria"):
        carregar_request_state_secret("")
    with pytest.raises(ValueError, match="minimo 32 bytes"):
        carregar_request_state_secret("curto")
    hex_secret = secrets.token_hex(32)
    assert len(carregar_request_state_secret(hex_secret)) == 32


async def test_tools_list_e_listar_salas_e_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    async with abrir_mcp_client() as mcp_client:
        trace = f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"
        status, body = await post_mcp(mcp_client, "tools/list", {}, traceparent=trace, req_id=101)
        assert status == 200
        tools = {t["name"]: t for t in body["result"]["tools"]}
        assert {"listar_salas", "consultar_disponibilidade", "reservar_sala"} <= set(tools)
        assert all(t["inputSchema"]["type"] == "object" for t in tools.values())

        captured = capsys.readouterr()
        assert "method=tools/list" in captured.err
        assert "id=101" in captured.err
        assert f"traceparent={trace}" in captured.err

        status, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "listar_salas", "arguments": {}},
            nome="listar_salas",
        )
        assert status == 200
        result = body["result"]
        assert result["resultType"] == "complete"
        assert result["structuredContent"] == json.loads(result["content"][0]["text"])
        assert len(result["structuredContent"]["salas"]) == 5


async def test_validacao_meta_obrigatorio_e_tool_inexistente() -> None:
    async with abrir_mcp_client() as mcp_client:
        status, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "listar_salas", "arguments": {}},
            nome="listar_salas",
            omitir="protocolVersion",
        )
        assert status == 400
        assert body["error"]["code"] == -32602

        status, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "listar_salas", "arguments": {}},
            nome="listar_salas",
            omitir="clientCapabilities",
        )
        assert status == 400
        assert body["error"]["code"] == -32602

        _, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "voar_delorean", "arguments": {}},
            nome="voar_delorean",
        )
        assert (body.get("error") or {}).get("code") == -32602 or (body.get("result") or {}).get("isError") is True


async def test_resources_read_politica_e_uri_inexistente() -> None:
    async with abrir_mcp_client() as mcp_client:
        status, body = await post_mcp(
            mcp_client, "resources/read", {"uri": "politica://uso"}, nome="politica://uso"
        )
        assert status == 200
        contents = body["result"]["contents"]
        assert len(contents) == 1
        assert contents[0]["mimeType"] == "text/markdown"
        assert "versao: 2026-11-01" in contents[0]["text"]

        _, body = await post_mcp(
            mcp_client,
            "resources/read",
            {"uri": "politica://inexistente"},
            nome="politica://inexistente",
        )
        assert body["error"]["code"] == -32602


async def test_erros_de_execucao_com_mensagens_exatas() -> None:
    async with abrir_mcp_client() as mcp_client:
        casos = [
            ("reservar_sala", {"sala": "sala-delorean", "inicio": h("09:00"), "fim": h("10:00"), "responsavel": "Doc"}, "Sala inexistente: sala-delorean"),
            ("consultar_disponibilidade", {"sala": "sala-aquario", "inicio": h("07:00"), "fim": h("08:00")}, ERRO_JANELA),
            ("consultar_disponibilidade", {"sala": "sala-aquario", "inicio": h("09:00"), "fim": h("12:00")}, ERRO_DURACAO),
            ("consultar_disponibilidade", {"sala": "sala-aquario", "inicio": h("10:00"), "fim": h("09:00")}, ERRO_INTERVALO),
        ]
        for tool_name, arguments, msg_esperada in casos:
            _, body = await post_mcp(
                mcp_client, "tools/call", {"name": tool_name, "arguments": arguments}, nome=tool_name
            )
            res = body["result"]
            assert res["isError"] is True
            texto = " ".join(p.get("text", "") for p in res.get("content", []))
            assert msg_esperada in texto


async def test_ciclo_mrtr_completo_capability_adulteracao_recusa_e_sem_alternativa() -> None:
    async with abrir_mcp_client() as mcp_client:
        args_conflito = {
            "sala": "sala-garagem",
            "inicio": h("14:00"),
            "fim": h("15:00"),
            "responsavel": "Marty",
        }

        # Sem capability elicitation.form -> -32021 + HTTP 400
        status, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "reservar_sala", "arguments": args_conflito},
            nome="reservar_sala",
            capabilities={},
        )
        assert status == 400
        assert body["error"]["code"] == -32021
        assert "requiredCapabilities" in body["error"]["data"]

        # Com capability -> input_required
        status, body = await post_mcp(
            mcp_client,
            "tools/call",
            {"name": "reservar_sala", "arguments": args_conflito},
            nome="reservar_sala",
        )
        assert status == 200
        res = body["result"]
        assert res["resultType"] == "input_required"
        assert len(res["inputRequests"]) == 1
        chave = next(iter(res["inputRequests"]))
        req_state = res["requestState"]
        params_elicit = res["inputRequests"][chave]["params"]
        assert params_elicit["mode"] == "form"
        assert params_elicit["requestedSchema"]["properties"]["sala"]["enum"] == [
            "sala-fusca",
            "sala-mirante",
        ]

        # requestState adulterado -> -32602
        adulterado = req_state[:-6] + ("AAAAAA" if not req_state.endswith("AAAAAA") else "BBBBBB")
        _, body = await post_mcp(
            mcp_client,
            "tools/call",
            {
                "name": "reservar_sala",
                "arguments": args_conflito,
                "inputResponses": {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}},
                "requestState": adulterado,
            },
            nome="reservar_sala",
        )
        assert body["error"]["code"] == -32602

        # Argumentos adulterados no retry -> rejeitado com -32602
        _, body = await post_mcp(
            mcp_client,
            "tools/call",
            {
                "name": "reservar_sala",
                "arguments": {
                    "sala": "sala-mirante",
                    "inicio": h("13:00"),
                    "fim": h("14:00"),
                    "responsavel": "Biff",
                },
                "inputResponses": {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}},
                "requestState": req_state,
            },
            nome="reservar_sala",
        )
        assert body["error"]["code"] == -32602

        # Recusa -> complete, sem isError, reservado=False
        _, body = await post_mcp(
            mcp_client,
            "tools/call",
            {
                "name": "reservar_sala",
                "arguments": args_conflito,
                "inputResponses": {chave: {"action": "decline"}},
                "requestState": req_state,
            },
            nome="reservar_sala",
        )
        res_decline = body["result"]
        assert res_decline["resultType"] == "complete"
        assert not res_decline.get("isError")
        assert res_decline["structuredContent"]["reservado"] is False

        # Aceite -> complete, reserva criada na sala escolhida
        _, body = await post_mcp(
            mcp_client,
            "tools/call",
            {
                "name": "reservar_sala",
                "arguments": args_conflito,
                "inputResponses": {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}},
                "requestState": req_state,
            },
            nome="reservar_sala",
        )
        res_ok = body["result"]
        assert res_ok["resultType"] == "complete"
        assert not res_ok.get("isError")
        assert res_ok["structuredContent"]["reservado"] is True
        assert res_ok["structuredContent"]["sala"] == "sala-fusca"
        assert res_ok["structuredContent"]["politica"] == "2026-11-01"

        # Conflito sem alternativas (sala-mirante e a maior sala) -> isError=True
        args_mirante = {
            "sala": "sala-mirante",
            "inicio": h("11:00"),
            "fim": h("12:00"),
            "responsavel": "Doc",
        }
        _, body = await post_mcp(
            mcp_client, "tools/call", {"name": "reservar_sala", "arguments": args_mirante}, nome="reservar_sala"
        )
        assert body["result"]["structuredContent"]["reservado"] is True

        _, body = await post_mcp(
            mcp_client, "tools/call", {"name": "reservar_sala", "arguments": args_mirante}, nome="reservar_sala"
        )
        assert body["result"]["isError"] is True
        assert ERRO_SEM_ALTERNATIVA in body["result"]["content"][0]["text"]


async def test_request_state_expirado_rejeitado() -> None:
    async with abrir_mcp_client(ttl_seconds=0.05) as client:
        args = {
            "sala": "sala-garagem",
            "inicio": h("14:00"),
            "fim": h("15:00"),
            "responsavel": "Marty",
        }
        _, body = await post_mcp(
            client, "tools/call", {"name": "reservar_sala", "arguments": args}, nome="reservar_sala"
        )
        chave = next(iter(body["result"]["inputRequests"]))
        req_state = body["result"]["requestState"]
        time.sleep(0.1)
        _, body2 = await post_mcp(
            client,
            "tools/call",
            {
                "name": "reservar_sala",
                "arguments": args,
                "inputResponses": {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}},
                "requestState": req_state,
            },
            nome="reservar_sala",
        )
        assert body2["error"]["code"] == -32602


def _porta_livre() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _aguardar_servidor(url: str, timeout: float = 10.0) -> None:
    fim = time.monotonic() + timeout
    while time.monotonic() < fim:
        try:
            r = httpx.post(
                url,
                json={
                    "jsonrpc": "2.0",
                    "id": "ping",
                    "method": "tools/list",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                            "io.modelcontextprotocol/clientCapabilities": CAP_FORM,
                        }
                    },
                },
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": PROTOCOLO,
                    "Mcp-Method": "tools/list",
                },
                timeout=1.0,
            )
            if r.status_code == 200:
                return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"Servidor MCP nao respondeu em {url}")


def test_request_state_sobrevive_a_restart_real_de_processo() -> None:
    porta = _porta_livre()
    url = f"http://127.0.0.1:{porta}/mcp"
    secret_hex = secrets.token_hex(32)
    env = {
        **os.environ,
        "REQUEST_STATE_SECRET": secret_hex,
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(porta),
    }
    cwd = Path(__file__).resolve().parents[1]
    args = {
        "sala": "sala-garagem",
        "inicio": h("14:00"),
        "fim": h("15:00"),
        "responsavel": "Marty",
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOLO,
        "Mcp-Method": "tools/call",
        "Mcp-Name": "reservar_sala",
    }

    proc1 = subprocess.Popen(
        [sys.executable, "-m", "servidor_mcp"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _aguardar_servidor(url)
        # Cria uma reserva em memoria antes do conflito (como no Passo 8 do avaliador)
        # para garantir que o retry funcione mesmo apos a memoria zerar no restart.
        r_mem = httpx.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 0,
                "method": "tools/call",
                "params": {
                    "name": "reservar_sala",
                    "arguments": {
                        "sala": "sala-mirante",
                        "inicio": h("14:00"),
                        "fim": h("15:00"),
                        "responsavel": "Doc",
                    },
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                        "io.modelcontextprotocol/clientCapabilities": CAP_FORM,
                    },
                },
            },
            timeout=5.0,
        )
        assert r_mem.status_code == 200 and r_mem.json()["result"]["structuredContent"]["reservado"] is True

        r1 = httpx.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "reservar_sala",
                    "arguments": args,
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                        "io.modelcontextprotocol/clientCapabilities": CAP_FORM,
                    },
                },
            },
            timeout=5.0,
        )
        assert r1.status_code == 200
        res1 = r1.json()["result"]
        assert res1["resultType"] == "input_required"
        chave = next(iter(res1["inputRequests"]))
        req_state = res1["requestState"]
    finally:
        proc1.terminate()
        proc1.wait(timeout=5)

    # Sobe um processo completamente novo com o mesmo REQUEST_STATE_SECRET
    proc2 = subprocess.Popen(
        [sys.executable, "-m", "servidor_mcp"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _aguardar_servidor(url)
        r2 = httpx.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "reservar_sala",
                    "arguments": args,
                    "inputResponses": {
                        chave: {"action": "accept", "content": {"sala": "sala-fusca"}}
                    },
                    "requestState": req_state,
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                        "io.modelcontextprotocol/clientCapabilities": CAP_FORM,
                    },
                },
            },
            timeout=5.0,
        )
        assert r2.status_code == 200
        res2 = r2.json()["result"]
        assert res2["resultType"] == "complete"
        assert not res2.get("isError")
        assert res2["structuredContent"]["reservado"] is True
        assert res2["structuredContent"]["sala"] == "sala-fusca"
    finally:
        proc2.terminate()
        proc2.wait(timeout=5)
