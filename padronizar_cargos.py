"""
padronizar_cargos.py — Nomenclatura comum de cargos entre os sete Tribunais de Contas (objetivo f).

Cada cargo publicado (tribunal + texto do cargo) recebe um cargo padronizado de uma nomenclatura
única, ancorada na Constituição e nas leis dos tribunais:
    membros            — Conselheiro e Conselheiro Substituto (CF, arts. 73 e 75) e Procurador de Contas
                         (CF, art. 130);
    controle externo   — cargos efetivos da atividade-fim: Auditor, Técnico e Auxiliar de Controle Externo,
                         qualquer que seja o nome local (Analista, Agente da Fiscalização, Auditor Fiscal...);
    apoio              — cargos efetivos fora da atividade-fim (especialistas, técnicos, auxiliares);
    comissionados      — CF, art. 37, V: direção e chefia ou assessoramento;
    outros vínculos    — servidor de outro órgão, militar, estagiário, aposentado, pensionista.

A decisão segue duas etapas, como no dicionário de rubricas:
    1. regras explícitas — sinônimos e denominações de cada tribunal, depois de separar nível e função
       (levantar_cargos.DecompositorCargo); cada regra registra o motivo e, quando a decisão depende de
       evidência e não de fonte oficial, pede revisão;
    2. LLM para a cauda — os cargos sem regra vão ao Gemini em lotes com esquema JSON, junto com as
       evidências do levantamento (salário, matrículas, mudanças de cargo). Três execuções; vale a
       maioria. Toda decisão do LLM fica marcada para revisão, mesmo unânime: a cauda é justamente o que
       nome e regra não resolvem, e a unanimidade não protegeu contra erros visíveis nas evidências
       (ex.: salário de comissionado classificado como membro). A concordância vai na coluna própria.
Cada execução do LLM é gravada lote a lote e continua de onde parou se for interrompida.
    3. decisões humanas — referencia/cargos_decisoes_humanas.csv, editado à mão, prevalece sobre regra e LLM
       (fonte "humano", valor previsto no schema). O mapeamento é regravado do zero a cada execução; sem
       essa camada, uma correção feita direto no CSV de saída se perderia na próxima rodada.

Uso:
    python padronizar_cargos.py [--modelo gemini-3.5-flash-lite] [--execucoes 3] [--sem-llm]
                                [--regerar-amostra] [--lista-revisao]
Lê:
    referencia/cargos_decisoes_humanas.csv                          — correções do autor (versionado)
Gera:
    referencia/cargos_padronizados.csv                              — mapeamento completo (versionado)
    ../TCC Textos/Classificacao LLM cargos <modelo> exec<n> TCC2.json — respostas e custo do LLM
    ../TCC Textos/Amostra cargos para conferencia TCC2.csv          — amostra estratificada, às cegas (só se
                                                                      ainda não existir ou com --regerar-amostra)
    ../TCC Textos/Cargos a revisar TCC2.csv                         — com --lista-revisao: cargos de LLM e de
                                                                      regra a revisar fora da amostra
"""

import argparse
import csv
import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal, Optional

import pandas as pd
from pydantic import BaseModel

from levantar_cargos import ESTADOS, Cargo, LevantamentoCargos, sem_acento

TEXTOS_DIR = Path(__file__).parent.parent / "TCC Textos"
SAIDA = Path(__file__).parent / "referencia" / "cargos_padronizados.csv"
AMOSTRA = TEXTOS_DIR / "Amostra cargos para conferencia TCC2.csv"
DECISOES = Path(__file__).parent / "referencia" / "cargos_decisoes_humanas.csv"
LISTA_REVISAO = TEXTOS_DIR / "Cargos a revisar TCC2.csv"
MODELO_PADRAO = "gemini-3.5-flash-lite"
TAMANHO_LOTE = 25


