"""
Testes do backend DuckDB da API (DB_BACKEND=duckdb), o que o site público usa.

Três partes:
  * a tradução T-SQL → DuckDB (sem banco): parâmetros que mudam de lugar (TOP, OFFSET/FETCH) e LIKE sem caixa;
  * o arquivo exportado não leva CPF nem colunas além das que as rotas leem;
  * paridade: cada rota da API devolve o mesmo pelo SQL Server e pelo arquivo DuckDB. É o teste a rodar depois de
    cada exportar_modelo_leitura.py, antes de publicar o arquivo.

A paridade precisa do SQL Server local e do arquivo Dados_Painel/remuneracao_painel.duckdb; sem um deles, é pulada
com o motivo. Só lê: nada é gravado em nenhum dos dois.

Rodar a partir da raiz do backend (TCC/TCC/TCC):
    python -m pytest tests/test_backend_duckdb.py -v
"""
import json
import math
from decimal import Decimal
from unittest import mock
from urllib.parse import quote

import duckdb
import pyodbc
import pytest
from fastapi.testclient import TestClient

import api.main as api_main
from api.duckdb_backend import BancoDuckDB, TradutorTSQL
from exportar_modelo_leitura import TABELAS
from settings import ARQUIVO_DUCKDB_PADRAO, DatabaseSettings, get_database_settings


class TestTradutorTSQL:
    @pytest.fixture(scope="class")
    def banco(self):
        banco = duckdb.connect()
        banco.execute("CREATE SCHEMA dbo")
        banco.execute("CREATE TABLE dbo.t (id INTEGER, nome VARCHAR COLLATE NOCASE, ano INTEGER, valor DECIMAL(18,2))")
        banco.execute("INSERT INTO dbo.t VALUES (1, 'José SILVA', 2024, 30), (2, 'Ana', 2024, 20), "
                      "(3, 'Bia', 2023, 10), (4, 'Caio', 2024, 5)")
        return banco

    def _rodar(self, banco, sql, *params):
        return banco.execute(TradutorTSQL.traduzir(sql), list(params)).fetchall()

    def test_top_com_parametro_continua_valendo_para_o_limite(self, banco):
        # Em T-SQL o TOP (?) é o primeiro parâmetro; no DuckDB vira LIMIT, no fim do comando.
        sql = "SELECT TOP (?) id FROM dbo.t WHERE ano = ? ORDER BY valor DESC"
        assert self._rodar(banco, sql, 2, 2024) == [(1,), (2,)]

    def test_offset_fetch_mantem_pagina_e_tamanho(self, banco):
        sql = "SELECT id FROM dbo.t ORDER BY id OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
        assert self._rodar(banco, sql, 1, 2) == [(2,), (3,)]

    def test_like_ignora_maiusculas_como_a_collation_ci(self, banco):
        assert self._rodar(banco, "SELECT id FROM dbo.t WHERE nome LIKE ?", "%silva%") == [(1,)]

    def test_igualdade_ignora_maiusculas_pela_collation_da_coluna(self, banco):
        assert self._rodar(banco, "SELECT id FROM dbo.t WHERE nome = ?", "ana") == [(2,)]

    def test_interrogacao_dentro_de_texto_nao_e_parametro(self, banco):
        assert self._rodar(banco, "SELECT id FROM dbo.t WHERE nome <> 'quem?' AND id = ?", 3) == [(3,)]

    def test_mediana_por_janela_em_double_como_no_sql_server(self, banco):
        # Número ímpar de valores: o do meio. Número par: a média dos dois centrais, sem perder o meio centavo.
        sql = ("SELECT DISTINCT ano, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY valor) OVER (PARTITION BY ano) AS m "
               "FROM dbo.t ORDER BY ano")
        assert self._rodar(banco, sql) == [(2023, 10.0), (2024, 20.0)]
        sql_par = ("SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY v) OVER () "
                   "FROM (SELECT CAST(10.01 AS DECIMAL(18,2)) AS v UNION ALL SELECT CAST(10.02 AS DECIMAL(18,2))) x")
        assert self._rodar(banco, sql_par)[0][0] == pytest.approx(10.015)


