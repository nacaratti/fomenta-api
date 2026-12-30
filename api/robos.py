"""Robôs de coleta barrados na entrada, antes de qualquer consulta ao banco.

A mesma lista do firewall do site (Vercel). Vale o nome com que o robô se apresenta (`User-Agent`); quem
esconde o nome cai na exigência de chave (`api/guard.py`). Buscadores (Googlebot) e assistentes que abrem
uma página a pedido de alguém (ChatGPT-User, Claude-User) não entram na lista. O `robots.txt` continua legível.
"""
from __future__ import annotations

import re

ROBOS = ("ExaSearchBot", "meta-externalagent", "GPTBot", "CCBot", "Bytespider", "Amazonbot")
_PADRAO = re.compile("|".join(map(re.escape, ROBOS)).encode(), re.IGNORECASE)
_CORPO = '{"detail":"Coleta automática não permitida. Para usar os dados, peça uma chave ao Fomenta BR."}'.encode()


class BarraRobos:
    def __init__(self, app) -> None:  # noqa: ANN001
        self.app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] == "http" and scope["path"] != "/robots.txt":
            agente = b" ".join(v for k, v in scope["headers"] if k == b"user-agent")
            if _PADRAO.search(agente):
                await send({"type": "http.response.start", "status": 403, "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(_CORPO)).encode()),
                    (b"cache-control", b"private, no-store")]})
                await send({"type": "http.response.body", "body": _CORPO})
                return
        await self.app(scope, receive, send)
