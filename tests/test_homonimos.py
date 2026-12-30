"""A mesma pessoa com mais de um id no OpenAlex: o build junta os ids e a API redireciona o antigo."""
import json

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from pipeline.homonimos import compativeis, tokens

LAB = {"confianca": 1.0, "ultimo_ano": 2025, "anos_em_comum": 1, "colaborador_estavel": False}


def _pessoa(rid, nome, origem="coautor", orcid=None, pubs=None):
    return {"id": rid, "openalex_ids": [rid], "orcid": orcid, "nome": nome, "inst_cnpj": None, "publicacoes": pubs, "citacoes": None,
            "h_index": None, "desde_2019": None, "grandes_areas": None,
            "ultimo_ano": 2025, "origem": origem, "instituicao_openalex": None, "instituicao_nome": None,
            "instituicao_sigla": None, "instituicao_pais": None}


def _coautor(rid, n, obras):
    return {"researcher_id": rid, "lab_id": 5, "papel": "coautor", "responsavel_id": "A1",
            "publicacoes_em_comum": n, "obras": obras, **LAB}


TABLES = {
    "elos_researcher": [
        _pessoa("A1", "Ana Pérez", "responsavel", pubs=50),
        _pessoa("A2", "Davi Pontes Nacaratti", "equipe", orcid="0000-0002-2996-7317", pubs=10),
        _pessoa("A3", "Davi Nacaratti"),
        # "Maria Silva" caberia nas duas Marias: fica como está
        _pessoa("A5", "Maria Clara Silva"), _pessoa("A6", "Maria Eduarda Silva"), _pessoa("A7", "Maria Silva"),
        # ORCIDs diferentes
        _pessoa("A8", "João Costa Neves", orcid="0000-0000-0000-0001"),
        _pessoa("A9", "João C. Neves", orcid="0000-0000-0000-0002"),
        # publicaram juntos: pessoas diferentes
        _pessoa("A10", "Pedro Alves Lima"), _pessoa("A11", "Pedro Lima"),
    ],
    "elos_researcher_lab": [
        {"researcher_id": "A1", "lab_id": 5, "papel": "responsavel", "responsavel_id": None,
         "publicacoes_em_comum": None, "obras": None, **LAB},
        {"researcher_id": "A2", "lab_id": 5, "papel": "equipe", "responsavel_id": None,
         "publicacoes_em_comum": 6, "obras": None, **LAB},
        _coautor("A3", 2, ["W8", "W9"]),
        *[_coautor(r, 1, [f"W{r}"]) for r in ("A5", "A6", "A7", "A8", "A9", "A10", "A11")],
    ],
    "elos_edge": [
        {"a": "A1", "b": "A2", "tipo": "coautoria", "peso": 6.0, "ultimo_ano": 2024, "obras": ["W1", "W2"]},
        {"a": "A1", "b": "A3", "tipo": "coautoria", "peso": 2.0, "ultimo_ano": 2026, "obras": ["W8", "W9"]},
        *[{"a": "A1", "b": r, "tipo": "coautoria", "peso": 1.0, "ultimo_ano": 2025, "obras": [f"W{r}"]}
          for r in ("A10", "A11", "A5", "A6", "A7", "A8", "A9")],
        {"a": "A2", "b": "A5", "tipo": "afinidade", "peso": 0.4, "ultimo_ano": None, "obras": None},
        {"a": "A3", "b": "A5", "tipo": "afinidade", "peso": 0.6, "ultimo_ano": None, "obras": None},
    ],
    "elos_researcher_topic": [{"researcher_id": "A2", "topic_id": "T1", "n": 3},
                              {"researcher_id": "A3", "topic_id": "T1", "n": 2},
                              {"researcher_id": "A3", "topic_id": "T2", "n": 1}],
    "elos_lab_link": [{"lab_a": 5, "lab_b": 6, "coautorias": 2, "pessoas": ["A3", "A1", "A2"]}],
    "oa_work_author": [{"work_id": "W1", "researcher_id": "A2", "posicao": "first", "correspondente": False},
                       {"work_id": "W8", "researcher_id": "A3", "posicao": "first", "correspondente": False},
                       {"work_id": "WA10", "researcher_id": "A10", "posicao": "first", "correspondente": False},
                       {"work_id": "WA10", "researcher_id": "A11", "posicao": "last", "correspondente": False}],
    "elos_topic": [{"id": t, "nome": t, "subarea": "s", "area": "a", "dominio": "d", "field_id": 1, "grande_area": "1"}
                   for t in ("T1", "T2")],
    "pnipe_laboratory": [{"id": 5, "name": "Laboratório de Fibras", "initials": "LF", "about": None,
                          "institution_cnpj": "1"}],
    "edital_pesquisador": [{"call_id": 1, "researcher_id": "A2", "posicao": 4, "nota": 0.2},
                           {"call_id": 1, "researcher_id": "A3", "posicao": 2, "nota": 0.3}],
}


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    snap = tmp_path_factory.mktemp("snap")
    for name, rows in TABLES.items():
        pq.write_table(pa.Table.from_pylist(rows), snap / f"{name}.parquet")
    (snap / "snapshot.json").write_text(json.dumps({"exported_at": "2026-12-01T00:00:00Z",
                                                    "tables": {n: {} for n in TABLES}}), encoding="utf-8")
    from pipeline.build import SCHEMA, load_snapshot
    db = tmp_path_factory.mktemp("db") / "fomenta.duckdb"
    con = duckdb.connect(str(db))
    con.execute(SCHEMA)
    meta = load_snapshot(con, snap, db.parent / "tabelas")
    con.close()
    con = duckdb.connect()
    con.execute(f"ATTACH '{db.as_posix()}' AS fomenta (READ_ONLY)")
    con.execute("SET search_path = 'memory.main,fomenta.main'")
    for f in (db.parent / "tabelas").glob("*.parquet"):
        con.execute(f"CREATE VIEW {f.stem} AS SELECT * FROM read_parquet('{f.as_posix()}')")
    return db, con, meta


