"""
Testes da camada de decisões humanas da padronização de cargos (objetivo f), com cargos sintéticos.

A camada lê referencia/cargos_decisoes_humanas.csv e prevalece sobre regra e LLM. Os casos usam cargos
reais do levantamento só pelo nome ("Advogado" de SC cai na regra especialista_sc; "Servidores Efetivos Em
Atividade" não tem regra e iria ao LLM), sem ler os arquivos do projeto.
"""
import csv

import pytest

from levantar_cargos import Cargo
from padronizar_cargos import AmostraConferencia, DecisoesHumanas, ListaRevisao, Padronizacao


def _decisoes(*linhas):
    return DecisoesHumanas([{"estado": e, "cargo_original": o, "cargo_padronizado": p, "motivo": "teste",
                             "data": "2026-11-10"} for e, o, p in linhas])


def _cargo(estado, original, ocorrencias=10):
    c = Cargo(estado, original)
    for i in range(ocorrencias):
        c.registrar({"matricula": str(i), "ano": 2025, "mes": 1 + i % 12, "situacao": "Ativo",
                     "salario_base": 1000.0, "salario_bruto": 1500.0})
    return c


@pytest.fixture
def padronizacao():
    """Um cargo por regra a revisar, um da cauda já com voto simulado do LLM e um por regra comum."""
    p = Padronizacao([_cargo("SC", "Advogado"), _cargo("SC", "Servidores Efetivos Em Atividade"),
                      _cargo("RS", "Auditor De Controle Externo")])
    cauda = p.aplicar_regras()
    assert [c.original for c in cauda] == ["Servidores Efetivos Em Atividade"]
    p.decisoes["SC|Servidores Efetivos Em Atividade"] = ("Técnico ou assistente de apoio", "LLM", "2/3", True, "voto")
    return p


def _linha(p, original):
    return next(l for l in p.linhas() if l["cargo_original"] == original)


def test_decisao_humana_prevalece_sobre_regra_e_llm(padronizacao):
    padronizacao.aplicar_decisoes_humanas(_decisoes(("SC", "Advogado", "Procurador do Tribunal"),
                                                    ("SC", "Servidores Efetivos Em Atividade", "Não informado")))
    advogado = _linha(padronizacao, "Advogado")
    assert (advogado["cargo_padronizado"], advogado["fonte"], advogado["revisar"]) == ("Procurador do Tribunal", "humano", "")
    assert advogado["regra_ou_concordancia"] == "substitui regra especialista_sc: Especialista de apoio"
    rotulo = _linha(padronizacao, "Servidores Efetivos Em Atividade")
    assert (rotulo["cargo_padronizado"], rotulo["grupo"]) == ("Não informado", "nao_informado")
    assert rotulo["regra_ou_concordancia"] == "substitui LLM 2/3: Técnico ou assistente de apoio"
    # o cargo sem decisão humana não muda
    assert _linha(padronizacao, "Auditor De Controle Externo")["fonte"] == "regra"


def test_chave_ignora_diferencas_de_espaco():
    p = Padronizacao([_cargo("ES", "Auditor De Controle Externo      Chefe De Gabinete ")])
    p.aplicar_regras()
    obsoletas, _ = p.aplicar_decisoes_humanas(
        _decisoes(("ES", " Auditor De Controle Externo Chefe De Gabinete", "Comissionado de direção e chefia")))
    assert obsoletas == []
    assert p.linhas()[0]["fonte"] == "humano"


def test_relata_decisao_obsoleta_e_redundante(padronizacao):
    obsoletas, redundantes = padronizacao.aplicar_decisoes_humanas(_decisoes(
        ("SC", "Cargo Que Sumiu", "Não informado"),
        ("RS", "Auditor De Controle Externo", "Auditor de Controle Externo")))
    assert obsoletas == ["SC|Cargo Que Sumiu"]
    assert redundantes == ["RS|Auditor De Controle Externo"]


def test_rejeita_cargo_desconhecido_e_chave_repetida():
    with pytest.raises(ValueError, match="desconhecido"):
        _decisoes(("SC", "Advogado", "Advogado Público"))
    with pytest.raises(ValueError, match="repetido"):
        _decisoes(("SC", "Advogado", "Procurador do Tribunal"), ("SC", "Advogado ", "Especialista de apoio"))


def test_le_csv_com_bom_e_arquivo_ausente(tmp_path):
    assert len(DecisoesHumanas.ler(tmp_path / "nao_existe.csv")) == 0
    arquivo = tmp_path / "decisoes.csv"
    with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=DecisoesHumanas.COLUNAS, delimiter=";")
        w.writeheader()
        w.writerow({"estado": "MG", "cargo_original": "Auditor", "cargo_padronizado": "Conselheiro Substituto",
                    "motivo": "subsídio; notícia do TCE-MG", "data": "2026-11-10"})
    decisoes = DecisoesHumanas.ler(arquivo)
    assert decisoes.decidir(Cargo("MG", "Auditor"))["cargo_padronizado"] == "Conselheiro Substituto"


def test_fonte_humana_cabe_na_coluna_do_schema():
    assert len(Padronizacao.FONTE_HUMANA) <= 10   # schema.sql e load_data.py: fonte VARCHAR(10)


def test_amostra_existente_nao_e_sobrescrita(tmp_path, padronizacao):
    arquivo = tmp_path / "amostra.csv"
    arquivo.write_text("conferida pelo autor", encoding="utf-8")
    assert AmostraConferencia(padronizacao.linhas(), padronizacao.cargos).gravar(arquivo) is None
    assert arquivo.read_text(encoding="utf-8") == "conferida pelo autor"


def test_lista_revisao_exclui_amostra_e_decididos(tmp_path):
    cargos = [_cargo("SC", "Advogado"), _cargo("SC", "Professor"), _cargo("SC", "Servidores Efetivos Em Atividade"),
              _cargo("RS", "Auditor De Controle Externo")]
    p = Padronizacao(cargos)
    for c in p.aplicar_regras():
        p.decisoes[f"SC|{c.original}"] = ("Servidor de outro órgão", "LLM", "3/3", True, "voto")
    amostra = tmp_path / "amostra.csv"
    amostra.write_text("id;estado;cargo_original\n1;SC;Professor\n", encoding="utf-8-sig")
    lista = ListaRevisao(p.linhas(), cargos, _decisoes(("SC", "Advogado", "Procurador do Tribunal")), amostra)
    # Advogado (regra a revisar) tem decisão humana; Professor está na amostra; o ACE do RS é regra comum.
    assert [(e, l["cargo_original"]) for e, l in lista.selecionar()] == [("LLM", "Servidores Efetivos Em Atividade")]
    saida = tmp_path / "revisar.csv"
    linhas = lista.gravar(saida)
    assert linhas[0]["decisao_final"] == "" and linhas[0]["cargo_padronizado_automatico"] == "Servidor de outro órgão"
    with pytest.raises(FileExistsError):
        lista.gravar(saida)