@pytest.fixture(scope="module")
def arquivo():
    if not ARQUIVO_DUCKDB_PADRAO.is_file():
        pytest.skip(f"arquivo DuckDB ausente ({ARQUIVO_DUCKDB_PADRAO}); gere com python exportar_modelo_leitura.py")
    return ARQUIVO_DUCKDB_PADRAO


def test_arquivo_sem_cpf_e_so_com_as_colunas_exportadas(arquivo):
    banco = duckdb.connect(str(arquivo), read_only=True)
    try:
        colunas = banco.execute(
            "SELECT table_schema || '.' || table_name, column_name FROM information_schema.columns"
        ).fetchall()
    finally:
        banco.close()
    assert not [c for c in colunas if "cpf" in c[1].lower()]
    esperado = {(t.nome, nome) for t in TABELAS for nome, _ in t.colunas}
    assert set(colunas) == esperado


# --- Paridade SQL Server × DuckDB --------------------------------------------------------------------------------

ACE = quote("Auditor de Controle Externo")

# Rotas com ordem determinística: a resposta tem de ser a mesma, na mesma ordem.
ROTAS_EXATAS = [
    "/estados", "/estados/resumo", "/estados/SC/resumo", "/periodos", "/periodos?estado=RJ",
    "/overview/kpis", "/overview/kpis?competencia=2024-03",
    "/overview/historico?inicio=2020-01&fim=2026-12",
    "/cargos/padronizados",
    f"/cargos/padronizados/{ACE}/estados/resumo", f"/cargos/padronizados/{ACE}/estados/resumo?ano=2024",
    "/evolucao?estado=SC", "/evolucao?estado=RJ&cargo=auditor&ano_ini=2022&ano_fim=2024",
]
# Rotas ordenadas por uma média ou soma (empates podem sair em ordem diferente) e /cargos, ordenada pelo texto: o
# SQL Server dá peso próprio a hífen e espaços repetidos ("Conselheiro -" antes de "Conselheiro   Corregedor"), que
# a collation do DuckDB não reproduz. Compara-se o conteúdo.
ROTAS_SEM_ORDEM = [
    "/cargos",
    "/cargos/padronizados/resumo", "/cargos/padronizados/resumo?grupo_cargo=membro&estado=SP",
    "/cargos/padronizados/resumo?ano=2025", "/cargos/resumo", "/estados/SC/cargos/resumo",
]
# Páginas: com salários iguais, quem fica na fronteira da página depende do motor. O total e a sequência
# dos valores ordenados, não.
ROTAS_PAGINADAS = [
    ("/servidores?page=1&page_size=50", "remuneracao_bruta"),
    ("/servidores?page=3&page_size=25&estado=SC&competencia=2024-05", "remuneracao_bruta"),
    ("/servidores?nome=silva&sort_by=remuneracao_liquida&sort_order=asc", "remuneracao_liquida"),
    (f"/servidores?cargo_padronizado={ACE}&grupo_cargo=controle_externo", "remuneracao_bruta"),
    ("/servidores?cargo=analista&sort_by=descontos", "descontos"),
    # Ordem alfabética com acentos ("Ângela" junto do "A"): a collation nocase.pt da coluna nome.
    ("/servidores?estado=SC&competencia=2024-05&sort_by=nome&sort_order=asc&page_size=200", "nome"),
    ("/servidores?estado=MG&competencia=2025-01&sort_by=nome&sort_order=desc&page=2&page_size=200", "nome"),
]
# Rotas com TOP: num empate na fronteira, o último da lista depende do motor (medido: dois cargos do MG com a mesma
# média em 06/2025 disputam o 20º lugar). A sequência dos valores ordenados é a mesma.
ROTAS_TOP = [
    ("/ranking?ano=2024&mes=3", "rendimento_bruto"),
    ("/ranking?ano=2025&mes=1&estado=PR&top=100", "rendimento_bruto"),
    ("/comparacao/cargos?ano=2024&mes=3", "media_bruto"),
    ("/comparacao/cargos?ano=2025&mes=6&estado=MG&top=20", "media_bruto"),
]


class _Numero:
    """Número comparado com tolerância: o SQL Server devolve AVG em decimal truncado na 6ª casa, o DuckDB em double.

    Arredondar os dois lados não basta: 0,0049999 e 0,0050001 caem em centavos diferentes.
    """

    def __init__(self, valor):
        self.valor = float(valor)

    def __eq__(self, outro):
        return isinstance(outro, _Numero) and math.isclose(self.valor, outro.valor, rel_tol=1e-9, abs_tol=1e-5)

    __hash__ = None

    def __repr__(self):
        return repr(self.valor)


