"""
test_normalize_data.py — Testes dos formatos da coleta final em normalize_data.py (unittest, sem dependências).

Cada teste monta um registro mínimo no formato gravado pelo coletor (conferido nos arquivos de
Scrapers/coleta_final em 10/11/2026) e verifica a regra comum: bruto = base + benefícios = soma dos créditos.

Uso (na raiz do backend; o pytest.ini põe a raiz no sys.path):
    python -m pytest tests/test_normalize_data.py -v
"""

import unittest
from pathlib import Path

import normalize_data as nd
from registro_descartes import RegistroDescartes


class _Base(unittest.TestCase):
    def setUp(self):
        self.registro = RegistroDescartes("teste", pasta=Path("nao_gravado"))

    def avisos(self, motivo):
        return [o for o in self.registro._ocorrencias if o["motivo"] == motivo]

    def assertIdentidades(self, rec):
        self.assertAlmostEqual(rec["salario_base"] + rec["beneficios"], rec["salario_bruto"], places=2)
        self.assertAlmostEqual(rec["salario_bruto"] - rec["descontos"], rec["salario_liquido"], places=2)


class TesteContrachequeTRU(_Base):
    def test_mg_bruto_inclui_indenizatorias_que_o_totalbruto_exclui(self):
        linha = {"TRU-1001": "41845,48", "TRU-1004": "4184,54", "TRU-2001": "16110,50", "TRU-2007": "6259,47",
                 "TRU-9002": "9687,94", "TRU-9003": "7117,48", "TRU-1005": None}
        valores = nd._registro_tru("MG", {}, nd.ContrachequeTRU.de_planilha_mg(linha),
                                   {"bruto": 46030.02, "descontos": 16805.42, "liquido": 29224.60}, self.registro, "2026-08")
        self.assertAlmostEqual(valores["salario_bruto"], 41845.48 + 4184.54 + 16110.50 + 6259.47, places=2)
        self.assertAlmostEqual(valores["salario_base"], 41845.48, places=2)          # TRU-1001 = subsídio
        self.assertAlmostEqual(valores["descontos"], 16805.42, places=2)
        self.assertIdentidades(valores)
        self.assertEqual(len(self.avisos("tru_total_bruto_difere_da_soma_dos_creditos")), 1)
        self.assertFalse(self.avisos("tru_liquido_diverge"))

    def test_rs_deducao_negativa_entra_com_sinal(self):
        # Caso real (09/2026): TRU-9001 negativo; total de descontos publicado = −8.262,89.
        rubricas = [{"codigo": c, "valor": v, "rubrica": ""} for c, v in (
            ("TRU-1201", "R$41.845,49"), ("TRU-1204", "-R$2.032,68"), ("TRU-9001", "-R$24.442,08"),
            ("TRU-9002", "R$8.962,99"), ("TRU-9003", "R$7.209,62"), ("TRU-9004", "R$6,58"),
            ("TRU-2207", "R$2.652,62"), ("TRU-2210", "R$12.553,64"))]
        valores = nd._registro_tru("RS", {}, nd.ContrachequeTRU.de_rubricas_rs(rubricas),
                                   {"bruto": 55019.07, "descontos": -8262.89, "liquido": 63281.96}, self.registro, "2026-09")
        # A dedução negativa (devolução de abate-teto) vira crédito: o banco exige descontos >= 0 (CHK_fato_descontos)
        # e o líquido publicado continua igual.
        self.assertAlmostEqual(valores["salario_bruto"], 55019.07 + 24442.08, places=2)
        self.assertAlmostEqual(valores["descontos"], -8262.89 + 24442.08, places=2)
        self.assertAlmostEqual(valores["salario_liquido"], 63281.96, places=2)
        self.assertGreaterEqual(valores["descontos"], 0)
        self.assertEqual([o["motivo"] for o in self.registro._ocorrencias], ["tru_desconto_negativo_tratado_como_credito"])


