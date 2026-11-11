"""
Testes do detector de renomeações de cargo (objetivo f), com dados sintéticos e sem ler os arquivos reais.

O tribunal sintético tem, ao longo de oito meses, os quatro padrões que o método precisa separar:
    renomeação     — 40 "Analista De Controle" passam juntos a "Auditor De Controle Externo" em 05/2025;
    grafia         — 30 "Técnico Da Fiscalização" passam a "Tec. Fiscalizacao" em 03/2025;
    oscilação      — 12 "Assessor De Gabinete" aparecem como "Servidores Em Cargo Comissionado" só em 04/2025;
    individual     — um "Técnico" promovido a "Chefe De Seção" em 06/2025.
"""
import csv

import pytest

from detectar_renomeacoes_cargos import (Classificador, ComparadorNomes, Conferencia, HistoricoTribunal, Limiares,
                                         Normas, TesteConcentracao)

MESES = range(1, 9)


def _registros():
    regs = []

    def add(prefixo, n, cargo_do_mes):
        for m in range(n):
            for mes in MESES:
                regs.append({"matricula": f"{prefixo}{m}", "ano": 2025, "mes": mes, "folha": "UNICA",
                             "cargo": cargo_do_mes(m, mes)})

    add("A", 40, lambda m, mes: "Analista De Controle" if mes < 5 else "Auditor De Controle Externo")
    add("T", 30, lambda m, mes: "Técnico Da Fiscalização" if mes < 3 else "Tec. Fiscalizacao")
    add("G", 12, lambda m, mes: "Servidores Em Cargo Comissionado" if mes == 4 else "Assessor De Gabinete")
    add("P", 60, lambda m, mes: "Chefe De Seção" if m == 0 and mes >= 6 else "Técnico")
    return regs


@pytest.fixture(scope="module")
def episodios():
    historicos = {"XX": HistoricoTribunal("XX", _registros())}
    grupos = historicos["XX"].grupos()
    TesteConcentracao.aplicar(grupos, historicos)
    return {(e.antigo, e.novo): e for e in Classificador(historicos, Limiares()).classificar(grupos)}


def test_classes_dos_quatro_padroes(episodios):
    assert episodios[("Analista De Controle", "Auditor De Controle Externo")].classe == "renomeacao"
    assert episodios[("Técnico Da Fiscalização", "Tec. Fiscalizacao")].classe == "grafia"
    assert episodios[("Assessor De Gabinete", "Servidores Em Cargo Comissionado")].classe == "reorganizacao"
    assert episodios[("Servidores Em Cargo Comissionado", "Assessor De Gabinete")].classe == "reorganizacao"
    assert episodios[("Técnico", "Chefe De Seção")].classe == "individual"


def test_metricas_da_renomeacao(episodios):
    e = episodios[("Analista De Controle", "Auditor De Controle Externo")]
    assert (e.matriculas, e.em_risco, e.inicio) == (40, 40, "2025-05")
    assert e.proporcao == 1 and e.residual == 0 and e.permanencia == 1
    assert e.concentrado and min(g.p_ajustado for g in e.grupos) < 1e-6


def test_oscilacao_nao_permanece_e_volta(episodios):
    assert episodios[("Assessor De Gabinete", "Servidores Em Cargo Comissionado")].permanencia == 0
    volta = episodios[("Servidores Em Cargo Comissionado", "Assessor De Gabinete")]
    assert volta.permanencia == 1 and volta.retorno == 1          # só o retorno separa a volta de uma renomeação
    assert episodios[("Analista De Controle", "Auditor De Controle Externo")].retorno == 0


@pytest.mark.parametrize("a, b, similaridade, cobertura", [
    ("Assessor Técnico De Gabinete", "Asses.Tecn.Gabinete", 1, 1),          # abreviação por truncamento (SP)
    ("Agente Da Fiscalização", "Agente De Fiscalizacao", 1, 1),             # acento e preposição
    ("Analista De Controle Externo", "Auditor De Controle Externo", 2 / 3, 2 / 3),   # renomeação (MG)
    ("Conselheiro", "Conselheiro Tribun.Contas", 1 / 3, 1),                 # um nome contém o outro
    ("Agente De Fiscalizacao", "Auditor De Controle Externo", 0, 0),
    ("", "Auditor", 0, 0),
])
def test_comparador_nomes(a, b, similaridade, cobertura):
    r = ComparadorNomes.comparar(a, b)
    assert r["similaridade"] == pytest.approx(similaridade)
    assert r["cobertura"] == pytest.approx(cobertura)


def test_termo_de_uma_letra_nao_e_abreviacao():
    assert not ComparadorNomes.casam("i", "informatica")
    assert ComparadorNomes.casam("ag", "agente")


def test_conferencia_preserva_rotulo_e_conferido(tmp_path, episodios):
    arquivo = tmp_path / "conferencia.csv"
    Conferencia(arquivo).gravar(list(episodios.values()))
    with open(arquivo, encoding="utf-8-sig", newline="") as f:
        linhas = list(csv.DictReader(f, delimiter=";"))
    for l in linhas:
        l.update(rotulo_referencia="individual", justificativa="x", conferido="ok")
    with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
        w.writeheader()
        w.writerows(linhas)
    Conferencia(arquivo).gravar(list(episodios.values()))          # regenerar não apaga a conferência
    regravada = Conferencia(arquivo)
    assert regravada.conferidos() == len(linhas)
    assert {l["rotulo_referencia"] for l in regravada.rotulos.values()} == {"individual"}


def test_normas_casam_sem_acento_e_preposicao(tmp_path):
    arquivo = tmp_path / "normas.csv"
    arquivo.write_text("evento;tribunal;cargo_antigo;cargo_novo;norma;dispositivo;vigencia;referencia_bib;situacao\n"
                       "XX-1;XX;Analista de Controle;Auditor de Controle Externo;Lei 1/2025;art. 1º;2025-04-01;x;"
                       "confirmada\n", encoding="utf-8")
    normas = Normas(arquivo)
    assert normas.indice[Normas.chave("XX", "ANALISTA DE CONTROLE", "Auditor Controle Externo")]["norma"] == "Lei 1/2025"
    assert len(normas.confirmadas(["XX"])) == 1 and normas.confirmadas(["YY"]) == []
