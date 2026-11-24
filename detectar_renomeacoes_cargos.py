"""
detectar_renomeacoes_cargos.py — Renomeação legal, mudança de grafia ou troca individual de cargo (objetivo f).

Nas séries por matrícula, o texto do cargo muda por motivos diferentes: uma lei renomeia o cargo de todo um
quadro, o portal passa a escrever o mesmo nome de outro jeito, ou um servidor muda de cargo (promoção,
nomeação, aposentadoria). Este script separa esses casos com regras explícitas e um teste estatístico, e
confere o resultado contra as normas levantadas em "Notas - leis de renomeacao de cargos TCC2.md".

Método (os limiares estão em Limiares e a justificativa, nas notas do método):
    1. Trocas. Para cada matrícula, o conjunto de cargos base (sem nível nem função; DecompositorCargo) de
       cada competência, juntando todas as folhas do mês. Entre duas competências consecutivas da matrícula,
       cada cargo que sai do conjunto forma um par com cada cargo que entra. Grupo = (tribunal, cargo antigo,
       cargo novo, competência), com o nº de matrículas que trocaram e o nº "em risco" (matrículas observadas
       na competência que tinham o cargo antigo na observação anterior).
    2. Concentração. Hipótese nula: cada matrícula em risco troca de cargo de forma independente, com a taxa
       de base do tribunal (trocas / pares de competências consecutivas, estimada nos próprios dados, com os
       eventos em massa incluídos, o que torna o teste conservador). p = P(X >= n), X ~ Binomial(em risco,
       taxa) (scipy). Correção de Benjamini-Hochberg sobre todos os grupos (statsmodels). Concentrado =
       p ajustado < alfa e n >= n mínimo. Grupos concentrados do mesmo par em competências próximas formam
       um único episódio (renomeações implantadas em duas folhas, como em SP).
    3. Similaridade. Nomes em minúsculas, sem acento, pontuação e preposições; os termos são alinhados em
       ordem, e dois termos casam se forem iguais ou se um for truncamento do outro ("Asses." e "Assessor").
       Similaridade = termos casados / termos do nome mais longo; cobertura = termos casados / termos do mais
       curto. A RapidFuzz dá a verificação de prefixo e as métricas alternativas da análise de sensibilidade.
    4. Classe, nesta ordem:
         em_branco      — um dos lados é cargo vazio (a fonte deixou ou voltou a publicar o cargo);
         grafia         — similaridade >= tau, ou episódio concentrado em que um nome contém o outro;
         individual     — não concentrado;
         renomeacao     — concentrado, com proporção do cargo antigo >= s_min, o cargo antigo praticamente
                          extinto h competências depois (residual <= r_max), quem trocou ainda com o nome
                          novo nessa data (permanência >= q_min) e o nome novo de fato novo para quem trocou
                          (retorno <= v_max: na volta de uma oscilação, todos já tinham tido o nome);
         reorganizacao  — concentrado, mas sem os quatro sinais acima (oscilação da fonte entre o vínculo e o
                          cargo, desmembramento de um rótulo em vários cargos, movimentação em bloco).
       Com as normas: renomeação com norma confirmada = renomeação legal; sem norma = em massa sem norma.
    5. Validação. Precisão e revocação contra as normas (referencia/renomeacoes_normas.csv), matriz de
       confusão contra a conferência manual e sensibilidade a cada limiar, um de cada vez.

Uso:
    python detectar_renomeacoes_cargos.py [--estados MG,SP] [--gerar-conferencia] [--so-conferencia]
                                          [--sem-sensibilidade]
Gera:
    ../TCC Textos/Renomeacoes de cargos detectadas TCC2.csv        — um episódio por linha, com a classe
    ../TCC Textos/Renomeacoes de cargos - sensibilidade TCC2.csv   — classes e validação por limiar
    ../TCC Textos/Renomeacoes de cargos - confusao TCC2.csv        — matrizes de confusão: bruta, por estrato
                                                                     da amostra e ponderada pela população
    ../TCC Textos/Conferencia renomeacoes de cargos base final TCC2.csv
                                                                   — só com --gerar-conferencia: rótulos de
                                                                     11/11 que continuam (referencia/), censo e
                                                                     sorteio dos episódios novos; rótulos já
                                                                     preenchidos na planilha são preservados
"""

import argparse
import csv
import json
import math
import random
import re
import statistics
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler, Prefix
from scipy.stats import binom
from statsmodels.stats.multitest import multipletests

from levantar_cargos import DADOS_DIR, ESTADOS, DecompositorCargo

TEXTOS_DIR = Path(__file__).parent.parent / "TCC Textos"
REFERENCIA_DIR = Path(__file__).parent / "referencia"
SAIDA = TEXTOS_DIR / "Renomeacoes de cargos detectadas TCC2.csv"
SENSIBILIDADE = TEXTOS_DIR / "Renomeacoes de cargos - sensibilidade TCC2.csv"
CONFERENCIA = TEXTOS_DIR / "Conferencia renomeacoes de cargos base final TCC2.csv"
CONFUSAO = TEXTOS_DIR / "Renomeacoes de cargos - confusao TCC2.csv"
NORMAS = REFERENCIA_DIR / "renomeacoes_normas.csv"
# Conferência humana de 11/11/2026 (191 episódios, coleta antiga) e a lista de episódios de onde ela foi sorteada.
CONFERENCIA_11_11 = REFERENCIA_DIR / "conferencia_renomeacoes_2026-11-11.csv"
EPISODIOS_11_11 = REFERENCIA_DIR / "renomeacoes_episodios_2026-11-11.csv"

CLASSES = ("renomeacao", "grafia", "em_branco", "reorganizacao", "individual")


@dataclass(frozen=True)
class Limiares:
    alfa: float = 0.05          # FDR de Benjamini-Hochberg
    n_min: int = 3              # matrículas mínimas num grupo concentrado
    tau: float = 0.8            # similaridade mínima para grafia
    s_min: float = 0.5          # fração mínima dos ocupantes do cargo antigo que troca no episódio
    r_max: float = 0.1          # fração máxima dos ocupantes que ainda tem o nome antigo h competências depois
    q_min: float = 0.8          # fração mínima de quem trocou que ainda tem o nome novo h competências depois
    v_max: float = 0.2          # fração máxima de quem trocou que já tinha tido o nome novo antes (retorno)
    horizonte: int = 3          # h, em competências do tribunal
    intervalo: int = 2          # distância máxima, em competências, entre grupos do mesmo episódio
    metrica: str = "alinhamento"    # ou "token_sort", "jaro_winkler" (RapidFuzz), só para a sensibilidade
    taxa: str = "agregada"          # ou "mediana" (mediana das taxas mensais)


