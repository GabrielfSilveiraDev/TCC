"""
Testes das mudanças de cargo do levantamento (objetivo f), com dados sintéticos em pasta temporária.

O caso reproduz o defeito visto em MG: na competência da aposentadoria, a matrícula aparece com o cargo na
folha principal ("TIPO 1") e como "Aposentado" numa segunda folha ("TIPO 2"). Ordenar só por (ano, mês) e
pelo texto do cargo punha "Aposentado" antes de "Auditor" e criava a troca falsa "Aposentado -> Auditor".
"""
import json

from levantar_cargos import LevantamentoCargos


def _registro(matricula, ano, mes, folha, cargo):
    return {"estado": "MG", "matricula": matricula, "ano": ano, "mes": mes, "folha": folha, "cargo": cargo,
            "situacao": "", "salario_base": 1.0, "salario_bruto": 1.0}


def _levantar(tmp_path, registros):
    (tmp_path / "remuneracoes_mg.json").write_text(json.dumps(registros), encoding="utf-8")
    cargos, _ = LevantamentoCargos(pasta=tmp_path, estados=("MG",)).ler_estado("MG")
    return {c.original: c.transicoes for c in cargos}


def test_segunda_folha_do_mes_nao_cria_troca_falsa(tmp_path):
    registros = [
        _registro("1", 2025, 9, "TIPO 1", "Auditor De Controle Externo"),
        _registro("1", 2025, 10, "TIPO 1", "Auditor De Controle Externo"),
        _registro("1", 2025, 10, "TIPO 2", "Aposentado"),
        _registro("1", 2025, 11, "TIPO 1", "Aposentado"),
        # outras matrículas só com a folha principal, para "TIPO 1" ser a mais frequente
        *[_registro(str(m), 2025, mes, "TIPO 1", "Oficial De Controle Externo") for m in range(2, 5) for mes in (9, 10)],
    ]
    transicoes = _levantar(tmp_path, registros)
    assert transicoes["Auditor De Controle Externo"] == {"-> Aposentado": 1}
    assert transicoes["Aposentado"] == {"<- Auditor De Controle Externo": 1}


def test_renomeacao_e_cargos_repetidos(tmp_path):
    registros = [_registro("1", 2025, mes, "TIPO 1", "Analista De Controle Externo") for mes in (8, 9, 10)]
    registros += [_registro("1", 2025, mes, "TIPO 1", "Auditor De Controle Externo") for mes in (11, 12)]
    transicoes = _levantar(tmp_path, registros)
    assert transicoes["Analista De Controle Externo"] == {"-> Auditor De Controle Externo": 1}
    assert transicoes["Auditor De Controle Externo"] == {"<- Analista De Controle Externo": 1}


def test_folha_principal_e_a_mais_frequente():
    registros = [{"folha": "TIPO 2"}] + [{"folha": "TIPO 1"}] * 3 + [{"folha": "FOLHA 0"}]
    assert LevantamentoCargos.ordem_das_folhas(registros) == {"TIPO 1": 0, "FOLHA 0": 1, "TIPO 2": 2}