def test_nomes():
    assert compativeis(tokens("Davi Nacaratti"), tokens("Davi Pontes Nacaratti"))
    assert compativeis(tokens("J. G. M. Furtado"), tokens("José Geraldo M. Furtado"))
    assert compativeis(tokens("Sérgio Klippel"), tokens("Sergio Klippel Filho"))
    assert not compativeis(tokens("Maria Clara Silva"), tokens("Maria Eduarda Silva"))
    assert not compativeis(tokens("Davi Nacaratti"), tokens("Daniel Nacaratti"))
    assert not compativeis(tokens("Ana Souza"), tokens("Ana Lima"))


def test_juntou_so_a_mesma_pessoa(base):
    _, con, meta = base
    assert con.execute("SELECT alias, id FROM elos_researcher_alias").fetchall() == [("A3", "A2")]
    assert meta["elos_homonimos"]["ids_juntados"] == 1
    ids = [r[0] for r in con.execute("SELECT id FROM elos_researcher ORDER BY id").fetchall()]
    assert "A3" not in ids and {"A5", "A6", "A7", "A8", "A9", "A10", "A11"} <= set(ids)
    nome, oa, orcid, busca = con.execute(
        "SELECT nome, openalex_ids, orcid, busca FROM elos_researcher WHERE id = 'A2'").fetchone()
    assert nome == "Davi Pontes Nacaratti" and oa == ["A2", "A3"] and orcid == "0000-0002-2996-7317"
    assert "nacaratti" in busca


def test_tabelas_reescritas(base):
    _, con, _ = base
    # o vínculo mais forte (equipe) fica; nada de coautor de si mesmo
    assert con.execute("SELECT papel FROM elos_researcher_lab WHERE researcher_id = 'A2'").fetchall() == [("equipe",)]
    # coautoria com o responsável: as publicações dos dois ids somadas
    peso, ultimo, obras = con.execute(
        "SELECT peso, ultimo_ano, obras FROM elos_edge WHERE a = 'A1' AND b = 'A2' AND tipo = 'coautoria'").fetchone()
    assert peso == 8.0 and ultimo == 2026 and obras == ["W9", "W8", "W2", "W1"]
    assert con.execute("SELECT max(peso) FROM elos_edge WHERE tipo = 'afinidade' AND b = 'A5'").fetchone()[0] == 0.6
    assert con.execute("SELECT count(*) FROM elos_edge WHERE 'A3' IN (a, b)").fetchone()[0] == 0
    assert con.execute("SELECT topic_id, n FROM elos_researcher_topic WHERE researcher_id = 'A2' ORDER BY 1"
                       ).fetchall() == [("T1", 5), ("T2", 1)]
    assert con.execute("SELECT pessoas FROM elos_lab_link").fetchone()[0] == ["A2", "A1"]
    assert con.execute("SELECT work_id FROM oa_work_author WHERE researcher_id = 'A2' ORDER BY 1"
                       ).fetchall() == [("W1",), ("W8",)]
    assert con.execute("SELECT researcher_id, posicao FROM edital_pesquisador").fetchall() == [("A2", 2)]


def test_api_redireciona_id_antigo(base):
    db, _, _ = base
    from fastapi.testclient import TestClient

    from api import index, queries
    queries.DB_PATH = db
    queries._connection.cache_clear()
    queries._search_path.cache_clear()
    c = TestClient(index.app, headers={"Origin": "https://www.fomentabr.org"})
    r = c.get("/v1/elos/pesquisadores/A3/coautores", params={"page": 2}, follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/v1/elos/pesquisadores/A2/coautores?page=2"
    assert c.get("/v1/elos/pesquisadores/A3").json()["id"] == "A2"
    assert c.get("/v1/elos/pesquisadores", params={"q": "nacaratti"}).json()["total"] == 1
