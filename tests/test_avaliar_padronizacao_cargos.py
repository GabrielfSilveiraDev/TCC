"""
Testes da avaliação da padronização de cargos (objetivo f), com amostra sintética em pasta temporária.

Cobrem a junção das três fontes (conferência às cegas, adjudicação e mapeamento) e as propriedades que
justificam a escolha dos intervalos: num estrato só de acertos, a aproximação normal e o bootstrap têm
largura zero, e o intervalo bayesiano com priori de Jeffreys, não.
"""
import csv

import pytest

from avaliar_padronizacao_cargos import (AcuraciaEstratificada, Concordancia, ConferenciaCargos, MatrizConfusao,
                                         Proporcao)


def test_wilson_com_todos_os_acertos():
    inferior, superior = Proporcao.wilson(29, 29)
    assert inferior == pytest.approx(0.883, abs=1e-3)
    assert superior == pytest.approx(1.0)


def test_kappa_contra_calculo_manual():
    # po = 35/50 = 0,7; pe = 0,5 x 0,6 + 0,5 x 0,4 = 0,5; kappa = (0,7 - 0,5) / 0,5 = 0,4
    pares = [("a", "a")] * 20 + [("b", "b")] * 15 + [("a", "b")] * 5 + [("b", "a")] * 10
    c = Concordancia(pares)
    assert c.acordos == 35
    assert c.kappa()[0] == pytest.approx(0.4)
    assert Concordancia([("a", "a"), ("b", "b")]).kappa()[0] == pytest.approx(1.0)


@pytest.fixture
def acuracia():
    universo = {"regra": 644, "regra_revisar": 42, "LLM": 43}
    return AcuraciaEstratificada({"regra": [True] * 29, "regra_revisar": [True] * 8 + [False] * 2,
                                  "LLM": [True] * 11 + [False] * 9}, universo)


def test_ponderada_pelo_universo(acuracia):
    assert acuracia.pontual() == pytest.approx((644 + 42 * 0.8 + 43 * 0.55) / 729)
    assert acuracia.pontual(corrigidos=True) == pytest.approx((644 + 10 + 32 * 0.8 + 20 + 23 * 0.55) / 729)


def test_estrato_sem_erros_nao_degenera_no_bayesiano():
    so_regra = AcuraciaEstratificada({"regra": [True] * 29}, {"regra": 644})
    assert so_regra.normal() == pytest.approx((1.0, 1.0))
    assert so_regra.bootstrap(reamostras=2000) == pytest.approx((1.0, 1.0))
    inferior, superior, _, _ = so_regra.bayes(sorteios=20000)
    assert inferior < 0.97 and superior <= 1.0


def test_ordem_dos_intervalos(acuracia):
    p = acuracia.pontual()
    bonf, simples = acuracia.wilson_bonferroni(), acuracia.wilson_simples()
    bayes = acuracia.bayes(sorteios=20000)
    assert bonf[0] < simples[0] < bayes[0] < p
    assert acuracia.bayes(sorteios=20000, corrigidos=True)[0] > bayes[0]


def _gravar(arquivo, linhas, delimitador):
    with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=delimitador)
        w.writeheader()
        w.writerows(linhas)


def _mapa(estado, original, cargo, fonte, revisar=""):
    return {"estado": estado, "cargo_original": original, "cargo_padronizado": cargo, "fonte": fonte,
            "revisar": revisar, "ocorrencias": 5, "matriculas": 1}


@pytest.fixture
def arquivos(tmp_path):
    conferida = [
        {"id": 1, "estado": "SC", "cargo_original": "Advogado ", "cargo_padronizado_conferencia": "Procurador do Tribunal"},
        {"id": 2, "estado": "RS", "cargo_original": "Auditor De Controle Externo",
         "cargo_padronizado_conferencia": "Auditor de Controle Externo"},
    ]
    adjudicacao = [{"id": 1, "estado": "SC", "cargo_original": "Advogado", "resposta_humana": "Procurador do Tribunal",
                    "resposta_automatica": "Especialista de apoio", "fonte_automatica": "regra (revisar)",
                    "decisao_final": "Procurador do Tribunal"}]
    # o Advogado já tem a decisão humana no mapeamento; estrato e resposta automática vêm da adjudicação
    mapeamento = [_mapa("SC", "Advogado", "Procurador do Tribunal", "humano"),
                  _mapa("RS", "Auditor De Controle Externo", "Auditor de Controle Externo", "regra")]
    caminhos = tmp_path / "conferida.csv", tmp_path / "adjudicacao.csv", tmp_path / "mapa.csv"
    for caminho, linhas, d in zip(caminhos, (conferida, adjudicacao, mapeamento), (",", ";", ";")):
        _gravar(caminho, linhas, d)
    return caminhos


def test_junta_conferencia_adjudicacao_e_mapeamento(arquivos):
    itens = {i.id: i for i in ConferenciaCargos(*arquivos).itens()}
    advogado, ace = itens[1], itens[2]
    assert (advogado.estrato, advogado.automatico, advogado.verdade) == ("regra_revisar", "Especialista de apoio",
                                                                         "Procurador do Tribunal")
    assert advogado.divergente and not advogado.acerto_automatico and advogado.acerto_autor
    assert (ace.estrato, ace.divergente, ace.acerto_automatico) == ("regra", False, True)
    matriz = MatrizConfusao(list(itens.values()), "automatico")
    assert matriz.contagem[("apoio", "apoio")] == 1 and matriz.acertos() == 2   # erro dentro do grupo


def test_divergencia_sem_adjudicacao_e_erro(arquivos):
    conferida, adjudicacao, mapa = arquivos
    _gravar(adjudicacao, [{"id": 9, "estado": "", "cargo_original": "", "resposta_humana": "", "resposta_automatica": "",
                           "fonte_automatica": "", "decisao_final": ""}], ";")
    with pytest.raises(ValueError, match="divergência sem adjudicação"):
        ConferenciaCargos(conferida, adjudicacao, mapa).itens()
