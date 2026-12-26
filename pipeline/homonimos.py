"""Homônimos do Elos: a mesma pessoa com mais de um id de autor no OpenAlex.

O OpenAlex às vezes divide uma pessoa em dois ou mais autores ("Davi Pontes Nacaratti" e
"Davi Nacaratti", cada um com algumas publicações). No Elos isso aparece como duas pessoas,
às vezes ligadas ao mesmo laboratório. Este passo, no build, junta esses ids num só e reescreve
todas as tabelas que guardam ids de pesquisador.

Critérios (conservadores: juntar duas pessoas diferentes é pior que deixar um duplicado):

- nomes compatíveis: mesmo sobrenome final, mesmo prenome (ou um é a inicial do outro) e os nomes
  do meio do mais curto aparecem, na ordem, no mais longo ("Davi Nacaratti" ⊂ "Davi Pontes
  Nacaratti"; "J. G. M. Furtado" ~ "José Geraldo M. Furtado");
- nunca juntos: ORCIDs diferentes, coautoria entre os dois ou a mesma publicação (ninguém é
  coautor de si mesmo);
- e uma evidência de que é a mesma pessoa:
  * o mesmo ORCID; ou
  * prenome completo igual, 1+ coautor em comum e o mesmo laboratório ou instituição (ou 2+
    coautores em comum); com prenome abreviado, ou com um dos nomes só "prenome sobrenome" e
    sobrenome comum ("Carlos Souza"), 2+ coautores em comum e laboratório ou instituição; ou
  * o mesmo nome completo (3+ nomes, prenome por extenso) na mesma instituição, se o nome não for
    comum na base.
- "Filho", "Júnior", "Neto" e "Sobrinho" não contam como sobrenome (muitas vezes somem na assinatura).
- um nome abreviado que caberia em duas pessoas diferentes ("M. Silva" com "Maria Silva" e
  "Marcos Silva") fica como está.

Fica o id de quem tem papel mais forte (responsável > equipe > instituição > outro > coautor) e mais
publicações; os outros vão para `openalex_ids` e para a tabela `elos_researcher_alias` (id antigo
-> id novo), que a API usa para redirecionar quem guardou o id antigo.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb

log = logging.getLogger(__name__)

PARTICULAS = {"de", "da", "do", "dos", "das", "e", "del", "della", "van", "von", "der", "den", "y", "di", "du", "la", "le"}
ORIGEM_RANK = ("CASE origem WHEN 'responsavel' THEN 0 WHEN 'equipe' THEN 1 WHEN 'instituicao' THEN 2 "
               "WHEN 'outro' THEN 3 ELSE 4 END")
_ORIGEM = {"responsavel": 0, "equipe": 1, "instituicao": 2, "outro": 3}
MAX_GRUPO = 60  # vizinhos de um mesmo hub com a mesma chave: acima disso, nome comum demais para confiar
SUFIXOS = {"filho", "junior", "jr", "neto", "sobrinho", "segundo"}
CHAVE_COMUM = 40  # pessoas na base com a mesma inicial e o mesmo sobrenome final ("c souza"): nome comum


def tokens(nome: str | None) -> tuple[str, ...]:
    s = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]+", " ", s.replace("-", " ").replace(".", ". "))
    t = [x for x in s.split() if x not in PARTICULAS]
    while len(t) > 2 and t[-1] in SUFIXOS:
        t.pop()
    return tuple(t)


def _tok(x: str, y: str) -> bool:
    return x == y or (len(x) == 1 and y[0] == x) or (len(y) == 1 and x[0] == y)


def compativeis(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Os nomes podem ser da mesma pessoa: mesmo sobrenome final, prenome igual ou inicial, e os nomes
    do meio do mais curto aparecem, na ordem, no mais longo."""
    if len(a) < 2 or len(b) < 2:
        return False
    if len(a) > len(b):
        a, b = b, a
    if a[-1] != b[-1] or len(a[-1]) < 2 or not _tok(a[0], b[0]):
        return False
    j = 1
    for t in a[1:-1]:
        while j < len(b) - 1 and not _tok(t, b[j]):
            j += 1
        if j >= len(b) - 1:
            return False
        j += 1
    return True


def _chave(t: tuple[str, ...]) -> tuple[str, str] | None:
    return (t[0][0], t[-1]) if len(t) >= 2 and len(t[-1]) >= 2 else None


