"""
load_data.py — Carrega os JSONs normalizados no SQL Server.

Uso:
    python load_data.py [--estado ES] [--batch 5000] [--permitir-remocao-em-massa]

Chave natural: (estado, matrícula, ano, mês, folha). Cada arquivo normalizado é o retrato completo do
tribunal, e a carga o sincroniza com o banco por MERGE (objetivo e do TCC 2):
    folha nova                     → inserida
    folha existente com valor novo → atualizada (a versão anterior vai para o histórico temporal)
    folha que sumiu da normalização → removida (também preservada no histórico)
    folha idêntica                  → inalterada
Recargas, portanto, não duplicam registros nem exigem esvaziar a tabela. Cada execução ganha uma linha
em dbo.dim_carga com as contagens e o commit do código; as ocorrências vão para logs/carga_*.jsonl.

Ao fim, sincroniza a padronização de cargos (objetivo f) a partir de referencia/cargos_padronizados.csv;
cargo carregado que não está no arquivo gera o aviso cargo_fora_da_padronizacao.

Proteção: se a normalização vier incompleta (ex.: arquivos brutos ausentes), a sincronização removeria
folhas válidas. Acima de LIMITE_REMOCAO das folhas do tribunal, a carga daquele tribunal é recusada,
salvo com --permitir-remocao-em-massa.

Conexão configurada em settings.py (arquivo .env / variáveis DB_SERVER, DB_NAME,
DB_USER, DB_PASSWORD; DB_USER vazio usa autenticação do Windows).
"""

import csv
import json
import argparse
import subprocess
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Optional

import pyodbc

from registro_descartes import RegistroDescartes
from settings import get_database_settings

NORMALIZED_DIR = Path(__file__).parent / "Dados_Normalizados"
CARGOS_PADRONIZADOS = Path(__file__).parent / "referencia" / "cargos_padronizados.csv"
LIMITE_REMOCAO = 0.05

COLUNAS = ("estado_id", "cargo_id", "matricula", "nome", "lotacao", "situacao", "mes", "ano", "folha",
           "tipo_folha", "folha_origem", "salario_base", "beneficios", "descontos", "carga_id")
CHAVE = ("estado_id", "matricula", "ano", "mes", "folha")
COMPARADAS = [c for c in COLUNAS if c not in CHAVE and c != "carga_id"]
# Tipos declarados para o envio em lote: o driver ODBC não descreve parâmetros de tabela #temporária
# e, sem isso, infere o tipo pela primeira linha (um NULL vira texto e quebra as linhas seguintes).
TIPOS = [(pyodbc.SQL_INTEGER, 0, 0), (pyodbc.SQL_INTEGER, 0, 0), (pyodbc.SQL_VARCHAR, 30, 0),
         (pyodbc.SQL_WVARCHAR, 200, 0), (pyodbc.SQL_WVARCHAR, 200, 0), (pyodbc.SQL_VARCHAR, 50, 0),
         (pyodbc.SQL_INTEGER, 0, 0), (pyodbc.SQL_INTEGER, 0, 0), (pyodbc.SQL_VARCHAR, 80, 0),
         (pyodbc.SQL_VARCHAR, 30, 0), (pyodbc.SQL_WVARCHAR, 200, 0), (pyodbc.SQL_DECIMAL, 14, 2),
         (pyodbc.SQL_DECIMAL, 14, 2), (pyodbc.SQL_DECIMAL, 14, 2), (pyodbc.SQL_INTEGER, 0, 0)]


def get_connection() -> pyodbc.Connection:
    return pyodbc.connect(get_database_settings().connection_string(), autocommit=False)


def get_estado_map(cur: pyodbc.Cursor) -> dict[str, int]:
    cur.execute("SELECT sigla, estado_id FROM dbo.dim_estado")
    return {row[0]: row[1] for row in cur.fetchall()}


