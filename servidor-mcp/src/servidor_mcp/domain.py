"""Dominio de salas, reservas e politica de uso da Hill Valley Tech."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

TZ_SAO_PAULO = timezone(timedelta(hours=-3))
HORA_INICIO_JANELA = time(8, 0, 0)
HORA_FIM_JANELA = time(20, 0, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


class RegraDeNegocioError(ValueError):
    """Erro de regra de negocio que deve ser devolvido com isError=true."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str
    inicio_dt: datetime
    fim_dt: datetime


def resolver_diretorio_dados(dados_dir: Path | str | None = None) -> Path:
    """Resolve o caminho para dados/ na raiz do repositorio."""
    if dados_dir is not None:
        return Path(dados_dir)
    env_dir = os.environ.get("DADOS_DIR")
    if env_dir:
        return Path(env_dir)
    # servidor-mcp/src/servidor_mcp/domain.py -> sobe 4 niveis ate a raiz do repo
    candidato = Path(__file__).resolve().parents[3] / "dados"
    if candidato.is_dir():
        return candidato
    return Path.cwd() / "dados"


def parse_iso8601(valor: str) -> datetime:
    """Converte string ISO 8601 para datetime aware no fuso de Sao Paulo (-03:00)."""
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError as exc:
        raise RegraDeNegocioError(ERRO_INTERVALO) from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_SAO_PAULO)
    return dt.astimezone(TZ_SAO_PAULO)


def extrair_versao_politica(texto: str) -> str:
    """Extrai o valor de 'versao: <valor>' da primeira linha de politica-de-uso.md."""
    primeira_linha = texto.splitlines()[0].strip() if texto.splitlines() else ""
    if ":" in primeira_linha:
        return primeira_linha.split(":", 1)[1].strip()
    return primeira_linha


class RepositorioSalas:
    """Estado em memoria de salas e reservas carregado dos JSONs do starter."""

    def __init__(self, dados_dir: Path | str | None = None) -> None:
        self._dados_dir = resolver_diretorio_dados(dados_dir)
        self._salas: list[Sala] = self._carregar_salas()
        self._salas_por_id: dict[str, Sala] = {s.id: s for s in self._salas}
        self._reservas: list[Reserva] = self._carregar_reservas()
        self._politica_texto: str = (self._dados_dir / "politica-de-uso.md").read_text(encoding="utf-8")
        self._versao_politica: str = extrair_versao_politica(self._politica_texto)
        self._proximo_numero: int = self._calcular_proximo_numero()

    def _carregar_salas(self) -> list[Sala]:
        bruto: list[dict[str, Any]] = json.loads(
            (self._dados_dir / "salas.json").read_text(encoding="utf-8")
        )
        return [
            Sala(
                id=item["id"],
                nome=item["nome"],
                capacidade=int(item["capacidade"]),
                recursos=list(item["recursos"]),
            )
            for item in bruto
        ]

    def _carregar_reservas(self) -> list[Reserva]:
        bruto: list[dict[str, Any]] = json.loads(
            (self._dados_dir / "reservas.json").read_text(encoding="utf-8")
        )
        reservas: list[Reserva] = []
        for item in bruto:
            reservas.append(
                Reserva(
                    id=item["id"],
                    sala=item["sala"],
                    inicio=item["inicio"],
                    fim=item["fim"],
                    responsavel=item["responsavel"],
                    inicio_dt=parse_iso8601(item["inicio"]),
                    fim_dt=parse_iso8601(item["fim"]),
                )
            )
        return reservas

    def _calcular_proximo_numero(self) -> int:
        maior = 0
        for reserva in self._reservas:
            match = re.search(r"(\d+)$", reserva.id)
            if match:
                maior = max(maior, int(match.group(1)))
        return maior + 1

    @property
    def politica_texto(self) -> str:
        return self._politica_texto

    @property
    def versao_politica(self) -> str:
        return self._versao_politica

    def listar_salas(self) -> list[Sala]:
        return list(self._salas)

    def obter_sala(self, sala_id: str) -> Sala:
        sala = self._salas_por_id.get(sala_id)
        if sala is None:
            raise RegraDeNegocioError(f"Sala inexistente: {sala_id}")
        return sala

    def validar_pedido(self, sala_id: str, inicio: str, fim: str) -> tuple[Sala, datetime, datetime]:
        """Valida existencia da sala e regras da politica de uso."""
        sala = self.obter_sala(sala_id)
        inicio_dt = parse_iso8601(inicio)
        fim_dt = parse_iso8601(fim)

        if fim_dt <= inicio_dt:
            raise RegraDeNegocioError(ERRO_INTERVALO)

        if (
            inicio_dt.date() != fim_dt.date()
            or inicio_dt.time() < HORA_INICIO_JANELA
            or fim_dt.time() > HORA_FIM_JANELA
        ):
            raise RegraDeNegocioError(ERRO_JANELA)

        if (fim_dt - inicio_dt) > DURACAO_MAXIMA:
            raise RegraDeNegocioError(ERRO_DURACAO)

        return sala, inicio_dt, fim_dt

    def conflitos(self, sala_id: str, inicio_dt: datetime, fim_dt: datetime) -> list[Reserva]:
        """Retorna reservas que sobrepoem [inicio_dt, fim_dt) na sala informada."""
        return [
            r
            for r in self._reservas
            if r.sala == sala_id and inicio_dt < r.fim_dt and r.inicio_dt < fim_dt
        ]

    def consultar_disponibilidade(self, sala_id: str, inicio: str, fim: str) -> list[Reserva]:
        """Valida o pedido e devolve a lista de reservas conflitantes (vazia se livre)."""
        _, inicio_dt, fim_dt = self.validar_pedido(sala_id, inicio, fim)
        return self.conflitos(sala_id, inicio_dt, fim_dt)

    def calcular_alternativas(self, sala_pedida: Sala, inicio_dt: datetime, fim_dt: datetime) -> list[Sala]:
        """Salas livres com capacidade >= pedida, ordenadas por (capacidade, id), max 3."""
        candidatas = [
            s
            for s in self._salas
            if s.id != sala_pedida.id
            and s.capacidade >= sala_pedida.capacidade
            and not self.conflitos(s.id, inicio_dt, fim_dt)
        ]
        candidatas.sort(key=lambda s: (s.capacidade, s.id))
        return candidatas[:MAX_ALTERNATIVAS]

    def criar_reserva(self, sala_id: str, inicio: str, fim: str, responsavel: str) -> Reserva:
        """Valida novamente disponibilidade e registra uma nova reserva em memoria."""
        _, inicio_dt, fim_dt = self.validar_pedido(sala_id, inicio, fim)
        if self.conflitos(sala_id, inicio_dt, fim_dt):
            raise RegraDeNegocioError(ERRO_SEM_ALTERNATIVA)

        reserva_id = f"res-{self._proximo_numero:04d}"
        self._proximo_numero += 1
        reserva = Reserva(
            id=reserva_id,
            sala=sala_id,
            inicio=inicio,
            fim=fim,
            responsavel=responsavel,
            inicio_dt=inicio_dt,
            fim_dt=fim_dt,
        )
        self._reservas.append(reserva)
        return reserva
