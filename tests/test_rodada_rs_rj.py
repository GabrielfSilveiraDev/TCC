"""
test_rodada_rs_rj.py — Código da integração do RS (coleta completa) e do RJ pelo RHSys (13/11/2026), fora da
normalização (que está em test_normalize_data.py): decomposição e padronização dos cargos do RJ, trava de remoção
em massa com número declarado, fontes RS e RJ da validação amostral e avaliação da padronização com um par que saiu
da base. Sem banco e sem rede: conexão e HTTP simulados.
"""

from types import SimpleNamespace
from unittest import mock

import pytest

import load_data as ld
import validar_amostra as va
from avaliar_padronizacao_cargos import ConferenciaCargos
from levantar_cargos import Cargo, DecompositorCargo
from padronizar_cargos import RegrasCargos
from registro_descartes import RegistroDescartes


# ---------------------------------------------------------------- cargos do RJ (RHSys)

@pytest.mark.parametrize("cargo, base, nivel", [
    ("Analista - Área De Controle Externo Analista 2", "Analista - Área De Controle Externo", "ANALISTA 2"),
    ("Técnico Tecnico 1", "Técnico", "TECNICO 1"),
    ("Motorista-Segurança Auxiliar 3", "Motorista-Segurança", "AUXILIAR 3"),
    ("Assessor Ccdal-4", "Assessor", "CCDAL-4"),
    ("Chefe De Gabinete Cg", "Chefe De Gabinete", "CG"),
    ("Conselheiro Inativo 6101800", "Conselheiro Inativo", "6101800"),
])
def test_decompositor_separa_classe_e_simbolo_do_rj(cargo, base, nivel):
    partes = DecompositorCargo.decompor(cargo)
    assert (partes.base, partes.nivel) == (base, nivel)


@pytest.mark.parametrize("cargo", ["Assessor Técnico Iii", "Auditor De Controle Externo - N02", "Aadm-4",
                                   "Analista De Controle Externo"])
def test_decompositor_nao_muda_os_outros_tribunais(cargo):
    # Conferido em 13/11/2026 nos 745 pares de cargos_padronizados.csv: nenhuma decomposição fora do RJ mudou.
    assert DecompositorCargo.decompor(cargo).nivel in ("III", "N02", "4", "")


@pytest.mark.parametrize("estado, cargo, padronizado, revisar", [
    ("RJ", "Analista - Área De Controle Externo Analista 1", "Auditor de Controle Externo", False),
    ("RJ", "Técnico De Notificações Tecnico 2", "Técnico de Controle Externo", False),
    ("RJ", "Auxiliar Administrativo Auxiliar 1", "Auxiliar de Controle Externo", False),
    ("RJ", "Motorista-Segurança Auxiliar 1", "Auxiliar de Controle Externo", True),
    ("RJ", "Contador-Chefe Ccdal-1", "Comissionado de direção e chefia", False),
    ("RJ", "Subprocurador-Geral Sa", "Comissionado de direção e chefia", False),
    ("RJ", "Assistente Ccdal-5", "Comissionado de assessoramento", False),
    ("RJ", "Procurador Do Ministério Público Especial", "Procurador de Contas", False),
    ("RJ", "Cedidos Procuradores", "Servidor de outro órgão", False),
    ("RJ", "Efetivo - Aposentados", "Aposentado sem cargo informado", False),
    # o "Técnico" sem complemento só é Técnico de Controle Externo no RJ
    ("ES", "Técnico", None, None),
])
def test_regras_dos_cargos_do_rj(estado, cargo, padronizado, revisar):
    regra = RegrasCargos.decidir(Cargo(estado, cargo))
    if padronizado is None:
        assert regra is None or regra.cargo != "Técnico de Controle Externo"
    else:
        assert (regra.cargo, regra.revisar) == (padronizado, revisar)


# ---------------------------------------------------------------- trava de remoção em massa

def _conexao(existentes, a_remover):
    cursor = mock.MagicMock()
    cursor.fetchone.return_value = (existentes, a_remover)
    cursor.fetchall.return_value = [("DELETE", a_remover)]
    conn = mock.MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