class Nomenclatura:
    """Cargos padronizados: (nome, grupo, o que entra). O grupo agrega para os gráficos do painel."""

    CARGOS = [
        ("Conselheiro", "membro",
         "Titular do Tribunal (sete por TCE), inclusive no exercício de Presidência, Corregedoria etc. CF, art. 75"),
        ("Conselheiro Substituto", "membro",
         "Substituto de Conselheiro; a CF (art. 73, § 4º) e leis antigas o chamam de 'auditor'"),
        ("Procurador de Contas", "membro",
         "Membro do Ministério Público junto ao Tribunal de Contas (CF, art. 130), inclusive o Procurador-Geral"),
        ("Auditor de Controle Externo", "controle_externo",
         "Cargo efetivo de nível superior da atividade-fim (fiscalização e auditoria), com qualquer nome local: "
         "Analista de Controle, Agente da Fiscalização, Auditor Fiscal, Auditor Público Externo"),
        ("Técnico de Controle Externo", "controle_externo",
         "Cargo efetivo intermediário da carreira de controle externo (técnico, oficial)"),
        ("Auxiliar de Controle Externo", "controle_externo", "Cargo efetivo auxiliar da carreira de controle externo"),
        ("Especialista de apoio", "apoio",
         "Cargo efetivo de nível superior fora da atividade-fim: área administrativa, TI, saúde, biblioteca, "
         "taquigrafia, consultoria jurídica efetiva"),
        ("Técnico ou assistente de apoio", "apoio", "Cargo efetivo intermediário fora da atividade-fim"),
        ("Auxiliar de apoio operacional", "apoio", "Cargo efetivo auxiliar ou operacional: serviços gerais, motorista"),
        ("Procurador do Tribunal", "apoio",
         "Advogado público do próprio Tribunal; não é membro do Ministério Público de Contas"),
        ("Comissionado de direção e chefia", "comissionado",
         "Cargo em comissão de direção ou chefia: diretor, secretário, chefe, coordenador, gerente, ouvidor"),
        ("Comissionado de assessoramento", "comissionado", "Cargo em comissão de assessoramento: assessor, assistente de gabinete"),
        ("Comissionado sem especificação", "comissionado", "A fonte informa só que é cargo em comissão"),
        ("Servidor de outro órgão", "cedido",
         "Servidor cedido ou à disposição; o cargo publicado é o do órgão de origem"),
        ("Militar à disposição", "cedido", "Policial ou bombeiro militar em assessoria militar ou destacamento"),
        ("Estagiário ou residente", "estagiario", "Estagiário ou residente técnico, sem cargo"),
        ("Aposentado sem cargo informado", "inativo", "A fonte informa só que é aposentado"),
        ("Pensionista", "pensionista", "Beneficiário de pensão de membro ou servidor"),
        ("Não informado", "nao_informado", "Cargo vazio ou 'não informado' na fonte"),
    ]
    GRUPO = {nome: grupo for nome, grupo, _ in CARGOS}
    NOMES = tuple(GRUPO)


@dataclass
class Regra:
    id: str
    padrao: str                        # regex sobre o cargo base sem acentos, em minúsculas
    cargo: str
    motivo: str
    estados: tuple = ESTADOS
    revisar: bool = False
    condicao: Optional[Callable[[Cargo], bool]] = None

    def __post_init__(self):
        assert self.cargo in Nomenclatura.GRUPO, self.cargo
        self.regex = re.compile(self.padrao)

    def aplica(self, cargo, base):
        return (cargo.estado in self.estados and self.regex.search(base)
                and (self.condicao is None or self.condicao(cargo)))


def _nivel_comissao_pr(cargo):
    return re.fullmatch(r"DAS\d|\dC", cargo.partes.nivel or "") is not None


def _nivel_comissao_rj(cargo):
    # TCE-RJ (RHSys): símbolos dos cargos em comissão publicados depois do nome (levantar_cargos.DecompositorCargo).
    return cargo.estado == "RJ" and re.fullmatch(r"CCDAL-\d|DAI-\d|CG|SS|SA|DG", cargo.partes.nivel or "") is not None


# Categoria da carreira publicada pelo RHSys do TCE-RJ ("AUDITOR/TÉCNICO/AUXILIAR DE CONTROLE EXTERNO"): é o nome que o
# portal antigo publicava como cargo (2020–2023), padronizado pelas regras ace, tce e auxce.
MOTIVO_CATEGORIA_RJ = ("TCE-RJ (RHSys): categoria publicada '{}' em todas as folhas do cargo, o nome que o portal antigo "
                       "publicava como cargo")


def _sem_salario_base(cargo):
    return cargo.evidencias()["mediana_salario_base"] == 0


PROFISSAO_SUPERIOR = (r"^(analista administrativo|analista de sistemas|analista em informatica|analista tecnico administrativo|"
                      r"tecnico de nivel superior|bibliotecari|medic|odontologo|enfermeir|economista|contador|administrador|"
                      r"advogado$|arquiteto|engenheiro|taquigrafo|redator de acordao|consultor (tecnico|juridico)$|"
                      r"pesquisador juridico|assistente social)")
CHEFIA = r"^(chefe|subchefe|diretor|diretora|secretario|subsecretario|coordenador|coord |gerente|supervisor|ouvidor|consultor-geral|inspetor de controle)"


