"""Testes unitarios do parser deterministico e propagacao de traceparent."""

from __future__ import annotations

from agente.parser import PedidoReserva, parse_escolha, parse_pedido_reserva
from agente.tracing import derivar_traceparent


def test_parse_pedido_reserva_valido() -> None:
    texto = (
        "reservar sala=sala-garagem "
        "inicio=2026-11-03T14:00:00-03:00 "
        "fim=2026-11-03T15:00:00-03:00 "
        "responsavel=Marty"
    )
    assert parse_pedido_reserva(texto) == PedidoReserva(
        sala="sala-garagem",
        inicio="2026-11-03T14:00:00-03:00",
        fim="2026-11-03T15:00:00-03:00",
        responsavel="Marty",
    )


def test_parse_pedido_reserva_invalido() -> None:
    assert parse_pedido_reserva("") is None
    assert parse_pedido_reserva("cancelar sala=sala-garagem") is None
    assert parse_pedido_reserva("reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00") is None
    assert parse_pedido_reserva("reservar sala= inicio=a fim=b responsavel=c") is None


def test_parse_escolha() -> None:
    assert parse_escolha("escolha=sala-fusca") == "sala-fusca"
    assert parse_escolha("escolha=recusar") == "recusar"
    assert parse_escolha("  escolha=sala-mirante  ") == "sala-mirante"
    assert parse_escolha("sala-fusca") is None
    assert parse_escolha("outra=sala-fusca") is None
    assert parse_escolha("escolha=") is None


def test_derivar_traceparent_preserva_trace_id_e_gera_novo_span() -> None:
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    original = f"00-{trace_id}-00f067aa0ba902b7-01"
    derivado1 = derivar_traceparent(original)
    derivado2 = derivar_traceparent(original)
    assert derivado1 is not None and derivado2 is not None
    assert derivado1.startswith(f"00-{trace_id}-")
    assert derivado1.endswith("-01")
    assert derivado1 != original
    assert derivado1 != derivado2
    assert derivar_traceparent(None) is None
