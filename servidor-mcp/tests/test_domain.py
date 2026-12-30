"""Testes unitarios das regras de dominio da Hill Valley Tech."""

from __future__ import annotations

import pytest

from servidor_mcp.domain import (
    ERRO_DURACAO,
    ERRO_INTERVALO,
    ERRO_JANELA,
    ERRO_SEM_ALTERNATIVA,
    RegraDeNegocioError,
    RepositorioSalas,
    parse_iso8601,
)

DIA = "2026-11-03"


def h(hora: str) -> str:
    return f"{DIA}T{hora}:00-03:00"


def test_carregamento_inicial_do_starter() -> None:
    repo = RepositorioSalas()
    salas = repo.listar_salas()
    assert [s.id for s in salas] == [
        "sala-aquario",
        "sala-porao",
        "sala-garagem",
        "sala-fusca",
        "sala-mirante",
    ]
    assert repo.versao_politica == "2026-11-01"
    assert "08:00 e 20:00" in repo.politica_texto


def test_validacao_sala_inexistente() -> None:
    repo = RepositorioSalas()
    with pytest.raises(RegraDeNegocioError, match="Sala inexistente: sala-delorean"):
        repo.validar_pedido("sala-delorean", h("09:00"), h("10:00"))


def test_validacao_intervalo_invertido_e_vazio() -> None:
    repo = RepositorioSalas()
    with pytest.raises(RegraDeNegocioError, match=ERRO_INTERVALO):
        repo.validar_pedido("sala-aquario", h("10:00"), h("09:00"))
    with pytest.raises(RegraDeNegocioError, match=ERRO_INTERVALO):
        repo.validar_pedido("sala-aquario", h("10:00"), h("10:00"))


def test_validacao_janela_de_uso_incluindo_conversao_fuso() -> None:
    repo = RepositorioSalas()
    with pytest.raises(RegraDeNegocioError, match=ERRO_JANELA):
        repo.validar_pedido("sala-aquario", h("07:00"), h("08:00"))
    with pytest.raises(RegraDeNegocioError, match=ERRO_JANELA):
        repo.validar_pedido("sala-aquario", h("19:00"), h("20:30"))
    # 10:00Z == 07:00-03:00 -> fora da janela em Sao Paulo
    with pytest.raises(RegraDeNegocioError, match=ERRO_JANELA):
        repo.validar_pedido("sala-aquario", f"{DIA}T10:00:00Z", f"{DIA}T11:00:00Z")
    # 11:00Z == 08:00-03:00 -> dentro da janela
    sala, _, _ = repo.validar_pedido("sala-aquario", f"{DIA}T11:00:00Z", f"{DIA}T13:00:00Z")
    assert sala.id == "sala-aquario"


def test_validacao_duracao_maxima() -> None:
    repo = RepositorioSalas()
    with pytest.raises(RegraDeNegocioError, match=ERRO_DURACAO):
        repo.validar_pedido("sala-aquario", h("09:00"), h("11:01"))
    # 2h exatas sao permitidas
    repo.validar_pedido("sala-aquario", h("09:00"), h("11:00"))


def test_alternativas_ordenadas_por_capacidade_e_id_com_limite_de_tres() -> None:
    repo = RepositorioSalas()
    # sala-aquario (cap 4) ocupada -> alternativas livres com cap >= 4:
    # sala-porao (6), sala-fusca (12), sala-garagem (12), sala-mirante (20) -> max 3
    sala_aquario = repo.obter_sala("sala-aquario")
    alternativas = repo.calcular_alternativas(sala_aquario, parse_iso8601(h("09:00")), parse_iso8601(h("10:00")))
    assert [s.id for s in alternativas] == ["sala-porao", "sala-fusca", "sala-garagem"]

    # sala-garagem (cap 12) ocupada as 14h -> sala-fusca (12), sala-mirante (20)
    sala_garagem = repo.obter_sala("sala-garagem")
    alternativas_14h = repo.calcular_alternativas(
        sala_garagem, parse_iso8601(h("14:00")), parse_iso8601(h("15:00"))
    )
    assert [s.id for s in alternativas_14h] == ["sala-fusca", "sala-mirante"]


def test_intervalos_adjacentes_nao_conflitam_e_reserva_incrementa_id() -> None:
    repo = RepositorioSalas()
    # res-0001 e 14:00-15:00 em sala-garagem; 15:00-16:00 deve estar livre
    assert repo.consultar_disponibilidade("sala-garagem", h("15:00"), h("16:00")) == []
    r3 = repo.criar_reserva("sala-garagem", h("15:00"), h("16:00"), "Doc")
    assert r3.id == "res-0003"
    # Tentar criar novamente no mesmo intervalo falha
    with pytest.raises(RegraDeNegocioError, match=ERRO_SEM_ALTERNATIVA):
        repo.criar_reserva("sala-garagem", h("15:00"), h("16:00"), "Marty")