class ComparadorNomes:
    """Similaridade entre dois nomes de cargo, tolerante a acento, pontuação, preposição e abreviação."""

    PREPOSICOES = frozenset("a o e de da do das dos em na no".split())

    @classmethod
    def termos(cls, nome):
        texto = unicodedata.normalize("NFKD", nome or "")
        texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
        return [t for t in re.split(r"[^a-z0-9]+", texto) if t and t not in cls.PREPOSICOES]

    @staticmethod
    def casam(a, b):
        """Iguais, ou o mais curto (com 2 letras ou mais) é o início do outro: abreviação por truncamento."""
        if a == b:
            return True
        return min(len(a), len(b)) >= 2 and Prefix.similarity(a, b) == min(len(a), len(b))

    @classmethod
    def alinhar(cls, a, b):
        """Nº de termos casados, percorrendo os dois nomes na mesma ordem (abreviações não mudam a ordem)."""
        curto, longo = (a, b) if len(a) <= len(b) else (b, a)
        casados, inicio = 0, 0
        for termo in curto:
            for j in range(inicio, len(longo)):
                if cls.casam(termo, longo[j]):
                    casados, inicio = casados + 1, j + 1
                    break
        return casados

    @classmethod
    def comparar(cls, nome_a, nome_b):
        a, b = cls.termos(nome_a), cls.termos(nome_b)
        if not a or not b:
            return {"similaridade": 0.0, "cobertura": 0.0, "token_sort": 0.0, "jaro_winkler": 0.0}
        casados = cls.alinhar(a, b)
        ta, tb = " ".join(a), " ".join(b)
        return {"similaridade": casados / max(len(a), len(b)),
                "cobertura": casados / min(len(a), len(b)),
                "token_sort": fuzz.token_sort_ratio(ta, tb) / 100,
                "jaro_winkler": JaroWinkler.normalized_similarity(ta, tb)}


@dataclass
class Grupo:
    tribunal: str
    antigo: str
    novo: str
    indice: int
    competencia: str
    matriculas: int
    em_risco: int
    p_valor: float = 1.0
    p_ajustado: float = 1.0


class HistoricoTribunal:
    """Conjuntos de cargo base por matrícula e competência de um tribunal, e as trocas entre elas."""

    def __init__(self, tribunal, registros):
        self.tribunal = tribunal
        conjuntos = defaultdict(lambda: defaultdict(set))
        for r in registros:
            base = DecompositorCargo.decompor(r.get("cargo") or "").base
            conjuntos[r.get("matricula")][(r["ano"], r["mes"])].add(base)
        self.competencias = sorted({c for por_comp in conjuntos.values() for c in por_comp})
        indice = {c: i for i, c in enumerate(self.competencias)}
        self.ocupantes = Counter()          # (índice, cargo) -> matrículas com o cargo na competência
        self.em_risco = Counter()           # (índice, cargo) -> matrículas que o tinham na observação anterior
        self.pares = defaultdict(list)      # (antigo, novo, índice) -> matrículas que trocaram
        self.linhas = {}                    # matrícula -> {índice: conjunto de cargos}
        self.exposicoes, self.trocas = Counter(), Counter()     # por índice da competência
        for matricula, por_comp in conjuntos.items():
            ordem = sorted(por_comp)
            self.linhas[matricula] = {indice[c]: por_comp[c] for c in ordem}
            for c in ordem:
                for cargo in por_comp[c]:
                    self.ocupantes[(indice[c], cargo)] += 1
            for anterior, atual in zip(ordem, ordem[1:]):
                i, antes, depois = indice[atual], por_comp[anterior], por_comp[atual]
                self.exposicoes[i] += 1
                for cargo in antes:
                    self.em_risco[(i, cargo)] += 1
                if antes != depois:
                    self.trocas[i] += 1
                    for a in antes - depois:
                        for b in depois - antes:
                            self.pares[(a, b, i)].append(matricula)
        self.matriculas = len(conjuntos)

    @classmethod
    def de_arquivo(cls, tribunal, pasta=DADOS_DIR):
        arquivo = pasta / f"remuneracoes_{tribunal.lower()}.json"
        return cls(tribunal, json.loads(arquivo.read_text(encoding="utf-8")))

    def competencia(self, i):
        ano, mes = self.competencias[i]
        return f"{ano}-{mes:02d}"

    def taxa(self, estimador="agregada"):
        """Probabilidade de base de uma matrícula trocar de cargo entre duas competências consecutivas."""
        total = sum(self.exposicoes.values())
        if not total:
            return 0.0
        if estimador == "mediana":
            return statistics.median(self.trocas[i] / n for i, n in self.exposicoes.items() if n)
        return sum(self.trocas.values()) / total

    def grupos(self):
        return [Grupo(self.tribunal, a, b, i, self.competencia(i), len(quem), self.em_risco[(i, a)])
                for (a, b, i), quem in sorted(self.pares.items(), key=lambda kv: (kv[0][2], kv[0][0], kv[0][1]))]

    def sobrepostos(self, antigo, novo, competencia):
        """Matrículas que têm os dois cargos ao mesmo tempo na competência ("AAAA-MM")."""
        i = next((i for i in range(len(self.competencias)) if self.competencia(i) == competencia), None)
        if i is None:
            return 0
        return sum(1 for linha in self.linhas.values() if {antigo, novo} <= linha.get(i, set()))

    def permanencia(self, grupos, fim):
        """
        Fração das matrículas que trocaram (nos grupos dados) que ainda tem o cargo novo na competência `fim`,
        ou na última observação antes dela, se a matrícula saiu dos dados (aposentadoria, exoneração).
        """
        quem = {m for g in grupos for m in self.pares[(g.antigo, g.novo, g.indice)]}
        ficaram = 0
        for m in quem:
            linha = self.linhas[m]
            ultima = max(i for i in linha if i <= fim)
            ficaram += grupos[0].novo in linha[ultima]
        return ficaram / len(quem) if quem else 0.0

    def retorno(self, grupos):
        """Fração das matrículas que trocaram que já tinha o cargo novo antes: volta, e não nome novo."""
        quem = {m for g in grupos for m in self.pares[(g.antigo, g.novo, g.indice)]}
        inicio, novo = grupos[0].indice, grupos[0].novo
        voltaram = sum(any(novo in cargos for i, cargos in self.linhas[m].items() if i < inicio) for m in quem)
        return voltaram / len(quem) if quem else 0.0