def _nota_nome(nome: str) -> tuple:
    """Para escolher o nome exibido: mais nomes por extenso, depois o mais longo, e com acentos e caixa mista."""
    t = tokens(nome)
    return (sum(len(x) > 1 for x in t), len(t), not nome.isupper(), nome != unicodedata.normalize(
        "NFKD", nome).encode("ascii", "ignore").decode(), len(nome))


def _cols(con: duckdb.DuckDBPyConnection, path: str) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()]


def find_aliases(con: duckdb.DuckDBPyConnection, snapshot: Path) -> tuple[dict[str, str], dict[str, str]]:
    """({id antigo: id que fica}, {id que fica: nome exibido}) a partir do retrato."""
    p = {n: (snapshot / f"{n}.parquet").as_posix() for n in
         ("elos_researcher", "elos_edge", "elos_researcher_lab", "oa_work_author")}
    if not (snapshot / "elos_researcher.parquet").exists():
        return {}, {}
    cols = set(_cols(con, p["elos_researcher"]))
    opt = {c: (c if c in cols else f"NULL AS {c}") for c in ("orcid", "inst_cnpj", "instituicao_openalex", "publicacoes")}
    pessoas: dict[str, dict[str, Any]] = {}
    por_chave_inst: dict[tuple, list[str]] = defaultdict(list)
    por_orcid: dict[str, list[str]] = defaultdict(list)
    for rid, nome, orcid, origem, cnpj, inst, pubs in con.execute(
            f"SELECT id, nome, {opt['orcid']}, origem, {opt['inst_cnpj']}, {opt['instituicao_openalex']}, "
            f"{opt['publicacoes']} FROM read_parquet('{p['elos_researcher']}')").fetchall():
        t = tokens(nome)
        k = _chave(t)
        if not k:
            continue
        pessoas[rid] = {"nome": nome, "t": t, "k": k, "orcid": orcid, "origem": origem, "cnpj": cnpj, "inst": inst,
                        "pubs": pubs or 0}
        if orcid:
            por_orcid[orcid].append(rid)
        for lugar in {inst, cnpj} - {None}:
            por_chave_inst[(t, lugar)].append(rid)

    freq = Counter(x["k"] for x in pessoas.values())
    viz: dict[str, set[str]] = defaultdict(set)
    if (snapshot / "elos_edge.parquet").exists():
        for a, b in con.execute(f"SELECT a, b FROM read_parquet('{p['elos_edge']}') WHERE tipo = 'coautoria'").fetchall():
            viz[a].add(b)
            viz[b].add(a)
    labs: dict[str, set[int]] = defaultdict(set)
    membros: dict[int, list[str]] = defaultdict(list)
    if (snapshot / "elos_researcher_lab.parquet").exists():
        for rid, lab in con.execute(f"SELECT DISTINCT researcher_id, lab_id FROM read_parquet('{p['elos_researcher_lab']}')"
                                    ).fetchall():
            labs[rid].add(lab)
            membros[lab].append(rid)

    # candidatos: pares com a mesma chave (inicial do prenome + sobrenome final) que dividem um
    # coautor, um laboratório, o ORCID ou (com o mesmo nome) a instituição
    cand: set[tuple[str, str]] = set()

    def pares(ids: list[str] | set[str]) -> None:
        grupos: dict[tuple, list[str]] = defaultdict(list)
        for x in ids:
            if x in pessoas:
                grupos[pessoas[x]["k"]].append(x)
        for g in grupos.values():
            if 1 < len(g) <= MAX_GRUPO:
                cand.update(tuple(sorted(c)) for c in combinations(g, 2))

    for vs in viz.values():
        pares(vs)
    for ms in membros.values():
        pares(ms)
    for g in (*por_orcid.values(), *por_chave_inst.values()):
        if 1 < len(g) <= MAX_GRUPO:
            cand.update(tuple(sorted(c)) for c in combinations(g, 2))

    aceitos: list[tuple[int, str, str]] = []
    for x, y in cand:
        X, Y = pessoas[x], pessoas[y]
        if X["orcid"] and Y["orcid"] and X["orcid"] != Y["orcid"]:
            continue
        if y in viz[x] or not compativeis(X["t"], Y["t"]):
            continue
        if X["orcid"] and X["orcid"] == Y["orcid"]:
            aceitos.append((1000, x, y))
            continue
        comuns = len(viz[x] & viz[y])
        lugar = bool(labs[x] & labs[y]) or (X["inst"] is not None and X["inst"] == Y["inst"]) or (
            X["cnpj"] is not None and X["cnpj"] == Y["cnpj"])
        mesmo_lugar = (X["inst"] is not None and X["inst"] == Y["inst"]) or (X["cnpj"] is not None and X["cnpj"] == Y["cnpj"])
        prenome = X["t"][0] == Y["t"][0] and len(X["t"][0]) > 1
        # "Carlos Souza" ⊂ "Carlos Dornels Freire de Souza": com só prenome e sobrenome comum, cabe em muita
        # gente; pede 2+ coautores em comum
        curto = X["t"] != Y["t"] and min(len(X["t"]), len(Y["t"])) == 2 and freq[X["k"]] > CHAVE_COMUM
        if prenome and curto:
            if comuns >= 2 and lugar:
                aceitos.append((comuns, x, y))
        elif prenome and ((comuns >= 1 and lugar) or comuns >= 2):
            aceitos.append((comuns, x, y))
        elif not prenome and comuns >= 2 and lugar:
            aceitos.append((comuns, x, y))
        elif X["t"] == Y["t"] and len(X["t"]) >= 3 and prenome and mesmo_lugar and freq[X["k"]] <= CHAVE_COMUM:
            aceitos.append((0, x, y))

    # nome abreviado que caberia em pessoas diferentes: fica de fora
    parceiros: dict[str, set[str]] = defaultdict(set)
    for _, x, y in aceitos:
        parceiros[x].add(y)
        parceiros[y].add(x)
    ambiguos = {n for n, ps in parceiros.items()
                if any(not compativeis(pessoas[a]["t"], pessoas[b]["t"]) for a, b in combinations(ps, 2))}
    aceitos = [e for e in aceitos if e[1] not in ambiguos and e[2] not in ambiguos]

    # a mesma publicação com os dois: pessoas diferentes
    obras: dict[str, set[str]] = defaultdict(set)
    nos = sorted({n for _, x, y in aceitos for n in (x, y)})
    if nos and (snapshot / "oa_work_author.parquet").exists():
        con.execute("CREATE OR REPLACE TEMP TABLE _hom_nos AS SELECT unnest(?::VARCHAR[]) AS id", [nos])
        for rid, wid in con.execute(f"SELECT a.researcher_id, a.work_id FROM read_parquet('{p['oa_work_author']}') a "
                                    "JOIN _hom_nos n ON n.id = a.researcher_id").fetchall():
            obras[rid].add(wid)
        con.execute("DROP TABLE _hom_nos")

    def juntos(a: str, b: str) -> bool:
        return b in viz[a] or bool(obras[a] & obras[b])

    # agrupamento guloso: da evidência mais forte para a mais fraca, só une se o grupo continuar coerente
    grupo: dict[str, set[str]] = {}
    for _, x, y in sorted(aceitos, key=lambda e: (-e[0], e[1], e[2])):
        gx, gy = grupo.get(x, {x}), grupo.get(y, {y})
        if gx is gy:
            continue
        orcids = {pessoas[n]["orcid"] for n in gx | gy} - {None}
        if len(orcids) > 1 or any(juntos(a, b) or not compativeis(pessoas[a]["t"], pessoas[b]["t"])
                                  for a in gx for b in gy):
            continue
        novo = gx | gy
        for n in novo:
            grupo[n] = novo

    alias: dict[str, str] = {}
    nomes: dict[str, str] = {}
    vistos: set[int] = set()
    for g in grupo.values():
        if id(g) in vistos:
            continue
        vistos.add(id(g))
        fica = min(g, key=lambda n: (_ORIGEM.get(pessoas[n]["origem"], 4), -pessoas[n]["pubs"],
                                     pessoas[n]["orcid"] is None, n))
        nomes[fica] = max((pessoas[n]["nome"] for n in g), key=_nota_nome)
        alias.update({n: fica for n in g if n != fica})
    log.info("homônimos: %d ids juntados em %d pessoas (%d pares candidatos, %d aceitos, %d nomes ambíguos)",
             len(alias), len(nomes), len(cand), len(aceitos), len(ambiguos))
    return alias, nomes


