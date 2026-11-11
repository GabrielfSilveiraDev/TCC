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
    python detectar_renomeacoes_cargos.py [--estados MG,SP] [--gerar-conferencia] [--sem-sensibilidade]
Gera:
    ../TCC Textos/Renomeacoes de cargos detectadas TCC2.csv        — um episódio por linha, com a classe
    ../TCC Textos/Renomeacoes de cargos - sensibilidade TCC2.csv   — classes e validação por limiar
    ../TCC Textos/Conferencia renomeacoes de cargos TCC2.csv       — só com --gerar-conferencia; rótulos
                                                                     já preenchidos são preservados
"""

import argparse
import csv
import json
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
SAIDA = TEXTOS_DIR / "Renomeacoes de cargos detectadas TCC2.csv"
SENSIBILIDADE = TEXTOS_DIR / "Renomeacoes de cargos - sensibilidade TCC2.csv"
CONFERENCIA = TEXTOS_DIR / "Conferencia renomeacoes de cargos TCC2.csv"
NORMAS = Path(__file__).parent / "referencia" / "renomeacoes_normas.csv"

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


class Conferencia:
    """
    Rótulos de referência dados por inspeção (nomes, datas, contagens), sem ver a classe do detector.
    Estratos: todos os episódios concentrados, todos os de grafia não concentrados e uma amostra com semente
    fixa dos individuais e dos em branco não concentrados. A coluna `conferido` registra a conferência do
    autor, linha a linha ("ok" ou o rótulo corrigido já aplicado em `rotulo_referencia`); linhas novas, que
    surgem quando os dados mudam, entram com ela vazia.
    """

    SEMENTE = 2026
    AMOSTRA_INDIVIDUAL = 40
    AMOSTRA_EM_BRANCO = 10
    CAMPOS = ["chave", "estrato", "tribunal", "competencia", "cargo_antigo", "cargo_novo", "matriculas",
              "em_risco", "competencias", "residual_antigo", "permanencia_novo", "rotulo_referencia",
              "justificativa", "conferido"]

    def __init__(self, arquivo=CONFERENCIA):
        self.arquivo = arquivo
        self.rotulos = {}
        if arquivo.exists():
            with open(arquivo, encoding="utf-8-sig", newline="") as f:
                self.rotulos = {l["chave"]: l for l in csv.DictReader(f, delimiter=";")}

    def estrato(self, e):
        if e.concentrado:
            return "concentrado"
        if e.classe == "grafia":
            return "grafia"
        return "individual" if e.antigo and e.novo else "em_branco"

    def gravar(self, episodios):
        por_estrato = defaultdict(list)
        for e in episodios:
            por_estrato[self.estrato(e)].append(e)
        sorteio = random.Random(self.SEMENTE)
        escolhidos = por_estrato["concentrado"] + por_estrato["grafia"]
        for estrato, n in (("individual", self.AMOSTRA_INDIVIDUAL), ("em_branco", self.AMOSTRA_EM_BRANCO)):
            grupo = sorted(por_estrato[estrato], key=lambda e: e.chave)
            escolhidos += sorteio.sample(grupo, min(n, len(grupo)))
        linhas = []
        for e in sorted(escolhidos, key=lambda e: (e.tribunal, e.inicio, e.antigo, e.novo)):
            anterior = self.rotulos.get(e.chave, {})
            linhas.append({"chave": e.chave, "estrato": self.estrato(e), "tribunal": e.tribunal,
                           "competencia": e.inicio, "cargo_antigo": e.antigo, "cargo_novo": e.novo,
                           "matriculas": e.matriculas, "em_risco": e.em_risco,
                           "competencias": Relatorio.competencias(e), "residual_antigo": f"{e.residual:.3f}",
                           "permanencia_novo": f"{e.permanencia:.3f}",
                           "rotulo_referencia": anterior.get("rotulo_referencia", ""),
                           "justificativa": anterior.get("justificativa", ""),
                           "conferido": anterior.get("conferido", "")})
        with open(self.arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=self.CAMPOS, delimiter=";")
            w.writeheader()
            w.writerows(linhas)
        return len(linhas)

    def conferidos(self):
        return sum(1 for l in self.rotulos.values() if l.get("conferido"))

    def pares(self, episodios):
        """(referência, detector) dos episódios rotulados."""
        return [(self.rotulos[e.chave]["rotulo_referencia"], e.classe) for e in episodios
                if self.rotulos.get(e.chave, {}).get("rotulo_referencia")]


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

    def contra_conferencia(self, episodios):
        pares = self.conferencia.pares(episodios)
        matriz = Counter(pares)
        acertos = sum(n for (ref, det), n in matriz.items() if ref == det)
        return {"rotulados": len(pares), "conferidos": self.conferencia.conferidos(), "acuracia": acertos / len(pares) if pares else float("nan"),
                "matriz": matriz}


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
        print(f"\nConferência manual: {conferencia_v['rotulados']} rotulados ({conferencia_v['conferidos']} conferidos "
              f"pelo autor), acurácia {conferencia_v['acuracia']:.3f}")
        if conferencia_v["rotulados"]:
            print("  matriz (linhas = referência, colunas = detector):")
            print("  " + " " * 14 + "".join(f"{c[:12]:>14}" for c in CLASSES))
            for ref in CLASSES:
                print(f"  {ref:<14}" + "".join(f"{conferencia_v['matriz'][(ref, det)]:>14}" for det in CLASSES))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Separa renomeação legal, grafia e troca individual de cargo.")
    parser.add_argument("--estados", default=",".join(ESTADOS), help="Ex.: MG,SP (padrão: todos).")
    parser.add_argument("--dados", type=Path, default=DADOS_DIR, help="pasta dos remuneracoes_<uf>.json")
    parser.add_argument("--saida", type=Path, default=SAIDA)
    parser.add_argument("--sensibilidade", type=Path, default=SENSIBILIDADE)
    parser.add_argument("--conferencia", type=Path, default=CONFERENCIA)
    parser.add_argument("--gerar-conferencia", action="store_true",
                        help="regrava a planilha de conferência, preservando os rótulos já dados")
    parser.add_argument("--sem-sensibilidade", action="store_true")
    args = parser.parse_args()

    estados = [e.strip().upper() for e in args.estados.split(",") if e.strip()]
    historicos = {e: HistoricoTribunal.de_arquivo(e, args.dados) for e in estados}
    grupos = [g for h in historicos.values() for g in h.grupos()]
    limiares = Limiares()
    taxas = TesteConcentracao.aplicar(grupos, historicos, limiares.taxa)
    normas = Normas()
    episodios = Classificador(historicos, limiares).classificar(grupos, normas)

    conferencia = Conferencia(args.conferencia)
    if args.gerar_conferencia:
        print(f"conferência: {conferencia.gravar(episodios)} episódios -> {args.conferencia}")
        conferencia = Conferencia(args.conferencia)
    validacao = Validacao(normas, conferencia, estados)

    Relatorio.gravar_episodios(episodios, args.saida)
    Relatorio.imprimir(historicos, taxas, grupos, episodios, validacao.contra_normas(episodios),
                       validacao.contra_conferencia(episodios), limiares)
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