class TesteRS(_Base):
    BASE = {"mes_ano": "09/2026", "matricula": "1", "nome": "x", "situacao": "Inativos", "cargo": "AUDITOR",
            "remuneracao_bruta": "R$ 10.000,00", "parcelas_indenizatorias": "R$ 1.000,00",
            "abono_permanencia": None, "terco_ferias": None, "gratificacao_natalina": "R$ 0,00",
            "descontos_legais": "R$ -2.000,00", "liquido": "R$ 9.000,00"}

    def test_folhas_do_mesmo_mes_tem_chaves_distintas_e_inativo_sem_abono(self):
        recs = nd._parse_rs([{**self.BASE, "folha": "MENSAL", "codigo_folha": "101"},
                             {**self.BASE, "folha": "MENSAL", "codigo_folha": "201"},
                             {**self.BASE, "folha": "RETROATIVOS-PODERES", "codigo_folha": "156",
                              "remuneracao_bruta": None, "parcelas_indenizatorias": None,
                              "vantagens_retroativas": "R$ 8.500,00", "descontos_legais": "R$ -602,00",
                              "liquido": "R$ 7.898,00"}], self.registro)
        self.assertEqual([r["folha"] for r in recs], ["101 MENSAL", "201 MENSAL", "156 RETROATIVOS-PODERES"])
        # RETROATIVO não existe no CHECK de tipo_folha do schema: a folha de retroativos é uma folha suplementar.
        self.assertEqual([r["tipo_folha"] for r in recs], ["NORMAL", "NORMAL", "SUPLEMENTAR"])
        self.assertEqual(recs[0]["salario_bruto"], 11000.0)
        self.assertEqual(recs[0]["situacao"], "Inativo/Aposentado")
        self.assertEqual(recs[2]["beneficios"], 8500.0)              # retroativos entram como benefício
        for r in recs:
            self.assertIdentidades(r)
        self.assertFalse(self.avisos("liquido_diverge_de_bruto_menos_descontos"))

    def test_folha_que_so_publica_liquido_nao_some(self):
        rec = nd._parse_rs([{**self.BASE, "folha": "RPM", "codigo_folha": "106", "remuneracao_bruta": None,
                             "parcelas_indenizatorias": None, "gratificacao_natalina": None,
                             "descontos_legais": "R$ 0,00", "liquido": "R$ 13.948,50"}], self.registro)[0]
        self.assertEqual((rec["salario_bruto"], rec["descontos"]), (13948.5, 0.0))
        self.assertEqual(len(self.avisos("folha_publica_so_o_liquido")), 1)

    def test_folha_so_com_descontos_e_liquido_fecha_no_liquido(self):
        # Caso real (11659653, 12/2022, RPM 102): nenhum crédito, descontos 6.449,53 e líquido 12.645,69.
        rec = nd._parse_rs([{**self.BASE, "folha": "RPM", "codigo_folha": "102", "remuneracao_bruta": None,
                             "parcelas_indenizatorias": None, "gratificacao_natalina": None,
                             "descontos_legais": "R$ -6.449,53", "liquido": "R$ 12.645,69"}], self.registro)[0]
        self.assertEqual((rec["salario_bruto"], rec["descontos"], rec["salario_liquido"]), (19095.22, 6449.53, 12645.69))
        self.assertFalse(self.avisos("liquido_diverge_de_bruto_menos_descontos"))

    def test_pensionista_tru(self):
        rec = nd._parse_rs([{"mes_ano": "09/2026", "matricula": "PENS-30210-1", "nome": "y", "situacao": "Pensionista",
                             "cargo_instituidor": "CONSELHEIRO", "folha": None, "codigo_folha": None,
                             "formato_contracheque": "TRU", "total_bruto": "R$ 10.496,86",
                             "total_descontos": "R$ 2.756,62", "total_liquido": "R$ 7.740,24",
                             "rubricas_tru": [{"codigo": "TRU-1301", "valor": "R$10.496,86"},
                                              {"codigo": "TRU-9002", "valor": "R$1.000,00"},
                                              {"codigo": "TRU-9003", "valor": "R$1.756,62"}]}], self.registro)[0]
        self.assertEqual((rec["matricula"], rec["folha"], rec["situacao"]), ("PENS-30210-1", "UNICA", "Pensionista"))
        self.assertEqual(rec["cargo"], "Pensionista (Conselheiro)")
        self.assertEqual(rec["salario_base"], 10496.86)
        self.assertIdentidades(rec)

    def test_terco_ja_contido_no_bruto_nao_e_somado_de_novo(self):
        # Caso das notas da coleta: 34.550,59 + 838,64 − 13.782,82 = 21.606,41, com terço de 3.455,05 publicado à parte.
        rec = nd._parse_rs([{**self.BASE, "folha": "MENSAL", "codigo_folha": "101",
                             "remuneracao_bruta": "R$ 34.550,59", "parcelas_indenizatorias": "R$ 838,64",
                             "terco_ferias": "R$ 3.455,05", "descontos_legais": "R$ -13.782,82",
                             "liquido": "R$ 21.606,41"}], self.registro)[0]
        self.assertEqual(rec["salario_bruto"], 35389.23)
        self.assertEqual(rec["salario_liquido"], 21606.41)
        self.assertEqual(len(self.avisos("terco_ferias_ja_contido_no_bruto")), 1)
        self.assertFalse(self.avisos("liquido_diverge_de_bruto_menos_descontos"))

    def test_credito_que_a_pagina_de_inativo_nao_publica_vem_do_liquido(self):
        # Caso da validação amostral (13073915, 04/2023, MENSAL 101): a página de inativo não publica o abono de
        # 5.626,52, mas o líquido publicado (28.730,60) o inclui; a página de efetivos mostra o abono.
        rec = nd._parse_rs([{**self.BASE, "mes_ano": "04/2023", "folha": "MENSAL", "codigo_folha": "101",
                             "remuneracao_bruta": "R$ 35.462,22", "parcelas_indenizatorias": "R$ 2.098,99",
                             "descontos_legais": "R$ -14.457,13", "liquido": "R$ 28.730,60"}], self.registro)[0]
        self.assertEqual((rec["salario_bruto"], rec["salario_liquido"]), (43187.73, 28730.6))
        self.assertEqual(len(self.avisos("credito_nao_detalhado_inferido_do_liquido")), 1)
        self.assertFalse(self.avisos("liquido_diverge_de_bruto_menos_descontos"))

    def test_terco_separado_continua_somado(self):
        rec = nd._parse_rs([{**self.BASE, "folha": "MENSAL", "codigo_folha": "101", "terco_ferias": "R$ 1.000,00",
                             "liquido": "R$ 10.000,00"}], self.registro)[0]
        self.assertEqual(rec["salario_bruto"], 12000.0)
        self.assertFalse(self.avisos("terco_ferias_ja_contido_no_bruto"))

    def test_diarias_do_cedido_entram_uma_vez_e_as_copias_ficam_iguais(self):
        # O cedido aparece na lista de efetivos (sem a seção "Diárias") e na de cedidos (com ela, repetida em
        # todas as folhas da página). As diárias vão só para a MENSAL, e as duas cópias da MENSAL ficam iguais.
        efetivo = {**self.BASE, "situacao": "Ativos", "folha": "MENSAL", "codigo_folha": "101"}
        cedido = {**efetivo, "situacao": "Servidores cedidos", "total_diarias_pagas": "R$ 548,46",
                  "total_indenizacao_veiculo_particular": "R$ 0,00"}
        decimo = {**cedido, "folha": "13o PAGAMENTO", "codigo_folha": "114", "parcelas_indenizatorias": None,
                  "remuneracao_bruta": None, "gratificacao_natalina": "R$ 5.000,00", "descontos_legais": "R$ 0,00",
                  "liquido": "R$ 5.000,00"}
        recs = nd._parse_rs([efetivo, cedido, decimo], self.registro)
        self.assertEqual([r["salario_bruto"] for r in recs], [11548.46, 11548.46, 5000.0])
        self.assertEqual({r["situacao"] for r in recs}, {"Ativo"})
        self.assertFalse(self.avisos("liquido_diverge_de_bruto_menos_descontos"))
        self.assertEqual(len(nd._deduplicar("RS", recs, self.registro)), 2)