class TesteConcentracao:
    """Binomial unilateral por grupo, com a taxa de base do tribunal, e Benjamini-Hochberg sobre todos."""

    @staticmethod
    def aplicar(grupos, historicos, estimador="agregada"):
        taxas = {t: h.taxa(estimador) for t, h in historicos.items()}
        for g in grupos:
            g.p_valor = float(binom.sf(g.matriculas - 1, g.em_risco, taxas[g.tribunal]))
        if grupos:
            ajustados = multipletests([g.p_valor for g in grupos], method="fdr_bh")[1]
            for g, p in zip(grupos, ajustados):
                g.p_ajustado = float(p)
        return taxas


@dataclass
class Episodio:
    grupos: list
    concentrado: bool
    proporcao: float = 0.0
    residual: float = 0.0
    permanencia: float = 0.0
    retorno: float = 0.0
    similaridade: dict = field(default_factory=dict)
    contagens: dict = field(default_factory=dict)   # ocupantes dos dois nomes antes e h competências depois
    classe: str = ""
    norma: dict = None

    @property
    def tribunal(self):
        return self.grupos[0].tribunal

    @property
    def antigo(self):
        return self.grupos[0].antigo

    @property
    def novo(self):
        return self.grupos[0].novo

    @property
    def inicio(self):
        return self.grupos[0].competencia

    @property
    def matriculas(self):
        return sum(g.matriculas for g in self.grupos)

    @property
    def em_risco(self):
        return self.grupos[0].em_risco

    @property
    def chave(self):
        return f"{self.tribunal}|{self.antigo}|{self.novo}|{self.inicio}"

    @property
    def classe_final(self):
        if self.classe != "renomeacao":
            return self.classe
        return "renomeacao_legal" if self.norma and self.norma["situacao"] == "confirmada" else "renomeacao_sem_norma"


class Classificador:
    """Monta os episódios e aplica as regras de classe com um conjunto de limiares."""

    def __init__(self, historicos, limiares=Limiares()):
        self.historicos = historicos
        self.limiares = limiares
        self._similaridades = {}

    def concentrado(self, g):
        return g.p_ajustado < self.limiares.alfa and g.matriculas >= self.limiares.n_min

    def episodios(self, grupos):
        episodios, abertos = [], {}
        for g in sorted(grupos, key=lambda g: (g.tribunal, g.antigo, g.novo, g.indice)):
            if not self.concentrado(g):
                episodios.append(Episodio([g], False))
                continue
            chave = (g.tribunal, g.antigo, g.novo)
            aberto = abertos.get(chave)
            if aberto and g.indice - aberto.grupos[-1].indice <= self.limiares.intervalo:
                aberto.grupos.append(g)
            else:
                abertos[chave] = Episodio([g], True)
                episodios.append(abertos[chave])
        return episodios

    def similaridade(self, a, b):
        if (a, b) not in self._similaridades:
            self._similaridades[(a, b)] = ComparadorNomes.comparar(a, b)
        return self._similaridades[(a, b)]

    def classificar(self, grupos, normas=None):
        lim = self.limiares
        episodios = self.episodios(grupos)
        for e in episodios:
            hist = self.historicos[e.tribunal]
            fim = min(e.grupos[-1].indice + lim.horizonte, len(hist.competencias) - 1)
            e.proporcao = e.matriculas / e.em_risco
            e.residual = hist.ocupantes[(fim, e.antigo)] / e.em_risco
            e.permanencia = hist.permanencia(e.grupos, fim)
            e.retorno = hist.retorno(e.grupos)
            antes = max(e.grupos[0].indice - 1, 0)
            e.contagens = {"antes": hist.competencia(antes), "depois": hist.competencia(fim),
                           "antigo_antes": hist.ocupantes[(antes, e.antigo)],
                           "novo_antes": hist.ocupantes[(antes, e.novo)],
                           "antigo_depois": hist.ocupantes[(fim, e.antigo)],
                           "novo_depois": hist.ocupantes[(fim, e.novo)]}
            e.similaridade = self.similaridade(e.antigo, e.novo)
            sim = e.similaridade["similaridade" if lim.metrica == "alinhamento" else lim.metrica]
            contido = lim.metrica == "alinhamento" and e.similaridade["cobertura"] == 1
            if not e.antigo or not e.novo:
                e.classe = "em_branco"
            elif sim >= lim.tau or (e.concentrado and contido):
                e.classe = "grafia"
            elif not e.concentrado:
                e.classe = "individual"
            elif (e.proporcao >= lim.s_min and e.residual <= lim.r_max and e.permanencia >= lim.q_min
                  and e.retorno <= lim.v_max):
                e.classe = "renomeacao"
            else:
                e.classe = "reorganizacao"
            e.norma = normas.buscar(e) if normas else None
        return episodios


class Normas:
    """Renomeações com norma levantada; o casamento ignora caixa, acento, pontuação e preposições."""

    def __init__(self, arquivo=NORMAS):
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            self.linhas = list(csv.DictReader(f, delimiter=";"))
        self.indice = {self.chave(l["tribunal"], l["cargo_antigo"], l["cargo_novo"]): l for l in self.linhas}

    @staticmethod
    def chave(tribunal, antigo, novo):
        return tribunal, tuple(ComparadorNomes.termos(antigo)), tuple(ComparadorNomes.termos(novo))

    def buscar(self, episodio):
        return self.indice.get(self.chave(episodio.tribunal, episodio.antigo, episodio.novo))

    def confirmadas(self, estados=ESTADOS):
        return [l for l in self.linhas if l["situacao"] == "confirmada" and l["tribunal"] in estados]


