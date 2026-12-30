# A Ponte: Agente A2A com MCP por Dentro

Entrega do desafio **A Ponte** (Central de Salas da Hill Valley Tech), implementando dois processos independentes em Python 3.11+ com `uv` e o SDK oficial MCP v2 (`mcp==2.4.1`, revisão `2026-07-28`):

- **`servidor-mcp/`** (porta `7301`, endpoint `/mcp`): servidor MCP stateless em Streamable HTTP com as três tools (`listar_salas`, `consultar_disponibilidade`, `reservar_sala`), o resource `politica://uso`, logging no `stderr` e ciclo completo de MRTR (`input_required` + `requestState` selado).
- **`agente/`** (porta `7300`, endpoints `/.well-known/agent-card.json` e `/a2a`): agente determinístico (sem LLM e sem regras de negócio de sala) que atua como host MCP por dentro e servidor A2A v1.0 (JSON-RPC 2.0) por fora, costurando MRTR e máquina de estados da Task.

---

## Como rodar

### Pré-requisitos

- Python 3.11 ou superior
- [`uv`](https://docs.astral.sh/uv/) instalado no ambiente

### 1. Instalar dependências (a partir de um clone limpo)

```bash
cd servidor-mcp && uv sync && cd ..
cd agente && uv sync && cd ..
```

### 2. Gerar e exportar a chave `REQUEST_STATE_SECRET` (mínimo 32 bytes)

Nunca utilize segredo fixo no código. Gere uma chave aleatória de 32 bytes e exporte-a no terminal onde o servidor MCP vai rodar:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

> Para testar a sobrevivência do `requestState` após reiniciar o servidor MCP, reutilize o mesmo valor de `REQUEST_STATE_SECRET` ao subir o processo novamente.

### 3. Subir o servidor MCP (Terminal 1 — porta `7301`, `stderr` visível)

```bash
cd servidor-mcp
uv run python -m servidor_mcp
```

Variáveis opcionais: `MCP_HOST` (padrão `127.0.0.1`), `MCP_PORT` (padrão `7301`), `MCP_PATH` (padrão `/mcp`).

### 4. Subir o agente A2A (Terminal 2 — porta `7300`)

```bash
cd agente
uv run python -m agente
```

Variáveis opcionais: `AGENTE_HOST` (padrão `127.0.0.1`), `AGENTE_PORT` (padrão `7300`), `MCP_URL` (padrão `http://127.0.0.1:7301/mcp`), `AGENTE_PUBLIC_URL` (padrão `http://127.0.0.1:7300/a2a`).

### 5. Executar o validador oficial (Terminal 3)

Com os dois processos recém-iniciados:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

### 6. Executar as suítes de testes automatizados

```bash
cd servidor-mcp && uv run pytest -v && cd ..
cd agente && uv run pytest -v && cd ..
```

---

## Onde a ponte acontece

A tradução de estado entre os dois protocolos acontece em [`agente/src/agente/bridge.py`](agente/src/agente/bridge.py), apoiada pelo cliente MCP cru em [`agente/src/agente/mcp_host.py`](agente/src/agente/mcp_host.py). Na ida, quando `McpHost.call_reservar` invoca `session.call_tool(..., allow_input_required=True)` e o servidor MCP responde `InputRequiredResult`, o método `A2ABridge._aplicar_resultado_mcp` intercepta `McpInputRequired`, grava o `request_state` estritamente opaco (junto da chave da elicitation, alternativas e argumentos originais) no mapa privado `self._paused[task.id]` e transita a Task para `TASK_STATE_INPUT_REQUIRED` devolvendo apenas `alternativas: <ids>` ao cliente A2A (sem jamais expor o `requestState`). Na volta, quando o cliente envia um novo `SendMessage` referenciando `taskId` com `escolha=<id>` ou `escolha=recusar`, `A2ABridge._continuar_task` recupera `self._paused[task_id]`, transita a Task de volta para `TASK_STATE_WORKING` e chama `McpHost.retry_reservar`, que dispara um novo `tools/call` no SDK MCP com um **novo `id` de JSON-RPC**, levando `inputResponses` na mesma chave original e ecoando o `requestState` byte a byte sem interpretá-lo; ao receber o `CallToolResult` completo, a ponte remove o contexto pausado e conclui a Task em `TASK_STATE_COMPLETED` (com o artifact `reserva` contendo a versão da política lida de `politica://uso`) ou `TASK_STATE_CANCELED` em caso de recusa.

---

## Decisões técnicas

- **Proteção e tempo de vida do `requestState`:** o servidor MCP configura `RequestStateSecurity(keys=[chave], ttl=600.0, audience="central-de-salas")` do SDK oficial `mcp==2.4.1`, que sela e autentica o payload com **AES-256-GCM** (integridade + confidencialidade) vinculando automaticamente expiração (**10 minutos / 600s**, dentro da faixa de 5 a 30 minutos), `audience` fixo e digest dos argumentos da chamada (`request binding`). A chave vem obrigatoriamente de `REQUEST_STATE_SECRET` (>= 32 bytes; o servidor falha na inicialização se ausente ou curta). Qualquer `requestState` adulterado, expirado ou apresentado com argumentos divergentes é rejeitado antes do handler com `-32602`.
- **Reconstrução stateless no retry (sobrevivência a restart):** em [`servidor-mcp/src/servidor_mcp/server.py`](servidor-mcp/src/servidor_mcp/server.py), a tool `reservar_sala` retorna `InputRequiredResult` diretamente com o payload do pedido original e das alternativas selado dentro do `requestState`, em vez de depender de reexecução contra estado volátil em memória no round 2. Assim, mesmo que o processo do servidor MCP seja reiniciado entre o `input_required` e o retry (zerando reservas em memória), o retry com o `requestState` válido continua reconstruindo o pedido a partir do próprio token autenticado e concluindo a reserva.
- **Guarda de estado das Tasks e isolamento do `requestState`:** em [`agente/src/agente/bridge.py`](agente/src/agente/bridge.py), as Tasks públicas A2A vivem em `A2ABridge._tasks` (em memória) e os contextos MRTR pausados vivem em um dicionário separado e privado `A2ABridge._paused`, indexado por `task_id`. Essa separação estrutural impede que `requestState` vaze em `SendMessage`, `GetTask`, `history`, `artifacts` ou no Agent Card, além de permitir múltiplas Tasks pausadas simultaneamente sem colisão de estado.
- **Host MCP sem auto-fulfill e propagação de `traceparent`:** [`agente/src/agente/mcp_host.py`](agente/src/agente/mcp_host.py) mantém vivo um `Client(..., mode="2026-07-28")` do SDK oficial `mcp==2.4.1` (stateless, sem `initialize`), declarando `{"elicitation": {"form": {}}}` nas capabilities mas chamando `session.call_tool(..., allow_input_required=True)` diretamente para receber o `InputRequiredResult` cru sem auto-responder. A descoberta (`tools/list` + `resources/read` de `politica://uso`) ocorre em runtime antes do primeiro `tools/call`, e o header W3C `traceparent` recebido no `/a2a` tem seu `trace-id` preservado com novo `span-id` em `params._meta.traceparent` de todas as chamadas MCP, registrado no `stderr` pelo middleware ASGI `StderrRequestLoggerMiddleware`.
- **Observabilidade no `stderr`:** o middleware ASGI em [`servidor-mcp/src/servidor_mcp/server.py`](servidor-mcp/src/servidor_mcp/server.py) registra no `stderr` o `method`, `id`, `traceparent` e status HTTP de todos os requests POST em `/mcp`, incluindo os rejeitados na borda com `-32602` ou `-32021`.

---

## Saída do validador

```text
trace-id desta execucao: 156ab1fc6169eda60742288a746ae467
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
