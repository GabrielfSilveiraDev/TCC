"""
exportar_modelo_leitura.py — Copia do SQL Server para um arquivo DuckDB só o que a API consulta.

Uso:
    python exportar_modelo_leitura.py [--saida Dados_Painel/remuneracao_painel.duckdb] [--lote 50000]

Para que serve: o site público (Dockerfile, render.yaml, docs/hospedagem.md) roda num serviço gratuito sem SQL
Server. Como a base é estática e a API só lê, a API do site lê este arquivo (DB_BACKEND=duckdb) com as mesmas
rotas, e o SQL Server continua sendo o banco do pipeline: coletar → normalizar → carregar → exportar.

O que vai para o arquivo — o modelo de leitura, e nada além do que as rotas consultam:
    dbo.vw_remuneracao_mensal   a visão mensal, já calculada (uma tabela; a API a lê pelo mesmo nome)
    dbo.fato_remuneracao        só id, tribunal, matrícula, ano e mês (detalhe por id e lista de períodos)
    dbo.dim_estado, dbo.dim_cargo, dbo.dim_cargo_padronizado
Fica de fora: o histórico temporal, as cargas, as rubricas, as fontes alternativas e qualquer coluna que as rotas
não leem. A base não tem CPF em nenhuma tabela; a API devolve sempre a máscara.

As colunas de texto têm collation que imita a do SQL Server (Latin1_General_100_CI_AS_SC_UTF8): = e ORDER BY ignoram
maiúsculas e distinguem acentos (ver TEXTO e TEXTO_PT). O arquivo é gravado ao lado com outro nome e só substitui o
anterior depois de conferido: contagem de linhas por tabela e soma dos valores por tribunal iguais às do SQL Server.

Conexão com o SQL Server: a mesma do load_data.py (settings.py, variáveis DB_*), qualquer que seja DB_BACKEND.
"""

import argparse
import hashlib
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pyarrow as pa
import pyodbc

from settings import ARQUIVO_DUCKDB_PADRAO, get_database_settings

# Texto: sem caixa, como a collation CI do SQL Server. TEXTO_PT ordena também como o português ("Ângela" junto do
# "A", e não depois do "Z"), mas custa caro em GROUP BY (5 vezes mais, medido em /cargos/resumo: 0,23 s contra 0,05 s
# com um thread). Por isso só vai nas colunas que a API ordena e nunca agrupa: nome, lotação e a lista de cargos.
# Cargo e cargo padronizado, agrupados em várias rotas, ficam em TEXTO: ao ordenar servidores por cargo, os 6 dos
# 810 cargos que começam com acento ("À Disposição…") vão para o fim da lista.
TEXTO = ("VARCHAR COLLATE NOCASE", pa.string())
TEXTO_PT = ("VARCHAR COLLATE nocase.pt", pa.string())
INTEIRO = ("INTEGER", pa.int32())
GRANDE = ("BIGINT", pa.int64())
# Somas mensais de DECIMAL(14,2): 18 dígitos cobrem com folga e o valor continua exato (nada de float).
VALOR = ("DECIMAL(18,2)", pa.decimal128(18, 2))


@dataclass(frozen=True)
class TabelaExportada:
    """Uma tabela do arquivo DuckDB: nome (igual ao do SQL Server), colunas com tipos e a consulta de origem."""

    nome: str
    colunas: tuple[tuple[str, tuple[str, pa.DataType]], ...]
    origem: str
    ordem: str = ""

    def consulta(self) -> str:
        nomes = ", ".join(nome for nome, _ in self.colunas)
        return f"SELECT {nomes} FROM {self.origem} {self.ordem}"

    def ddl(self) -> str:
        colunas = ", ".join(f"{nome} {tipo[0]}" for nome, tipo in self.colunas)
        return f"CREATE TABLE {self.nome} ({colunas})"

    def esquema_arrow(self) -> pa.Schema:
        return pa.schema([(nome, tipo[1]) for nome, tipo in self.colunas])


TABELAS = (
    TabelaExportada(
        nome="dbo.vw_remuneracao_mensal",
        colunas=(
            ("id", GRANDE), ("estado", TEXTO), ("matricula", TEXTO), ("nome", TEXTO_PT), ("cargo", TEXTO),
            ("cargo_padronizado", TEXTO), ("grupo_cargo", TEXTO), ("lotacao", TEXTO_PT), ("situacao", TEXTO),
            ("mes", INTEIRO), ("ano", INTEIRO), ("mes_ano", TEXTO),
            ("salario_base", VALOR), ("beneficios", VALOR), ("descontos", VALOR),
            ("rendimento_bruto", VALOR), ("salario_liquido", VALOR),
        ),
        origem="dbo.vw_remuneracao_mensal",
        # Gravar agrupado por tribunal e competência deixa o DuckDB pular blocos inteiros nos filtros mais comuns.
        ordem="ORDER BY estado, ano, mes",
    ),
    TabelaExportada(
        nome="dbo.fato_remuneracao",
        colunas=(("id", GRANDE), ("estado_id", INTEIRO), ("matricula", TEXTO), ("ano", INTEIRO), ("mes", INTEIRO)),
        origem="dbo.fato_remuneracao",
        ordem="ORDER BY id",
    ),
    TabelaExportada(
        nome="dbo.dim_estado",
        colunas=(("estado_id", INTEIRO), ("sigla", TEXTO), ("nome", TEXTO_PT)),
        origem="dbo.dim_estado",
    ),
    TabelaExportada(
        nome="dbo.dim_cargo",
        colunas=(("cargo_id", INTEIRO), ("descricao", TEXTO_PT)),
        origem="dbo.dim_cargo",
    ),
    TabelaExportada(
        nome="dbo.dim_cargo_padronizado",
        colunas=(("cargo_padronizado_id", INTEIRO), ("nome", TEXTO), ("grupo", TEXTO)),
        origem="dbo.dim_cargo_padronizado",
    ),
)