# ───────────────────────────────────────────── reescrita das tabelas

def _first(col: str, ordem: str) -> str:
    return f'(list("{col}" ORDER BY {ordem}) FILTER (WHERE "{col}" IS NOT NULL))[1] AS "{col}"'


def _obras(col: str = "obras", n: int = 5) -> str:
    # publicações em comum dos dois ids, as mais recentes primeiro (ids do OpenAlex crescem com o tempo)
    return f'list_sort(list_distinct(flatten(list("{col}") FILTER (WHERE "{col}" IS NOT NULL))), \'DESC\')[1:{n}] AS "{col}"'


def _researcher(src: str, cols: list[str]) -> str:
    ordem = f"(id <> _g), {ORIGEM_RANK}, publicacoes DESC NULLS LAST, id" if "publicacoes" in cols else \
        f"(id <> _g), {ORIGEM_RANK}, id"
    agg = []
    for c in cols:
        if c == "id":
            agg.append("_g AS id")
        elif c == "openalex_ids":
            agg.append("list_sort(list_distinct(flatten(list(coalesce(openalex_ids, [id]))))) AS openalex_ids")
        elif c == "nome":
            agg.append(f"coalesce(any_value(_nome), {_first('nome', ordem).rsplit(' AS ', 1)[0]}) AS nome")
        elif c == "ultimo_ano":
            agg.append("max(ultimo_ano) AS ultimo_ano")
        else:
            agg.append(_first(c, ordem))
    return (f"WITH s AS (SELECT * FROM {src}), "
            "t AS (SELECT s.*, coalesce(a.new, s.id) AS _g, n.nome AS _nome FROM s "
            "      LEFT JOIN _alias a ON a.old = s.id LEFT JOIN _alias_nome n ON n.id = coalesce(a.new, s.id) "
            "      WHERE s.id IN (SELECT old FROM _alias UNION SELECT new FROM _alias)) "
            "SELECT * FROM s WHERE id NOT IN (SELECT old FROM _alias UNION SELECT new FROM _alias) "
            f"UNION ALL BY NAME SELECT {', '.join(agg)} FROM t GROUP BY _g")