def _carregar(conn, autorizada=None, permitir=False, destino=ld.FATO):
    registro = RegistroDescartes("teste", pasta=mock.MagicMock())
    carga = SimpleNamespace(carga_id=1, contagens=__import__("collections").Counter())
    registros = [{"estado": "RS", "matricula": "1", "ano": 2026, "mes": 1, "folha": "101 MENSAL",
                  "tipo_folha": "NORMAL", "salario_base": 1, "beneficios": 0, "descontos": 0}]
    with mock.patch.object(ld, "upsert_cargos", return_value={}):
        resultado = ld.load_records(registros, conn, {"RS": 4}, registro, carga, permitir_remocao_em_massa=permitir,
                                    remocao_autorizada=autorizada, destino=destino)
    return resultado, [o["motivo"] for o in registro._ocorrencias]


def _merge_executado(cursor):
    return any("MERGE" in str(c.args[0]) for c in cursor.execute.call_args_list)


def test_sem_declaracao_a_trava_de_5_por_cento_continua_recusando():
    conn, cursor = _conexao(100, 50)
    (gravadas, erros), motivos = _carregar(conn)
    assert (gravadas, erros) == (0, 1)
    assert motivos == ["remocao_em_massa_recusada"]
    conn.rollback.assert_called()
    assert not _merge_executado(cursor)


def test_sem_declaracao_remocao_abaixo_do_limite_passa_como_antes():
    conn, cursor = _conexao(100, 5)          # 5% não passa do limite (> 5%)
    (gravadas, erros), motivos = _carregar(conn)
    assert (gravadas, erros) == (1, 0)
    assert motivos == []
    assert _merge_executado(cursor)


def test_permitir_remocao_em_massa_continua_valendo_e_fica_no_log():
    conn, _ = _conexao(100, 50)
    (gravadas, erros), motivos = _carregar(conn, permitir=True)
    assert (gravadas, erros) == (1, 0)
    assert motivos == ["remocao_em_massa_permitida_sem_contagem"]


def test_remocao_declarada_com_o_numero_exato_passa_e_fica_no_log():
    conn, cursor = _conexao(100, 50)
    (gravadas, erros), motivos = _carregar(conn, ld.RemocaoAutorizada(50, "troca de fonte"))
    assert (gravadas, erros) == (1, 0)
    assert motivos == ["remocao_em_massa_autorizada"]
    assert _merge_executado(cursor)


@pytest.mark.parametrize("existentes, a_remover, declarada", [
    (100, 51, 50),    # remove mais que o declarado
    (100, 49, 50),    # remove menos que o declarado
    (100, 3, 50),     # abaixo do limite de 5%, mas diferente do declarado
    (100, 0, 50),     # não remove nada
])
def test_remocao_declarada_com_outro_numero_aborta(existentes, a_remover, declarada):
    conn, cursor = _conexao(existentes, a_remover)
    (gravadas, erros), motivos = _carregar(conn, ld.RemocaoAutorizada(declarada, "troca de fonte"))
    assert (gravadas, erros) == (0, 1)
    assert motivos == ["remocao_em_massa_recusada"]
    conn.rollback.assert_called()
    assert not _merge_executado(cursor)


def test_destino_alternativo_filtra_pela_fonte_e_nao_toca_o_fato():
    destino = ld.Destino.alternativa("RJ_PORTAL_ANTIGO")
    sql = destino.merge_sql()
    assert "MERGE dbo.fato_remuneracao_fonte_alternativa" in sql
    assert "t.fonte = ?" in sql and "DELETE" in sql
    assert destino.params_merge(7) == ["RJ_PORTAL_ANTIGO", "RJ_PORTAL_ANTIGO", 7, "RJ_PORTAL_ANTIGO"]
    assert sql.count("?") == len(destino.params_merge(7))
    assert destino.contagem_sql().count("?") == len(destino.params_contagem(7))
    conn, cursor = _conexao(100, 0)
    _carregar(conn, destino=destino)
    merge = next(c for c in cursor.execute.call_args_list if "MERGE" in str(c.args[0]))
    assert "fato_remuneracao_fonte_alternativa" in merge.args[0] and "RJ_PORTAL_ANTIGO" in merge.args[1:]


def test_destino_padrao_continua_o_merge_do_fato():
    sql = ld.FATO.merge_sql()
    assert "MERGE dbo.fato_remuneracao WITH" in sql and "fonte" not in sql
    assert ld.FATO.params_merge(7) == [7] and sql.count("?") == 1


# ---------------------------------------------------------------- validação amostral: RJ (RHSys) e RS (por folha)