# Conferência dos valores: a soma exata por tribunal tem de bater nos dois bancos.
SOMA_POR_TRIBUNAL = """
    SELECT estado, COUNT(*), SUM(rendimento_bruto), SUM(salario_liquido), SUM(descontos)
    FROM dbo.vw_remuneracao_mensal GROUP BY estado ORDER BY estado
"""


class ExportadorModeloLeitura:
    """SQL Server → arquivo DuckDB, em lotes, com conferência antes de substituir o arquivo anterior."""

    def __init__(self, origem: pyodbc.Connection, saida: Path, lote: int = 50_000):
        self._origem = origem
        self._saida = saida
        self._lote = lote

    def exportar(self) -> Path:
        self._saida.parent.mkdir(parents=True, exist_ok=True)
        parcial = self._saida.with_name(self._saida.name + ".parcial")
        parcial.unlink(missing_ok=True)

        destino = duckdb.connect(str(parcial))
        try:
            destino.execute("CREATE SCHEMA dbo")
            for tabela in TABELAS:
                linhas = self._copiar(tabela, destino)
                print(f"  {tabela.nome}: {linhas:,} linhas".replace(",", "."))
            self._conferir(destino)
            destino.execute("CHECKPOINT")
        finally:
            destino.close()

        parcial.replace(self._saida)
        return self._saida

    def _copiar(self, tabela: TabelaExportada, destino: duckdb.DuckDBPyConnection) -> int:
        destino.execute(tabela.ddl())
        esquema = tabela.esquema_arrow()
        cursor = self._origem.cursor()
        cursor.execute(tabela.consulta())
        total = 0
        while linhas := cursor.fetchmany(self._lote):
            # Arrow com tipos declarados: o Decimal do pyodbc entra exato no DECIMAL(18,2), sem passar por float.
            lote = pa.Table.from_arrays(
                [pa.array([linha[i] for linha in linhas], type=campo.type) for i, campo in enumerate(esquema)],
                schema=esquema,
            )
            destino.register("lote_arrow", lote)
            destino.execute(f"INSERT INTO {tabela.nome} SELECT * FROM lote_arrow")
            destino.unregister("lote_arrow")
            total += len(linhas)
        return total

    def _conferir(self, destino: duckdb.DuckDBPyConnection) -> None:
        cursor = self._origem.cursor()
        for tabela in TABELAS:
            esperado = cursor.execute(f"SELECT COUNT(*) FROM {tabela.origem}").fetchone()[0]
            obtido = destino.execute(f"SELECT COUNT(*) FROM {tabela.nome}").fetchone()[0]
            if esperado != obtido:
                raise RuntimeError(f"{tabela.nome}: {obtido} linhas no DuckDB, {esperado} no SQL Server")

        esperado = [tuple(linha) for linha in cursor.execute(SOMA_POR_TRIBUNAL).fetchall()]
        obtido = destino.execute(SOMA_POR_TRIBUNAL).fetchall()
        if esperado != obtido:
            raise RuntimeError(f"Somas por tribunal diferentes.\nSQL Server: {esperado}\nDuckDB:     {obtido}")
        print("  conferido: linhas por tabela e somas por tribunal iguais às do SQL Server")


def sha256(arquivo: Path) -> str:
    resumo = hashlib.sha256()
    with arquivo.open("rb") as entrada:
        for bloco in iter(lambda: entrada.read(1 << 20), b""):
            resumo.update(bloco)
    return resumo.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Exporta do SQL Server o modelo de leitura da API para DuckDB")
    parser.add_argument("--saida", type=Path, default=ARQUIVO_DUCKDB_PADRAO,
                        help="Arquivo DuckDB de saída (padrão: Dados_Painel/remuneracao_painel.duckdb)")
    parser.add_argument("--lote", type=int, default=50_000, help="Linhas por lote lido do SQL Server (padrão 50000)")
    args = parser.parse_args()

    origem = pyodbc.connect(get_database_settings().connection_string(), autocommit=True)
    try:
        print(f"Exportando para {args.saida}")
        arquivo = ExportadorModeloLeitura(origem, args.saida, args.lote).exportar()
    finally:
        origem.close()

    tamanho = arquivo.stat().st_size / 1024 / 1024
    print(f"\nPronto: {arquivo} ({tamanho:.1f} MB)")
    print(f"SHA-256: {sha256(arquivo)}")
    print("Para publicar no site, ver docs/hospedagem.md (seção 'Atualizar os dados').")


if __name__ == "__main__":
    main()