class RegrasCargos:
    """
    Regras em ordem de prioridade; vale a primeira que se aplica. As denominações locais vêm das leis e
    documentos citados no motivo ou de renomeações visíveis nos próprios dados (mesmas matrículas trocando
    de nome de cargo no mesmo mês, em massa).
    """

    REGRAS = [
        # Sem cargo e vínculos que não são cargo
        Regra("vazio", r"^$|^nao informado$", "Não informado", "cargo vazio na fonte"),
        Regra("pensionista", r"pensionista", "Pensionista", "nome do cargo"),
        Regra("aposentado", r"^aposentado$|^servidores aposentados$|^efetivo - aposentados$", "Aposentado sem cargo informado",
              "nome do cargo"),
        Regra("estagiario", r"^estagiari|^residentes$", "Estagiário ou residente", "nome do cargo; situação Estagiario na fonte"),
        # Membros
        Regra("cons_substituto", r"^conselheiro[ -]substituto", "Conselheiro Substituto", "nome do cargo"),
        Regra("cons_substituto_sp", r"^auditor do tribunal de contas$", "Conselheiro Substituto",
              "TCE-SP: PLC 38/2024 renomeia 'Auditor do Tribunal de Contas' para 'Conselheiro Substituto - Auditor'",
              estados=("SP",)),
        Regra("cons_substituto_pr", r"^auditor$", "Conselheiro Substituto",
              "TCE-PR: natureza 'Membros'; as mesmas matrículas passam a 'Conselheiro Substituto' em 2024",
              estados=("PR",)),
        Regra("cons_substituto_sc", r"^auditor$", "Conselheiro Substituto",
              "TCE-SC: 7 matrículas com salário base no valor do subsídio; 5 delas passam a 'Conselheiro-Substituto' "
              "em out/2025", estados=("SC",)),
        Regra("conselheiro", r"^conselheiro\b", "Conselheiro", "nome do cargo (inclui Presidente, Corregedor, inativo)"),
        Regra("procurador_contas", r"procurador (especial )?de contas|procurador (geral )?do mp|mptc.*procurador|"
              r"procurador.*mptc|^procurador do ministerio publico especial$", "Procurador de Contas",
              "nome do cargo (Ministério Público de Contas)"),
        Regra("procurador_pr", r"^procurador( geral)?$", "Procurador de Contas",
              "TCE-PR: natureza 'Membros' e salário base no valor do subsídio", estados=("PR",),
              condicao=lambda c: c.evidencias()["situacao"] == "Membros"),
        Regra("procurador_sp", r"^procurador$", "Procurador de Contas",
              "TCE-SP: salário base no valor do subsídio de membro; matrículas vindas de 'Procurador do MP junto ao "
              "TCE-SP' (ago/2023)", estados=("SP",)),
        Regra("procurador_mg", r"^procurador$", "Procurador de Contas",
              "TCE-MG: 7 matrículas com remuneração no valor do subsídio de membro; a fonte não identifica o MPC",
              estados=("MG",), revisar=True),
        Regra("procurador_rj", r"^procurador( do tribunal de contas do estado do rio de janeiro)?$", "Procurador do Tribunal",
              "TCE-RJ publica à parte o 'Procurador de Contas' (subsídio de membro); 'Procurador' tem remuneração "
              "distinta e corresponde à Procuradoria-Geral do TCE-RJ", estados=("RJ",), revisar=True),
        # Vínculos com outro órgão
        Regra("militar", r"policia(l|is) militar|assessoria militar|^agente operacional$", "Militar à disposição",
              "nome do cargo; no PR, natureza 'Assessoria Militar'"),
        Regra("cedido", r"disposi[cç]ao|^cedidos?( procuradores)?$|outros orgaos|a disp\.?$", "Servidor de outro órgão",
              "nome do cargo"),
        # Comissionados
        Regra("comissao_generico", r"cargo em comissao|cargo comissionado", "Comissionado sem especificação",
              "nome do cargo"),
        Regra("comissao_pr_chefia", CHEFIA, "Comissionado de direção e chefia",
              "TCE-PR: símbolo DAS ou C de cargo em comissão; nome de direção/chefia", estados=("PR",),
              condicao=_nivel_comissao_pr),
        Regra("comissao_pr_assessoria", r".", "Comissionado de assessoramento",
              "TCE-PR: símbolo DAS ou C de cargo em comissão", estados=("PR",), condicao=_nivel_comissao_pr),
        Regra("comissao_rj_chefia", CHEFIA + r"|^(sub)?procurador-geral|-chefe$", "Comissionado de direção e chefia",
              "TCE-RJ: símbolo de cargo em comissão (CCDAL, DAI, CG, SS, SA, DG) e nome de direção/chefia",
              estados=("RJ",), condicao=_nivel_comissao_rj),
        Regra("comissao_rj_assessoria", r".", "Comissionado de assessoramento",
              "TCE-RJ: símbolo de cargo em comissão (CCDAL, DAI, SS)", estados=("RJ",), condicao=_nivel_comissao_rj),
        Regra("comissao_es", r"^(consultor juridico|inspetor|adjunto operativo|adjunto de gabinete|auxiliar de gabinete)$",
              "Comissionado de assessoramento",
              "TCE-ES: cargos de gabinete e de assessoria no quadro de ocupação de 2013 (portal da transparência)",
              estados=("ES",)),
        Regra("assessor_tecnico_sp", r"^assessor tecnico(( -)? procurador)?$|^assessor procurador", "Comissionado de assessoramento",
              "TCE-SP: fontes secundárias indicam provimento em comissão (Assessor Técnico e Assessor Técnico-Procurador)",
              estados=("SP",), revisar=True),
        Regra("assessor_sc", r"^(assessor|assistente)( tecnico)?$", "Comissionado de assessoramento",
              "TCE-SC: as mesmas matrículas alternam com 'Servidores em Cargo Comissionado'", estados=("SC",)),
        Regra("chefia", CHEFIA, "Comissionado de direção e chefia", "nome de direção ou chefia (CF, art. 37, V)"),
        Regra("assessoramento", r"^(assessor|asses\.|assistente de (conselheiro|gab|gabinete|procurador)|"
              r"assistente do procurador|auxiliar de gabinete|consultor (especial|legislativo))(?!.*transp)",
              "Comissionado de assessoramento", "nome de assessoramento (CF, art. 37, V)"),
        Regra("cedido_sc", r".", "Servidor de outro órgão",
              "TCE-SC: sem salário base (só comissão ou gratificação); o cargo publicado é o de origem",
              estados=("SC",), condicao=_sem_salario_base, revisar=True),
        # Carreira de controle externo
        Regra("ace", r"^auditor(a)? (fiscal )?de controle externo$|^auditor contr(ole)? externo|^auditor publico externo$|"
              r"^agente (da|de) fiscalizacao( - (administracao|ti))?$|^agente fiscalizacao administ",
              "Auditor de Controle Externo",
              "nome do cargo; RS: Lei 15.938/2023 (APE -> ACE); SP: PLC 38/2024 (Agente da Fiscalização -> ACE)",
              estados=("ES", "RJ", "RS", "SC", "SP", "MG", "PR")),
        Regra("ace_rj", r"^analista - area de controle externo$", "Auditor de Controle Externo",
              MOTIVO_CATEGORIA_RJ.format("AUDITOR DE CONTROLE EXTERNO"), estados=("RJ",)),
        Regra("tce_rj", r"^tecnico( de notificacoes)?$", "Técnico de Controle Externo",
              MOTIVO_CATEGORIA_RJ.format("TÉCNICO DE CONTROLE EXTERNO"), estados=("RJ",)),
        Regra("auxce_rj", r"^auxiliar administrativo$", "Auxiliar de Controle Externo",
              MOTIVO_CATEGORIA_RJ.format("AUXILIAR DE CONTROLE EXTERNO"), estados=("RJ",)),
        Regra("auxce_rj_operacional", r"^(motorista-seguranca|auxiliar de servico especializado)$",
              "Auxiliar de Controle Externo",
              MOTIVO_CATEGORIA_RJ.format("AUXILIAR DE CONTROLE EXTERNO") + "; o nome sugere apoio operacional",
              estados=("RJ",), revisar=True),
        Regra("ace_analista", r"^analista de controle( externo)?$", "Auditor de Controle Externo",
              "MG e PR: as mesmas matrículas passam de Analista a Auditor de Controle Externo (597 no MG, 505 no PR)",
              estados=("MG", "PR")),
        Regra("ace_aff_sp", r"^(agente|ag\.?) ?(da|de)? ?fisc[a-z]*\.? ?financ","Auditor de Controle Externo",
              "TCE-SP: 'Agente da Fiscalização Financeira', denominação anterior à LC 1.272/2015", estados=("SP",),
              revisar=True),
        Regra("ace_es", r"^(controlador de recursos publicos|contr\. rec\. publ\.)$", "Auditor de Controle Externo",
              "TCE-ES: cargo de nível superior de controle (concurso Cebraspe 2004) ausente do quadro de 2013, que só "
              "tem ACE: provável denominação anterior", estados=("ES",), revisar=True),
        Regra("estabilizado_ace", r"^estabilizado \(tabela ace\)$", "Auditor de Controle Externo",
              "TCE-ES: estável pelo ADCT, art. 19, pago pela tabela do ACE", estados=("ES",), revisar=True),
        Regra("tce", r"^tecnico (de )?controle externo|^tecnico de controle$|^tecnico de atividades administrativas e de controle externo$|"
              r"^oficial de controle( externo)?$|auxiliar tecnico (da )?fiscalizacao|^aux\.? tecnico fiscalizacao",
              "Técnico de Controle Externo",
              "nome do cargo; SP: as mesmas matrículas passam de Auxiliar Técnico da Fiscalização a Técnico de "
              "Controle Externo (414)"),
        Regra("auxce", r"^auxiliar de controle( externo)?$|^aux(iliar)? de ativ(idades)? administrativas e de controle externo$|"
              r"^auxiliar (da|de) fiscalizacao( financeira)?$", "Auxiliar de Controle Externo", "nome do cargo"),
        # Apoio efetivo
        Regra("estabilizado_assistente", r"^estabilizado \(tabela assistente\)$", "Técnico ou assistente de apoio",
              "TCE-ES: estável pelo ADCT, art. 19, pago pela tabela do Assistente Técnico", estados=("ES",), revisar=True),
        Regra("estabilizado_auxiliar", r"^estabilizado \(tabela auxiliar\)$", "Auxiliar de apoio operacional",
              "TCE-ES: estável pelo ADCT, art. 19, pago pela tabela do Auxiliar de Serviços", estados=("ES",), revisar=True),
        Regra("especialista_sc", PROFISSAO_SUPERIOR, "Especialista de apoio",
              "TCE-SC: profissão de nível superior no nome, mas com 1 ou 2 matrículas pode ser servidor de outro órgão",
              estados=("SC",), revisar=True),
        Regra("especialista", PROFISSAO_SUPERIOR, "Especialista de apoio", "profissão de nível superior no nome"),
        Regra("tecnico_apoio", r"^(assistente tecnico|tecnico de atividades administrativas|tecnico em enfermagem|"
              r"tecnico em informacao|assistente administrativo)", "Técnico ou assistente de apoio",
              "nome do cargo; ES: Assistente Técnico é cargo efetivo no quadro de 2013"),
        Regra("auxiliar_apoio", r"^(auxiliar de servicos|auxiliar administrativo operacional|motorista oficial$)",
              "Auxiliar de apoio operacional", "nome do cargo"),
    ]

    @classmethod
    def decidir(cls, cargo):
        base = sem_acento(cargo.partes.base)
        for regra in cls.REGRAS:
            if regra.aplica(cargo, base):
                return regra
        return None