def upsert_cargos(cur: pyodbc.Cursor, descricoes: set[str]) -> dict[str, int]:
    if not descricoes:
        return {}

    existing: dict[str, int] = {}
    cur.execute("SELECT descricao, cargo_id FROM dbo.dim_cargo")
    for row in cur.fetchall():
        existing[row[0]] = row[1]

    novos = [d for d in descricoes if d not in existing]
    if novos:
        cur.executemany(
            "INSERT INTO dbo.dim_cargo (descricao) VALUES (?)",
            [(d,) for d in novos],
        )
        cur.connection.commit()
        cur.execute("SELECT descricao, cargo_id FROM dbo.dim_cargo")
        existing = {row[0]: row[1] for row in cur.fetchall()}

    return existing


def _decimal(valor) -> Decimal:
    return Decimal(f"{float(valor or 0):.2f}")


def _commit_git() -> Optional[str]:
    """Commit do código que gerou a carga; '+alteracoes' quando há mudanças não commitadas."""
    raiz = Path(__file__).parent
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=raiz, capture_output=True,
                                text=True, check=True).stdout.strip()
        sujo = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=raiz,
                              capture_output=True, text=True, check=True).stdout.strip()
        return commit + ("+alteracoes" if sujo else "")
    except (OSError, subprocess.CalledProcessError):
        return None


class Carga:
    """Uma execução de load_data.py: a linha em dbo.dim_carga e as contagens acumuladas."""

    def __init__(self, conn: pyodbc.Connection, estados: str):
        self.conn = conn
        self.contagens = Counter()
        cur = conn.cursor()
        cur.execute("INSERT INTO dbo.dim_carga (commit_git, estados) OUTPUT INSERTED.carga_id VALUES (?, ?)",
                    _commit_git(), estados)
        self.carga_id = cur.fetchone()[0]
        conn.commit()

    def finalizar(self, com_erros: bool) -> None:
        cur = self.conn.cursor()
        cur.execute(
            "UPDATE dbo.dim_carga SET fim = SYSDATETIME(), inseridas = ?, atualizadas = ?, removidas = ?, "
            "inalteradas = ?, situacao = ? WHERE carga_id = ?",
            self.contagens["inseridas"], self.contagens["atualizadas"], self.contagens["removidas"],
            self.contagens["inalteradas"], "COM_ERROS" if com_erros else "CONCLUIDA", self.carga_id)
        self.conn.commit()


# A comparação por EXCEPT trata NULL como igual a NULL; com "<>" uma lotação NULL nunca contaria
# como inalterada e toda recarga geraria versões falsas no histórico.
_MERGE = f"""
SET NOCOUNT ON;
DECLARE @acoes TABLE (acao NVARCHAR(10));
MERGE dbo.fato_remuneracao WITH (HOLDLOCK) AS t
USING #carga AS s
   ON {" AND ".join(f"t.{c} = s.{c}" for c in CHAVE)}
WHEN MATCHED AND EXISTS (SELECT {", ".join(f"s.{c}" for c in COMPARADAS)}
                         EXCEPT
                         SELECT {", ".join(f"t.{c}" for c in COMPARADAS)}) THEN
    UPDATE SET {", ".join(f"{c} = s.{c}" for c in COMPARADAS)}, carga_id = s.carga_id, data_carga = SYSDATETIME()
WHEN NOT MATCHED BY TARGET THEN
    INSERT ({", ".join(COLUNAS)}) VALUES ({", ".join(f"s.{c}" for c in COLUNAS)})
WHEN NOT MATCHED BY SOURCE AND t.estado_id = ? THEN
    DELETE
OUTPUT $action INTO @acoes;
SELECT acao, COUNT(*) FROM @acoes GROUP BY acao;
"""

