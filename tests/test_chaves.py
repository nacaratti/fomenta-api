"""A lista de chaves do dashboard, lida pela API sem publicar versão nova."""
import json

import pytest

from tests.conftest import EDITAIS_KEY
from tests.test_plataforma import make_client

CHAVE = "fmt_criada_no_dashboard"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    return make_client(tmp_path_factory)


@pytest.fixture
def arquivo(tmp_path, monkeypatch):
    from api.chaves import lista
    p = tmp_path / "chaves.json"
    p.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FOMENTA_CHAVES_URL", p.as_uri())
    lista.limpa()
    yield p
    lista.limpa()


def grava(p, dados):
    p.write_text(json.dumps(dados), encoding="utf-8")


def vence():
    """Passou o minuto: a próxima consulta relê o arquivo."""
    from api.chaves import lista
    lista._ate = 0.0


def pede(client, chave=CHAVE, rota="/v1/laboratorios"):
    # origem vazia: não é o site
    return client.get(rota, headers={"Origin": "", "Authorization": f"Bearer {chave}"})


def test_criar_vencer_e_cancelar(client, arquivo):
    from api.planos import key_hash
    assert pede(client).status_code == 401
    grava(arquivo, {key_hash(CHAVE): {"plano": "gratuito"}})
    assert pede(client).status_code == 401  # ainda na lista antiga
    vence()
    r = pede(client)
    assert r.status_code == 200 and r.headers["x-plano"] == "gratuito"
    assert pede(client, rota="/v1/editais").status_code == 403
    assert pede(client, "fmt_outra").status_code == 401
    grava(arquivo, {key_hash(CHAVE): {"plano": "gratuito", "expira": "2020-01-01"}})
    vence()
    assert "expirada" in pede(client).json()["detail"]
    grava(arquivo, {})
    vence()
    assert pede(client).status_code == 401


def test_lista_fora_do_ar(client, arquivo):
    from api.planos import key_hash
    arquivo.unlink()
    r = pede(client)
    assert r.status_code == 503 and r.headers["retry-after"]
    assert client.get("/v1/laboratorios").status_code == 200  # o site não depende da lista
    assert pede(client, EDITAIS_KEY).status_code == 200  # nem as chaves da variável de ambiente
    grava(arquivo, {key_hash(CHAVE): {"plano": "gratuito"}})
    vence()
    assert pede(client).status_code == 200
    arquivo.write_text("quebrado", encoding="utf-8")
    vence()
    assert pede(client).status_code == 200  # vale a última lista lida


def test_entrada_estranha_nao_libera(client, arquivo):
    from api.planos import key_hash
    for v in ("gratuito", {"plano": "inexistente"}, None):
        grava(arquivo, {key_hash(CHAVE): v})
        vence()
        assert pede(client).status_code == 401


def test_navegador_sem_chave_vai_para_a_pagina_que_explica(client):
    html = {"Origin": "", "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    r = client.get("/v1/laboratorios", headers=html, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://www.fomentabr.org/api"
    assert "no-store" in r.headers["cache-control"]
    # programa, chave errada e MCP continuam com o erro em JSON; o que é aberto continua abrindo
    assert client.get("/v1/laboratorios", headers={"Origin": "", "Accept": "*/*"}).status_code == 401
    assert client.get("/v1/laboratorios", headers={**html, "X-API-Key": "errada"}, follow_redirects=False).status_code == 401
    assert client.post("/mcp", headers=html, json={}, follow_redirects=False).status_code == 401
    assert client.get("/v1/planos", headers=html, follow_redirects=False).status_code == 200