class CargoClassificado(BaseModel):
    id: int
    cargo_padronizado: Literal[Nomenclatura.NOMES]
    motivo: str


class PromptCargos:
    """Instruções do modelo: a nomenclatura com as definições e as evidências de cada cargo."""

    @staticmethod
    def sistema():
        linhas = [f"- {nome} (grupo {grupo}): {definicao}." for nome, grupo, definicao in Nomenclatura.CARGOS]
        return "\n".join([
            "Você padroniza cargos publicados nas folhas de pagamento de Tribunais de Contas estaduais brasileiros "
            "(ES, MG, PR, RJ, RS, SC, SP). Cada cargo recebe exatamente um cargo padronizado da lista:",
            *linhas,
            "",
            "Regras:",
            "- Classifique pelo cargo efetivo ou vínculo da pessoa no Tribunal; nível e função vêm separados.",
            "- Use as evidências: salário base e bruto medianos (R$/mês), matrículas distintas, período, situação na "
            "fonte e mudanças de cargo das mesmas matrículas ('-> X' = passou a X; '<- X' = veio de X).",
            "- Salário base próximo do subsídio de Conselheiro (R$ 35 mil a 47 mil) indica membro; salário base zero "
            "com bruto pequeno indica pagamento só por comissão ou gratificação.",
            "- Cargo típico de outro órgão (polícia civil, receita, secretaria de estado, assembleia) indica servidor "
            "de outro órgão.",
            "- Não invente atribuições: se o nome e as evidências não bastarem, escolha a opção mais genérica do "
            "grupo mais provável e diga no motivo que é incerto.",
            "- motivo: até 20 palavras, em português.",
            "- Responda com um item por cargo, usando o mesmo id recebido.",
        ])

    @staticmethod
    def lote(itens):
        dados = []
        for i, cargo in itens:
            partes = cargo.partes
            dados.append({"id": i, "tribunal": cargo.estado, "cargo_publicado": " ".join(cargo.original.split()),
                          "cargo_base": partes.base, "nivel": partes.nivel, "funcao": partes.funcao,
                          "ocorrencias": cargo.ocorrencias, **cargo.evidencias()})
        return "Padronize os cargos:\n" + json.dumps(dados, ensure_ascii=False, indent=1)


