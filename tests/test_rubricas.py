"""
Testes do fluxo de rubricas da coleta final: levantamento (levantar_rubricas.py), universo a classificar
(dicionario_rubricas.UniversoRubricas) e montagem do dicionário (montar_dicionario_rubricas.py).

Tudo roda em pastas temporárias do pytest (tmp_path): nenhum arquivo de "TCC Textos", de referencia/ ou de
Scrapers/ é lido ou gravado, e o LLM não é chamado (as execuções são arquivos JSON montados no teste).

Uso (na raiz do backend):
    python -m pytest tests/test_rubricas.py -v
"""
import csv
import json

import pytest

import levantar_rubricas as lr
import montar_dicionario_rubricas as md
from dicionario_rubricas import DicionarioRubricas, UniversoRubricas


def _gravar_csv(caminho, linhas, colunas=DicionarioRubricas.COLUNAS_NOVAS):
    with open(caminho, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=colunas, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows([{c: l.get(c, "") for c in colunas} for l in linhas])
    return caminho


def _linha(estado, rubrica, tipo="credito", categoria="", ocorrencias=1, **extra):
    return {"estado": estado, "tipo": tipo, "rubrica": rubrica, "categoria": categoria,
            "ocorrencias": ocorrencias, "valor_medio": 1.0, "valor_maximo": 1.0, **extra}


def _execucao(pasta, modelo, n, previsoes):
    (pasta / f"Classificacao LLM {modelo} universo exec{n} TCC2.json").write_text(json.dumps(
        {"modelo": modelo, "escopo": "universo", "execucao": n, "lotes": [],
         "previsoes": [{"estado": e, "rubrica": r, "categoria": c, "natureza": ""} for e, r, c in previsoes]},
        ensure_ascii=False), encoding="utf-8")


class TestUniversoRubricas:
    def test_planilha_prevalece_e_espacos_nao_criam_rubrica(self, tmp_path):
        planilha = _gravar_csv(tmp_path / "planilha.csv", [_linha("ES", "SUBSIDIO", categoria="remuneracao_basica")])
        novas = _gravar_csv(tmp_path / "novas.csv", [_linha("ES", "SUBSIDIO  "), _linha("SP", "PVTAC", nova="sim")])
        linhas = UniversoRubricas(planilha, [novas]).linhas()
        assert [(l["estado"], l["rubrica"], l["categoria"]) for l in linhas] == [
            ("ES", "SUBSIDIO", "remuneracao_basica"), ("SP", "PVTAC", "")]


class TestMontarDicionario:
    MODELO = "modelo-teste"

    @pytest.fixture
    def cenario(self, tmp_path):
        planilha = _gravar_csv(tmp_path / "planilha.csv", [
            _linha("ES", "SUBSIDIO", categoria="remuneracao_basica", natureza_da_verba="fixa"),
            _linha("ES", "DIARIAS"),
            _linha("TRU", "TRU-1001"),                                  # levantada; o LLM votou outra coisa
            _linha("TRU", "TRU-2001", categoria="verba_eventual"),       # rótulo humano diverge da TRU/CNJ
        ])
        novas = _gravar_csv(tmp_path / "novas.csv", [_linha("SP", "PVTAC"), _linha("SP", "GECJAO")])
        for n in (1, 2, 3):
            _execucao(tmp_path, self.MODELO, n, [("ES", "DIARIAS", "indenizatoria"),
                                                 ("TRU", "TRU-1001", "vantagem_pessoal"),
                                                 ("SP", "PVTAC", "vantagem_pessoal")])   # GECJAO sem voto
        atual = _gravar_csv(tmp_path / "dicionario_atual.csv", [
            {"estado": "TRU", "tipo": "credito", "rubrica": r, "categoria": c, "classe": k, "fonte": "TRU/CNJ",
             "revisar": "", "legenda_da_fonte": leg}
            for r, c, k, leg in (("TRU-1001", "remuneracao_basica", "salario_base", "Subsídio / Provento"),
                                 ("TRU-2001", "indenizatoria", "beneficios", "Auxílio-Alimentação"),
                                 ("TRU-9002", "desconto_legal", "descontos", "IRRF"))]
            + [{"estado": "ES", "tipo": "credito", "rubrica": "ANTIGA", "categoria": "verba_eventual",
                "classe": "beneficios", "fonte": "LLM"}], md.COLUNAS)
        dicionario = md.DicionarioRubricas(self.MODELO, planilha=planilha, novas=[novas],
                                           pasta_execucoes=tmp_path, preservar_de=atual)
        return dicionario, tmp_path

    def test_precedencia_humano_tru_llm_e_pendentes_fora(self, cenario):
        dicionario, pasta = cenario
        entradas = dicionario.gravar((pasta / "textos.csv", pasta / "pipeline.csv"))
        por_rubrica = {(e["estado"], e["rubrica"]): e for e in entradas}

        assert por_rubrica[("ES", "SUBSIDIO")]["fonte"] == "gabarito humano"
        assert por_rubrica[("ES", "DIARIAS")]["fonte"] == "LLM"
        assert (por_rubrica[("TRU", "TRU-1001")]["fonte"], por_rubrica[("TRU", "TRU-1001")]["classe"]) == \
            ("TRU/CNJ", "salario_base")                                     # TRU/CNJ vence o LLM
        assert por_rubrica[("TRU", "TRU-2001")]["fonte"] == "gabarito humano"   # humano vence a TRU/CNJ ...
        assert [h["rubrica"] for h, _ in dicionario.conflitos_tru] == ["TRU-2001"]  # ... e a divergência é listada
        assert por_rubrica[("TRU", "TRU-9002")]["fonte"] == "TRU/CNJ"       # TRU/CNJ fora da planilha é mantida
        assert ("ES", "ANTIGA") not in por_rubrica                          # só TRU/CNJ é preservada do atual

        # Nova com voto do LLM entra; nova sem nenhum voto fica fora e é listada como pendente.
        assert (por_rubrica[("SP", "PVTAC")]["fonte"], por_rubrica[("SP", "PVTAC")]["classe"]) == ("LLM", "beneficios")
        assert ("SP", "GECJAO") not in por_rubrica
        assert [l["rubrica"] for l in dicionario.pendentes] == ["GECJAO"]

    def test_saida_e_lida_pela_normalizacao(self, cenario):
        dicionario, pasta = cenario
        dicionario.gravar((pasta / "textos.csv", pasta / "pipeline.csv"))
        consulta = DicionarioRubricas(pasta / "pipeline.csv")
        assert consulta.classe("TRU", "TRU-1001") == "salario_base"
        assert consulta.classe("SP", "PVTAC") == "beneficios"
        assert consulta.classe("SP", "GECJAO") is None          # continua caindo na reserva e sendo avisada
        assert "subsidioprovento" in consulta.tru_por_rotulo     # legenda TRU preservada alimenta o fallback


class TestPlanilhaRotulacao:
    @staticmethod
    def _rubrica(estado, nome, tipo="credito", ocorrencias=3):
        r = lr.Rubrica(estado, tipo, nome)
        for _ in range(ocorrencias):
            r.registrar(10.0, "2026-09")
        return r

    def test_rotulos_preservados_e_ausentes_mantidos(self, tmp_path):
        planilha = lr.PlanilhaRotulacao(tmp_path, entrada=tmp_path)
        planilha.gerar([self._rubrica("ES", "SUBSIDIO"), self._rubrica("MG", "coluna 4 (benefícios, hipótese)")])
        # rótulos feitos à mão na planilha
        from openpyxl import load_workbook
        wb = load_workbook(planilha.xlsx)
        ws = wb["Rotular"]
        cabecalho = [c.value for c in ws[1]]
        for linha in ws.iter_rows(min_row=2):
            valores = {cabecalho[i]: c for i, c in enumerate(linha)}
            valores["categoria"].value = ("remuneracao_basica" if valores["rubrica"].value == "SUBSIDIO"
                                          else "verba_eventual")
        wb.save(planilha.xlsx)

        # nova coleta: MG mudou de formato e o ES ganhou uma rubrica
        linhas, preservados, ausentes = planilha.gerar(
            [self._rubrica("ES", "SUBSIDIO", ocorrencias=5), self._rubrica("ES", "DIARIAS"),
             self._rubrica("MG", "VENCIMENTO EFETIVO CARGO")])
        por_rubrica = {(l["estado"], l["rubrica"]): l for l in linhas}
        assert por_rubrica[("ES", "SUBSIDIO")]["categoria"] == "remuneracao_basica"
        assert por_rubrica[("ES", "SUBSIDIO")]["ocorrencias"] == 5 and por_rubrica[("ES", "SUBSIDIO")]["nova"] == ""
        assert por_rubrica[("ES", "DIARIAS")]["nova"] == "sim"
        assert por_rubrica[("MG", "VENCIMENTO EFETIVO CARGO")]["classe_regra_atual"] == "salario_base"
        antiga = por_rubrica[("MG", "coluna 4 (benefícios, hipótese)")]
        assert (antiga["categoria"], antiga["nova"], antiga["classe_regra_atual"]) == \
            ("verba_eventual", "ausente na coleta", "beneficios")
        assert preservados == 1 and len(ausentes) == 1


class TestLevantamento:
    def test_complementares_sp_tru_rs_e_natureza_pr(self, tmp_path):
        for uf, nome, registros in (
            ("SP", "tce_sp_09_2026.json", [{"mes_ano": "09/2026", "proventos": [{"descricao": "Vencimentos", "valor": "10,00"}],
                                            "descontos": [], "verbas_tabelas_complementares": [
                                                {"tabela": "pvtac", "descricao": "PVTAC", "valor": "1.500,00"}]}]),
            ("RS", "tce_rs_09_2026.json", [
                {"mes_ano": "09/2026", "formato_contracheque": "TRU", "remuneracao_bruta": "R$ 1,00",
                 "rubricas_tru": [{"codigo": "TRU-1001", "rubrica": "Subsídio / Provento", "valor": "R$10,00"},
                                  {"codigo": "TRU-9002", "rubrica": "IRRF", "valor": "-R$2,00"}]},
                {"mes_ano": "09/2026", "folha": "RPM", "codigo_folha": "106", "liquido": "R$ 50,00",
                 "descontos_legais": "R$ 0,00", "vantagens_retroativas": None}]),
            ("PR", "tce_pr_09_2026.json", [{"periodo_folha": "2026.09", "natureza": "Efetivo",
                                            "natureza_descricao": "Efetivo",
                                            "financeiro": {"Vantagens Fixas [1]": 1.0, "Total Bruto [9]": 1.0}}]),
            ("PR", "tce_pr_10_2026.json", "{ arquivo truncado"),
        ):
            pasta = tmp_path / f"Dados_{uf}"
            pasta.mkdir(exist_ok=True)
            texto = registros if isinstance(registros, str) else json.dumps(registros, ensure_ascii=False)
            (pasta / nome).write_text(texto, encoding="utf-8")

        levantamento = lr.LevantamentoRubricas(tmp_path, tmp_path / "sem_mg")
        levantamento.ler_listas("SP", "Dados_SP", "tce_sp_*.json", ("proventos",), ("descontos",))
        levantamento.ler_rs()
        levantamento.ler_por_posicao("PR", "Dados_PR", "tce_pr_*.json", "financeiro", "periodo_folha")
        chaves = {(r.estado, r.tipo, r.nome): r for r in levantamento.rubricas.values()}

        assert ("SP", "credito", "PVTAC") in chaves
        assert chaves[("TRU", "credito", "TRU-1001")].legenda == "Subsídio / Provento"
        assert chaves[("TRU", "desconto", "TRU-9002")].maximo == 2.0
        assert ("RS", "credito", "remuneracao_bruta") not in chaves       # registro TRU não lê os campos antigos
        assert ("RS", "credito", "liquido_sem_detalhamento") in chaves
        assert ("PR", "credito", "Vantagens Fixas [1] — Efetivos") in chaves  # rótulo da natureza pelo código
        assert len(levantamento.ilegiveis) == 1                               # JSON truncado é pulado e listado
