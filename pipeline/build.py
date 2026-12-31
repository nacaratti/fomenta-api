"""Build dos dados: fontes oficiais -> build/fomenta.duckdb + Parquet + JSON estático + manifesto.

    python -m pipeline.build                 # baixa FINEP e CAPES e monta tudo
    python -m pipeline.build --no-download   # usa os arquivos já baixados em build/cache

Saída em `build/`:
- `fomenta.duckdb`: o banco que a API lê (somente leitura).
- `tabelas/*.parquet`: Elos e publicações, que a API lê como views ao lado do banco.
- `parquet/*.parquet`: as mesmas tabelas para download e análise.
- `static/v1/...`: respostas prontas das rotas fixas da API (servidas pela CDN).
- `manifest.json`: posição de cada fonte, contagens, totais e sha256 dos arquivos.

Validações: cada fonte precisa trazer um mínimo de registros e totais positivos;
se não, o build falha antes de gerar a saída (o deploy anterior continua no ar).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from pipeline import homonimos
from pipeline.common import AWARD_FIELDS, SourceData
from pipeline.matching import REF_DIR, InstitutionMatcher
from pipeline.sources import capes, cnpq, finep
from pipeline.summary import build_summary

log = logging.getLogger("build")
ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
# Mínimo de awards por fonte para o build ser aceito (protege contra planilha vazia/formato novo).
MIN_AWARDS = {"finep": 10_000, "capes": 30_000, "cnpq": 40_000}
# O banco vai num commit da branch `deploy`: o GitHub recusa arquivo acima de 100 MB.
MAX_DB_BYTES = 95 * 1024 * 1024
MAX_FUNCTION_DATA_BYTES = 190 * 1024 * 1024

SCHEMA = """
CREATE TABLE funding_source (
    id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, source_urls JSON, notes VARCHAR,
    data_as_of DATE, imported_at TIMESTAMP, sort_order INTEGER, summary JSON, stats JSON);
CREATE TABLE institution (cnpj VARCHAR PRIMARY KEY, name VARCHAR, initials VARCHAR, uf VARCHAR, city VARCHAR);
CREATE TABLE funding_award (
    id INTEGER PRIMARY KEY, source_id VARCHAR NOT NULL, source_key VARCHAR NOT NULL, ref VARCHAR, title VARCHAR,
    instrument VARCHAR, program VARCHAR, proponent_cnpj VARCHAR, proponent_name VARCHAR, executor_cnpj VARCHAR,
    executor_name VARCHAR, city VARCHAR, uf VARCHAR, signing_date DATE, end_date DATE,
    approved_value DOUBLE, paid_value DOUBLE, released_value DOUBLE, status VARCHAR, extra JSON);
CREATE TABLE funding_disbursement (
    award_id INTEGER NOT NULL, paid_on DATE, value DOUBLE, parcel_number INTEGER, release_number INTEGER);
CREATE TABLE funding_award_institution (
    award_id INTEGER NOT NULL, institution_cnpj VARCHAR NOT NULL, role VARCHAR NOT NULL, match_method VARCHAR NOT NULL);
