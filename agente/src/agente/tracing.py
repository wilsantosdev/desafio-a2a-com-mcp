"""Propagacao de W3C traceparent entre o servidor A2A e as chamadas ao servidor MCP."""

from __future__ import annotations

import re
import secrets

_TRACEPARENT_RE = re.compile(
    r"^(?P<version>[0-9a-f]{2})-(?P<trace_id>[0-9a-f]{32})-(?P<parent_id>[0-9a-f]{16})-(?P<flags>[0-9a-f]{2})$"
)


def derivar_traceparent(traceparent: str | None) -> str | None:
    """Preserva o trace-id recebido e gera um novo span-id para o request MCP.

    Se o header nao vier, retorna None. Se vier em formato fora do padrao W3C,
    propaga o valor bruto sem descarta-lo.
    """
    if not traceparent:
        return None
    limpo = traceparent.strip().lower()
    match = _TRACEPARENT_RE.match(limpo)
    if not match:
        return traceparent.strip()
    novo_span = secrets.token_hex(8)
    return f"{match.group('version')}-{match.group('trace_id')}-{novo_span}-{match.group('flags')}"