# Tabela #temporária nasce com a collation do tempdb; DATABASE_DEFAULT a alinha à do banco para o MERGE.
_TABELA_CARGA = """
CREATE TABLE #carga (
    estado_id TINYINT, cargo_id INT, matricula VARCHAR(30) COLLATE DATABASE_DEFAULT,
    nome NVARCHAR(200) COLLATE DATABASE_DEFAULT, lotacao NVARCHAR(200) COLLATE DATABASE_DEFAULT,
    situacao VARCHAR(50) COLLATE DATABASE_DEFAULT, mes TINYINT, ano SMALLINT,
    folha VARCHAR(80) COLLATE DATABASE_DEFAULT, tipo_folha VARCHAR(30) COLLATE DATABASE_DEFAULT,
    folha_origem NVARCHAR(200) COLLATE DATABASE_DEFAULT,
    salario_base DECIMAL(14,2), beneficios DECIMAL(14,2), descontos DECIMAL(14,2),
    carga_id INT,
    PRIMARY KEY (estado_id, matricula, ano, mes, folha)
)
"""


def load_records(records: list[dict], conn: pyodbc.Connection, estado_id_map: dict,
                 registro: RegistroDescartes, carga: Carga, batch_size: int = 5000,
                 permitir_remocao_em_massa: bool = False) -> tuple[int, int]:
    """Sincroniza o tribunal do arquivo com o banco. Retorna (folhas gravadas, folhas com erro)."""
    if not records:
        return 0, 0
    cur = conn.cursor()
    sigla = records[0].get("estado", "")
    estado_id = estado_id_map.get(sigla)
    if estado_id is None:
        registro.registrar(sigla, "estado_desconhecido", {"quantidade": len(records)})
        return 0, len(records)

    descricoes = {r.get("cargo") for r in records if r.get("cargo")}
    cargo_map = upsert_cargos(cur, descricoes)

    linhas, vistas, ocorrencias = [], set(), Counter()
    for rec in records:
        if not rec.get("matricula"):
            ocorrencias["sem_matricula"] += 1
            continue
        chave = (rec["matricula"], rec["ano"], rec["mes"], rec["folha"])
        if chave in vistas:
            ocorrencias["chave_repetida_no_arquivo"] += 1
            continue
        vistas.add(chave)
        cargo_desc = rec.get("cargo")
        linhas.append((
            estado_id, cargo_map.get(cargo_desc) if cargo_desc else None, rec["matricula"], rec.get("nome"),
            rec.get("lotacao"), rec.get("situacao"), rec["mes"], rec["ano"], rec["folha"], rec["tipo_folha"],
            rec.get("folha_origem"), _decimal(rec.get("salario_base")), _decimal(rec.get("beneficios")),
            _decimal(rec.get("descontos")), carga.carga_id,
        ))
    for motivo, qtd in ocorrencias.items():
        registro.registrar(sigla, motivo, {"quantidade": qtd})

    try:
        cur.execute("DROP TABLE IF EXISTS #carga")
        cur.execute(_TABELA_CARGA)
        cur.fast_executemany = True
        cur.setinputsizes(TIPOS)
        sql = f"INSERT INTO #carga ({', '.join(COLUNAS)}) VALUES ({', '.join('?' * len(COLUNAS))})"
        for i in range(0, len(linhas), batch_size):
            cur.executemany(sql, linhas[i: i + batch_size])
        cur.fast_executemany = False

        cur.execute(f"""
            SELECT (SELECT COUNT(*) FROM dbo.fato_remuneracao WHERE estado_id = ?),
                   (SELECT COUNT(*) FROM dbo.fato_remuneracao t
                     WHERE t.estado_id = ?
                       AND NOT EXISTS (SELECT 1 FROM #carga s
                                       WHERE {" AND ".join(f"s.{c} = t.{c}" for c in CHAVE)}))""",
                    estado_id, estado_id)
        existentes, a_remover = cur.fetchone()
        if existentes and a_remover / existentes > LIMITE_REMOCAO and not permitir_remocao_em_massa:
            conn.rollback()
            registro.registrar(sigla, "remocao_em_massa_recusada",
                               {"existentes": existentes, "a_remover": a_remover, "limite": LIMITE_REMOCAO})
            print(f"  [RECUSADA] removeria {a_remover:,} de {existentes:,} folhas "
                  f"(> {LIMITE_REMOCAO:.0%}); use --permitir-remocao-em-massa se for intencional")
            return 0, len(linhas)

        cur.execute(_MERGE, estado_id)
        acoes = {acao: qtd for acao, qtd in cur.fetchall()}
        conn.commit()
    except pyodbc.Error as exc:
        conn.rollback()
        registro.registrar(sigla, "erro_sincronizacao", {"registros": len(linhas), "erro": str(exc)})
        print(f"  [ERRO] {exc}")
        return 0, len(linhas)

    contagem = {"inseridas": acoes.get("INSERT", 0), "atualizadas": acoes.get("UPDATE", 0),
                "removidas": acoes.get("DELETE", 0)}
    contagem["inalteradas"] = len(linhas) - contagem["inseridas"] - contagem["atualizadas"]
    carga.contagens.update(contagem)
    print("  " + ", ".join(f"{k}: {v:,}" for k, v in contagem.items()))
    if ocorrencias:
        print(f"  Não carregados: {dict(ocorrencias)}")
    return len(linhas), 0


