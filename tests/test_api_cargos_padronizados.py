"""
Testes de integração dos cargos padronizados na API (objetivo f), contra o banco local e só com leitura.

Usam o fastapi.testclient (que depende do httpx) e só fazem GET: nada é gravado no banco. Os números
esperados que dependem da carga (quantos cargos padronizados existem, quantos registros um cargo tem) vêm
de uma consulta ao próprio banco, para o teste não quebrar a cada nova carga; o que está fixo no código é
o que é regra do domínio (o Auditor de Controle Externo existe nos 7 tribunais, o grupo "membro" vem
primeiro, a mediana do SQL bate com a do Python).

Se o SQL Server não estiver acessível, os testes são pulados com o motivo (não falham em silêncio).

Rodar a partir da raiz do backend (TCC/TCC/TCC):
    python -m pytest tests/test_api_cargos_padronizados.py -v
"""
import statistics
from urllib.parse import quote

import pyodbc
import pytest
from fastapi.testclient import TestClient

from api.database import get_conn
from api.main import GRUPOS_CARGO, app

ACE = "Auditor de Controle Externo"
ESTADOS = {"ES", "MG", "PR", "RJ", "RS", "SC", "SP"}
CAMPOS_METRICAS = [f"{p}_{m}" for m in ("bruta", "salario_base", "beneficios", "liquida") for p in ("media", "mediana")]


@pytest.fixture(scope="module")
def cursor():
    try:
        return get_conn().cursor()
    except (pyodbc.Error, RuntimeError) as erro:
        pytest.skip(f"banco local indisponível: {erro}")


@pytest.fixture(scope="module")
def client(cursor):
    return TestClient(app)


def _escalar(cursor, sql, *params):
    cursor.execute(sql, *params)
    return cursor.fetchone()[0]


class TestListagemCargosPadronizados:
    def test_lista_todos_os_cargos_da_dimensao_com_grupo_valido(self, client, cursor):
        r = client.get("/cargos/padronizados")
        assert r.status_code == 200
        dados = r.json()
        assert len(dados) == _escalar(cursor, "SELECT COUNT(*) FROM dbo.dim_cargo_padronizado")
        assert all(set(d) == {"cargo_padronizado", "grupo_cargo"} for d in dados)
        assert all(d["grupo_cargo"] in GRUPOS_CARGO for d in dados)
        assert {"cargo_padronizado": ACE, "grupo_cargo": "controle_externo"} in dados

    def test_ordenada_pela_ordem_dos_grupos_e_depois_pelo_nome(self, client):
        dados = client.get("/cargos/padronizados").json()
        ordem = {g: i for i, g in enumerate(GRUPOS_CARGO)}
        chaves = [(ordem[d["grupo_cargo"]], d["cargo_padronizado"]) for d in dados]
        assert chaves == sorted(chaves)
        assert dados[0]["grupo_cargo"] == "membro"


class TestCamposNaListagemENoRanking:
    def test_listagem_de_servidores_traz_cargo_padronizado_e_grupo(self, client):
        r = client.get("/servidores", params={"page_size": 5})
        assert r.status_code == 200
        itens = r.json()["items"]
        assert itens and all("cargo_padronizado" in i and "grupo_cargo" in i for i in itens)

    def test_filtro_por_cargo_padronizado(self, client):
        r = client.get("/servidores", params={"cargo_padronizado": ACE, "estado": "SC", "page_size": 50})
        assert r.status_code == 200
        corpo = r.json()
        assert corpo["total"] > 0
        assert all(i["cargo_padronizado"] == ACE and i["grupo_cargo"] == "controle_externo" and i["estado"] == "SC"
                   for i in corpo["items"])

    def test_filtro_por_grupo(self, client):
        r = client.get("/servidores", params={"grupo_cargo": "membro", "page_size": 50})
        assert r.status_code == 200
        corpo = r.json()
        assert corpo["total"] > 0
        assert all(i["grupo_cargo"] == "membro" for i in corpo["items"])

    def test_auditor_muda_de_sentido_entre_tribunais(self, client):
        # "Auditor" é conselheiro substituto em SC: a chave tribunal + cargo tem de refletir isso.
        r = client.get("/servidores", params={"cargo": "Auditor", "estado": "SC", "grupo_cargo": "membro",
                                              "page_size": 5})
        assert r.status_code == 200
        assert r.json()["total"] > 0

    def test_grupo_invalido_da_400(self, client):
        assert client.get("/servidores", params={"grupo_cargo": "xyz"}).status_code == 400

    def test_ordena_por_cargo_padronizado(self, client):
        r = client.get("/servidores", params={"sort_by": "cargo_padronizado", "sort_order": "asc", "page_size": 5})
        assert r.status_code == 200

    def test_detalhe_traz_cargo_padronizado(self, client):
        item = client.get("/servidores", params={"cargo_padronizado": ACE, "page_size": 1}).json()["items"][0]
        r = client.get(f"/servidores/{item['id']}")
        assert r.status_code == 200
        assert (r.json()["cargo_padronizado"], r.json()["grupo_cargo"]) == (ACE, "controle_externo")

    def test_ranking_traz_cargo_padronizado_e_grupo(self, client):
        r = client.get("/ranking", params={"ano": 2024, "mes": 6, "top": 5})
        assert r.status_code == 200
        linhas = r.json()
        assert linhas and all("cargo_padronizado" in l and "grupo_cargo" in l for l in linhas)
        brutos = [l["rendimento_bruto"] for l in linhas]
        assert brutos == sorted(brutos, reverse=True)