class TesteOutrosTribunais(_Base):
    def test_sc_folha5_preservada_leva_a_origem(self):
        r = {"ID_Servidor_Completo": "4512154##12##2025##5", "Nome": "a", "Cargo_Principal": "b", "situacao": "ATIVO",
             "Tipo_Folha": "Décimo Terceiro 12/2025", "origem_coleta": "anterior_a_2026-11",
             "Detalhes_Remuneracao": {"proventos": [{"descricao": "13º SALÁRIO", "valor": "1.000,00"}],
                                      "descontos": [{"descricao": "IRRF", "valor": "100,00"}]}}
        rec = nd._parse_sc([r], self.registro)[0]
        self.assertEqual((rec["folha"], rec["tipo_folha"]), ("FOLHA 5", "DECIMO_TERCEIRO"))
        self.assertEqual(rec["folha_origem"], "Décimo Terceiro 12/2025 | origem_coleta=anterior_a_2026-11")
        self.assertIdentidades(rec)

    def test_sp_complementares_entram_no_bruto(self):
        r = {"matricula": "1", "mes_ano": "09/2026", "tipo": "INATIVO", "identificacao": "Membro",
             "proventos": [{"descricao": "Vencimentos", "valor": "10.000,00"}],
             "descontos": [{"descricao": "Descontos Legais", "valor": "-2.000,00"}],
             "total_descontos": "-2.000,00", "salario_liquido": "8.000,00",
             "verbas_tabelas_complementares": [{"tabela": "pvtac", "descricao": "PVTAC", "valor": "1.500,00"}]}
        rec = nd._parse_sp([r], self.registro)[0]
        esperado_bruto = 11500.0 if nd.INCLUIR_COMPLEMENTARES_SP else 10000.0
        self.assertEqual(rec["salario_bruto"], esperado_bruto)
        self.assertEqual(rec["valor_tabelas_complementares"], esperado_bruto - 10000.0)
        self.assertEqual(rec["salario_liquido"] - rec["valor_tabelas_complementares"], 8000.0)  # líquido do portal
        self.assertEqual(rec["situacao"], "Inativo/Aposentado")
        self.assertIdentidades(rec)

    def test_pr_natureza_da_coleta_final_usa_o_rotulo_do_dicionario(self):
        r = {"periodo_folha": "2025.10", "natureza": "Efetivo", "natureza_descricao": "Efetivo", "matricula": "1",
             "financeiro": {"Vantagens Fixas [1]": 100.0, "Vantagens Pessoais [2]": 50.0, "Total Bruto [9]": 150.0,
                            "Descontos Obrigatórios [11]": -30.0}}
        rec = nd._parse_pr([r], self.registro)[0]
        # No dicionário: Vantagens Fixas [1] — Efetivos = base; Vantagens Pessoais [2] — Efetivos = benefício.
        # A natureza vira situação Ativo e continua no identificador da folha.
        self.assertEqual((rec["salario_base"], rec["beneficios"], rec["situacao"]), (100.0, 50.0, "Ativo"))
        self.assertEqual(rec["folha"], "ORDINARIA | Efetivo")
        self.assertFalse(self.avisos("rubrica_fora_do_dicionario"))

    def test_pr_registro_preservado_leva_a_origem_sem_mudar_a_chave(self):
        r = {"periodo_folha": "2026.08", "natureza": "Membros", "natureza_descricao": "Membros", "matricula": "1",
             "origem_coleta": "anterior_a_2026-11",
             "financeiro": {"Vantagens Fixas [1]": 100.0, "Total Bruto [8]": 100.0, "Descontos Obrigatórios [10]": -30.0}}
        rec = nd._parse_pr([r], self.registro)[0]
        self.assertEqual(rec["folha"], "ORDINARIA | Membros")
        self.assertEqual(rec["folha_origem"], "2026.08 | origem_coleta=anterior_a_2026-11")
        self.assertIdentidades(rec)

    def _pr_com_redutor(self, redutor):
        r = {"periodo_folha": "2026.08", "natureza": "Efetivo", "natureza_descricao": "Efetivo", "matricula": "1",
             "financeiro": {"Vantagens Fixas [1]": 1000.0, "Total Bruto [9]": 1000.0, "Redutor Constitucional [10]": redutor,
                            "Descontos Obrigatórios [11]": -300.0, "Valor Líquido [12]": 1000.0 - 300.0 + redutor}}
        return nd._parse_pr([r], self.registro)[0], r["financeiro"]["Valor Líquido [12]"]

    def test_pr_redutor_positivo_menor_que_os_descontos_reduz_o_desconto(self):
        rec, liquido_publicado = self._pr_com_redutor(100.0)
        self.assertEqual((rec["salario_bruto"], rec["descontos"]), (1000.0, 200.0))
        self.assertEqual(rec["salario_liquido"], liquido_publicado)
        self.assertFalse(self.avisos("devolucao_supera_descontos_tratada_como_credito"))
        self.assertIdentidades(rec)

    def test_pr_redutor_positivo_maior_que_os_descontos_vira_credito(self):
        rec, liquido_publicado = self._pr_com_redutor(450.0)
        # 150 de devolução além dos 300 de descontos: desconto zero, excesso no benefício e no bruto
        self.assertEqual((rec["descontos"], rec["salario_bruto"], rec["beneficios"]), (0.0, 1150.0, 150.0))
        self.assertEqual(rec["salario_liquido"], liquido_publicado)
        self.assertEqual(len(self.avisos("devolucao_supera_descontos_tratada_como_credito")), 1)
        self.assertIdentidades(rec)

    def test_pr_redutor_negativo_continua_desconto(self):
        rec, liquido_publicado = self._pr_com_redutor(-100.0)
        self.assertEqual((rec["descontos"], rec["salario_liquido"]), (400.0, liquido_publicado))

    def test_es_cargo_restaura_o_separador_da_funcao(self):
        sep = nd.CargoES.SEPARADOR
        # coleta final (espaços colapsados) e coleta anterior (84 espaços) dão a mesma descrição
        for publicado in ("Auditor De Controle Externo FUNÇÃO GRATIFICADA FG1",
                          f"Auditor De Controle Externo{sep}FUNÇÃO GRATIFICADA FG1"):
            self.assertEqual(nd.CargoES.normalizar(publicado), f"Auditor De Controle Externo{sep}Função Gratificada Fg1")
        # sufixo curto em maiúsculas não é função
        for publicado in ("Assessor De Nível Superior I", "Técnico De Nível Superior - Desenvolvedor Web C#",
                          f"Auditor De Controle Externo{sep}", "CONSELHEIRO"):
            self.assertEqual(nd.CargoES.normalizar(publicado), publicado.strip().title())

    def test_es_rotulo_tru_sem_codigo_e_diarias(self):
        r = {"matricula": "1", "ano": 2026, "mes": 9, "situacao": "Ativo",
             "financeiro": {"creditos": [{"descricao": "Subsídio / Provento", "valor": 41000.0, "natureza": "CreditoRemuneratorio"},
                                         {"descricao": "DIÁRIAS", "valor": 1000.0, "natureza": "CreditoIndenizatorio"}],
                            "descontos": [{"descricao": "REPOSIÇÃO DIÁRIAS", "valor": 200.0, "natureza": "Desconto"}]}}
        rec = nd._parse_es([r], self.registro)[0]
        self.assertEqual((rec["salario_base"], rec["beneficios"], rec["descontos"]), (41000.0, 1000.0, 200.0))
        self.assertIdentidades(rec)