class AmostraAnterior:
    """
    A conferência rotulada em 11/11/2026 (coleta antiga) e a lista de episódios de onde ela foi sorteada.

    Serve para três coisas: reaproveitar os rótulos humanos dos episódios que continuam existindo, saber quais
    episódios da base atual já existiam em 11/11 (só os que não existiam entram no novo sorteio) e manter a
    fração de amostragem de 11/11 nos estratos sorteados.
    """

    def __init__(self, rotulos=CONFERENCIA_11_11, episodios=EPISODIOS_11_11):
        with open(rotulos, encoding="utf-8-sig", newline="") as f:
            self.rotulos = {l["chave"]: l for l in csv.DictReader(f, delimiter=";")}
        with open(episodios, encoding="utf-8-sig", newline="") as f:
            linhas = list(csv.DictReader(f, delimiter=";"))
        self.populacao = {}         # chave -> estrato de desenho em 11/11
        for l in linhas:
            chave = f"{l['tribunal']}|{l['cargo_antigo']}|{l['cargo_novo']}|{l['competencia_inicial']}"
            self.populacao[chave] = Conferencia.estrato_desenho(l["concentrado"] == "sim", l["classe"],
                                                                l["cargo_antigo"], l["cargo_novo"])
        self.tamanhos = Counter(self.populacao.values())

    def existia(self, chave):
        return chave in self.populacao

    def sumidos(self, episodios, historicos=None, intervalo=Limiares().intervalo):
        """
        Episódios rotulados em 11/11 que não existem mais, com o motivo que dá para afirmar automaticamente:
            - concentrado com o mesmo par (tribunal, antigo, novo) numa competência próxima: o episódio mudou de
              data (num individual, o mesmo par perto é outra pessoa, e o critério não vale);
            - matrículas com os dois cargos na mesma competência (duas folhas no mês): a troca deixou de ser
              A -> B entre competências consecutivas;
            - senão, a troca simplesmente não aparece mais na base final.
        """
        atuais = {e.chave for e in episodios}
        por_par = defaultdict(list)
        for e in episodios:
            por_par[(e.tribunal, e.antigo, e.novo)].append(e.inicio)
        saida = []
        for chave, l in sorted(self.rotulos.items()):
            if chave in atuais:
                continue
            ano, mes = map(int, l["competencia"].split("-"))
            vizinhas = [c for c in por_par.get((l["tribunal"], l["cargo_antigo"], l["cargo_novo"]), [])
                        if abs((int(c[:4]) - ano) * 12 + int(c[5:]) - mes) <= intervalo]
            hist = (historicos or {}).get(l["tribunal"])
            juntos = hist.sobrepostos(l["cargo_antigo"], l["cargo_novo"], l["competencia"]) if hist else 0
            if l["estrato"] == "concentrado" and vizinhas:
                motivo = (f"mesmo par em competência próxima ({', '.join(sorted(vizinhas))}): a série do tribunal "
                          "mudou na base final")
            elif juntos:
                motivo = (f"na base final, {juntos} matrícula(s) têm os dois cargos em {l['competencia']} "
                          "(duas folhas no mês): a troca deixou de ser antigo -> novo entre competências consecutivas")
            else:
                motivo = "a troca não aparece mais nessa competência na base final (a série das matrículas mudou)"
            saida.append({"chave": chave, "estrato_11_11": l["estrato"], "rotulo_referencia": l["rotulo_referencia"],
                          "motivo": motivo})
        return saida


