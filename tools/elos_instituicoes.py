"""Pesquisadores por instituição: quem tem vínculo estável com uma instituição do PNIPE, mesmo
sem publicar com o responsável de um laboratório.

O Elos só alcança quem é responsável, equipe provável ou coautor do responsável. Professores
que publicam sozinhos ou com outros grupos ficavam de fora. Aqui, para cada instituição do
OpenAlex casada com um CNPJ do PNIPE (`elos_institution`), entram os autores que:

- têm a instituição como última afiliação conhecida no OpenAlex;
- têm 5+ publicações no total;
- aparecem afiliados a ela em 5+ anos distintos desde 2019 (separa professores de alunos de
  mestrado e doutorado, que passam 2 a 4 anos);
- publicaram por ela em 2024 ou depois (ainda ativos).

Na UNIFEI (conferido em dez/2026), a regra achou 355 pessoas; 353 delas também saem da regra
mais cara, de 5+ publicações com a instituição contadas obra por obra.

Três etapas:

    # 1) baixa do OpenAlex (cache em .data/elos_inst/, retoma de onde parou). Sem chave a cota é de
    #    ~1.000 consultas por dia; com OPENALEX_API_KEY (conta grátis em openalex.org) é maior
    python tools/elos_instituicoes.py coletar

    # 2) pedidos de remoção do Elos (só leitura no Supabase do FomentaBR)
    DATABASE_URL=postgresql://... python tools/elos_instituicoes.py optout

    # 3) junta ao retrato: novas pessoas com origem `instituicao`, temas, e o CNPJ de quem já
    #    estava na base sem instituição. Não roda sem a lista de remoção, a não ser com
    #    --sem-optout (aí quem pediu para sair do Elos pode voltar; fica anotado no snapshot.json).
    python tools/elos_instituicoes.py exportar

Não traz coautorias nem publicações das pessoas novas (o OpenAlex daria, mas multiplica o
tamanho do banco): a ficha mostra perfil, temas e instituição, e as afinidades saem do cálculo
sob demanda, que usa os temas.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "build" / "snapshot"
CACHE = ROOT / ".data" / "elos_inst"
OPTOUT = ROOT / ".data" / "elos_optout.json"
API = "https://api.openalex.org/"
PAGE = 200
MAX_RESULTS = 10_000  # sem chave, o OpenAlex pagina por número só até 10 mil resultados por consulta
SELECT = ("id,display_name,orcid,works_count,cited_by_count,summary_stats,affiliations,"
          "last_known_institutions,topics,counts_by_year")

MIN_OBRAS = 5
MIN_ANOS = 5
DESDE = 2019
ATIVO_DESDE = 2024
TEMAS_POR_PESSOA = 5
CONFIANCA_MIN = 0.8


def short(x: str | None) -> str | None:
    return x.rsplit("/", 1)[-1] if x else None


# ─────────────────────────────────────────────────────────────── regra
def anos_na_instituicao(autor: dict[str, Any], iid: str) -> set[int]:
    return {y for af in autor.get("affiliations") or [] if short((af.get("institution") or {}).get("id")) == iid
            for y in af.get("years") or [] if y >= DESDE}


def vinculo_estavel(autor: dict[str, Any], iid: str) -> bool:
    """A regra de entrada (ver o cabeçalho). `last_known` e as 5+ obras já vêm do filtro da consulta,
    mas são conferidos de novo para a função valer sozinha."""
    if (autor.get("works_count") or 0) < MIN_OBRAS:
        return False
    if iid not in {short(i.get("id")) for i in autor.get("last_known_institutions") or []}:
        return False
    anos = anos_na_instituicao(autor, iid)
    return len(anos) >= MIN_ANOS and max(anos) >= ATIVO_DESDE


# ─────────────────────────────────────────────────────────────── 1: coletar
def _get(path: str, **params: Any) -> dict[str, Any]:
    url = API + path + "?" + urllib.parse.urlencode(params)
    for tentativa in range(6):
        try:
            headers = {"User-Agent": "fomenta-api (elos_instituicoes)"}
            if chave := os.environ.get("OPENALEX_API_KEY"):
                headers["Authorization"] = f"Bearer {chave}"  # no cabeçalho, para não aparecer em URL nem em erro
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and int(e.headers.get("Retry-After") or 0) > 600:
                horas = int(e.headers["Retry-After"]) / 3600
                sys.exit(f"Cota diária do OpenAlex esgotada; volta em {horas:.1f} h (meia-noite UTC). O que já foi "
                         "baixado está no cache; rode `coletar` de novo. Com OPENALEX_API_KEY (grátis) a cota é maior.")
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(2 ** tentativa)
    raise RuntimeError(f"OpenAlex não respondeu: {url}")


def _fatias(iid: str, lo: int, hi: int | None) -> list[tuple[int, int | None]]:
    """Divide a faixa de works_count até cada fatia caber em 10 mil resultados."""
    filt = f"last_known_institutions.id:{iid},works_count:>{lo - 1}" + (f",works_count:<{hi + 1}" if hi else "")
    n = _get("authors", filter=filt, per_page=1, select="id")["meta"]["count"]
    if n <= MAX_RESULTS:
        return [(lo, hi)] if n else []
    if hi is None:
        hi_eff = max(lo * 4, lo + 50)
        return _fatias(iid, lo, hi_eff) + _fatias(iid, hi_eff + 1, None)
    if hi == lo:
        raise RuntimeError(f"{iid}: mais de {MAX_RESULTS} autores com exatamente {lo} obras")
    mid = (lo + hi) // 2
    return _fatias(iid, lo, mid) + _fatias(iid, mid + 1, hi)


def coletar_instituicao(iid: str) -> list[dict[str, Any]]:
    autores: dict[str, dict[str, Any]] = {}
    for lo, hi in _fatias(iid, MIN_OBRAS, None):
        filt = f"last_known_institutions.id:{iid},works_count:>{lo - 1}" + (f",works_count:<{hi + 1}" if hi else "")
        page = 1
        while True:
            d = _get("authors", filter=filt, select=SELECT, per_page=PAGE, page=page)
            for a in d["results"]:
                autores[short(a["id"])] = a
            if len(d["results"]) < PAGE or page * PAGE >= MAX_RESULTS:
                break
            page += 1
            time.sleep(0.12)
    return list(autores.values())


def instituicoes() -> dict[str, dict[str, Any]]:
    """Cada instituição do OpenAlex casada com o PNIPE e o CNPJ que a representa: entre os CNPJs
    casados com ela (campi de uma universidade), o que tem mais laboratórios."""
    import duckdb

    s = SNAPSHOT.as_posix()
    rows = duckdb.sql(f"""
        SELECT e.openalex_id, e.cnpj, any_value(e.nome_openalex), any_value(p.initials), count(l.id) labs
        FROM '{s}/elos_institution.parquet' e
        LEFT JOIN '{s}/pnipe_institution.parquet' p ON p.cnpj = e.cnpj
        LEFT JOIN '{s}/pnipe_laboratory.parquet' l ON l.institution_cnpj = e.cnpj
        WHERE e.confianca >= {CONFIANCA_MIN} AND e.openalex_id IS NOT NULL
        GROUP BY 1, 2 ORDER BY 1, labs DESC, 2""").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for iid, cnpj, nome, sigla, labs in rows:
        out.setdefault(iid, {"cnpj": cnpj, "nome": nome, "sigla": sigla, "labs": labs})
    return out


def coletar(so: list[str] | None) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    insts = instituicoes()
    alvo = [i for i in insts if not so or i in so]
    print(f"{len(alvo)} instituições do OpenAlex casadas com o PNIPE")
    for k, iid in enumerate(alvo, 1):
        path = CACHE / f"{iid}.json.gz"
        if path.exists():
            continue
        t = time.time()
        autores = coletar_instituicao(iid)
        path.write_bytes(gzip.compress(json.dumps(autores, ensure_ascii=False).encode("utf-8")))
        ok = sum(vinculo_estavel(a, iid) for a in autores)
        print(f"[{k}/{len(alvo)}] {iid} {insts[iid]['nome']}: {len(autores)} autores lidos, {ok} com vínculo "
              f"estável ({time.time() - t:.0f}s)", flush=True)


# ─────────────────────────────────────────────────────────────── 2: optout
def optout() -> None:
    """Pedidos de remoção aprovados ou pendentes do Elos, os mesmos que o retrato já exclui."""
    import asyncio

    import asyncpg

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from export_supabase_snapshot import _dsn  # mesmo DATABASE_URL e o mesmo ajuste de esquema

    async def run() -> list[tuple[str | None, str | None]]:
        con = await asyncpg.connect(_dsn(), statement_cache_size=0)
        try:
            rows = await con.fetch("SELECT openalex_id, orcid FROM elos_optout WHERE status IN ('aprovado', 'pendente')")
        finally:
            await con.close()
        return [(r["openalex_id"], r["orcid"]) for r in rows]

    rows = asyncio.run(run())
    OPTOUT.parent.mkdir(parents=True, exist_ok=True)
    OPTOUT.write_text(json.dumps({"gerado_em": datetime.now(UTC).isoformat(timespec="seconds"),
                                  "openalex_ids": sorted({r[0] for r in rows if r[0]}),
                                  "orcids": sorted({r[1] for r in rows if r[1]})}, indent=1), encoding="utf-8")
    print(f"{len(rows)} pedidos de remoção -> {OPTOUT}")


# ─────────────────────────────────────────────────────────────── 3: exportar
def _orcid(x: str | None) -> str | None:
    return x.rsplit("/", 1)[-1] if x else None


def novas_linhas(insts: dict[str, dict[str, Any]], existentes: set[str], fora_ids: set[str], fora_orcids: set[str],
                 area_de_campo: dict[int, str]) -> tuple[dict[str, dict], dict[str, str], list[dict], dict[str, dict]]:
    """Lê o cache e devolve: pessoas novas, CNPJ para quem já existe, temas das novas e temas a criar."""
    escolha: dict[str, tuple[int, str, dict]] = {}  # autor -> (anos, iid, registro), a instituição com mais anos
    for iid in insts:
        path = CACHE / f"{iid}.json.gz"
        if not path.exists():
            continue
        for a in json.loads(gzip.decompress(path.read_bytes())):
            if not vinculo_estavel(a, iid):
                continue
            aid = short(a["id"])
            if aid in fora_ids or (_orcid(a.get("orcid")) or "") in fora_orcids:
                continue
            anos = len(anos_na_instituicao(a, iid))
            if aid not in escolha or anos > escolha[aid][0]:
                escolha[aid] = (anos, iid, a)

    novas: dict[str, dict] = {}
    cnpj_existentes: dict[str, str] = {}
    temas: list[dict] = []
    topicos: dict[str, dict] = {}
    for aid, (_, iid, a) in escolha.items():
        inst = insts[iid]
        if aid in existentes:
            cnpj_existentes[aid] = inst["cnpj"]
            continue
        anos = {c["year"]: c.get("works_count") or 0 for c in a.get("counts_by_year") or []}
        tops = (a.get("topics") or [])[:TEMAS_POR_PESSOA]
        campos = [int(short((t.get("field") or {}).get("id")) or 0) for t in tops]
        grandes = [g for g in dict.fromkeys(area_de_campo.get(c) for c in campos) if g]
        novas[aid] = {
            "id": aid, "openalex_ids": [aid], "orcid": _orcid(a.get("orcid")), "nome": a.get("display_name"),
            "inst_cnpj": inst["cnpj"], "publicacoes": a.get("works_count"), "citacoes": a.get("cited_by_count"),
            "h_index": (a.get("summary_stats") or {}).get("h_index"),
            "desde_2019": sum(n for y, n in anos.items() if y >= DESDE),
            "ultimo_ano": max((y for y, n in anos.items() if n), default=None),
            "grandes_areas": grandes, "origem": "instituicao", "instituicao_openalex": iid,
            "instituicao_nome": inst["nome"], "instituicao_sigla": inst["sigla"], "instituicao_pais": "BR",
        }
        for t in tops:
            tid = short(t.get("id"))
            temas.append({"researcher_id": aid, "topic_id": tid, "n": t.get("count") or 1})
            campo = int(short((t.get("field") or {}).get("id")) or 0)
            topicos.setdefault(tid, {"id": tid, "nome": t.get("display_name"),
                                     "subarea": (t.get("subfield") or {}).get("display_name"),
                                     "area": (t.get("field") or {}).get("display_name"),
                                     "dominio": (t.get("domain") or {}).get("display_name"),
                                     "field_id": campo, "grande_area": area_de_campo.get(campo)})
    return novas, cnpj_existentes, temas, topicos


def exportar(sem_optout: bool = False) -> None:
    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    if OPTOUT.exists():
        out = json.loads(OPTOUT.read_text(encoding="utf-8"))
    elif sem_optout:
        print("AVISO: sem a lista de remoção; quem pediu para sair do Elos pode voltar por esta carga.")
        out = {"openalex_ids": [], "orcids": []}
    else:
        sys.exit(f"Falta {OPTOUT}: rode a etapa `optout` antes (ou passe --sem-optout, ciente de que quem "
                 "pediu remoção do Elos pode voltar).")
    s = SNAPSHOT.as_posix()
    res = pq.read_table(SNAPSHOT / "elos_researcher.parquet")
    rows = res.to_pylist()
    if any(r["origem"] == "instituicao" for r in rows):
        sys.exit("O retrato já tem pessoas com origem `instituicao`: parta do elos_researcher.parquet original.")
    existentes = {x for r in rows for x in [r["id"], *(r["openalex_ids"] or [])]}
    alias = {x: r["id"] for r in rows for x in (r["openalex_ids"] or [])}
    area_de_campo = dict(duckdb.sql(f"SELECT DISTINCT field_id, grande_area FROM '{s}/elos_topic.parquet'").fetchall())

    novas, cnpj_existentes, temas, topicos = novas_linhas(
        instituicoes(), existentes, set(out["openalex_ids"]), set(out["orcids"]), area_de_campo)

    preenchidas = 0
    for r in rows:
        cnpj = cnpj_existentes.get(r["id"]) or next((cnpj_existentes[x] for x in r["openalex_ids"] or []
                                                     if x in cnpj_existentes), None)
        if cnpj and not r["inst_cnpj"]:
            r["inst_cnpj"] = cnpj
            preenchidas += 1
    pq.write_table(pa.Table.from_pylist(rows + list(novas.values()), schema=res.schema),
                   SNAPSHOT / "elos_researcher.parquet", compression="zstd")

    rt = pq.read_table(SNAPSHOT / "elos_researcher_topic.parquet")
    pq.write_table(pa.Table.from_pylist(rt.to_pylist() + temas, schema=rt.schema),
                   SNAPSHOT / "elos_researcher_topic.parquet", compression="zstd")
    tp = pq.read_table(SNAPSHOT / "elos_topic.parquet")
    ja = set(tp.column("id").to_pylist())
    novos_topicos = [t for t in topicos.values() if t["id"] not in ja]
    pq.write_table(pa.Table.from_pylist(tp.to_pylist() + novos_topicos, schema=tp.schema),
                   SNAPSHOT / "elos_topic.parquet", compression="zstd")

    meta_path = SNAPSHOT / "snapshot.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["tables"]["elos_researcher"] = {"rows": len(rows) + len(novas)}
    meta["tables"]["elos_researcher_topic"] = {"rows": rt.num_rows + len(temas)}
    meta["tables"]["elos_topic"] = {"rows": tp.num_rows + len(novos_topicos)}
    meta["elos_instituicoes"] = {
        "calculado_em": datetime.now(UTC).isoformat(timespec="seconds"),
        "regra": {"min_obras": MIN_OBRAS, "min_anos_afiliado": MIN_ANOS, "desde": DESDE, "ativo_desde": ATIVO_DESDE,
                  "ultima_afiliacao": True},
        "novas_pessoas": len(novas), "cnpj_preenchido_em_existentes": preenchidas,
        "ja_estavam_na_base": len(cnpj_existentes), "pedidos_de_remocao_respeitados": len(out["openalex_ids"]),
        "lista_de_remocao": OPTOUT.exists(),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    por_inst = Counter(n["instituicao_sigla"] or n["instituicao_nome"] for n in novas.values())
    print(json.dumps(meta["elos_instituicoes"], ensure_ascii=False, indent=1))
    print("mais pessoas novas:", por_inst.most_common(10))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("coletar")
    c.add_argument("--so", nargs="*", help="só estas instituições do OpenAlex (ids I...)")
    sub.add_parser("optout")
    e = sub.add_parser("exportar")
    e.add_argument("--sem-optout", action="store_true", help="exporta sem a lista de pedidos de remoção")
    x = p.parse_args()
    if x.cmd == "coletar":
        coletar(x.so)
    elif x.cmd == "optout":
        optout()
    else:
        exportar(x.sem_optout)


if __name__ == "__main__":
    main()