class TesteSituacaoFuncional(unittest.TestCase):
    CASOS = {
        # publicado na fonte -> categoria normalizada
        None: "Desconhecido", "": "Desconhecido",
        "Ativo": "Ativo", "ATIVO": "Ativo", "Ativos": "Ativo",
        "Inativo": "Inativo/Aposentado", "INATIVO": "Inativo/Aposentado", "Inativos": "Inativo/Aposentado",
        "Pensionista": "Pensionista", "PENSIONISTA": "Pensionista", "Pensionistas": "Pensionista",
        "Exonerado": "Exonerado",                                   # TCE-ES
        "ESTAGIARIO": "Estagiario",                                 # TCE-SC: segue em Title Case
        # TCE-PR: naturezas funcionais (rótulos de _NATUREZAS_PR) -> Ativo; Aposentados -> Inativo
        "Efetivos": "Ativo", "Cargos Comissionados": "Ativo", "Membros": "Ativo", "Assessoria Militar": "Ativo",
        "Aposentados": "Inativo/Aposentado",
    }

    def test_vocabulario_comum(self):
        for publicado, esperado in self.CASOS.items():
            with self.subTest(publicado=publicado):
                self.assertEqual(nd._normalize_situacao(publicado), esperado)

    def test_inativo_nao_vira_ativo(self):
        self.assertEqual(nd._normalize_situacao("Inativo"), "Inativo/Aposentado")

    def test_mg_lotacao_aposentado_pensionista_continua_inativo(self):
        self.assertEqual(nd._situacao_mg("Aposentado", "Aposentado/Pensionista"), "Inativo/Aposentado")
        self.assertEqual(nd._situacao_mg("Pensionista", None), "Pensionista")
        self.assertEqual(nd._situacao_mg("Analista", "Diretoria"), "Desconhecido")

    def test_todas_as_naturezas_do_pr_sao_mapeadas(self):
        for rotulo in nd._NATUREZAS_PR.values():
            with self.subTest(rotulo=rotulo):
                self.assertIn(nd._normalize_situacao(rotulo), ("Ativo", "Inativo/Aposentado"))


