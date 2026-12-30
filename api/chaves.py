"""A lista de chaves criada no dashboard: `chaves.json`, na branch `chaves` deste repositório.

Criar ou cancelar uma chave não exige publicar a API: cada instância relê o arquivo a cada minuto, e só
quando chega um pedido com chave (o site não usa chave e não espera por isso). O arquivo é público e traz só
o SHA-256, o plano e a validade; o GitHub guarda cada versão por 5 minutos. Se a leitura falhar, vale a
última lista lida.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from typing import Any

log = logging.getLogger("fomenta.chaves")

#: `FOMENTA_CHAVES_URL` vazia desliga a leitura (testes)
URL = "https://raw.githubusercontent.com/nacaratti/fomenta-api/chaves/chaves.json"
VALE_S = 60
APOS_FALHA_S = 15
ESPERA_S = 3


class ListaIndisponivel(RuntimeError):
    """Nenhuma lista foi lida ainda: não dá para dizer se a chave existe."""


class Lista:
    def __init__(self) -> None:
        self._trava = threading.Lock()
        self.limpa()

    def limpa(self) -> None:
        self._dados: dict[str, Any] | None = None
        self._ate = 0.0

    def _le(self, url: str) -> dict[str, Any]:
        with urllib.request.urlopen(url, timeout=ESPERA_S) as r:
            d = json.loads(r.read())
        if not isinstance(d, dict):
            raise ValueError("a lista não é um objeto")
        return d

    def pega(self, hash_: str) -> dict[str, Any] | None:
        url = os.environ.get("FOMENTA_CHAVES_URL", URL)
        if not url:
            return None
        with self._trava:
            if time.monotonic() >= self._ate:
                try:
                    self._dados = self._le(url)
                    self._ate = time.monotonic() + VALE_S
                except Exception as e:  # noqa: BLE001 - qualquer falha mantém a última lista
                    log.warning("Lista de chaves não lida (%s).", e)
                    self._ate = time.monotonic() + APOS_FALHA_S
            if self._dados is None:
                raise ListaIndisponivel
            return self._dados.get(hash_)


lista = Lista()