"""


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat() + ("Z" if o.tzinfo is None else "")
    if isinstance(o, date):
        return o.isoformat()
    raise TypeError(type(o))


def _dump(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, default=_json_default, separators=(",", ":")),
                    encoding="utf-8")


def _insert(con: duckdb.DuckDBPyConnection, table: str, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    t = pa.Table.from_pylist(rows)
    con.register("_rows", t)
    cols = ", ".join(t.column_names)
    con.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM _rows")
    con.unregister("_rows")


def _fetch(name: str, fn, directory: Path, required: str) -> str | None:
    """Baixa uma fonte. Se falhar e houver arquivos da última coleta boa em `directory`
    (no GitHub Actions eles vêm da Release `fontes-<nome>`), segue com eles e devolve o
    erro — a data de posição sai dos próprios arquivos, então a API mostra a idade real."""
    try:
        fn(directory)
        return None
    except Exception as e:  # noqa: BLE001 — qualquer falha de rede/servidor da fonte
        if not any(directory.glob(required)):
            raise
        msg = f"{type(e).__name__}: {str(e)[:200]}"
        log.warning("%s: download falhou (%s); usando os arquivos da última coleta", name, msg)
        return msg


def load_sources(cache: Path, download: bool, only: set[str]) -> list[SourceData]:
    out = []
    if "finep" in only:
        err = _fetch("finep", finep.download, cache / "finep", "Liberacao.xlsx") if download else None
        out.append(finep.parse(cache / "finep"))
        if err:
            out[-1].stats["download_falhou"] = err
    if "capes" in only:
        err = _fetch("capes", capes.download, cache / "capes", "*.csv") if download else None
        out.append(capes.parse(cache / "capes"))
        if err:
            out[-1].stats["download_falhou"] = err
    if "cnpq" in only:
        out.append(cnpq.parse())
    return out


# Tabelas grandes (Elos e publicações) vão para `tabelas/<nome>.parquet` em vez do banco: em
# Parquet zstd ocupam menos da metade do DuckDB, e a função da Vercel tem teto de 225 MB. A API
# as lê como views (`api/queries.py`), pelo nome simples, inclusive em JOIN.
PARQUET_PREFIXES = ("elos_", "oa_")
# Outras tabelas em Parquet, com a coluna pela qual a API as busca. Os grafos da sinergia têm
# listas grandes (nós, arestas, comunidades): ~28 MB no banco contra ~6,5 MB em Parquet. Gravados
# em ordem da chave e em blocos pequenos, a leitura de um grafo pula os blocos dos outros (um
# grafo típico em ~6 ms, o maior em ~18 ms; no banco, ~2 ms).
PARQUET_TABLES = {"synergy_graph": "key"}
PARQUET_SORTED_ROW_GROUP = 512


def load_snapshot(con: duckdb.DuckDBPyConnection, snapshot: Path, tabelas: Path | None = None) -> dict[str, Any]:
    """Tabelas da plataforma (editais, congressos, PNIPE, sinergia, Elos) a partir do retrato
    exportado do Supabase (`tools/export_supabase_snapshot.py`, Release `snapshot-plataforma`).
    Com `tabelas`, as de `PARQUET_PREFIXES` e `PARQUET_TABLES` são gravadas lá em Parquet em vez de
    no banco. Os ids de pesquisador que o OpenAlex dividiu em mais de um são juntados aqui
    (`pipeline/homonimos.py`), em todas as tabelas que os guardam."""
    meta_path = snapshot / "snapshot.json"
    if not meta_path.exists():
        raise SystemExit(f"Retrato da plataforma não encontrado em {snapshot} (snapshot.json)")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    # Busca sem acento e sem caixa, pré-calculada na criação (um UPDATE depois deixaria
    # blocos mortos no arquivo, que precisa ficar abaixo de 100 MB para ir à branch deploy).
    busca = {
        "edital": "concat_ws(' ', title, description_summary)",
        "congresso": "concat_ws(' ', title, acronym, location)",
        "pnipe_institution": "concat_ws(' ', social_reason, initials, city)",
        "pnipe_laboratory": "concat_ws(' ', name, initials, about)",
        "pnipe_equipment": "concat_ws(' ', name, initials, brand, model)",
        "elos_researcher": "concat_ws(' ', nome, instituicao_nome, instituicao_sigla)",
        "oa_work": "titulo",
    }
    if tabelas:
        tabelas.mkdir(parents=True, exist_ok=True)
        for old in tabelas.glob("*.parquet"):
            old.unlink()
    alias, nomes = homonimos.find_aliases(con, snapshot) if "elos_researcher" in meta["tables"] else ({}, {})
    homonimos.register(con, alias, nomes)
    for name in meta["tables"]:
        path = (snapshot / f"{name}.parquet").as_posix()
        extra = f", lower(strip_accents({busca[name]})) AS busca" if name in busca else ""
        src = (homonimos.remap_sql(con, name, path) if alias else None) or f"SELECT * FROM read_parquet('{path}')"
        select = f"SELECT *{extra} FROM ({src})"
        if tabelas and name in PARQUET_TABLES:
            con.execute(f"COPY ({select} ORDER BY {PARQUET_TABLES[name]}) TO "
                        f"'{(tabelas / f'{name}.parquet').as_posix()}' (FORMAT parquet, COMPRESSION zstd, "
                        f"COMPRESSION_LEVEL 9, ROW_GROUP_SIZE {PARQUET_SORTED_ROW_GROUP})")
        elif tabelas and name.startswith(PARQUET_PREFIXES):
            con.execute(f"COPY ({select}) TO '{(tabelas / f'{name}.parquet').as_posix()}' "
                        "(FORMAT parquet, COMPRESSION zstd, COMPRESSION_LEVEL 9)")
        else:
            con.execute(f"CREATE TABLE {name} AS {select}")
    if "elos_researcher" in meta["tables"]:
        # id antigo -> id que ficou, para a API redirecionar quem guardou o antigo
        select = "SELECT old AS alias, new AS id FROM _alias ORDER BY old"
        if tabelas:
            con.execute(f"COPY ({select}) TO '{(tabelas / 'elos_researcher_alias.parquet').as_posix()}' "
                        "(FORMAT parquet, COMPRESSION zstd)")
        else:
            con.execute(f"CREATE TABLE elos_researcher_alias AS {select}")
        meta = {**meta, "elos_homonimos": homonimos.resumo(alias)}
    con.execute("DROP TABLE IF EXISTS _alias; DROP TABLE IF EXISTS _alias_nome")
    indicadores_extras(con, set(meta["tables"]), tabelas)
    log.info("plataforma: %d tabelas do retrato de %s", len(meta["tables"]), meta["exported_at"])
    return meta


EXTRAS_TOP = 5


def indicadores_extras(con: duckdb.DuckDBPyConnection, tables: set[str], tabelas: Path | None) -> None:
    """ODS e financiadores mais frequentes nas publicações de cada laboratório e instituição, prontos no banco
    (`ind_extra`). Na hora do pedido, a rota de indicadores varria as tabelas de publicações em Parquet: ~1 s de
    CPU por chamada, que o painel de laboratório repete a cada abertura."""
    need = {"ind_laboratorio", "ind_instituicao", "oa_work_author", "oa_work_sdg", "oa_work_funder", "oa_funder",
            "elos_researcher_lab", "elos_researcher"}
    if not need <= tables:
        return

    def ref(name: str) -> str:
        f = tabelas / f"{name}.parquet" if tabelas else None
        return f"read_parquet('{f.as_posix()}')" if f and f.exists() else name

    # (tipo, chave, obra) distintos: as mesmas publicações que a rota usava, `rl.papel <> 'coautor'` no
    # laboratório e `r.origem <> 'coautor'` na instituição
    obras = (f"SELECT DISTINCT 'laboratorio' AS tipo, CAST(rl.lab_id AS VARCHAR) AS chave, a.work_id "
             f"FROM {ref('oa_work_author')} a JOIN {ref('elos_researcher_lab')} rl ON rl.researcher_id = a.researcher_id "
             f"WHERE rl.papel <> 'coautor' "
             f"UNION ALL SELECT DISTINCT 'instituicao', r.inst_cnpj, a.work_id "
             f"FROM {ref('oa_work_author')} a JOIN {ref('elos_researcher')} r ON r.id = a.researcher_id "
             f"WHERE r.origem <> 'coautor' AND r.inst_cnpj IS NOT NULL")
    con.execute(f"""
        CREATE TABLE ind_extra AS
        WITH obras AS ({obras}),
        ods AS (
            SELECT o.tipo, o.chave, 'ods' AS lista, CAST(s.ods_id AS VARCHAR) AS id, s.ods AS nome, count(*) AS n
            FROM obras o JOIN {ref('oa_work_sdg')} s ON s.work_id = o.work_id GROUP BY ALL),
        fin AS (
            SELECT o.tipo, o.chave, 'financiadores' AS lista, CAST(f.id AS VARCHAR) AS id, f.nome, count(*) AS n
            FROM obras o JOIN {ref('oa_work_funder')} x ON x.work_id = o.work_id
            JOIN {ref('oa_funder')} f ON f.id = x.funder_id GROUP BY ALL)
        SELECT tipo, chave, lista, id, nome, n, pos FROM (
            SELECT *, row_number() OVER (PARTITION BY tipo, chave, lista ORDER BY n DESC, id) AS pos
            FROM (SELECT * FROM ods UNION ALL SELECT * FROM fin))
        WHERE pos <= {EXTRAS_TOP} ORDER BY tipo, chave, lista, pos""")
    log.info("indicadores: %d linhas de ODS e financiadores pré-calculadas",
             con.execute("SELECT count(*) FROM ind_extra").fetchone()[0])


def validate(src: SourceData, released: float, approved: float) -> list[str]:
    errors = []
    if len(src.awards) < MIN_AWARDS.get(src.id, 1):
        errors.append(f"{src.id}: só {len(src.awards)} registros (mínimo {MIN_AWARDS.get(src.id)})")
    if released <= 0 or approved <= 0:
        errors.append(f"{src.id}: totais zerados (aprovado {approved}, pago {released})")
    if not src.as_of:
        errors.append(f"{src.id}: sem data de posição")
    return errors


def build(out: Path, cache: Path, download: bool, only: set[str], snapshot: Path | None) -> dict[str, Any]:
    sources = load_sources(cache, download, only)
    tmp = out / "fomenta.duckdb.tmp"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.unlink(missing_ok=True)
    con = duckdb.connect(str(tmp))
    con.execute(SCHEMA)
    con.execute(
        "INSERT INTO institution SELECT cnpj, social_reason, nullif(initials, ''), nullif(state, ''), nullif(city, '') "
        "FROM read_csv(?, header=true, all_varchar=true)", [str(REF_DIR / "pnipe_institutions.csv")])
    matcher = InstitutionMatcher.from_ref()
    # UTC sem fuso no banco (TIMESTAMPTZ exigiria pytz na API); o manifesto leva o "Z".
    imported_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    manifest_sources, errors, next_id = [], [], 1

    for src in sources:
        ids = {}
        released_by_key: dict[str, float] = {}
        for d in src.disbursements:
            released_by_key[d["source_key"]] = released_by_key.get(d["source_key"], 0.0) + (d["value"] or 0.0)
        awards, links, methods = [], [], {}
        for key, a in src.awards.items():
            ids[key] = next_id
            row = {f: a.get(f) for f in AWARD_FIELDS}
            row["extra"] = json.dumps(a["extra"], ensure_ascii=False) if a.get("extra") else None
            awards.append({"id": next_id, "source_id": src.id, **row,
                           "released_value": round(released_by_key.get(key, 0.0), 2)})
            seen = set()
            for cnpj, role, method in matcher.links_for(a, src.link_mode):
                if (cnpj, role) not in seen:
                    seen.add((cnpj, role))
                    links.append({"award_id": next_id, "institution_cnpj": cnpj, "role": role, "match_method": method})
                    methods[method] = methods.get(method, 0) + 1
            next_id += 1
        disb = [{"award_id": ids[d["source_key"]], "paid_on": d["paid_on"], "value": d["value"],
                 "parcel_number": d["parcel_number"], "release_number": d["release_number"]} for d in src.disbursements]
        _insert(con, "funding_award", awards)
        _insert(con, "funding_disbursement", disb)
        _insert(con, "funding_award_institution", links)

        stats = {**src.stats, "registros": len(awards), "pagamentos": len(disb), "vinculos": len(links),
                 "metodos_de_casamento": methods}
        con.execute("INSERT INTO funding_source VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    [src.id, src.name, json.dumps(src.urls), src.notes, src.as_of, imported_at, src.sort_order,
                     json.dumps(stats, ensure_ascii=False)])
        summary = build_summary(con, src.id)
        con.execute("UPDATE funding_source SET summary = ? WHERE id = ?",
                    [json.dumps(summary, ensure_ascii=False, default=_json_default), src.id])
        k = summary["kpis"]
        errors += validate(src, k["released_total"], k["approved_total"])
        manifest_sources.append({"id": src.id, "name": src.name, "data_as_of": src.as_of, **k, "stats": stats})
        log.info("%s: %d registros, aprovado R$ %.2f, pago R$ %.2f, %d vínculos %s",
                 src.id, len(awards), k["approved_total"], k["released_total"], len(links), methods)

    if errors:
        con.close()
        tmp.unlink(missing_ok=True)
        raise SystemExit("Build recusado:\n- " + "\n- ".join(errors))

    # Agregado por instituição × financiador × ano (rota /v1/instituicoes/{cnpj}/investimentos).
    con.execute("""
        CREATE TABLE inst_funder_year AS
        SELECT l.institution_cnpj, a.source_id, year(a.signing_date) AS year, count(*) AS projects,
               round(sum(a.approved_value), 2) AS approved, round(sum(a.released_value), 2) AS released
        FROM funding_award a JOIN funding_award_institution l ON l.award_id = a.id
        GROUP BY ALL ORDER BY 1, 2, 3""")
    platform = None
    if snapshot:
        platform = load_snapshot(con, snapshot, out / "tabelas")
    con.execute("CHECKPOINT")

    # Limpa só os arquivos (apagar a pasta falha às vezes no Windows, com OneDrive sincronizando).
    (out / "parquet").mkdir(parents=True, exist_ok=True)
    for old in (out / "parquet").glob("*.parquet"):
        old.unlink()
    for t in ("funding_source", "institution", "funding_award", "funding_disbursement",
              "funding_award_institution", "inst_funder_year"):
        con.execute(f"COPY {t} TO '{(out / 'parquet' / f'{t}.parquet').as_posix()}' (FORMAT parquet, COMPRESSION zstd)")

    funders = con.execute(
        "SELECT id, name, notes, data_as_of, imported_at, summary, source_urls FROM funding_source ORDER BY sort_order"
    ).fetchall()
    con.close()
    tabelas = sorted((out / "tabelas").glob("*.parquet")) if snapshot else []
    for f in [tmp, *tabelas]:
        if f.stat().st_size > MAX_DB_BYTES:
            size = f.stat().st_size / 1e6
            tmp.unlink(missing_ok=True)
            raise SystemExit(f"Build recusado: {f.name} com {size:.1f} MB passa do teto de 95 MB "
                             "(o GitHub recusa arquivos acima de 100 MB na branch deploy).")
    # Somados ao Python, os dados precisam caber no teto de 225 MB da função na Vercel.
    total = sum(f.stat().st_size for f in [tmp, *tabelas])
    if total > MAX_FUNCTION_DATA_BYTES:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"Build recusado: dados da função somam {total / 1e6:.1f} MB "
                         f"(teto de {MAX_FUNCTION_DATA_BYTES / 1e6:.0f} MB; a Vercel aceita 225 MB com as dependências).")
    for old in out.glob("*.duckdb"):  # inclui elos/obras/palavras.duckdb de builds anteriores
        old.unlink()
    tmp.rename(out / "fomenta.duckdb")
    dbs = [out / "fomenta.duckdb", *tabelas]

    static = out / "static" / "v1"
    shutil.rmtree(static, ignore_errors=True)
    listing = []
    for fid, name, notes, as_of, imp, summary, urls in funders:
        s = json.loads(summary)
        listing.append({"id": fid, "name": name, "notes": notes, "data_as_of": as_of, "imported_at": imp,
                        "kpis": s["kpis"]})
        _dump(static / "investimentos" / "financiadores" / f"{fid}.json",
              {"id": fid, "name": name, "sources": json.loads(urls), "notes": notes, "data_as_of": as_of,
               "imported_at": imp, **s})
    _dump(static / "investimentos" / "financiadores.json", {"items": listing})

    files = []
    for p in sorted([*dbs, *(out / "parquet").glob("*.parquet")]):
        files.append({"path": p.relative_to(out).as_posix(), "bytes": p.stat().st_size,
                      "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    manifest = {"schema_version": SCHEMA_VERSION, "built_at": imported_at, "sources": manifest_sources,
                "plataforma": platform, "files": files}
    _dump(out / "manifest.json", manifest)
    _dump(static / "meta.json", manifest)
    return manifest


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=ROOT / "build")
    p.add_argument("--cache", type=Path, default=ROOT / "build" / "cache")
    p.add_argument("--no-download", action="store_true", help="usar os arquivos já em --cache")
    p.add_argument("--only", default="finep,capes,cnpq", help="fontes, separadas por vírgula")
    p.add_argument("--snapshot", type=Path, default=ROOT / "build" / "snapshot",
                   help="retrato da plataforma (Parquet + snapshot.json)")
    p.add_argument("--sem-plataforma", action="store_true", help="só investimentos, sem o retrato")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    m = build(args.out, args.cache, not args.no_download, set(args.only.split(",")),
              None if args.sem_plataforma else args.snapshot)
    for s in m["sources"]:
        print(f"{s['id']:6s} posição {s['data_as_of']}  registros {s['projects']:>6}  "
              f"aprovado R$ {s['approved_total']:>18,.2f}  pago R$ {s['released_total']:>18,.2f}")
    for f in m["files"]:
        print(f"{f['bytes'] / 1e6:8.2f} MB  {f['path']}")


if __name__ == "__main__":
    sys.exit(main())