class ExecucaoLLM:
    """Uma execução sobre a cauda: lotes com temperatura 0, gravados assim que terminam."""

    def __init__(self, modelo, execucao):
        self.modelo = modelo
        self.arquivo = TEXTOS_DIR / f"Classificacao LLM cargos {modelo} exec{execucao} TCC2.json"
        self.resultado = (json.loads(self.arquivo.read_text(encoding="utf-8")) if self.arquivo.exists()
                          else {"modelo": modelo, "execucao": execucao, "prompt_sistema": PromptCargos.sistema(),
                                "lotes": [], "previsoes": []})

    @staticmethod
    def chave(cargo):
        return f"{cargo.estado}|{cargo.original}"

    def previsoes(self):
        return {p["chave"]: p for p in self.resultado["previsoes"]}

    def _cliente(self):
        from google import genai
        from google.genai import types
        from settings import get_gemini_settings
        cliente = genai.Client(
            api_key=get_gemini_settings().api_key.get_secret_value(),
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=6, max_delay=120)),
        )
        config = types.GenerateContentConfig(system_instruction=PromptCargos.sistema(), temperature=0,
                                             response_mime_type="application/json",
                                             response_schema=list[CargoClassificado])
        return cliente, config

    def executar(self, cargos):
        feitas = self.previsoes()
        pendentes = [c for c in cargos if self.chave(c) not in feitas]
        if not pendentes:
            return
        cliente, config = self._cliente()
        for inicio in range(0, len(pendentes), TAMANHO_LOTE):
            lote = list(enumerate(pendentes[inicio:inicio + TAMANHO_LOTE], 1))
            t0 = time.perf_counter()
            resposta = cliente.models.generate_content(model=self.modelo, contents=PromptCargos.lote(lote), config=config)
            segundos = round(time.perf_counter() - t0, 1)
            por_id = {c.id: c for c in (resposta.parsed or [])}
            for i, cargo in lote:
                if i in por_id:
                    self.resultado["previsoes"].append({"chave": self.chave(cargo), "cargo_padronizado":
                                                        por_id[i].cargo_padronizado, "motivo": por_id[i].motivo})
            uso = resposta.usage_metadata
            self.resultado["lotes"].append({
                "quando": datetime.now().isoformat(timespec="seconds"), "cargos": len(lote),
                "sem_resposta": sum(1 for i, _ in lote if i not in por_id), "segundos": segundos,
                "tokens_entrada": uso.prompt_token_count, "tokens_saida": uso.candidates_token_count,
                "tokens_raciocinio": uso.thoughts_token_count or 0, "tokens_total": uso.total_token_count})
            self.arquivo.write_text(json.dumps(self.resultado, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"  exec{self.resultado['execucao']}: lote de {len(lote)} em {segundos} s, "
                  f"{uso.total_token_count} tokens")

    def custo(self):
        lotes = self.resultado["lotes"]
        return {"chamadas": len(lotes), "segundos": round(sum(l["segundos"] for l in lotes), 1),
                "tokens": sum(l["tokens_total"] for l in lotes)}


class VotacaoCargos:
    """Maioria das execuções; sem maioria (três respostas diferentes), vale a primeira execução."""

    def __init__(self, execucoes):
        self.execucoes = execucoes
        self.mapas = [e.previsoes() for e in execucoes]

    def decidir(self, cargo):
        chave = ExecucaoLLM.chave(cargo)
        votos = [m[chave] for m in self.mapas if chave in m]
        if not votos:
            return None
        contagem = Counter(v["cargo_padronizado"] for v in votos)
        vencedor, n = contagem.most_common(1)[0]
        if n == 1 and len(votos) > 1:   # três respostas diferentes: vale a primeira execução
            vencedor = votos[0]["cargo_padronizado"]
        motivo = next(v["motivo"] for v in votos if v["cargo_padronizado"] == vencedor)
        return vencedor, f"{n}/{len(self.execucoes)}", motivo


class DecisoesHumanas:
    """
    Correções do autor, lidas de um CSV versionado (estado; cargo_original; cargo_padronizado; motivo; data).

    A chave é a de ExecucaoLLM.chave, com os espaços colapsados nos dois lados: o CSV passa por planilhas
    que cortam ou acrescentam espaços, e o Espírito Santo publica cargo e função separados por uma longa
    sequência deles. No universo atual nenhum par de cargos do mesmo tribunal difere só em espaços.
    """

    COLUNAS = ["estado", "cargo_original", "cargo_padronizado", "motivo", "data"]

    def __init__(self, linhas):
        self.por_chave = {}
        for n, l in enumerate(linhas, 2):   # linha 1 é o cabeçalho
            if l["cargo_padronizado"] not in Nomenclatura.GRUPO:
                raise ValueError(f"decisão humana, linha {n}: cargo padronizado desconhecido "
                                 f"{l['cargo_padronizado']!r}")
            chave = self.chave(l["estado"], l["cargo_original"])
            if chave in self.por_chave:
                raise ValueError(f"decisão humana, linha {n}: {chave!r} repetido")
            self.por_chave[chave] = l

    @staticmethod
    def chave(estado, original):
        return f"{estado}|{' '.join(original.split())}"

    @classmethod
    def ler(cls, arquivo=DECISOES):
        if not arquivo.exists():
            return cls([])
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            return cls(list(csv.DictReader(f, delimiter=";")))

    def __len__(self):
        return len(self.por_chave)

    def decidir(self, cargo):
        return self.por_chave.get(self.chave(cargo.estado, cargo.original))


class Padronizacao:
    """Aplica regras, LLM e decisões humanas, nessa ordem de precedência crescente, e monta o mapeamento."""

    COLUNAS = ["estado", "cargo_original", "cargo_padronizado", "grupo", "nivel", "funcao", "fonte",
               "regra_ou_concordancia", "revisar", "motivo", "ocorrencias", "matriculas"]
    FONTE_HUMANA = "humano"   # schema.sql: fonte VARCHAR(10), "regra | LLM | humano"

    def __init__(self, cargos):
        self.cargos = cargos
        self.decisoes = {}   # chave -> (cargo_padronizado, fonte, regra_ou_concordancia, revisar, motivo)
        self.automaticas = {}   # chave -> decisão de regra ou LLM substituída por decisão humana

    def aplicar_regras(self):
        cauda = []
        for c in self.cargos:
            regra = RegrasCargos.decidir(c)
            if regra:
                self.decisoes[ExecucaoLLM.chave(c)] = (regra.cargo, "regra", regra.id, regra.revisar, regra.motivo)
            else:
                cauda.append(c)
        return cauda

    def aplicar_llm(self, cauda, modelo, n_execucoes):
        execucoes = [ExecucaoLLM(modelo, n) for n in range(1, n_execucoes + 1)]
        for execucao in execucoes:
            execucao.executar(cauda)
        votacao = VotacaoCargos(execucoes)
        for c in cauda:
            voto = votacao.decidir(c)
            if voto:
                cargo, concordancia, motivo = voto
                self.decisoes[ExecucaoLLM.chave(c)] = (cargo, "LLM", concordancia, True, motivo)
        return execucoes

    def aplicar_decisoes_humanas(self, decisoes):
        """
        Roda depois de regras e LLM, que continuam a decidir todos os cargos: assim o LLM vê sempre a mesma
        cauda (sem novas chamadas) e a decisão automática substituída fica registrada em
        regra_ou_concordancia. Devolve as decisões que não casaram com nenhum cargo (obsoletas) e as que
        hoje coincidem com a automática (redundantes), para o relatório.
        """
        usadas, redundantes = set(), []
        for c in self.cargos:
            decisao = decisoes.decidir(c)
            if decisao is None:
                continue
            chave = ExecucaoLLM.chave(c)
            usadas.add(DecisoesHumanas.chave(c.estado, c.original))
            anterior = self.decisoes.get(chave)
            if anterior and anterior[0] == decisao["cargo_padronizado"]:
                redundantes.append(chave)
            if anterior:
                self.automaticas[chave] = anterior
            origem = f"{anterior[1]} {anterior[2]}: {anterior[0]}" if anterior else "sem decisão automática"
            self.decisoes[chave] = (decisao["cargo_padronizado"], self.FONTE_HUMANA, f"substitui {origem}", False,
                                    f"{decisao['motivo']} ({decisao['data']})")
        obsoletas = [k for k in decisoes.por_chave if k not in usadas]
        return obsoletas, redundantes

    def linhas(self):
        saida = []
        for c in sorted(self.cargos, key=lambda x: (x.estado, -x.ocorrencias, x.original)):
            cargo, fonte, regra, revisar, motivo = self.decisoes.get(
                ExecucaoLLM.chave(c), ("Não informado", "sem decisão", "", True, "nenhuma regra e nenhum voto do LLM"))
            partes = c.partes
            saida.append({"estado": c.estado, "cargo_original": c.original, "cargo_padronizado": cargo,
                          "grupo": Nomenclatura.GRUPO[cargo], "nivel": partes.nivel, "funcao": partes.funcao,
                          "fonte": fonte, "regra_ou_concordancia": regra, "revisar": "sim" if revisar else "",
                          "motivo": motivo, "ocorrencias": c.ocorrencias, "matriculas": len(c.matriculas)})
        return saida

    @classmethod
    def gravar(cls, linhas, arquivo=SAIDA):
        arquivo.parent.mkdir(exist_ok=True)
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cls.COLUNAS, delimiter=";")
            w.writeheader()
            w.writerows(linhas)