class Conferencia:
    """
    Rótulos de referência dados por inspeção (nomes, datas, contagens), sem ver a classe do detector.

    Desenho (estrato_desenho): todos os episódios concentrados e todos os de grafia não concentrados (censo),
    mais uma amostra com semente fixa dos individuais e dos em branco não concentrados.

    Na base final (opção b da nota da conferência), a amostra passa a ter dois estratos (estrato):
        rotulado_11_11  — episódios rotulados em 11/11/2026 que ainda existem, com o rótulo humano preservado;
        novo_base_final — o que falta rotular: episódios dos estratos de censo sem rótulo e uma amostra dos
                          episódios que não existiam em 11/11, com a fração de amostragem de 11/11 (40 de 849
                          individuais e 10 de 122 em branco) e a mesma semente.
    Os episódios que já existiam em 11/11 e não foram sorteados naquela data não voltam ao sorteio, o que
    mantém a amostra de 11/11 como amostra aleatória do estrato antigo. A coluna `conferido` registra a
    conferência do autor ("ok" ou o rótulo corrigido já aplicado em `rotulo_referencia`).
    """

    SEMENTE = 2026
    AMOSTRA_INDIVIDUAL = 40
    AMOSTRA_EM_BRANCO = 10
    CENSO = ("concentrado", "grafia")
    ROTULADO, NOVO = "rotulado_11_11", "novo_base_final"
    CAMPOS = ["chave", "estrato", "estrato_desenho", "existia_11_11", "tribunal", "competencia", "cargo_antigo",
              "cargo_novo", "matriculas", "em_risco", "competencias", "residual_antigo", "permanencia_novo",
              "evidencia", "alteracao_desde_11_11", "rotulo_referencia", "justificativa", "conferido"]

    def __init__(self, arquivo=CONFERENCIA, anterior=None):
        self.arquivo = arquivo
        self.anterior = anterior
        self.rotulos = {}
        if arquivo.exists():
            with open(arquivo, encoding="utf-8-sig", newline="") as f:
                self.rotulos = {l["chave"]: l for l in csv.DictReader(f, delimiter=";")}

    @staticmethod
    def estrato_desenho(concentrado, classe, antigo, novo):
        if concentrado:
            return "concentrado"
        if classe == "grafia":
            return "grafia"
        return "individual" if antigo and novo else "em_branco"

    def estrato(self, e):
        return self.estrato_desenho(e.concentrado, e.classe, e.antigo, e.novo)

    def tamanho_amostra(self, estrato, populacao):
        """Sem conferência anterior, o tamanho fixo de 11/11; com ela, a fração de 11/11 aplicada aos novos."""
        n = {"individual": self.AMOSTRA_INDIVIDUAL, "em_branco": self.AMOSTRA_EM_BRANCO}[estrato]
        if self.anterior is None:
            return min(n, populacao)
        referencia = self.anterior.tamanhos[estrato]
        return min(populacao, math.ceil(populacao * n / referencia)) if referencia else min(n, populacao)

    def selecionar(self, episodios):
        """Pares (episódio, estrato) da planilha: rótulos de 11/11 que continuam, censo e sorteio dos novos."""
        rotulados = self.anterior.rotulos if self.anterior else {}
        existia = self.anterior.existia if self.anterior else (lambda chave: False)
        escolhidos, sortear = [], defaultdict(list)
        for e in episodios:
            if e.chave in rotulados:
                escolhidos.append((e, self.ROTULADO))
            elif self.estrato(e) in self.CENSO:
                escolhidos.append((e, self.NOVO))
            elif not existia(e.chave):
                sortear[self.estrato(e)].append(e)
        sorteio = random.Random(self.SEMENTE)
        for estrato in ("individual", "em_branco"):
            grupo = sorted(sortear[estrato], key=lambda e: e.chave)
            escolhidos += [(e, self.NOVO) for e in sorteio.sample(grupo, self.tamanho_amostra(estrato, len(grupo)))]
        return escolhidos

    @staticmethod
    def evidencia(e):
        c = e.contagens
        norma = (f"{e.norma['norma']} ({e.norma['situacao']})" if e.norma and e.norma.get("norma")
                 else "nenhuma levantada")
        return (f"antes ({c['antes']}): antigo {c['antigo_antes']}, novo {c['novo_antes']} | "
                f"trocaram {e.matriculas} de {e.em_risco} em risco: {Relatorio.competencias(e)} | "
                f"depois ({c['depois']}): antigo {c['antigo_depois']}, novo {c['novo_depois']} | norma: {norma}")

    @staticmethod
    def alteracao(linha, anterior):
        """Contagens que mudaram desde 11/11 (o rótulo fica; a coluna só avisa o autor)."""
        if not anterior:
            return ""
        campos = (("matriculas", "matrículas"), ("em_risco", "em risco"), ("competencias", "competências"))
        return "; ".join(f"{nome} {anterior[c]} -> {linha[c]}" for c, nome in campos if str(linha[c]) != anterior[c])

    def gravar(self, episodios, historicos=None):
        """
        Regrava a planilha. Rótulos: o da própria planilha, se houver (é a edição mais recente do autor), senão o
        de 11/11. Devolve um resumo com o número de linhas por estrato, as que faltam rotular e os sumidos.
        """
        anteriores = self.anterior.rotulos if self.anterior else {}
        linhas = []
        for e, estrato in sorted(self.selecionar(episodios), key=lambda p: (p[0].tribunal, p[0].inicio,
                                                                            p[0].antigo, p[0].novo)):
            atual = self.rotulos.get(e.chave, {})
            rotulo = atual if atual.get("rotulo_referencia") else anteriores.get(e.chave, {})
            linha = {"chave": e.chave, "estrato": estrato, "estrato_desenho": self.estrato(e),
                     "existia_11_11": "sim" if self.anterior and self.anterior.existia(e.chave) else "",
                     "tribunal": e.tribunal, "competencia": e.inicio, "cargo_antigo": e.antigo,
                     "cargo_novo": e.novo, "matriculas": e.matriculas, "em_risco": e.em_risco,
                     "competencias": Relatorio.competencias(e), "residual_antigo": f"{e.residual:.3f}",
                     "permanencia_novo": f"{e.permanencia:.3f}", "evidencia": self.evidencia(e)}
            linha["alteracao_desde_11_11"] = self.alteracao(linha, anteriores.get(e.chave))
            linha.update({c: rotulo.get(c, "") for c in ("rotulo_referencia", "justificativa", "conferido")})
            linhas.append(linha)
        with open(self.arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=self.CAMPOS, delimiter=";")
            w.writeheader()
            w.writerows(linhas)
        self.rotulos = {l["chave"]: {k: str(v) for k, v in l.items()} for l in linhas}
        return {"linhas": len(linhas), "por_estrato": Counter(l["estrato"] for l in linhas),
                "a_rotular": sum(1 for l in linhas if not l["rotulo_referencia"]),
                "alteradas": sum(1 for l in linhas if l["alteracao_desde_11_11"]),
                "sumidos": self.anterior.sumidos(episodios, historicos) if self.anterior else []}

    def conferidos(self):
        return sum(1 for l in self.rotulos.values() if l.get("conferido"))

    def pares(self, episodios):
        """(referência, detector) dos episódios rotulados."""
        return [(self.rotulos[e.chave]["rotulo_referencia"], e.classe) for e in episodios
                if self.rotulos.get(e.chave, {}).get("rotulo_referencia")]

    def celula(self, e):
        """Célula de ponderação: o estrato de censo, ou o sorteado separado entre existia ou não em 11/11."""
        desenho = self.estrato(e)
        if desenho in self.CENSO:
            return desenho, "censo"
        existia = self.anterior.existia(e.chave) if self.anterior else False
        return desenho, self.ROTULADO if existia else self.NOVO

    def pesos(self, episodios):
        """
        Peso de cada episódio rotulado = episódios da célula na população atual / rotulados da célula
        (estimador de Horvitz-Thompson com amostragem aleatória simples dentro da célula). Células sem
        nenhum rótulo ficam de fora e aparecem em `descobertas`.
        """
        populacao, amostra = Counter(), Counter()
        rotulados = [e for e in episodios if self.rotulos.get(e.chave, {}).get("rotulo_referencia")]
        for e in episodios:
            populacao[self.celula(e)] += 1
        for e in rotulados:
            amostra[self.celula(e)] += 1
        pesos = {e.chave: populacao[self.celula(e)] / amostra[self.celula(e)] for e in rotulados}
        descobertas = {c: n for c, n in populacao.items() if not amostra[c]}
        return pesos, {"populacao": populacao, "amostra": amostra, "descobertas": descobertas}