def _remap(src: str, cols: list[str], idcols: tuple[str, ...]) -> str:
    """Troca os ids antigos e marca a linha tocada (`_t`)."""
    joins = [f"LEFT JOIN _alias a{i} ON a{i}.old = s.{c}" for i, c in enumerate(idcols)]
    touched = " OR ".join(f"a{i}.new IS NOT NULL" for i in range(len(idcols)))
    sel = [f"coalesce(a{idcols.index(c)}.new, s.{c}) AS {c}" if c in idcols else f's."{c}"' for c in cols]
    return f"SELECT {', '.join(sel)}, ({touched}) AS _t FROM {src} s {' '.join(joins)}"


def _merge(src: str, cols: list[str], idcols: tuple[str, ...], key: tuple[str, ...], aggs: dict[str, str],
           ordem: str, where: str = "") -> str:
    """Troca os ids e junta as linhas que passaram a ter a mesma chave (só as tocadas; as demais ficam como estão)."""
    k = ", ".join(key)
    agg = [aggs.get(c) or (c if c in key else _first(c, ordem)) for c in cols]
    filtro = f"WHERE {where}" if where else ""
    return (f"WITH x AS ({_remap(src, cols, idcols)}), "
            f"tk AS (SELECT DISTINCT {k} FROM x WHERE _t), "
            f"y AS (SELECT * FROM x WHERE ({k}) IN (SELECT ({k}) FROM tk)) "
            f"SELECT * FROM (SELECT * EXCLUDE (_t) FROM x WHERE ({k}) NOT IN (SELECT ({k}) FROM tk) "
            f"UNION ALL BY NAME SELECT {', '.join(agg)} FROM y GROUP BY {k}) {filtro}")


PAPEL_RANK = "CASE papel WHEN 'responsavel' THEN 0 WHEN 'equipe' THEN 1 ELSE 2 END"


