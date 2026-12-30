import threading

import duckdb
from fastapi.testclient import TestClient

from api import forcas, index, queries


def _lab(i, forca, tt, et=()):
    return {"no": {"id": i, "nome": f"Lab {i}", "sigla": None, "instituicao_cnpj": None, "instituicao": None, "uf": "SP",
                   "equipamentos": 0, "forca": forca}, "tt": set(tt), "et": set(et), "em": set(et)}


def test_so_compara_militares(monkeypatch):
    pesos = {b: {t: 1.0 for t in range(20)} for b in ("tt", "et")}
    labs = {1: _lab(1, "marinha", [1, 2, 3, 4]), 2: _lab(2, "exercito", [1, 2, 3, 4]),
            3: _lab(3, "aeronautica", [1, 9, 10]), 4: _lab(4, "marinha", [15])}
    monkeypatch.setattr(forcas, "_dados", (labs, pesos))
    c = TestClient(index.app, headers={"Origin": "https://www.fomentabr.org"})
    url = "/v1/sinergia/laboratorios/1/forcas"
    d = c.get(url).json()
    assert [x["id"] for x in d["items"]] == [2, 3] and d["items"][0]["em_comum"] == 4  # o 4 não tem nada em comum
    assert (d["ligacoes"][0]["a"], d["ligacoes"][0]["b"]) == (2, 3)
    assert [x["id"] for x in c.get(url, params={"forca": "aeronautica"}).json()["items"]] == [3]
    completa = c.get(url, params={"base": "technique", "relacao": "complementarity"}).json()
    assert [(x["id"], x["em_comum"]) for x in completa["items"]] == [(3, 2)]  # o 2 é igual demais para completar
    assert c.get("/v1/sinergia/laboratorios/99/forcas").status_code == 404  # civil
    assert c.get(url, params={"forca": "bombeiros"}).status_code == 422


def test_pedidos_juntos_nao_disputam_a_conexao(tmp_path, monkeypatch):
    banco = tmp_path / "fomenta.duckdb"
    (tmp_path / "tabelas").mkdir()
    with duckdb.connect(str(banco)) as con:
        con.execute("CREATE TABLE a AS SELECT 1 x")
        con.execute(f"COPY a TO '{(tmp_path / 'tabelas' / 'b.parquet').as_posix()}' (FORMAT parquet)")
    monkeypatch.setattr(queries, "DB_PATH", banco)
    erros = []

    def limpa():
        queries._connection.cache_clear()
        queries._search_path.cache_clear()

    for _ in range(15):
        limpa()
        largada = threading.Barrier(8)

        def pede():
            largada.wait()
            try:
                queries.cursor().execute("SELECT * FROM a, b").fetchall()
            except Exception as e:  # noqa: BLE001
                erros.append(repr(e))

        ts = [threading.Thread(target=pede) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    limpa()
    assert not erros