class Validacao:
    """Precisão e revocação contra as normas; matriz de confusão contra a conferência manual."""

    def __init__(self, normas, conferencia, estados):
        self.normas = normas
        self.conferencia = conferencia
        self.estados = estados

    def contra_normas(self, episodios):
        renomeacoes = [e for e in episodios if e.classe == "renomeacao"]
        com_norma = [e for e in renomeacoes if e.norma and e.norma["situacao"] == "confirmada"]
        confirmadas = self.normas.confirmadas(self.estados)
        detectados = {Normas.chave(e.tribunal, e.antigo, e.novo) for e in com_norma}
        pares_ok = [l for l in confirmadas if Normas.chave(l["tribunal"], l["cargo_antigo"], l["cargo_novo"]) in detectados]
        eventos = {l["evento"] for l in confirmadas}
        eventos_ok = {l["evento"] for l in pares_ok}
        eventos_completos = {ev for ev in eventos
                             if all(l in pares_ok for l in confirmadas if l["evento"] == ev)}
        return {"renomeacoes": len(renomeacoes), "com_norma": len(com_norma),
                "precisao": len(com_norma) / len(renomeacoes) if renomeacoes else float("nan"),
                "pares": len(confirmadas), "pares_detectados": len(pares_ok),
                "revocacao_pares": len(pares_ok) / len(confirmadas) if confirmadas else float("nan"),
                "eventos": len(eventos), "eventos_detectados": len(eventos_ok),
                "eventos_completos": len(eventos_completos),
                "revocacao_eventos": len(eventos_ok) / len(eventos) if eventos else float("nan"),
                "nao_detectados": [f"{l['tribunal']}: {l['cargo_antigo']} -> {l['cargo_novo']}"
                                   for l in confirmadas if l not in pares_ok],
                "sem_norma": [f"{e.tribunal} {e.inicio}: {e.antigo} -> {e.novo} ({e.matriculas})"
                              for e in renomeacoes if e not in com_norma]}

    @staticmethod
    def resumo(matriz):
        """Acurácia e precisão e revocação da renomeação de uma matriz {(referência, detector): peso}."""
        total = sum(matriz.values())
        acertos = sum(n for (ref, det), n in matriz.items() if ref == det)
        detectadas = sum(n for (ref, det), n in matriz.items() if det == "renomeacao")
        reais = sum(n for (ref, det), n in matriz.items() if ref == "renomeacao")
        certas = matriz.get(("renomeacao", "renomeacao"), 0)
        nan = float("nan")
        return {"total": total, "acuracia": acertos / total if total else nan,
                "precisao_renomeacao": certas / detectadas if detectadas else nan,
                "revocacao_renomeacao": certas / reais if reais else nan}

    def contra_conferencia(self, episodios):
        """
        Matriz bruta (todos os rotulados, como a tab:confusao), matrizes por estrato da amostra e, com a
        conferência anterior, a matriz ponderada pelo tamanho de cada célula na população atual.
        """
        conf = self.conferencia
        pares = conf.pares(episodios)
        matriz = Counter(pares)
        saida = {"rotulados": len(pares), "conferidos": conf.conferidos(),
                 "acuracia": self.resumo(matriz)["acuracia"], "matriz": matriz,
                 "a_rotular": sum(1 for l in conf.rotulos.values() if not l.get("rotulo_referencia")),
                 "por_estrato": {}, "ponderada": None}
        rotulados = [e for e in episodios if conf.rotulos.get(e.chave, {}).get("rotulo_referencia")]
        for estrato in sorted({conf.rotulos[e.chave].get("estrato", "") for e in rotulados}):
            saida["por_estrato"][estrato] = Counter((conf.rotulos[e.chave]["rotulo_referencia"], e.classe)
                                                    for e in rotulados
                                                    if conf.rotulos[e.chave].get("estrato", "") == estrato)
        if conf.anterior is not None and rotulados:
            pesos, celulas = conf.pesos(episodios)
            ponderada = Counter()
            for e in rotulados:
                ponderada[(conf.rotulos[e.chave]["rotulo_referencia"], e.classe)] += pesos[e.chave]
            saida["ponderada"] = {"matriz": ponderada, **celulas, "populacao_total": len(episodios),
                                  "populacao_coberta": sum(pesos.values())}
        return saida


class Sensibilidade:
    """Varia um limiar de cada vez em torno do padrão e repete classificação e validação."""

    GRADE = {"alfa": [0.01, 0.05, 0.10], "n_min": [2, 3, 5, 10], "tau": [0.6, 0.7, 0.8, 0.9, 1.0],
             "s_min": [0.5, 0.7, 0.8, 0.9], "r_max": [0.05, 0.1, 0.2, 0.3], "q_min": [0.0, 0.5, 0.8, 0.9],
             "v_max": [0.0, 0.2, 0.5, 1.0], "horizonte": [1, 3, 6],
             "intervalo": [0, 2, 4], "metrica": ["alinhamento", "token_sort", "jaro_winkler"],
             "taxa": ["agregada", "mediana"]}

    # Critérios desligados em bloco: os de trajetória são redundantes entre si, e um de cada vez não mostra
    # o que o conjunto agrega.
    CENARIOS = {"sem permanência nem retorno": {"q_min": 0.0, "v_max": 1.0},
                "sem residual, permanência nem retorno": {"r_max": 10.0, "q_min": 0.0, "v_max": 1.0},
                "só concentração e similaridade": {"s_min": 0.0, "r_max": 10.0, "q_min": 0.0, "v_max": 1.0}}

    def __init__(self, historicos, grupos, normas, validacao, padrao=Limiares()):
        self.historicos, self.grupos, self.normas = historicos, grupos, normas
        self.validacao, self.padrao = validacao, padrao

    def avaliar(self, parametro, valor, mudancas):
        limiares = replace(self.padrao, **mudancas)
        TesteConcentracao.aplicar(self.grupos, self.historicos, limiares.taxa)
        episodios = Classificador(self.historicos, limiares).classificar(self.grupos, self.normas)
        v = self.validacao.contra_normas(episodios)
        c = self.validacao.contra_conferencia(episodios)
        classes = Counter(e.classe for e in episodios)
        return {"parametro": parametro, "valor": valor, "padrao": "sim" if limiares == self.padrao else "",
                **{c_: classes[c_] for c_ in CLASSES},
                "precisao_normas": round(v["precisao"], 3), "revocacao_pares": round(v["revocacao_pares"], 3),
                "revocacao_eventos": round(v["revocacao_eventos"], 3),
                "acuracia_conferencia": round(c["acuracia"], 3), "rotulados": c["rotulados"]}

    def executar(self):
        linhas = [self.avaliar(p, v, {p: v}) for p, valores in self.GRADE.items() for v in valores]
        linhas += [self.avaliar("cenario", nome, mudancas) for nome, mudancas in self.CENARIOS.items()]
        TesteConcentracao.aplicar(self.grupos, self.historicos, self.padrao.taxa)   # restaura o padrão
        return linhas