class CargosPadronizados:
    """Mantém dim_cargo_padronizado e ref_cargo_padronizado iguais ao CSV de padronização."""

    def __init__(self, arquivo: Path = CARGOS_PADRONIZADOS):
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            self.linhas = [l for l in csv.DictReader(f, delimiter=";") if l["cargo_original"]]

    def sincronizar(self, conn: pyodbc.Connection, estado_id_map: dict, registro: RegistroDescartes) -> Counter:
        cur = conn.cursor()
        cur.execute("SELECT nome FROM dbo.dim_cargo_padronizado")
        existentes = {r[0] for r in cur.fetchall()}
        novos = {(l["cargo_padronizado"], l["grupo"]) for l in self.linhas if l["cargo_padronizado"] not in existentes}
        if novos:
            cur.executemany("INSERT INTO dbo.dim_cargo_padronizado (nome, grupo) VALUES (?, ?)", sorted(novos))
        cur.execute("SELECT nome, cargo_padronizado_id FROM dbo.dim_cargo_padronizado")
        padronizado_id = dict(cur.fetchall())
        cur.execute("SELECT descricao, cargo_id FROM dbo.dim_cargo")
        cargo_id = dict(cur.fetchall())

        # Só entram cargos já carregados; os demais do CSV (de outra coleta) ficam para uma próxima carga.
        linhas = [(estado_id_map[l["estado"]], cargo_id[l["cargo_original"]], padronizado_id[l["cargo_padronizado"]],
                   l["nivel"] or None, l["funcao"] or None, l["fonte"], 1 if l["revisar"] else 0)
                  for l in self.linhas if l["estado"] in estado_id_map and l["cargo_original"] in cargo_id]
        cur.execute("DROP TABLE IF EXISTS #ref")
        cur.execute("""CREATE TABLE #ref (estado_id TINYINT, cargo_id INT, cargo_padronizado_id TINYINT,
                       nivel NVARCHAR(40) COLLATE DATABASE_DEFAULT, funcao NVARCHAR(200) COLLATE DATABASE_DEFAULT,
                       fonte VARCHAR(10) COLLATE DATABASE_DEFAULT, revisar BIT, PRIMARY KEY (estado_id, cargo_id))""")
        cur.executemany("INSERT INTO #ref VALUES (?, ?, ?, ?, ?, ?, ?)", linhas)
        cur.execute("""
            SET NOCOUNT ON;
            DECLARE @acoes TABLE (acao NVARCHAR(10));
            MERGE dbo.ref_cargo_padronizado AS t
            USING #ref AS s ON t.estado_id = s.estado_id AND t.cargo_id = s.cargo_id
            WHEN MATCHED AND EXISTS (SELECT s.cargo_padronizado_id, s.nivel, s.funcao, s.fonte, s.revisar
                                     EXCEPT
                                     SELECT t.cargo_padronizado_id, t.nivel, t.funcao, t.fonte, t.revisar) THEN
                UPDATE SET cargo_padronizado_id = s.cargo_padronizado_id, nivel = s.nivel, funcao = s.funcao,
                           fonte = s.fonte, revisar = s.revisar
            WHEN NOT MATCHED BY TARGET THEN
                INSERT (estado_id, cargo_id, cargo_padronizado_id, nivel, funcao, fonte, revisar)
                VALUES (s.estado_id, s.cargo_id, s.cargo_padronizado_id, s.nivel, s.funcao, s.fonte, s.revisar)
            WHEN NOT MATCHED BY SOURCE THEN DELETE
            OUTPUT $action INTO @acoes;
            SELECT acao, COUNT(*) FROM @acoes GROUP BY acao;""")
        acoes = Counter(dict(cur.fetchall()))

        cur.execute("""
            SELECT e.sigla, c.descricao, COUNT(*)
            FROM dbo.fato_remuneracao f
            JOIN dbo.dim_estado e ON e.estado_id = f.estado_id
            JOIN dbo.dim_cargo  c ON c.cargo_id  = f.cargo_id
            LEFT JOIN dbo.ref_cargo_padronizado r ON r.estado_id = f.estado_id AND r.cargo_id = f.cargo_id
            WHERE r.cargo_id IS NULL
            GROUP BY e.sigla, c.descricao""")
        for sigla, descricao, folhas in cur.fetchall():
            registro.aviso(sigla, "cargo_fora_da_padronizacao", {"cargo": descricao, "folhas": folhas})
            acoes["fora_da_padronizacao"] += 1
        conn.commit()
        return acoes