class TestResumoCargosPadronizados:
    def test_resumo_geral(self, client):
        r = client.get("/cargos/padronizados/resumo")
        assert r.status_code == 200
        dados = r.json()
        nomes = [d["cargo_padronizado"] for d in dados]
        assert ACE in nomes
        assert len(nomes) == len(set(nomes)), "um cargo padronizado não pode aparecer em dois grupos"
        assert all(d["grupo_cargo"] in GRUPOS_CARGO for d in dados)
        ace = next(d for d in dados if d["cargo_padronizado"] == ACE)
        assert ace["total_tribunais"] == len(ESTADOS)
        assert ace["total_registros"] >= ace["total_servidores"] > 0
        medias = [d["media_bruta"] for d in dados]          # ordenado pela média bruta, decrescente
        assert medias == sorted(medias, reverse=True)

    def test_resumo_filtrado_por_grupo_e_estado(self, client):
        r = client.get("/cargos/padronizados/resumo", params={"grupo_cargo": "membro", "estado": "sc"})
        assert r.status_code == 200
        dados = r.json()
        assert dados and all(d["grupo_cargo"] == "membro" and d["total_tribunais"] == 1 for d in dados)

    def test_resumo_com_grupo_invalido_da_400(self, client):
        assert client.get("/cargos/padronizados/resumo", params={"grupo_cargo": "xyz"}).status_code == 400

    def test_resumo_nao_cai_na_rota_de_cargo_publicado(self, client):
        # /cargos/{cargo}/resumo devolveria um objeto; aqui tem de vir uma lista.
        assert isinstance(client.get("/cargos/padronizados/resumo").json(), list)


class TestComparacaoEntreTribunais:
    URL = f"/cargos/padronizados/{quote(ACE)}/estados/resumo"

    def test_compara_ace_nos_7_tribunais(self, client):
        r = client.get(self.URL)
        assert r.status_code == 200
        linhas = r.json()
        assert {l["estado"] for l in linhas} == ESTADOS
        for l in linhas:
            for campo in CAMPOS_METRICAS:
                assert l[campo] is not None, (l["estado"], l["ano"], campo)
        assert [(l["ano"], l["estado"]) for l in linhas] == sorted((l["ano"], l["estado"]) for l in linhas)

    def test_filtro_por_ano(self, client):
        r = client.get(self.URL, params={"ano": 2024})
        assert r.status_code == 200
        assert {l["ano"] for l in r.json()} == {2024}

    def test_media_e_mediana_conferem_com_calculo_em_python(self, client, cursor):
        """A mediana do SQL (PERCENTILE_CONT) e a média batem com statistics sobre os mesmos registros."""
        linha = client.get(self.URL, params={"ano": 2024, "estado": "ES"}).json()[0]
        cursor.execute("SELECT rendimento_bruto FROM dbo.vw_remuneracao_mensal "
                       "WHERE cargo_padronizado = ? AND ano = 2024 AND estado = 'ES'", ACE)
        valores = [float(v[0]) for v in cursor.fetchall()]
        assert len(valores) == linha["total_registros"]
        assert linha["mediana_bruta"] == pytest.approx(statistics.median(valores), abs=0.01)
        assert linha["media_bruta"] == pytest.approx(statistics.fmean(valores), abs=0.01)

    @pytest.mark.parametrize("nome", ["Inexistente", "Cargo Sem Correspondência"])
    def test_cargo_inexistente_da_404(self, client, nome):
        r = client.get(f"/cargos/padronizados/{quote(nome)}/estados/resumo")
        assert r.status_code == 404
        assert nome in r.json()["detail"]
