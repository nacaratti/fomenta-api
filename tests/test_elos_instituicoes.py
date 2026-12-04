"""Regra de vínculo estável e montagem das linhas de `tools/elos_instituicoes.py`."""
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import elos_instituicoes as ei  # noqa: E402

I = "I100"


def autor(aid, anos, obras=20, last=I, orcid=None):
    return {"id": f"https://openalex.org/{aid}", "display_name": f"Pessoa {aid}", "orcid": orcid,
            "works_count": obras, "cited_by_count": 50, "summary_stats": {"h_index": 4},
            "affiliations": [{"institution": {"id": f"https://openalex.org/{I}"}, "years": anos}],
            "last_known_institutions": [{"id": f"https://openalex.org/{last}"}],
            "counts_by_year": [{"year": 2025, "works_count": 3}, {"year": 2018, "works_count": 2}],
            "topics": [{"id": "https://openalex.org/T1", "display_name": "Lasers", "count": 7,
                        "field": {"id": "https://openalex.org/fields/31", "display_name": "Physics"},
                        "subfield": {"display_name": "Optics"}, "domain": {"display_name": "Physical Sciences"}}]}


def test_regra():
    assert ei.vinculo_estavel(autor("A1", [2019, 2020, 2021, 2023, 2025]), I)
    assert not ei.vinculo_estavel(autor("A2", [2022, 2023, 2024, 2025]), I)  # 4 anos: aluno de doutorado
    assert not ei.vinculo_estavel(autor("A3", [2017, 2018, 2019, 2020, 2021, 2022, 2023]), I)  # parou antes de 2024
    assert not ei.vinculo_estavel(autor("A4", [2019, 2020, 2021, 2022, 2025], last="I999"), I)  # mudou de instituição
    assert not ei.vinculo_estavel(autor("A5", [2019, 2020, 2021, 2022, 2025], obras=4), I)


def test_novas_linhas(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "CACHE", tmp_path)
    anos = [2019, 2020, 2021, 2022, 2024]
    pessoas = [autor("A1", anos), autor("A2", anos), autor("A3", anos, orcid="https://orcid.org/0000-0001"),
               autor("A4", [2024, 2025])]
    (tmp_path / f"{I}.json.gz").write_bytes(gzip.compress(json.dumps(pessoas).encode()))
    insts = {I: {"cnpj": "123", "nome": "Universidade X", "sigla": "UX", "labs": 3}}
    novas, cnpj, temas, topicos = ei.novas_linhas(insts, existentes={"A2"}, fora_ids=set(),
                                                   fora_orcids={"0000-0001"}, area_de_campo={31: "1"})
    assert list(novas) == ["A1"]  # A2 já estava, A3 pediu remoção (ORCID), A4 não tem vínculo estável
    assert cnpj == {"A2": "123"}
    n = novas["A1"]
    assert (n["origem"], n["inst_cnpj"], n["instituicao_sigla"], n["grandes_areas"]) == ("instituicao", "123", "UX", ["1"])
    assert (n["desde_2019"], n["ultimo_ano"], n["h_index"]) == (3, 2025, 4)
    assert temas == [{"researcher_id": "A1", "topic_id": "T1", "n": 7}]
    assert topicos["T1"]["grande_area"] == "1" and topicos["T1"]["subarea"] == "Optics"