def run(estado: Optional[str] = None, batch_size: int = 5000, permitir_remocao_em_massa: bool = False) -> None:
    if estado:
        arquivos = [NORMALIZED_DIR / f"remuneracoes_{estado.lower()}.json"]
    else:
        arquivos = sorted(NORMALIZED_DIR.glob("remuneracoes_??.json"))

    registro = RegistroDescartes("carga")
    conn = get_connection()
    cur  = conn.cursor()
    estado_id_map = get_estado_map(cur)
    carga = Carga(conn, estado.upper() if estado else "TODOS")
    print(f"Carga {carga.carga_id}")

    total_ok = 0
    total_erros = 0

    for arquivo in arquivos:
        if not arquivo.exists():
            print(f"[AVISO] Arquivo não encontrado: {arquivo}")
            registro.registrar(arquivo.stem[-2:].upper(), "arquivo_normalizado_ausente", {"arquivo": str(arquivo)})
            total_erros += 1
            continue

        print(f"\nCarregando: {arquivo.name}")
        with open(arquivo, encoding="utf-8") as f:
            records = json.load(f)

        ok, erros = load_records(records, conn, estado_id_map, registro, carga, batch_size,
                                 permitir_remocao_em_massa)
        total_ok    += ok
        total_erros += erros

    if CARGOS_PADRONIZADOS.exists():
        acoes = CargosPadronizados().sincronizar(conn, estado_id_map, registro)
        print(f"\nCargos padronizados: {dict(acoes) or 'sem mudanças'}")

    carga.finalizar(com_erros=total_erros > 0)
    conn.close()
    print(f"\nConcluído (carga {carga.carga_id}). Folhas sincronizadas: {total_ok:,}  Erros: {total_erros:,}")
    print("  " + ", ".join(f"{k}: {v:,}" for k, v in carga.contagens.items()))
    registro.imprimir_resumo()
    caminho_log = registro.salvar()
    if caminho_log:
        print(f"Log da carga: {caminho_log}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Carga dos dados normalizados no SQL Server")
    parser.add_argument("--estado", help="Sigla do estado (ex: ES). Omitir para carregar todos.")
    parser.add_argument("--batch",  type=int, default=5000, help="Tamanho do lote (default 5000)")
    parser.add_argument("--permitir-remocao-em-massa", action="store_true",
                        help=f"Aceita remover mais de {LIMITE_REMOCAO:.0%} das folhas de um tribunal")
    args = parser.parse_args()
    run(estado=args.estado, batch_size=args.batch, permitir_remocao_em_massa=args.permitir_remocao_em_massa)