RUBRICAS_API = [
    {"conta": 11, "descricao": "VENCIMENTO", "sinal": "+", "valor": 1000.0, "colunaMviewRemuneracao": "vlremuneracaoefetivo"},
    {"conta": 81, "descricao": "13 SALARIO ATI", "sinal": "+", "valor": 800.0, "colunaMviewRemuneracao": "vlr13"},
    {"conta": 4071, "descricao": "IMP RENDA 13S", "sinal": "-", "valor": 100.0, "colunaMviewRemuneracao": "vlr13"},
    {"conta": 4071, "descricao": "IMP RENDA 13S", "sinal": "-", "valor": 100.0, "colunaMviewRemuneracao": "vlrirrf"},
    {"conta": 0, "descricao": "LIQUIDO", "sinal": "+", "valor": 1600.0, "colunaMviewRemuneracao": "vlrendimentoliquido"},
]


@pytest.mark.parametrize("folha, esperado", [("MENSAL", (1000.0, 0.0, 1000.0)), ("13º SALARIO", (800.0, 100.0, 700.0))])
def test_fonte_rj_recompoe_a_folha_pedida(monkeypatch, folha, esperado):
    fonte = va.FonteRJ()
    monkeypatch.setattr(fonte, "_get", lambda caminho, **p: {"dados": {"detalhesValorColuna": RUBRICAS_API}})
    item = SimpleNamespace(matricula="003049", ano=2023, mes=12, folha=folha, folha_origem="RHSys | ...")
    valores = fonte.consultar(item)
    assert (valores.bruto, valores.descontos, valores.liquido) == esperado


def test_fonte_rj_sem_13o_na_fonte_e_nao_localizado(monkeypatch):
    fonte = va.FonteRJ()
    monkeypatch.setattr(fonte, "_get", lambda caminho, **p: {"dados": {"detalhesValorColuna": RUBRICAS_API[:1]}})
    item = SimpleNamespace(matricula="003049", ano=2023, mes=12, folha="13º SALARIO", folha_origem="RHSys")
    with pytest.raises(va.NaoLocalizado):
        fonte.consultar(item)


def _pagina_rs(pagina, periodo, folha, pares):
    dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in pares.items())
    return (f"<input id='P{pagina}_PERIODO_TXT' value='{periodo}'>"
            f"<select id='P{pagina}_FOLHA'><option value='{folha}' selected>X</option></select><dl>{dl}</dl>")


def test_fonte_rs_pede_a_folha_pelo_codigo_e_normaliza_a_pagina(monkeypatch):
    fonte = va.FonteRS()
    urls = []
    pares = {"Remuneração Total Bruta": "R$ 35.462,22", "Parcelas Indenizatórias": "R$ 2.098,99",
             "Abono de Permanência": "R$ 5.626,52", "Descontos Legais": "R$ -14.457,13",
             "Total Líquido Após Descontos Legais": "R$ 28.730,60"}

    def requisitar(metodo, url, **kwargs):
        urls.append(url)
        return SimpleNamespace(text=_pagina_rs(14, "04/2023", "101", pares))

    monkeypatch.setattr(fonte, "_requisitar", requisitar)
    item = SimpleNamespace(matricula="13073915", ano=2023, mes=4, folha="101 MENSAL")
    valores = fonte.consultar(item)
    assert (valores.bruto, valores.descontos, valores.liquido) == (43187.73, 14457.13, 28730.6)
    assert urls[0].endswith("P14_MATRICULA,P14_PERIODO,P14_FOLHA:13073915,202304,101")


def test_fonte_rs_folha_diferente_da_pedida_e_nao_localizada(monkeypatch):
    fonte = va.FonteRS()
    monkeypatch.setattr(fonte, "_requisitar", lambda m, u, **k: SimpleNamespace(
        text=_pagina_rs(14, "04/2023", "156", {"Vantagens Retroativas": "R$ 1,00"})))
    with pytest.raises(va.NaoLocalizado):
        fonte.consultar(SimpleNamespace(matricula="1", ano=2023, mes=4, folha="101 MENSAL"))


# ---------------------------------------------------------------- avaliação da padronização

def test_par_que_saiu_da_base_e_reconstituido_pela_regra():
    linha = {"id": "1", "estado": "RJ", "cargo_original": "Ocupante Exclusivamente De Cargo Em Comissao ",
             "ocorrencias": "11397", "matriculas": "390"}
    mapa = ConferenciaCargos._mapa_pela_regra(linha)
    assert (mapa["cargo_padronizado"], mapa["fonte"], mapa["revisar"]) == ("Comissionado sem especificação", "regra", "")
    assert ConferenciaCargos._estrato(mapa) == "regra"
