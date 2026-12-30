"""Parser deterministico dos formatos fixos de mensagem A2A (sem LLM)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PedidoReserva:
    sala: str
    inicio: str
    fim: str
    responsavel: str


def parse_pedido_reserva(texto: str) -> PedidoReserva | None:
    """Parseia: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>."""
    partes = texto.strip().split()
    if not partes or partes[0].lower() != "reservar":
        return None

    campos: dict[str, str] = {}
    for token in partes[1:]:
        if "=" not in token:
            return None
        chave, valor = token.split("=", 1)
        chave = chave.strip()
        valor = valor.strip()
        if not chave or not valor:
            return None
        campos[chave] = valor

    obrigatorios = ("sala", "inicio", "fim", "responsavel")
    if any(k not in campos for k in obrigatorios):
        return None

    return PedidoReserva(
        sala=campos["sala"],
        inicio=campos["inicio"],
        fim=campos["fim"],
        responsavel=campos["responsavel"],
    )


def parse_escolha(texto: str) -> str | None:
    """Parseia: escolha=<id da sala> ou escolha=recusar."""
    limpo = texto.strip()
    if "=" not in limpo:
        return None
    chave, valor = limpo.split("=", 1)
    if chave.strip().lower() != "escolha":
        return None
    valor = valor.strip()
    return valor or None