def _normalizar(valor):
    if isinstance(valor, dict):
        return {k: _normalizar(v) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_normalizar(v) for v in valor]
    if isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
        return _Numero(valor)
    return valor


def _ordenado(lista):
    # Só para pôr os dois lados na mesma ordem; a comparação de verdade é a do _Numero.
    return sorted(lista, key=lambda item: json.dumps(item, sort_keys=True, default=lambda n: round(n.valor, 2)))


@pytest.fixture(scope="module")
def conexoes(arquivo):
    try:
        sqlserver = pyodbc.connect(get_database_settings().connection_string(), autocommit=True, timeout=5)
    except (pyodbc.Error, ValueError) as erro:
        pytest.skip(f"SQL Server local indisponível: {erro}")
    duck = BancoDuckDB.do_arquivo(DatabaseSettings(backend="duckdb", arquivo=arquivo)).conectar()
    return {"sqlserver": sqlserver, "duckdb": duck}


@pytest.fixture(scope="module")
def consultar(conexoes):
    client = TestClient(api_main.app)

    def _consultar(url: str) -> dict:
        respostas = {}
        for nome, conexao in conexoes.items():
            with mock.patch.object(api_main, "get_conn", lambda c=conexao: c):
                resposta = client.get(url)
            assert resposta.status_code == 200, f"{nome} {url}: {resposta.status_code} {resposta.text[:200]}"
            respostas[nome] = _normalizar(resposta.json())
        return respostas

    return _consultar


@pytest.mark.parametrize("url", ROTAS_EXATAS)
def test_rota_identica(consultar, url):
    r = consultar(url)
    assert r["duckdb"] == r["sqlserver"]


@pytest.mark.parametrize("url", ROTAS_SEM_ORDEM)
def test_rota_com_mesmo_conteudo(consultar, url):
    r = consultar(url)
    assert _ordenado(r["duckdb"]) == _ordenado(r["sqlserver"])


@pytest.mark.parametrize("url,campo", ROTAS_PAGINADAS)
def test_pagina_com_mesmo_total_e_mesmos_valores(consultar, url, campo):
    r = consultar(url)
    for chave in ("total", "page", "page_size", "total_pages"):
        assert r["duckdb"][chave] == r["sqlserver"][chave], chave
    assert [i[campo] for i in r["duckdb"]["items"]] == [i[campo] for i in r["sqlserver"]["items"]]
    assert r["duckdb"]["items"], "página vazia: a rota não está sendo exercitada"
    assert not [i for i in r["duckdb"]["items"] if "cpf" in i], "a API não deve ter campo de CPF"


@pytest.mark.parametrize("url,campo", ROTAS_TOP)
def test_top_com_mesmos_valores(consultar, url, campo):
    r = consultar(url)
    assert [i[campo] for i in r["duckdb"]] == [i[campo] for i in r["sqlserver"]]
    assert r["duckdb"], "lista vazia: a rota não está sendo exercitada"


def test_detalhe_e_historico_de_um_servidor(consultar, conexoes):
    servidor = conexoes["duckdb"].cursor().execute(
        "SELECT TOP 1 id, estado, matricula FROM dbo.vw_remuneracao_mensal WHERE estado = 'RS' ORDER BY id"
    ).fetchone()
    r = consultar(f"/servidores/{servidor[0]}")
    assert r["duckdb"] == r["sqlserver"]
    r = consultar(f"/servidores/{servidor[1]}/{quote(servidor[2])}/historico")
    assert r["duckdb"] == r["sqlserver"]


def test_cargo_publicado(consultar, conexoes):
    cargo = conexoes["duckdb"].cursor().execute(
        "SELECT TOP 1 cargo FROM dbo.vw_remuneracao_mensal WHERE cargo IS NOT NULL GROUP BY cargo ORDER BY COUNT(*) DESC"
    ).fetchone()[0]
    r = consultar(f"/cargos/{quote(cargo)}/resumo")
    assert r["duckdb"] == r["sqlserver"]
    r = consultar(f"/cargos/{quote(cargo)}/estados/resumo")
    assert _ordenado(r["duckdb"]) == _ordenado(r["sqlserver"])