class AmostraConferencia:
    """
    Amostra estratificada para conferência manual, às cegas: o autor vê o cargo e as evidências, nunca o
    cargo padronizado nem a fonte da decisão. Estratos: a cauda do LLM é sobreamostrada (onde se esperam
    mais erros), as regras marcadas para revisão também, e o restante das regras é repartido entre os
    tribunais, com ao menos três cargos de cada um.
    """

    SEMENTE = 2026
    COTAS = {"LLM": 20, "regra_revisar": 10}

    def __init__(self, linhas, cargos, tamanho=60):
        self.tabela = pd.DataFrame(linhas)
        self.evidencias = {ExecucaoLLM.chave(c): c.evidencias() for c in cargos}
        self.tamanho = tamanho

    def estrato(self, linha):
        if linha["fonte"] == "LLM":
            return "LLM"
        return "regra_revisar" if linha["revisar"] else "regra"

    def sortear(self):
        t = self.tabela.assign(estrato=self.tabela.apply(self.estrato, axis=1))
        partes = []
        for estrato, cota in self.COTAS.items():
            grupo = t[t.estrato == estrato]
            partes.append(grupo.sample(min(cota, len(grupo)), random_state=self.SEMENTE))
        restante = self.tamanho - sum(len(p) for p in partes)
        regras = t[t.estrato == "regra"]
        # Mínimo de 3 por tribunal; o resto proporcional ao número de cargos do tribunal.
        por_estado = regras.groupby("estado").size()
        cotas = (3 + (restante - 3 * len(por_estado)) * por_estado / por_estado.sum()).round().astype(int)
        for estado, cota in cotas.items():
            grupo = regras[regras.estado == estado]
            partes.append(grupo.sample(min(cota, len(grupo)), random_state=self.SEMENTE))
        return pd.concat(partes).sample(frac=1, random_state=self.SEMENTE)

    @staticmethod
    def colunas_evidencia(linha, ev):
        """As colunas que o autor vê na conferência: o cargo e as evidências, nunca a decisão."""
        return {"estado": linha["estado"], "cargo_original": linha["cargo_original"],
                "ocorrencias": linha["ocorrencias"], "matriculas": linha["matriculas"],
                "periodo": ev["periodo"], "situacao_na_fonte": ev["situacao"],
                "mediana_salario_base": ev["mediana_salario_base"],
                "mediana_salario_bruto": ev["mediana_salario_bruto"],
                "mudancas_de_cargo": ev["mudancas_de_cargo"]}

    def gravar(self, arquivo=AMOSTRA, regerar=False):
        """
        Não sobrescreve uma amostra existente sem --regerar-amostra: depois de conferida, ela é o registro do
        que o autor viu, e as evidências (mudanças de cargo, por exemplo) mudam quando o levantamento muda.
        """
        if arquivo.exists() and not regerar:
            print(f"amostra mantida (já existe): {arquivo.name}")
            return None
        amostra = self.sortear()
        linhas = []
        for n, (_, l) in enumerate(amostra.iterrows(), 1):
            ev = self.evidencias[f"{l['estado']}|{l['cargo_original']}"]
            linhas.append({"id": n, **self.colunas_evidencia(l, ev),
                           "cargo_padronizado_conferencia": "", "observacao": ""})
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)
        return amostra