def _rubrica(conta, descricao, sinal, valor, coluna):
    return {"conta": conta, "descricao": descricao, "sinal": sinal, "valor": valor, "coluna": coluna}


class TesteRJRHSys(_Base):
    # Caso real (003049, 12/2023, notas da fonte alternativa do RJ, seção 5): IR e previdência do 13º repetidos na
    # coluna do 13º e na própria coluna; o portal antigo publicava o líquido do mês sem o 13º (26.911,19).
    RUBRICAS_3049 = [
        _rubrica(11, "VENCIMENTO", "+", 13118.05, "vlremuneracaoefetivo"),
        _rubrica(81, "13 SALARIO ATI", "+", 18794.97, "vlr13"),
        _rubrica(162, "AUXILIO LOCOMOÇÃO", "+", 284.64, "vlrindenizacoes"),
        _rubrica(191, "TRIENIO", "+", 7214.93, "vlremuneracaoefetivo"),
        _rubrica(802, "GR CONTROLE EXTERNO", "+", 20332.98, "vlremuneracaoefetivo"),
        _rubrica(862, "AUX EDUCAÇAO", "+", 1593.3, "vlrindenizacoes"),
        _rubrica(1081, "AQF PERMANENTE", "+", 1219.98, "vlremuneracaoefetivo"),
        _rubrica(1121, "AUXILIO SAUDE", "+", 985.29, "vlrindenizacoes"),
        _rubrica(4021, "IMP. RENDA", "-", 7848.65, "vlrirrf"),
        _rubrica(4071, "IMP RENDA 13S", "-", 7848.65, "vlr13"),
        _rubrica(4071, "IMP RENDA 13S", "-", 7848.65, "vlrirrf"),
        _rubrica(4081, "RIOPREVIDENCIA", "-", 5262.59, "vlrprevidencia"),
        _rubrica(4981, "RIO PREV. 13 SAL", "-", 2631.29, "vlr13"),
        _rubrica(5041, "SINDSERVTCE", "-", 32.01, "vlroutrosdesc"),
        _rubrica(5051, "ANTC", "-", 30.0, "vlroutrosdesc"),
        _rubrica(6162, "DEV AUX LOCOMOÇÃO", "-", 368.74, "vlroutrosdesc"),
        _rubrica(6341, "REDUTOR E.C. 41/03", "-", 4295.99, "vlrredutor"),
    ]
    BASE = {"matricula": "003049", "nome": "x", "cargo": "Analista - Área de Controle Externo ANALISTA 1",
            "vinculo": "EFETIVO", "mes_ano": "12 - 2023", "formato_contracheque": "RHSYS",
            "remuneracao": {"Total Liquido": "R$35.226,22"}}

    def test_13o_em_folha_propria_e_mes_igual_ao_portal_antigo(self):
        recs = nd._parse_rj_rhsys([{**self.BASE, "rubricas": self.RUBRICAS_3049}], self.registro)
        mes, decimo = recs
        self.assertEqual((mes["folha"], mes["tipo_folha"]), ("MENSAL", "NORMAL"))
        self.assertEqual((decimo["folha"], decimo["tipo_folha"]), ("13º SALARIO", "DECIMO_TERCEIRO"))
        self.assertEqual((mes["salario_bruto"], mes["descontos"], mes["salario_liquido"]), (44749.17, 17837.98, 26911.19))
        self.assertEqual(mes["salario_base"], 41885.94)                   # Remuneração Cargo Efetivo
        self.assertEqual((decimo["salario_bruto"], decimo["descontos"], decimo["salario_liquido"]),
                         (18794.97, 10479.94, 8315.03))                   # = coluna (7) publicada
        self.assertEqual(mes["situacao"], "Ativo")
        for r in recs:
            self.assertIdentidades(r)
        self.assertFalse(self.avisos("folhas_nao_fecham_com_o_liquido_recomposto"))

    def test_consignacao_do_13o_sem_13o_fica_no_mes(self):
        # 11/2023: "CLUBE MUNICIPAL 13ºSAL" na coluna do 13º, sem crédito de 13º no mês.
        rubricas = [_rubrica(11, "VENCIMENTO INAT", "+", 9370.03, "vlremuneracaoefetivo"),
                    _rubrica(5321, "CLUBE MUNICIPAL 13ºSAL", "-", 55.0, "vlr13"),
                    _rubrica(5321, "CLUBE MUNICIPAL 13ºSAL", "-", 55.0, "vlroutrosdesc")]
        recs = nd._parse_rj_rhsys([{**self.BASE, "vinculo": "EFETIVO - APOSENTADOS", "mes_ano": "11 - 2023",
                                    "rubricas": rubricas, "remuneracao": {"Total Liquido": "R$9.315,03"}}],
                                  self.registro)
        self.assertEqual([(r["folha"], r["salario_liquido"], r["situacao"]) for r in recs],
                         [("MENSAL", 9315.03, "Inativo/Aposentado")])

    def test_pensao_alimenticia_e_voluntario_sao_descartados_e_estagiario_tem_folha_propria(self):
        bolsa = [_rubrica(1, "BOLSA ESTAGIO", "+", 1500.0, "vlroutrasrem")]
        recs = nd._parse_rj_rhsys([
            {**self.BASE, "vinculo": "PENSAO ALIMENTO (DE ATIVOS)", "rubricas": bolsa},
            {**self.BASE, "vinculo": "VOLUNTÁRIO", "rubricas": bolsa},
            {**self.BASE, "vinculo": "ESTAGIÁRIO PÓS-GRADUAÇÃO", "cargo": "ESTAGIÁRIO PÓS GRADUAÇÃO", "rubricas": bolsa,
             "remuneracao": {"Total Liquido": "R$1.500,00"}}], self.registro)
        self.assertEqual([(r["folha"], r["tipo_folha"], r["situacao"]) for r in recs],
                         [("ESTAGIO", "ESTAGIARIOS", "Estagiario")])
        self.assertEqual(len(self.registro._ocorrencias), 2)
        self.assertEqual({o["motivo"] for o in self.registro._ocorrencias},
                         {"beneficiario_de_pensao_alimenticia", "voluntario"})

    def test_membro_tru_soma_as_indenizatorias_fora_do_total_publicado(self):
        # 10604, 10/2026 (notas, seção 5): TOTAL BRUTO = TRU-1001 + TRU-1010; as indenizatórias ficam de fora.
        r = {**self.BASE, "matricula": "010604", "vinculo": "CONSELHEIROS/PROCURADORES", "mes_ano": "10 - 2026",
             "formato_contracheque": "TRU", "cargo": "Procurador do Ministério Público Especial",
             "rubricas_tru": [{"codigo": "TRU-1001", "valor": 41845.49}, {"codigo": "TRU-1010", "valor": 22989.9},
                              {"codigo": "TRU-2001", "valor": 19392.67}, {"codigo": "TRU-9002", "valor": 10000.0}],
             "totais_publicados": {"total_bruto": 64835.39, "total_descontos": 10000.0, "total_liquido": 54835.39}}
        rec = nd._parse_rj_rhsys([r], self.registro)[0]
        self.assertEqual(rec["salario_bruto"], 84228.06)
        self.assertEqual(rec["salario_liquido"], 74228.06)
        self.assertEqual((rec["folha"], rec["tipo_folha"]), ("MENSAL", "NORMAL"))
        self.assertEqual(len(self.avisos("tru_total_bruto_difere_da_soma_dos_creditos")), 1)
        self.assertFalse(self.avisos("tru_liquido_diverge"))

    def test_rra_com_valor_de_outra_rubrica_e_mantida_e_registrada(self):
        rubricas = [_rubrica(11, "VENCIMENTO", "+", 1000.0, "vlremuneracaoefetivo"),
                    _rubrica(120, "DIF VENCIMENTO", "+", 77717.70, "vlroutrasrem"),
                    _rubrica(121, "DIF VENC RRA EX ANT", "+", 77717.70, "vlroutrasrem")]
        rec = nd._parse_rj_rhsys([{**self.BASE, "mes_ano": "08 - 2021", "rubricas": rubricas,
                                   "remuneracao": {"Total Liquido": "R$156.435,40"}}], self.registro)[0]
        self.assertEqual(rec["salario_bruto"], 156435.4)
        self.assertEqual(len(self.avisos("rra_com_valor_igual_a_outra_rubrica")), 1)

    def test_contracheque_so_com_rubricas_zeradas_e_descartado_com_registro(self):
        r = {**self.BASE, "vinculo": "ESTAGIÁRIO", "mes_ano": "02 - 2025", "remuneracao": {},
             "rubricas": [_rubrica(9, "AUXILIO REFEIÇÃO  ESTAGIÁRIO ", "+", 0.0, "vlroutrosindeniz")]}
        recs = nd._parse_rj_rhsys([r], self.registro)
        self.assertEqual(nd._validar("RJ", recs, self.registro), [])
        self.assertEqual([o["detalhe"] for o in self.avisos("competencia_sem_valores")], [{"ano": 2025, "quantidade": 1}])

    def test_cargo_comissionado_e_pensionista(self):
        self.assertEqual(nd.CargoRJ.normalizar({"cargo": "Não se aplica", "cargo_comissao": "Assessor  CCDAL-4"}),
                         "Assessor Ccdal-4")
        self.assertEqual(nd.CargoRJ.normalizar({"cargo": "Não se aplica", "cargo_comissao": "NAO INFORMADO",
                                                "vinculo": "PENSIONISTA DE CONSELHEIRO COM PARIDADE"}),
                         "Pensionista De Conselheiro Com Paridade")
        self.assertEqual(nd.VinculoRJ.situacao("PENSIONISTA DE SERVIDOR SEM PARIDADE"), "Pensionista")
        self.assertEqual(nd.VinculoRJ.situacao("CONSELHEIROS/PROCURADORES - APOSENTADOS"), "Inativo/Aposentado")
        self.assertEqual(nd.VinculoRJ.situacao("À DISPOSIÇÃO DO TCE - RPPS"), "Ativo")


