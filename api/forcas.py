"""Sinergia só entre laboratórios das Forças Armadas (Marinha, Exército e Aeronáutica).

Os grafos por área já vêm cortados nas ligações mais fortes de cada laboratório, e quase todas são com civis.
Aqui um laboratório militar é comparado na hora só com os outros militares (cerca de 220), com a mesma fórmula
do pré-cálculo do FomentaBR (synergy/scoring.py): itens raros pesam mais, portfólios grandes não dominam.
"""
from __future__ import annotations

import math
import threading
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response

from api import queries
from api.guard import guard

FORCAS = ("marinha", "exercito", "aeronautica")
JACCARD_MAX = 0.34
PORTFOLIO_POWER, SHRINK, EPS = 0.35, 2, 1e-9
MAXIMO = 40

rotas = APIRouter(prefix="/v1/sinergia", tags=["Sinergia"])
_trava = threading.Lock()
_dados: tuple[dict[int, dict[str, Any]], dict[str, dict[int, float]]] | None = None


def _carrega() -> tuple[dict[int, dict[str, Any]], dict[str, dict[int, float]]]:
    """Laboratórios militares e o peso de cada técnica e tipo de equipamento, medido em todos os laboratórios."""
    global _dados
    with _trava:
        if _dados is None:
            cur = queries.cursor()
            n = cur.execute("SELECT count(*) FROM synergy_lab").fetchone()[0]
            pesos = {k: {t: math.log((n + 1) / (c + 1)) for t, c in cur.execute(
                f"SELECT t, count(*) FROM (SELECT unnest({k}) t FROM synergy_lab) GROUP BY t").fetchall()} for k in ("tt", "et")}
            labs = {}
            for r in cur.execute(
                    "SELECT l.lab_id, l.name, l.initials, l.inst_cnpj, l.inst_label, l.uf, l.equip_count, l.tt, l.et, l.em, i.military_branch "
                    "FROM synergy_lab l JOIN pnipe_institution i ON i.cnpj = l.inst_cnpj WHERE i.military_branch IS NOT NULL ORDER BY l.lab_id").fetchall():
                labs[r[0]] = {"no": {"id": r[0], "nome": r[1], "sigla": r[2], "instituicao_cnpj": r[3], "instituicao": r[4], "uf": r[5],
                                     "equipamentos": r[6], "forca": r[10]},
                              "tt": set(r[7] or []), "et": set(r[8] or []), "em": set(r[9] if r[9] is not None else r[8] or [])}
            _dados = labs, pesos
        return _dados


def _par(a: dict[str, Any], b: dict[str, Any], base: str, relacao: str, peso: dict[int, float]) -> tuple[int, float] | None:
    """(itens em comum, ou oferecidos; nota) de `b` para `a`, numa base só."""
    ta, tb = a[base], b[base]
    comum = ta & tb
    soma = sum(peso.get(t, 0.0) for t in comum)
    if not comum or soma <= EPS:
        return None
    total = sum(peso.get(t, 0.0) for t in ta) * sum(peso.get(t, 0.0) for t in tb)
    nota = soma / total ** PORTFOLIO_POWER * (len(comum) / (len(comum) + SHRINK))
    if relacao == "affinity":
        return len(comum), nota
    if min(len(ta), len(tb)) < 2 or len(comum) / len(ta | tb) > JACCARD_MAX:
        return None
    oferece = b["tt" if base == "tt" else "em"] - ta
    return (len(oferece), nota * math.log1p(sum(peso.get(t, 0.0) for t in oferece))) if oferece else None


@rotas.get("/laboratorios/{lab_id}/forcas", summary="Sinergia de um laboratório militar só com as Forças Armadas")
def lab_forcas(
    lab_id: int, request: Request, response: Response,
    forca: str = Query("todas", pattern=f"^(todas|{'|'.join(FORCAS)})$", description="uma Força, ou as três"),
    base: str = Query("hybrid", pattern="^(hybrid|technique|equipment)$"),
    relacao: str = Query("affinity", pattern="^(affinity|complementarity)$"),
) -> dict:
    """Até 40 laboratórios militares, dos mais ligados aos menos. 404 quando o laboratório não é militar."""
    guard(request, response)
    labs, pesos = _carrega()
    centro = labs.get(lab_id)
    if not centro:
        raise HTTPException(404, "Este laboratório não é das Forças Armadas ou ficou fora da sinergia.")
    bases = {"hybrid": ("tt", "et"), "technique": ("tt",), "equipment": ("et",)}[base]
    achados: dict[str, dict[int, tuple[int, float]]] = {}
    for b in bases:
        achados[b] = {i: p for i, x in labs.items() if i != lab_id and forca in ("todas", x["no"]["forca"])
                      and (p := _par(centro, x, b, relacao, pesos[b]))}
    # com as duas bases, cada uma vale metade, na escala do seu melhor par
    maior = {b: max((n for _, n in v.values()), default=0.0) or 1.0 for b, v in achados.items()} if base == "hybrid" else {bases[0]: 1.0}

    def junta(pares: dict[str, tuple[int, float] | None]) -> tuple[int, float]:
        tem = {b: p for b, p in pares.items() if p}
        return sum(p[0] for p in tem.values()), sum(p[1] / maior[b] for b, p in tem.items()) / len(bases)

    itens = [(i, *junta({b: achados[b].get(i) for b in bases})) for i in set().union(*achados.values())]
    itens = sorted(itens, key=lambda x: (-x[2], x[0]))[:MAXIMO]
    perto = [i for i, _, _ in itens]
    ligacoes = []
    for k, a in enumerate(perto):
        for c in perto[k + 1:]:
            comum, nota = junta({b: _par(labs[a], labs[c], b, "affinity", pesos[b]) for b in bases})
            if comum:
                ligacoes.append({"a": a, "b": c, "em_comum": comum, "score": round(min(nota, 1.0) if base == "hybrid" else nota, 4)})
    return {"laboratorio": centro["no"], "forca": forca, "base": base, "relacao": relacao,
            "items": [{**labs[i]["no"], "em_comum": c, "score": round(n, 4)} for i, c, n in itens], "ligacoes": ligacoes}
