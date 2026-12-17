"""Equipe informada pelo laboratório, direto no retrato da API.

No FomentaBR, a equipe informada (`data/elos_team_overrides.json`) só entra na próxima carga do
Elos (`fomenta elos build`), que refaz todos os laboratórios. Para pôr uma pessoa na API antes
disso, esta ferramenta lê os perfis dela no OpenAlex pelo id e acrescenta ao retrato:

- `elos_researcher`: a pessoa (origem `equipe`, com o nome informado e todos os ids do OpenAlex);
- `elos_researcher_lab`: o vínculo `equipe` com o laboratório, confiança 1 (informado, não inferido);
- `elos_researcher_topic` / `elos_topic`: os temas do perfil;
- `oa_work` e tabelas ligadas: as publicações desde 2019 (o mesmo corte da base), e
  `oa_work_author` também para quem da base assina junto;
- `elos_edge`: as coautorias com quem já está na base.

Rodar de novo é seguro: a pessoa é trocada, não duplicada. Na próxima carga do FomentaBR com a
mesma pessoa em `elos_team_overrides.json`, o retrato vem com ela e isto deixa de ser preciso.

    python tools/equipe_informada.py --laboratorio 10952 --nome "Antônio Breno de Alleluia" \\
        --openalex A5010816725 A5038133513
    gh release upload snapshot-plataforma <arquivos que ela lista> --clobber
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.openalex_obras import FROM, SELECT as WORK_SELECT, _sid, _slim  # noqa: E402

SNAPSHOT = ROOT / "build" / "snapshot"
OPENALEX = "https://api.openalex.org"
AUTHOR_SELECT = ("id,display_name,orcid,works_count,cited_by_count,summary_stats,topics,counts_by_year,"
                 "last_known_institutions")
TOPICS = 5  # temas por pessoa de equipe, como no Elos ampliado
WORK_COLS = ("id", "doi", "titulo", "ano", "data", "tipo", "idioma", "veiculo_id", "veiculo", "veiculo_tipo",
             "issn_l", "acesso_aberto", "oa_url", "citacoes", "fwci", "percentil", "top10", "top1", "referencias",
             "tema", "n_autores")


def _get(path: str, **params: Any) -> dict[str, Any]:
    r = httpx.get(f"{OPENALEX}/{path}", params=params, timeout=60, headers={"User-Agent": "fomenta-api"})
    r.raise_for_status()
    return r.json()


def _read(name: str) -> pa.Table:
    return pq.read_table(SNAPSHOT / f"{name}.parquet")


def _rows(name: str) -> list[dict]:
    return _read(name).to_pylist()


def coletar(ids: list[str]) -> tuple[list[dict], list[dict]]:
    """Perfis (na ordem informada) e publicações desde 2019 dos ids do OpenAlex."""
    profiles = [_get(f"authors/{aid}", select=AUTHOR_SELECT) for aid in ids]
    works, cursor = [], "*"
    flt = f"author.id:{'|'.join(ids)},from_publication_date:{FROM}"
    while cursor:
        page = _get("works", filter=flt, select=WORK_SELECT, cursor=cursor, **{"per-page": 200})
        works += page["results"]
        cursor = page["meta"].get("next_cursor")
    return profiles, [_slim(w) for w in works]


def montar(lab_id: int, nome: str, profiles: list[dict], works: list[dict]) -> dict[str, list[dict]]:
    """Linhas novas de cada tabela (sem gravar)."""
    rid = _sid(profiles[0]["id"])
    oa_ids = [_sid(p["id"]) for p in profiles]
    labs = {r["id"]: r for r in _rows("pnipe_laboratory")}
    if lab_id not in labs:
        sys.exit(f"Laboratório {lab_id} não está no retrato do PNIPE.")
    cnpj = labs[lab_id]["institution_cnpj"]
    inst = next((r for r in _rows("pnipe_institution") if r["cnpj"] == cnpj), {})

    # temas do perfil (somados entre os ids); a grande área vem do campo, como nos temas já carregados
    known = {r["id"]: r for r in _rows("elos_topic")}
    ga_by_field = {f: Counter(r["grande_area"] for r in known.values() if r["field_id"] == f).most_common(1)[0][0]
                   for f in {r["field_id"] for r in known.values()}}
    counts: Counter[str] = Counter()
    new_topics: dict[str, dict] = {}
    for p in profiles:
        for t in p.get("topics") or []:
            tid = _sid(t["id"])
            counts[tid] += int(t.get("count") or 0)
            if tid not in known:
                field = int(_sid((t.get("field") or {}).get("id")) or 0)
                new_topics[tid] = {"id": tid, "nome": t["display_name"],
                                   "subarea": (t.get("subfield") or {}).get("display_name") or "",
                                   "area": (t.get("field") or {}).get("display_name") or "",
                                   "dominio": (t.get("domain") or {}).get("display_name") or "",
                                   "field_id": field, "grande_area": ga_by_field.get(field)}
    top = counts.most_common(TOPICS)
    topic_of = {**known, **new_topics}
    grandes = list(dict.fromkeys(topic_of[t]["grande_area"] for t, _ in top if topic_of[t]["grande_area"]))

    years: Counter[int] = Counter()
    for p in profiles:
        for y in p.get("counts_by_year") or []:
            years[int(y["year"])] += int(y.get("works_count") or 0)
    active = [y for y, n in years.items() if n > 0]
    researcher = {
        "id": rid, "openalex_ids": oa_ids, "nome": nome, "inst_cnpj": cnpj,
        "orcid": next((p["orcid"].rstrip("/").rsplit("/", 1)[-1] for p in profiles if p.get("orcid")), None),
        "publicacoes": sum(int(p.get("works_count") or 0) for p in profiles),
        "citacoes": sum(int(p.get("cited_by_count") or 0) for p in profiles),
        "h_index": max(((p.get("summary_stats") or {}).get("h_index") or 0) for p in profiles) or None,
        "desde_2019": sum(n for y, n in years.items() if y >= int(FROM[:4])),
        "ultimo_ano": max(active) if active else None, "grandes_areas": grandes or None, "origem": "equipe",
        "instituicao_openalex": None, "instituicao_nome": inst.get("social_reason"),
        "instituicao_sigla": inst.get("initials"), "instituicao_pais": "BR" if inst else None,
    }

    # quem da base assina as mesmas publicações (pelos ids do OpenAlex de cada um)
    alias: dict[str, str] = {}
    for r in pq.read_table(SNAPSHOT / "elos_researcher.parquet", columns=["id", "openalex_ids"]).to_pylist():
        for oa in r["openalex_ids"] or [r["id"]]:
            alias[oa] = r["id"]
    for oa in oa_ids:
        alias[oa] = rid
    work_rows, wa, kw, keywords, sdg, wf, funders = [], [], [], {}, [], [], {}
    co: dict[str, list[tuple[int, str]]] = {}
    for w in works:
        work_rows.append({k: w[k] for k in WORK_COLS})
        seen: set[str] = set()
        for a in w["autores"]:
            pid = alias.get(a["id"])
            if pid and pid not in seen:
                seen.add(pid)
                wa.append({"work_id": w["id"], "researcher_id": pid, "posicao": a["posicao"],
                           "correspondente": a["correspondente"]})
                if pid != rid:
                    co.setdefault(pid, []).append((w["ano"] or 0, w["id"]))
        for k in w["palavras"]:
            keywords[k["id"]] = {"id": k["id"], "nome": k["nome"]}
            kw.append({"work_id": w["id"], "keyword_id": k["id"], "nota": k["nota"]})
        sdg += [{"work_id": w["id"], "ods_id": s["id"], "ods": s["nome"], "nota": s["nota"]} for s in w["ods"]]
        for f in w["financiadores"]:
            if f["id"]:
                funders[f["id"]] = {"id": f["id"], "nome": f["nome"], "ror": f["ror"]}
                wf.append({"work_id": w["id"], "funder_id": f["id"]})
    edges = []
    for pid, ws in co.items():
        ws.sort(reverse=True)
        a, b = sorted((rid, pid))
        edges.append({"a": a, "b": b, "tipo": "coautoria", "peso": float(len(ws)), "ultimo_ano": ws[0][0] or None,
                      "obras": [x for _, x in ws[:5]]})
    return {
        "elos_researcher": [researcher],
        "elos_researcher_lab": [{"researcher_id": rid, "lab_id": lab_id, "papel": "equipe", "confianca": 1.0,
                                 "responsavel_id": None, "publicacoes_em_comum": None, "ultimo_ano": None,
                                 "obras": None, "anos_em_comum": None, "colaborador_estavel": None}],
        "elos_researcher_topic": [{"researcher_id": rid, "topic_id": t, "n": n} for t, n in top],
        "elos_topic": [new_topics[t] for t, _ in top if t in new_topics],
        "elos_edge": edges,
        "oa_work": work_rows, "oa_work_author": wa, "oa_keyword": list(keywords.values()),
        "oa_work_keyword": kw, "oa_work_sdg": sdg, "oa_funder": list(funders.values()), "oa_work_funder": wf,
    }


# como reconhecer a linha que já existe (para trocar, e não duplicar, ao rodar de novo)
CHAVES = {
    "elos_researcher": ("id",), "elos_researcher_lab": ("researcher_id", "lab_id"),
    "elos_researcher_topic": ("researcher_id", "topic_id"), "elos_topic": ("id",), "elos_edge": ("a", "b", "tipo"),
    "oa_work": ("id",), "oa_work_author": ("work_id", "researcher_id"), "oa_keyword": ("id",),
    "oa_work_keyword": ("work_id", "keyword_id"), "oa_work_sdg": ("work_id", "ods_id"), "oa_funder": ("id",),
    "oa_work_funder": ("work_id", "funder_id"),
}


def gravar(novas: dict[str, list[dict]], rid: str, oa_ids: list[str]) -> list[str]:
    """Acrescenta as linhas ao retrato, trocando as que já existiam; devolve os arquivos alterados."""
    import duckdb

    con = duckdb.connect()
    changed = []
    for name, rows in novas.items():
        if not rows:
            continue
        path = SNAPSHOT / f"{name}.parquet"
        con.register("novas", pa.Table.from_pylist(rows, schema=pq.read_schema(path)))
        same = " AND ".join(f"o.{k} IS NOT DISTINCT FROM n.{k}" for k in CHAVES[name])
        extra = ""
        if name == "elos_researcher_topic":  # a pessoa sai inteira antes de entrar de novo
            extra = "AND o.researcher_id <> $rid"
        elif name == "elos_researcher":  # outro registro com um dos ids (ex.: entrou como coautor) dá lugar a este
            extra = "AND NOT list_has_any(coalesce(o.openalex_ids, [o.id]), $ids)"
        before = con.sql(f"SELECT count(*) FROM read_parquet('{path.as_posix()}')").fetchall()[0][0]
        out = con.sql(
            f"SELECT * FROM read_parquet('{path.as_posix()}') o WHERE NOT EXISTS "
            f"(SELECT 1 FROM novas n WHERE {same}) {extra} UNION ALL BY NAME SELECT * FROM novas",
            params={k: v for k, v in (("rid", rid), ("ids", oa_ids)) if f"${k}" in extra}).to_arrow_table()
        con.unregister("novas")
        pq.write_table(out, path, compression="zstd")
        changed.append(name)
        print(f"{name:24s} +{len(rows):>3}  ({before} -> {out.num_rows} linhas)")
    meta_path = SNAPSHOT / "snapshot.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for name in changed:
        p = SNAPSHOT / f"{name}.parquet"
        meta["tables"][name] = {"rows": pq.ParquetFile(p).metadata.num_rows, "bytes": p.stat().st_size}
    meta.setdefault("equipe_informada", {})[rid] = {"lab_id": novas["elos_researcher_lab"][0]["lab_id"],
                                                    "openalex_ids": oa_ids}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return changed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--laboratorio", type=int, required=True, help="id do laboratório no PNIPE")
    ap.add_argument("--nome", required=True, help="nome como o laboratório informou")
    ap.add_argument("--openalex", nargs="+", required=True, help="ids de autor do OpenAlex; o primeiro é o principal")
    args = ap.parse_args()
    ids = [_sid(i) for i in args.openalex]
    if bad := [i for i in ids if not re.fullmatch(r"A\d+", i or "")]:
        sys.exit(f"Id de autor do OpenAlex inválido: {bad}")
    profiles, works = coletar(ids)
    novas = montar(args.laboratorio, " ".join(args.nome.split()), profiles, works)
    r = novas["elos_researcher"][0]
    print(f"{r['nome']} ({r['id']}): {r['publicacoes']} publicações, {len(works)} desde {FROM[:4]}, "
          f"{len(novas['elos_edge'])} coautores na base, temas {[t['topic_id'] for t in novas['elos_researcher_topic']]}")
    changed = gravar(novas, r["id"], ids)
    files = " ".join(f"build/snapshot/{n}.parquet" for n in changed)
    print(f"\nPublicar: gh release upload snapshot-plataforma {files} build/snapshot/snapshot.json --clobber")


if __name__ == "__main__":
    main()