class ListaRevisao:
    """
    Cargos ainda não conferidos nos estratos de risco (LLM e regra a revisar): os de fora da amostra e sem
    decisão humana. Diferente da amostra, a lista mostra a decisão automática e o motivo, porque serve para
    corrigir e não para medir; essas colunas ficam no fim para quem quiser escondê-las e decidir às cegas.
    A decisão preenchida em decisao_final vai, depois, para referencia/cargos_decisoes_humanas.csv.
    """

    def __init__(self, linhas_automaticas, cargos, decisoes, amostra=AMOSTRA):
        self.linhas = linhas_automaticas
        self.evidencias = {ExecucaoLLM.chave(c): c.evidencias() for c in cargos}
        self.decisoes = decisoes
        self.na_amostra = set()
        if amostra.exists():
            with open(amostra, encoding="utf-8-sig", newline="") as f:
                self.na_amostra = {DecisoesHumanas.chave(l["estado"], l["cargo_original"])
                                   for l in csv.DictReader(f, delimiter=";")}

    def selecionar(self):
        ordem = {"LLM": 0, "regra_revisar": 1}
        escolhidas = []
        for l in self.linhas:
            estrato = "LLM" if l["fonte"] == "LLM" else ("regra_revisar" if l["revisar"] else None)
            chave = DecisoesHumanas.chave(l["estado"], l["cargo_original"])
            if estrato and chave not in self.na_amostra and chave not in self.decisoes.por_chave:
                escolhidas.append((estrato, l))
        return sorted(escolhidas, key=lambda e: (ordem[e[0]], e[1]["estado"], -e[1]["ocorrencias"]))

    def gravar(self, arquivo=LISTA_REVISAO):
        if arquivo.exists():
            raise FileExistsError(f"{arquivo} já existe e pode ter decisões preenchidas; apague-o para regerar")
        linhas = []
        for n, (estrato, l) in enumerate(self.selecionar(), 1):
            ev = self.evidencias[f"{l['estado']}|{l['cargo_original']}"]
            linhas.append({"id": n, "estrato": estrato, **AmostraConferencia.colunas_evidencia(l, ev),
                           "decisao_final": "", "observacao": "",
                           "cargo_padronizado_automatico": l["cargo_padronizado"], "fonte_automatica": l["fonte"],
                           "regra_ou_concordancia": l["regra_ou_concordancia"], "motivo_automatico": l["motivo"]})
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)
        return linhas