class TesteConfiguracao(unittest.TestCase):
    def test_fonte_alternativa_do_rj_le_o_portal_antigo(self):
        cfg = nd.ConfiguracaoNormalizacao.da_linha_de_comando(
            ["--entrada", "Scrapers/coleta_final", "--saida", "x", "--estados", "--fontes-alternativas",
             "RJ_PORTAL_ANTIGO"])
        self.assertEqual((cfg.estados, cfg.fontes_alternativas), ([], ["RJ_PORTAL_ANTIGO"]))
        self.assertEqual(cfg.pasta("RJ_PORTAL_ANTIGO").name, "Dados_RJ")
        self.assertEqual(cfg.pasta("RJ").name, "Dados_RJ_RHSys")

    def test_entrada_nova_exige_saida(self):
        with self.assertRaises(SystemExit):
            nd.ConfiguracaoNormalizacao.da_linha_de_comando(["--entrada", "Scrapers/coleta_final"])

    def test_padrao_continua_dados_normalizados(self):
        cfg = nd.ConfiguracaoNormalizacao.da_linha_de_comando([])
        self.assertEqual(cfg.saida, nd.OUTPUT_DIR)
        self.assertEqual(cfg.pasta("MG"), nd.PASTA_MG)


if __name__ == "__main__":
    unittest.main()
