"""
duckdb_backend.py — A API lendo o arquivo DuckDB exportado do SQL Server (DB_BACKEND=duckdb).

Por que existe: o site público roda num serviço gratuito sem SQL Server, e a base é estática e só de leitura. O
exportar_modelo_leitura.py grava num arquivo DuckDB só o que as rotas consultam, com os mesmos nomes de tabela
(dbo.vw_remuneracao_mensal vira uma tabela pronta), e este módulo deixa as rotas de api/main.py rodarem sem
mudança: cada comando T-SQL é traduzido para o dialeto do DuckDB pelo sqlglot.

A tradução cuida de três diferenças que mudariam o resultado em silêncio:
  * parâmetros posicionais (?): TOP (?) vira LIMIT no fim do comando e OFFSET/FETCH troca de ordem; por isso os
    ? são numerados antes ($1, $2…), e cada valor continua indo para o lugar certo;
  * LIKE: o banco do SQL Server usa collation CI (maiúsculas = minúsculas); o LIKE do DuckDB distingue, então vira
    ILIKE. As comparações com = e as ordenações já seguem o SQL Server pela collation das colunas do arquivo
    (NOCASE ou nocase.pt, ver exportar_modelo_leitura.py);
  * NULL na ordenação: o sqlglot já acrescenta NULLS FIRST onde o SQL Server põe os nulos primeiro.
"""

import tempfile
import threading
from functools import lru_cache
from pathlib import Path
from typing import Optional

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from settings import DatabaseSettings


class TradutorTSQL:
    """T-SQL das rotas → SQL do DuckDB, com os parâmetros numerados na ordem em que aparecem no texto."""

    @staticmethod
    @lru_cache(maxsize=512)
    def traduzir(sql: str) -> str:
        # As rotas montam poucos textos distintos (filtros opcionais), então o cache evita reanalisar a cada pedido.
        sql = TradutorTSQL._numerar_parametros(sql)
        arvore = sqlglot.parse_one(sql, read="tsql")
        arvore = arvore.transform(TradutorTSQL._parametro_numerado)
        arvore = arvore.transform(TradutorTSQL._like_sem_caixa)
        arvore = arvore.transform(TradutorTSQL._percentil_em_double)
        return arvore.sql(dialect="duckdb")

    @staticmethod
    def _numerar_parametros(sql: str) -> str:
        # O tokenizador do sqlglot acha os ? de verdade (fora de textos e comentários) com a posição no texto. Cada um
        # vira a variável T-SQL @__pN, que sobrevive à análise e é trocada por $N depois.
        marcas = [t for t in sqlglot.tokenize(sql, read="tsql") if t.token_type == TokenType.PLACEHOLDER]
        for numero, marca in reversed(list(enumerate(marcas, start=1))):
            sql = f"{sql[:marca.start]}@__p{numero}{sql[marca.end + 1:]}"
        return sql

    @staticmethod
    def _parametro_numerado(no: exp.Expression) -> exp.Expression:
        if isinstance(no, exp.Parameter) and no.name.startswith("__p"):
            return exp.Placeholder(this=no.name.removeprefix("__p"))
        return no

    @staticmethod
    def _like_sem_caixa(no: exp.Expression) -> exp.Expression:
        if isinstance(no, exp.Like):
            return exp.ILike(this=no.this, expression=no.expression)
        return no

    @staticmethod
    def _percentil_em_double(no: exp.Expression) -> exp.Expression:
        # PERCENTILE_CONT do SQL Server devolve float. O do DuckDB devolve o tipo da coluna, e num DECIMAL(18,2) a
        # mediana de um número par de valores perderia o meio centavo (21888,005 → 21888,00).
        if isinstance(no, exp.WithinGroup) and isinstance(no.this, exp.PercentileCont):
            for ordenado in no.expression.find_all(exp.Ordered):
                ordenado.set("this", exp.cast(ordenado.this, exp.DataType.Type.DOUBLE))
        return no


class CursorDuckDB:
    """Cursor com a mesma forma de uso que as rotas fazem do pyodbc: execute(sql, *params)."""

    def __init__(self, cursor: duckdb.DuckDBPyConnection):
        self._cursor = cursor

    def execute(self, sql: str, *params) -> "CursorDuckDB":
        self._cursor.execute(TradutorTSQL.traduzir(sql), list(params))
        return self

    @property
    def description(self):
        return self._cursor.description

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()


class ConexaoDuckDB:
    """Uma conexão por thread (database.get_conn), todas sobre o mesmo banco aberto uma vez por processo."""

    def __init__(self, conexao: duckdb.DuckDBPyConnection):
        self._conexao = conexao

    def cursor(self) -> CursorDuckDB:
        # Um resultado por cursor, como no pyodbc: dois cursores da mesma conexão não se atropelam.
        return CursorDuckDB(self._conexao.cursor())

    def close(self) -> None:
        self._conexao.close()


class BancoDuckDB:
    """O arquivo aberto só para leitura, uma vez por processo e caminho."""

    _abertos: dict[Path, "BancoDuckDB"] = {}
    _trava = threading.Lock()

    def __init__(self, arquivo: Path, memoria: Optional[str], threads: Optional[int]):
        if not arquivo.is_file():
            raise FileNotFoundError(
                f"Arquivo DuckDB não encontrado: {arquivo}. Gere com: python exportar_modelo_leitura.py"
            )
        config = {
            # Num arquivo só de leitura, o DuckDB criaria a pasta de transbordo ao lado dele, onde pode não ter
            # permissão (a imagem roda sem root). Ele só a usa quando a memória não basta.
            "temp_directory": str(Path(tempfile.gettempdir()) / "duckdb"),
        }
        if memoria:
            config["memory_limit"] = memoria
        if threads:
            config["threads"] = threads
        self._banco = duckdb.connect(str(arquivo), read_only=True, config=config)

    @classmethod
    def do_arquivo(cls, config: DatabaseSettings) -> "BancoDuckDB":
        arquivo = Path(config.arquivo).resolve()
        with cls._trava:
            if arquivo not in cls._abertos:
                cls._abertos[arquivo] = cls(arquivo, config.memoria, config.threads)
            return cls._abertos[arquivo]

    def conectar(self) -> ConexaoDuckDB:
        # cursor() do DuckDB é uma conexão nova ao mesmo banco: é o jeito indicado de usá-lo em várias threads.
        return ConexaoDuckDB(self._banco.cursor())