class Relatorio:
    """Números para as notas da monografia."""

    @staticmethod
    def imprimir(linhas, execucoes):
        t = pd.DataFrame(linhas)
        print(f"\n{len(t)} cargos publicados -> {t.cargo_padronizado.nunique()} padronizados")
        resumo = t.groupby("estado").agg(publicados=("cargo_original", "size"),
                                         padronizados=("cargo_padronizado", "nunique"),
                                         por_regra=("fonte", lambda s: (s == "regra").sum()),
                                         por_llm=("fonte", lambda s: (s == "LLM").sum()),
                                         humano=("fonte", lambda s: (s == Padronizacao.FONTE_HUMANA).sum()),
                                         revisar=("revisar", lambda s: (s == "sim").sum()))
        print(resumo.to_string())
        print("\npor fonte:", t.fonte.value_counts().to_dict())
        ocorr = t.groupby("fonte").ocorrencias.sum()
        print("registros cobertos por fonte:", (ocorr / ocorr.sum()).round(4).to_dict())
        print("revisar:", (t.revisar == "sim").sum())
        print("\nregistros por grupo:", t.groupby("grupo").ocorrencias.sum().sort_values(ascending=False).to_dict())
        for e in execucoes:
            print(f"custo exec{e.resultado['execucao']}:", e.custo())


def main():
    parser = argparse.ArgumentParser(description="Padroniza os cargos dos sete TCEs.")
    parser.add_argument("--modelo", default=MODELO_PADRAO)
    parser.add_argument("--execucoes", type=int, default=3)
    parser.add_argument("--sem-llm", action="store_true", help="só as regras; a cauda fica sem decisão")
    parser.add_argument("--regerar-amostra", action="store_true",
                        help="sorteia de novo a amostra de conferência, sobrescrevendo a existente")
    parser.add_argument("--lista-revisao", action="store_true",
                        help="grava os cargos de LLM e regra a revisar ainda não conferidos")
    args = parser.parse_args()

    cargos, registros = LevantamentoCargos().executar()
    padronizacao = Padronizacao(cargos)
    cauda = padronizacao.aplicar_regras()
    print(f"{len(cargos)} cargos ({sum(registros.values())} registros): {len(cargos) - len(cauda)} por regra, "
          f"{len(cauda)} para o LLM")
    execucoes = [] if args.sem_llm else padronizacao.aplicar_llm(cauda, args.modelo, args.execucoes)
    # Amostra e lista de revisão usam a decisão automática: os estratos são de regra e LLM.
    automaticas = padronizacao.linhas()
    decisoes = DecisoesHumanas.ler()
    obsoletas, redundantes = padronizacao.aplicar_decisoes_humanas(decisoes)
    print(f"decisões humanas: {len(decisoes)} lidas, {len(decisoes) - len(obsoletas)} aplicadas")
    for chave in obsoletas:
        print(f"  AVISO: decisão humana sem cargo correspondente (obsoleta?): {chave}")
    for chave in redundantes:
        print(f"  aviso: a decisão automática já coincide com a humana: {chave}")
    linhas = padronizacao.linhas()
    Padronizacao.gravar(linhas)
    AmostraConferencia(automaticas, cargos).gravar(regerar=args.regerar_amostra)
    if args.lista_revisao:
        lista = ListaRevisao(automaticas, cargos, decisoes).gravar()
        print(f"{len(lista)} cargos a revisar -> {LISTA_REVISAO}")
    Relatorio.imprimir(linhas, execucoes)
    print(f"\n-> {SAIDA}")


if __name__ == "__main__":
    main()
