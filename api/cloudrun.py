"""Entrada da API no Google Cloud Run.

Na Vercel, `x-real-ip` vem da própria Vercel e é confiável. No Cloud Run, não: quem chama pode
mandar `x-real-ip` ou `x-forwarded-for` preenchidos para fugir do limite por IP (`api/guard.py`).
O Google acrescenta o IP real de quem conectou no fim do `x-forwarded-for`; este envoltório apaga o
`x-real-ip` recebido e o refaz com essa entrada, contada da direita (`FOMENTA_XFF_HOPS`, padrão 1:
a última). Também comprime as respostas (gzip), que na Vercel a CDN comprimia: um grafo da Sinergia
cai de ~450 KB para ~80 KB. O resto da API não muda.
"""
from __future__ import annotations

import os

from starlette.middleware.gzip import GZipMiddleware

from api.index import app as _index

_app = GZipMiddleware(_index, minimum_size=1024)

HOPS = max(1, int(os.environ.get("FOMENTA_XFF_HOPS", "1")))


def _ip_real(headers: list[tuple[bytes, bytes]]) -> bytes | None:
    xff = [v for k, v in headers if k == b"x-forwarded-for"]
    if not xff:
        return None
    hops = [h.strip() for h in b",".join(xff).split(b",") if h.strip()]
    return hops[-HOPS] if len(hops) >= HOPS else None


async def app(scope, receive, send):
    if scope["type"] == "http":
        headers = [(k, v) for k, v in scope["headers"] if k != b"x-real-ip"]
        ip = _ip_real(headers)
        if ip:
            headers.append((b"x-real-ip", ip))
        scope = {**scope, "headers": headers}
    await _app(scope, receive, send)