def remap_sql(con: duckdb.DuckDBPyConnection, name: str, path: str) -> str | None:
    """SELECT que lê a tabela do retrato já com os ids juntados, ou None se ela não guarda ids de pesquisador."""
    src = f"read_parquet('{path}')"
    cols = _cols(con, path)
    if name == "elos_researcher":
        return _researcher(src, cols)
    if name == "elos_researcher_lab":
        # fica o papel mais forte; as publicações em comum das linhas desse papel são somadas
        best = (f"(SELECT * FROM (SELECT *, min({PAPEL_RANK}) OVER (PARTITION BY researcher_id, lab_id) AS _m, "
                f"{PAPEL_RANK} AS _r FROM ({_remap(src, cols, ('researcher_id', 'responsavel_id'))})) "
                "WHERE _r = _m OR NOT _t)")
        aggs = {"confianca": "max(confianca) AS confianca", "publicacoes_em_comum":
                "sum(publicacoes_em_comum)::BIGINT AS publicacoes_em_comum", "ultimo_ano": "max(ultimo_ano) AS ultimo_ano",
                "obras": _obras(), "anos_em_comum": "max(anos_em_comum) AS anos_em_comum",
                "colaborador_estavel": "bool_or(colaborador_estavel) AS colaborador_estavel"}
        k = "researcher_id, lab_id"
        agg = [aggs.get(c) or (c if c in ("researcher_id", "lab_id") else _first(c, "publicacoes_em_comum DESC NULLS LAST"))
               for c in cols]
        return (f"WITH x AS (SELECT * EXCLUDE (_m, _r) FROM {best}), tk AS (SELECT DISTINCT {k} FROM x WHERE _t) "
                f"SELECT * FROM (SELECT * EXCLUDE (_t) FROM x WHERE ({k}) NOT IN (SELECT ({k}) FROM tk) "
                f"UNION ALL BY NAME SELECT {', '.join(agg)} FROM x WHERE ({k}) IN (SELECT ({k}) FROM tk) GROUP BY {k}) "
                "WHERE responsavel_id IS DISTINCT FROM researcher_id OR papel <> 'coautor'")
    if name == "elos_edge":
        # a < b, como na carga; a ligação de alguém consigo mesmo some
        norm = (f"(SELECT least(a, b) AS a, greatest(a, b) AS b, * EXCLUDE (a, b) "
                f"FROM ({_remap(src, cols, ('a', 'b'))}) WHERE a <> b)")
        aggs = {"peso": "CASE WHEN tipo = 'coautoria' THEN sum(peso) ELSE max(peso) END AS peso",
                "ultimo_ano": "max(ultimo_ano) AS ultimo_ano", "obras": _obras()}
        k = "a, b, tipo"
        agg = [aggs.get(c) or (c if c in ("a", "b", "tipo") else _first(c, "peso DESC")) for c in cols]
        return (f"WITH x AS (SELECT * FROM {norm}), tk AS (SELECT DISTINCT {k} FROM x WHERE _t) "
                f"SELECT * FROM (SELECT * EXCLUDE (_t) FROM x WHERE ({k}) NOT IN (SELECT ({k}) FROM tk) "
                f"UNION ALL BY NAME SELECT {', '.join(agg)} FROM x WHERE ({k}) IN (SELECT ({k}) FROM tk) GROUP BY {k})")
    if name == "elos_researcher_topic":
        return _merge(src, cols, ("researcher_id",), ("researcher_id", "topic_id"), {"n": "sum(n)::BIGINT AS n"}, "n DESC")
    if name == "edital_pesquisador":
        return _merge(src, cols, ("researcher_id",), ("call_id", "researcher_id"), {"posicao": "min(posicao) AS posicao"},
                      "posicao")
    if name == "oa_work_author":
        return _merge(src, cols, ("researcher_id",), ("work_id", "researcher_id"), {}, "posicao")
    if name == "oa_auxilio" and "researcher_id" in cols:
        return f"SELECT * EXCLUDE (_t) FROM ({_remap(src, cols, ('researcher_id',))})"
    if name == "elos_lab_link" and "pessoas" in cols:
        # sem repetir quem virou a mesma pessoa, na ordem original
        return (f"SELECT * EXCLUDE (_p) REPLACE (list_filter(_p, lambda x, i: list_position(_p, x) = i) AS pessoas) "
                f"FROM (SELECT s.*, list_transform(s.pessoas, lambda p: coalesce(m.m[p], p)) AS _p "
                f"FROM {src} s, (SELECT map(list(old), list(new)) AS m FROM _alias) m)")
    return None


def register(con: duckdb.DuckDBPyConnection, alias: dict[str, str], nomes: dict[str, str]) -> None:
    con.execute("CREATE OR REPLACE TEMP TABLE _alias (old VARCHAR PRIMARY KEY, new VARCHAR)")
    con.execute("CREATE OR REPLACE TEMP TABLE _alias_nome (id VARCHAR PRIMARY KEY, nome VARCHAR)")
    if alias:
        con.executemany("INSERT INTO _alias VALUES (?, ?)", sorted(alias.items()))
        con.executemany("INSERT INTO _alias_nome VALUES (?, ?)", sorted(nomes.items()))


def resumo(alias: dict[str, str]) -> dict[str, int]:
    return {"ids_juntados": len(alias), "pessoas": len(set(alias.values())),
            "maior_grupo": max(Counter(alias.values()).values(), default=0) + (1 if alias else 0)}
