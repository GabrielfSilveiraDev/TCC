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
        self.assertAlmostEqual(valores["salario_bruto"], 55019.07, places=2)
        self.assertAlmostEqual(valores["descontos"], -8262.89, places=2)
        self.assertAlmostEqual(valores["salario_liquido"], 63281.96, places=2)
        self.assertFalse(self.registro._ocorrencias)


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
        self.assertEqual([r["tipo_folha"] for r in recs], ["NORMAL", "NORMAL", "RETROATIVO"])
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


class TesteConfiguracao(unittest.TestCase):
    def test_entrada_nova_exige_saida(self):
        with self.assertRaises(SystemExit):
            nd.ConfiguracaoNormalizacao.da_linha_de_comando(["--entrada", "Scrapers/coleta_final"])

    def test_padrao_continua_dados_normalizados(self):
        cfg = nd.ConfiguracaoNormalizacao.da_linha_de_comando([])
        self.assertEqual(cfg.saida, nd.OUTPUT_DIR)
        self.assertEqual(cfg.pasta("MG"), nd.PASTA_MG)


if __name__ == "__main__":
    unittest.main()