class Relatorio:
    """CSV de episódios e números para as notas da monografia."""

    @staticmethod
    def competencias(e):
        return "; ".join(f"{g.competencia} ({g.matriculas})" for g in e.grupos)

    @classmethod
    def gravar_episodios(cls, episodios, arquivo=SAIDA):
        linhas = []
        for e in sorted(episodios, key=lambda e: (e.tribunal, e.inicio, -e.matriculas, e.antigo, e.novo)):
            norma = e.norma or {}
            linhas.append({
                "tribunal": e.tribunal, "competencia_inicial": e.inicio, "cargo_antigo": e.antigo,
                "cargo_novo": e.novo, "competencias": cls.competencias(e), "matriculas": e.matriculas,
                "em_risco": e.em_risco, "proporcao": f"{e.proporcao:.3f}", "residual_antigo": f"{e.residual:.3f}",
                "permanencia_novo": f"{e.permanencia:.3f}", "retorno_novo": f"{e.retorno:.3f}",
                "p_valor": f"{min(g.p_valor for g in e.grupos):.3g}",
                "p_ajustado": f"{min(g.p_ajustado for g in e.grupos):.3g}",
                "concentrado": "sim" if e.concentrado else "",
                **{k: f"{v:.3f}" for k, v in e.similaridade.items()},
                "classe": e.classe, "classe_final": e.classe_final,
                "evento_norma": norma.get("evento", ""), "norma": norma.get("norma", ""),
                "dispositivo": norma.get("dispositivo", ""), "vigencia": norma.get("vigencia", ""),
                "referencia_bib": norma.get("referencia_bib", "")})
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)

    @staticmethod
    def gravar_tabela(linhas, arquivo):
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)

    @staticmethod
    def imprimir(historicos, taxas, grupos, episodios, normas_v, conferencia_v, limiares):
        print(f"\nLimiares: {limiares}")
        print(f"{len(grupos)} grupos (tribunal, antigo, novo, competência); "
              f"{sum(1 for e in episodios if e.concentrado)} episódios concentrados de {len(episodios)}")
        print("\nPor tribunal: matrículas, pares de competências, trocas, taxa de base, episódios por classe "
              "(matrículas)")
        for t, h in historicos.items():
            do_t = [e for e in episodios if e.tribunal == t]
            classes = {c: (sum(1 for e in do_t if e.classe == c), sum(e.matriculas for e in do_t if e.classe == c))
                       for c in CLASSES}
            print(f"  {t}: {h.matriculas} matr., {sum(h.exposicoes.values())} pares, {sum(h.trocas.values())} trocas, "
                  f"taxa {taxas[t]:.4f} | " + ", ".join(f"{c} {n} ({m})" for c, (n, m) in classes.items() if n))
        print("\nEpisódios de renomeação:")
        for e in sorted((e for e in episodios if e.classe == "renomeacao"), key=lambda e: (e.tribunal, e.inicio)):
            norma = e.norma["norma"] if e.norma and e.norma["norma"] else "sem norma"
            print(f"  {e.tribunal} {Relatorio.competencias(e)}: {e.antigo} -> {e.novo} | em risco {e.em_risco}, "
                  f"proporção {e.proporcao:.2f}, residual {e.residual:.2f}, permanência {e.permanencia:.2f}, sim. "
                  f"{e.similaridade['similaridade']:.2f}, p aj. {min(g.p_ajustado for g in e.grupos):.2g} | {norma}")
        print("\nEpisódios de reorganização (concentrados, sem extinção do nome antigo):")
        for e in sorted((e for e in episodios if e.classe == "reorganizacao"), key=lambda e: (e.tribunal, e.inicio)):
            print(f"  {e.tribunal} {Relatorio.competencias(e)}: {e.antigo} -> {e.novo} | em risco {e.em_risco}, "
                  f"proporção {e.proporcao:.2f}, residual {e.residual:.2f}, permanência {e.permanencia:.2f}")
        print("\nGrafia concentrada:", sum(1 for e in episodios if e.classe == "grafia" and e.concentrado),
              "| grafia não concentrada:", sum(1 for e in episodios if e.classe == "grafia" and not e.concentrado))
        print("\nValidação contra as normas:", {k: v for k, v in normas_v.items() if not isinstance(v, list)})
        print("  normas não detectadas:", normas_v["nao_detectados"])
        print("  renomeações sem norma:", normas_v["sem_norma"])
        Relatorio.imprimir_conferencia(conferencia_v)

    @staticmethod
    def imprimir_matriz(titulo, matriz, formato="{:>14}"):
        r = Validacao.resumo(matriz)
        print(f"  {titulo}: total {r['total']:.1f}, acurácia {r['acuracia']:.3f}, precisão da renomeação "
              f"{r['precisao_renomeacao']:.3f}, revocação da renomeação {r['revocacao_renomeacao']:.3f}")
        print("  " + " " * 14 + "".join(f"{c[:12]:>14}" for c in CLASSES))
        for ref in CLASSES:
            print(f"  {ref:<14}" + "".join(formato.format(matriz.get((ref, det), 0)) for det in CLASSES))

    @classmethod
    def imprimir_conferencia(cls, conferencia_v):
        print(f"\nConferência manual: {conferencia_v['rotulados']} rotulados ({conferencia_v['conferidos']} conferidos "
              f"pelo autor), acurácia {conferencia_v['acuracia']:.3f}; {conferencia_v['a_rotular']} linhas da "
              "planilha ainda sem rótulo")
        if not conferencia_v["rotulados"]:
            return
        print("  matrizes: linhas = referência, colunas = detector")
        cls.imprimir_matriz("bruta, todos os rotulados (tab:confusao)", conferencia_v["matriz"])
        for estrato, matriz in conferencia_v["por_estrato"].items():
            cls.imprimir_matriz(f"estrato {estrato or '(sem estrato)'}", matriz)
        p = conferencia_v["ponderada"]
        if p:
            cls.imprimir_matriz("ponderada pela população atual (Horvitz-Thompson por célula)", p["matriz"],
                                "{:>14.1f}")
            print("  células (estrato de desenho, origem): população / rotulados")
            for celula in sorted(p["populacao"]):
                print(f"    {celula}: {p['populacao'][celula]} / {p['amostra'][celula]}")
            if p["descobertas"]:
                print(f"  ATENÇÃO: {sum(p['descobertas'].values())} episódios em células sem nenhum rótulo, fora "
                      f"da estimativa ponderada: {dict(p['descobertas'])}")

    @staticmethod
    def gravar_confusao(conferencia_v, arquivo=CONFUSAO):
        """Matrizes em formato longo (matriz; referencia; detector; valor) e o resumo de cada uma."""
        matrizes = {"bruta": conferencia_v["matriz"],
                    **{f"estrato {e}": m for e, m in conferencia_v["por_estrato"].items()}}
        if conferencia_v["ponderada"]:
            matrizes["ponderada"] = conferencia_v["ponderada"]["matriz"]
        linhas = []
        for nome, matriz in matrizes.items():
            linhas += [{"matriz": nome, "referencia": ref, "detector": det,
                        "valor": f"{matriz.get((ref, det), 0):.4g}"} for ref in CLASSES for det in CLASSES]
            linhas += [{"matriz": nome, "referencia": "resumo", "detector": k, "valor": f"{v:.4f}"}
                       for k, v in Validacao.resumo(matriz).items()]
        p = conferencia_v["ponderada"]
        if p:       # a estimativa ponderada só vale com descobertos = 0 (todas as células com rótulo)
            linhas += [{"matriz": "ponderada", "referencia": "resumo", "detector": k, "valor": v}
                       for k, v in (("populacao_total", p["populacao_total"]),
                                    ("populacao_coberta", f"{p['populacao_coberta']:.1f}"),
                                    ("episodios_descobertos", sum(p["descobertas"].values())))]
        Relatorio.gravar_tabela(linhas, arquivo)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Separa renomeação legal, grafia e troca individual de cargo.")
    parser.add_argument("--estados", default=",".join(ESTADOS), help="Ex.: MG,SP (padrão: todos).")
    parser.add_argument("--dados", type=Path, default=DADOS_DIR, help="pasta dos remuneracoes_<uf>.json")
    parser.add_argument("--saida", type=Path, default=SAIDA)
    parser.add_argument("--sensibilidade", type=Path, default=SENSIBILIDADE)
    parser.add_argument("--conferencia", type=Path, default=CONFERENCIA)
    parser.add_argument("--conferencia-anterior", type=Path, default=CONFERENCIA_11_11,
                        help="conferência rotulada de 11/11/2026, cujos rótulos são reaproveitados")
    parser.add_argument("--episodios-anteriores", type=Path, default=EPISODIOS_11_11,
                        help="lista de episódios de 11/11/2026, de onde a conferência anterior foi sorteada")
    parser.add_argument("--confusao", type=Path, default=CONFUSAO)
    parser.add_argument("--gerar-conferencia", action="store_true",
                        help="regrava a planilha de conferência: rótulos de 11/11 que continuam, censo e sorteio "
                             "dos episódios novos; preserva os rótulos já dados na própria planilha")
    parser.add_argument("--so-conferencia", action="store_true",
                        help="só a conferência e as matrizes de confusão (bruta, por estrato e ponderada); não "
                             "regrava o CSV de episódios nem a sensibilidade")
    parser.add_argument("--sem-sensibilidade", action="store_true")
    args = parser.parse_args()

    estados = [e.strip().upper() for e in args.estados.split(",") if e.strip()]
    historicos = {e: HistoricoTribunal.de_arquivo(e, args.dados) for e in estados}
    grupos = [g for h in historicos.values() for g in h.grupos()]
    limiares = Limiares()
    taxas = TesteConcentracao.aplicar(grupos, historicos, limiares.taxa)
    normas = Normas()
    episodios = Classificador(historicos, limiares).classificar(grupos, normas)

    anterior = AmostraAnterior(args.conferencia_anterior, args.episodios_anteriores)
    conferencia = Conferencia(args.conferencia, anterior)
    if args.gerar_conferencia:
        r = conferencia.gravar(episodios, historicos)
        print(f"conferência: {r['linhas']} episódios -> {args.conferencia}")
        print(f"  por estrato: {dict(r['por_estrato'])}; sem rótulo (a rotular): {r['a_rotular']}; "
              f"rotulados em 11/11 com contagens alteradas: {r['alteradas']}")
        print(f"  rotulados em 11/11 que não existem mais: {len(r['sumidos'])}")
        for s in r["sumidos"]:
            print(f"    {s['chave']} ({s['estrato_11_11']}, rótulo {s['rotulo_referencia']}): {s['motivo']}")
        conferencia = Conferencia(args.conferencia, anterior)
    validacao = Validacao(normas, conferencia, estados)

    if args.so_conferencia:
        conferencia_v = validacao.contra_conferencia(episodios)
        Relatorio.imprimir_conferencia(conferencia_v)
        Relatorio.gravar_confusao(conferencia_v, args.confusao)
        print(f"-> {args.confusao}")
        return

    Relatorio.gravar_episodios(episodios, args.saida)
    conferencia_v = validacao.contra_conferencia(episodios)
    Relatorio.imprimir(historicos, taxas, grupos, episodios, validacao.contra_normas(episodios), conferencia_v,
                       limiares)
    Relatorio.gravar_confusao(conferencia_v, args.confusao)
    if not args.sem_sensibilidade:
        linhas = Sensibilidade(historicos, grupos, normas, validacao, limiares).executar()
        Relatorio.gravar_tabela(linhas, args.sensibilidade)
        print("\nSensibilidade (um limiar de cada vez):")
        for l in linhas:
            print("  " + "; ".join(f"{k}={v}" for k, v in l.items()))
        print(f"-> {args.sensibilidade}")
    print(f"-> {args.saida}")


if __name__ == "__main__":
    main()
