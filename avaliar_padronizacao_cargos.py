"""
Mede a padronização de cargos (objetivo f do TCC 2) contra a conferência humana da amostra estratificada.

A amostra de 59 cargos foi sorteada por padronizar_cargos.AmostraConferencia em três estratos: 20 da cauda
decidida pelo LLM, 10 de regras marcadas para revisão e 29 das demais regras. O autor a conferiu às cegas,
sem ver o cargo padronizado nem a origem da decisão, e depois adjudicou as divergências com a evidência e a
sugestão do assistente à vista. A verdade de cada item é a decisão final da adjudicação; onde não houve
divergência, a resposta comum.

Mede:
    antes da adjudicação — concordância bruta e kappa de Cohen entre autor e classificação automática, no
                           geral e por estrato;
    depois               — acurácia da classificação automática e do autor contra a verdade, por estrato,
                           com IC de Wilson, e a acurácia automática ponderada pelo tamanho dos estratos no
                           universo, com quatro intervalos (ver AcuraciaEstratificada);
    grupos               — matriz de confusão por grupo de cargo (membro, controle externo, apoio...).

Uso: python avaliar_padronizacao_cargos.py
Lê:  ../TCC Textos/Amostra cargos conferida TCC2.csv (vírgula, exportada do Google Sheets)
     ../TCC Textos/Adjudicacao cargos TCC2.csv (ponto e vírgula)
     referencia/cargos_padronizados.csv (estrato dos itens sem divergência)
Gera: ../TCC Textos/Avaliacao padronizacao cargos - {itens,metricas,confusao} TCC2.csv
"""
import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from statsmodels.stats.inter_rater import cohens_kappa
from statsmodels.stats.proportion import proportion_confint

from levantar_cargos import Cargo
from padronizar_cargos import SAIDA as MAPEAMENTO
from padronizar_cargos import DecisoesHumanas, Nomenclatura, Padronizacao, RegrasCargos

TEXTOS_DIR = Path(__file__).parent.parent / "TCC Textos"
CONFERIDA = TEXTOS_DIR / "Amostra cargos conferida TCC2.csv"
ADJUDICACAO = TEXTOS_DIR / "Adjudicacao cargos TCC2.csv"
SAIDA_ITENS = TEXTOS_DIR / "Avaliacao padronizacao cargos - itens TCC2.csv"
SAIDA_METRICAS = TEXTOS_DIR / "Avaliacao padronizacao cargos - metricas TCC2.csv"
SAIDA_CONFUSAO = TEXTOS_DIR / "Avaliacao padronizacao cargos - confusao TCC2.csv"

ESTRATOS = ("regra", "regra_revisar", "LLM")
# Tamanho de cada estrato no universo de onde a amostra foi sorteada (729 cargos do mapeamento de
# 09/11/2026). É um dado do desenho amostral e fica fixo: o mapeamento de hoje já tem decisões humanas e,
# depois da coleta final, terá outros cargos.
UNIVERSO = {"regra": 644, "regra_revisar": 42, "LLM": 43}
FONTE_ADJUDICACAO = {"regra": "regra", "regra (revisar)": "regra_revisar", "LLM (revisar)": "LLM"}
SEMENTE = 2026


@dataclass
class ItemConferido:
    id: int
    estado: str
    cargo_original: str
    estrato: str
    autor: str            # resposta às cegas
    automatico: str       # regra ou LLM, antes das decisões humanas
    verdade: str          # decisão final da adjudicação, ou a resposta comum
    ocorrencias: int
    matriculas: int

    @property
    def divergente(self):
        return self.autor != self.automatico

    @property
    def acerto_automatico(self):
        return self.automatico == self.verdade

    @property
    def acerto_autor(self):
        return self.autor == self.verdade


class ConferenciaCargos:
    """
    Junta as três fontes e confere a coerência entre elas. Para os itens com divergência, a resposta
    automática e o estrato vêm da adjudicação, porque o mapeamento atual já traz a correção humana desses
    cargos; para os demais, do mapeamento, que nesses itens não foi alterado.
    """

    def __init__(self, conferida=CONFERIDA, adjudicacao=ADJUDICACAO, mapeamento=MAPEAMENTO):
        self.respostas = self._ler(conferida, ",")
        self.adjudicacao = {int(l["id"]): l for l in self._ler(adjudicacao, ";")}
        self.mapeamento = {DecisoesHumanas.chave(l["estado"], l["cargo_original"]): l
                           for l in self._ler(mapeamento, ";")}

    @staticmethod
    def _ler(arquivo, delimitador):
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f, delimiter=delimitador))

    @staticmethod
    def _limpar(texto):
        return " ".join((texto or "").split())

    @staticmethod
    def _mapa_pela_regra(linha):
        """
        Par sorteado que saiu da base depois do desenho amostral (o RJ do portal antigo, trocado pelo RHSys em
        13/11/2026: 1 item, "Ocupante Exclusivamente De Cargo Em Comissao"). O item continua no desenho de 09/11, e
        a decisão automática é reconstituída pelas mesmas regras explícitas, com as ocorrências e matrículas
        gravadas na própria amostra. Só vale para decisão por regra: a do LLM não se reconstitui sem a execução.
        """
        cargo = Cargo(linha["estado"], ConferenciaCargos._limpar(linha["cargo_original"]))
        regra = RegrasCargos.decidir(cargo)
        if regra is None:
            raise ValueError(f"item {linha['id']}: par fora do mapeamento e sem regra que o reconstitua")
        return {"cargo_padronizado": regra.cargo, "fonte": "regra", "revisar": "sim" if regra.revisar else "",
                "ocorrencias": linha["ocorrencias"], "matriculas": linha["matriculas"]}

    def itens(self):
        itens = []
        for l in self.respostas:
            i, autor = int(l["id"]), self._limpar(l["cargo_padronizado_conferencia"])
            mapa = (self.mapeamento.get(DecisoesHumanas.chave(l["estado"], l["cargo_original"]))
                    or self._mapa_pela_regra(l))
            adj = self.adjudicacao.get(i)
            if adj:
                if self._limpar(adj["resposta_humana"]) != autor:
                    raise ValueError(f"item {i}: resposta do autor difere entre conferência e adjudicação")
                automatico, verdade = self._limpar(adj["resposta_automatica"]), self._limpar(adj["decisao_final"])
                estrato = FONTE_ADJUDICACAO[adj["fonte_automatica"]]
                if mapa["fonte"] != Padronizacao.FONTE_HUMANA and self._estrato(mapa) != estrato:
                    raise ValueError(f"item {i}: estrato da adjudicação difere do mapeamento")
            else:
                if mapa["fonte"] == Padronizacao.FONTE_HUMANA or mapa["cargo_padronizado"] != autor:
                    raise ValueError(f"item {i}: divergência sem adjudicação ({autor} x {mapa['cargo_padronizado']})")
                automatico = verdade = autor
                estrato = self._estrato(mapa)
            for rotulo in (autor, automatico, verdade):
                if rotulo not in Nomenclatura.GRUPO:
                    raise ValueError(f"item {i}: cargo padronizado desconhecido {rotulo!r}")
            itens.append(ItemConferido(i, l["estado"], self._limpar(l["cargo_original"]), estrato, autor,
                                       automatico, verdade, int(mapa["ocorrencias"]), int(mapa["matriculas"])))
        sem_item = set(self.adjudicacao) - {i.id for i in itens}
        if sem_item:
            raise ValueError(f"adjudicação com ids fora da amostra: {sorted(sem_item)}")
        return itens

    @staticmethod
    def _estrato(linha):
        if linha["fonte"] == "LLM":
            return "LLM"
        return "regra_revisar" if linha["revisar"] else "regra"


class Proporcao:
    """Proporção com IC de Wilson, que, ao contrário do de Wald, não colapsa em p = 0 ou p = 1."""

    @staticmethod
    def wilson(acertos, n, alpha=0.05):
        inferior, superior = proportion_confint(acertos, n, alpha=alpha, method="wilson")
        return float(inferior), float(superior)


class Concordancia:
    """Concordância bruta e kappa de Cohen entre dois avaliadores, sobre a tabela de contingência quadrada."""

    def __init__(self, pares):
        self.pares = list(pares)
        self.categorias = sorted({c for par in self.pares for c in par})
        indice = {c: k for k, c in enumerate(self.categorias)}
        self.tabela = np.zeros((len(self.categorias),) * 2, dtype=int)
        for a, b in self.pares:
            self.tabela[indice[a], indice[b]] += 1

    @property
    def acordos(self):
        return int(np.trace(self.tabela))

    def kappa(self):
        """Kappa e IC assintótico de 95% (statsmodels)."""
        r = cohens_kappa(self.tabela, return_results=True)
        return float(r.kappa), float(r.kappa_low), float(r.kappa_upp)


class AcuraciaEstratificada:
    """
    Acurácia de um universo finito estimada por amostra estratificada desproporcional.

    O estimador pontual é a média das acurácias dos estratos ponderada por N_h/N. O intervalo é o ponto
    delicado: o estrato "regra" tem 29 acertos em 29, e todo método que estima a variância por p(1-p)
    lhe atribui variância zero, embora 29 acertos sejam compatíveis com até ~12% de erro. Por isso:
        normal        — aproximação normal com correção de população finita. Referência; otimista.
        bootstrap     — reamostragem dentro de cada estrato. Herda o mesmo defeito: um estrato só de
                        acertos reamostrado continua só de acertos.
        bayes         — principal. Priori de Jeffreys, Beta(1/2, 1/2), em cada estrato; sorteia-se p_h da
                        posteriori e, dele, quantos dos N_h - n_h cargos não conferidos estariam certos
                        (beta-binomial). A acurácia é a dos N cargos, os conferidos com valor conhecido. Trata
                        p = 1 sem degenerar e usa o fato de que 20 dos 43 cargos do LLM já foram vistos.
        wilson_bonf.  — limite conservador sem modelo: combina os extremos de Wilson de cada estrato, com
                        alpha/3 em cada um (Bonferroni). Se os três intervalos contêm seus p_h, o que ocorre
                        com probabilidade de ao menos 95%, a acurácia ponderada está entre os limites.
                        Exige que todos os estratos estejam no pior caso ao mesmo tempo, daí ser largo.
    """

    def __init__(self, estratos, universo=UNIVERSO, semente=SEMENTE):
        self.estratos = estratos          # nome -> lista de acertos (bool)
        self.universo = universo
        self.N = sum(universo.values())
        self.rng = np.random.default_rng(semente)

    def _peso(self, h):
        return self.universo[h] / self.N

    def _p(self, h):
        return sum(self.estratos[h]) / len(self.estratos[h])

    def pontual(self, corrigidos=False):
        """Com corrigidos=True, os n_h conferidos contam como certos e só os N_h - n_h seguem a taxa do estrato."""
        if not corrigidos:
            return sum(self._peso(h) * self._p(h) for h in self.estratos)
        return sum(len(a) + (self.universo[h] - len(a)) * self._p(h) for h, a in self.estratos.items()) / self.N

    def normal(self, alpha=0.05):
        from scipy.stats import norm
        var = sum(self._peso(h) ** 2 * self._p(h) * (1 - self._p(h)) / (len(a) - 1)
                  * (1 - len(a) / self.universo[h]) for h, a in self.estratos.items())
        z, p = norm.ppf(1 - alpha / 2), self.pontual()
        return p - z * var ** 0.5, min(1.0, p + z * var ** 0.5)

    def bootstrap(self, reamostras=20000, alpha=0.05):
        total = np.zeros(reamostras)
        for h, acertos in self.estratos.items():
            a = np.array(acertos, dtype=float)
            amostras = self.rng.choice(a, size=(reamostras, len(a)), replace=True)
            total += self._peso(h) * amostras.mean(axis=1)
        return tuple(float(q) for q in np.quantile(total, [alpha / 2, 1 - alpha / 2]))

    def bayes(self, sorteios=200000, alpha=0.05, corrigidos=False):
        """
        Com corrigidos=True, os cargos conferidos contam todos como certos: é a acurácia do mapeamento depois
        de aplicadas as decisões humanas da amostra, e não a da classificação automática.
        """
        certos = np.zeros(sorteios)
        for h, acertos in self.estratos.items():
            n, x, N_h = len(acertos), sum(acertos), self.universo[h]
            p = self.rng.beta(x + 0.5, n - x + 0.5, size=sorteios)
            certos += (n if corrigidos else x) + self.rng.binomial(N_h - n, p)
        acuracia = certos / self.N
        inferior, mediana, superior = np.quantile(acuracia, [alpha / 2, 0.5, 1 - alpha / 2])
        return float(inferior), float(superior), float(mediana), float(acuracia.mean())

    def wilson_bonferroni(self, alpha=0.05):
        k = len(self.estratos)
        limites = {h: Proporcao.wilson(sum(a), len(a), alpha / k) for h, a in self.estratos.items()}
        return (sum(self._peso(h) * limites[h][0] for h in limites),
                sum(self._peso(h) * limites[h][1] for h in limites))

    def wilson_simples(self, alpha=0.05):
        """Os mesmos extremos com 95% em cada estrato; cobertura conjunta garantida só de 0,95^3 = 85,7%."""
        limites = {h: Proporcao.wilson(sum(a), len(a), alpha) for h, a in self.estratos.items()}
        return (sum(self._peso(h) * limites[h][0] for h in limites),
                sum(self._peso(h) * limites[h][1] for h in limites))


class MatrizConfusao:
    """
    Matriz por grupo de cargo: linhas = verdade adjudicada; colunas = classificador. Os grupos são os que
    aparecem em qualquer das três respostas, para que as matrizes do autor e do automático tenham o mesmo eixo.
    """

    def __init__(self, itens, classificador):
        self.grupos = [g for g in dict.fromkeys(Nomenclatura.GRUPO.values())
                       if any(Nomenclatura.GRUPO[getattr(i, c)] == g for i in itens
                              for c in ("verdade", "automatico", "autor"))]
        self.contagem = Counter((Nomenclatura.GRUPO[i.verdade], Nomenclatura.GRUPO[getattr(i, classificador)])
                                for i in itens)

    def acertos(self):
        return sum(self.contagem[(g, g)] for g in self.grupos)


class Avaliacao:
    """Calcula as métricas e devolve as linhas do CSV de métricas."""

    def __init__(self, itens):
        self.itens = itens
        self.por_estrato = {h: [i for i in itens if i.estrato == h] for h in ESTRATOS}

    @staticmethod
    def _linha(secao, recorte, acertos, n, metodo="Wilson 95%", ic=None):
        ic = ic if ic is not None else Proporcao.wilson(acertos, n)
        return {"secao": secao, "recorte": recorte, "acertos": acertos, "n": n,
                "proporcao": round(acertos / n, 4) if n else "", "ic_inferior": round(ic[0], 4),
                "ic_superior": round(ic[1], 4), "metodo": metodo}

    def antes(self):
        linhas = []
        geral = Concordancia((i.autor, i.automatico) for i in self.itens)
        linhas.append(self._linha("antes da adjudicação", "concordância autor x automático (geral)",
                                  geral.acordos, len(self.itens)))
        k, k_inf, k_sup = geral.kappa()
        linhas.append({"secao": "antes da adjudicação", "recorte": "kappa de Cohen autor x automático (geral)",
                       "acertos": "", "n": len(self.itens), "proporcao": round(k, 4), "ic_inferior": round(k_inf, 4),
                       "ic_superior": round(k_sup, 4), "metodo": "assintótico 95% (statsmodels)"})
        for h, itens in self.por_estrato.items():
            linhas.append(self._linha("antes da adjudicação", f"concordância — {h}",
                                      sum(not i.divergente for i in itens), len(itens)))
        return linhas

    def depois(self):
        linhas = []
        for quem, atributo in (("automático", "acerto_automatico"), ("autor", "acerto_autor")):
            for h, itens in self.por_estrato.items():
                linhas.append(self._linha("depois da adjudicação", f"acurácia {quem} — {h}",
                                          sum(getattr(i, atributo) for i in itens), len(itens)))
            linhas.append(self._linha("depois da adjudicação", f"acurácia {quem} — amostra (sem ponderar)",
                                      sum(getattr(i, atributo) for i in self.itens), len(self.itens)))
        return linhas

    def estratificada(self):
        acc = AcuraciaEstratificada({h: [i.acerto_automatico for i in itens] for h, itens in self.por_estrato.items()})
        p, N = acc.pontual(), acc.N
        b_inf, b_sup, b_med, b_media = acc.bayes()
        c_inf, c_sup, c_med, c_media = acc.bayes(corrigidos=True)
        secao = "acurácia ponderada pelo universo (644/42/43)"

        def linha(recorte, ic, metodo, proporcao=p):
            return {"secao": secao, "recorte": recorte, "acertos": "", "n": N, "proporcao": round(proporcao, 4),
                    "ic_inferior": round(ic[0], 4), "ic_superior": round(ic[1], 4), "metodo": metodo}

        return [
            linha("automático — normal com correção de pop. finita", acc.normal(), "normal 95% (otimista: regra com variância 0)"),
            linha("automático — bootstrap estratificado", acc.bootstrap(), "percentil 95%, 20.000 reamostras"),
            linha("automático — Jeffreys, população finita", (b_inf, b_sup),
                  f"credibilidade 95%, 200.000 sorteios (mediana {b_med:.4f}, média {b_media:.4f})"),
            linha("automático — Wilson combinado com Bonferroni", acc.wilson_bonferroni(),
                  "conservador, cobertura conjunta >= 95%"),
            linha("automático — Wilson combinado (95% por estrato)", acc.wilson_simples(),
                  "conservador, cobertura conjunta >= 85,7%"),
            linha("mapeamento após as 11 correções — Jeffreys, população finita", (c_inf, c_sup),
                  f"credibilidade 95%; amostra conta como certa (mediana {c_med:.4f}, média {c_media:.4f})",
                  proporcao=acc.pontual(corrigidos=True)),
        ]

    def grupos(self):
        auto = MatrizConfusao(self.itens, "automatico")
        return [self._linha("grupo de cargo", "acurácia automático no nível do grupo", auto.acertos(), len(self.itens))]

    def metricas(self):
        return self.antes() + self.depois() + self.estratificada() + self.grupos()


class Relatorio:
    """Grava os três CSVs e imprime o resumo."""

    def __init__(self, itens):
        self.itens = itens
        self.avaliacao = Avaliacao(itens)

    @staticmethod
    def _gravar(arquivo, linhas):
        with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)

    def gravar(self):
        self._gravar(SAIDA_ITENS, [{
            "id": i.id, "estado": i.estado, "cargo_original": i.cargo_original, "estrato": i.estrato,
            "resposta_autor": i.autor, "resposta_automatica": i.automatico, "verdade_adjudicada": i.verdade,
            "grupo_verdade": Nomenclatura.GRUPO[i.verdade], "grupo_automatico": Nomenclatura.GRUPO[i.automatico],
            "divergencia_inicial": "sim" if i.divergente else "", "acerto_automatico": "sim" if i.acerto_automatico else "",
            "acerto_autor": "sim" if i.acerto_autor else "", "ocorrencias": i.ocorrencias, "matriculas": i.matriculas}
            for i in sorted(self.itens, key=lambda i: i.id)])
        metricas = self.avaliacao.metricas()
        self._gravar(SAIDA_METRICAS, metricas)
        confusao = []
        for classificador in ("automatico", "autor"):
            m = MatrizConfusao(self.itens, classificador)
            for g in m.grupos:
                confusao.append({"classificador": classificador, "verdade": g,
                                 **{col: m.contagem[(g, col)] for col in m.grupos}})
        self._gravar(SAIDA_CONFUSAO, confusao)
        return metricas

    def imprimir(self, metricas):
        secao = None
        for m in metricas:
            if m["secao"] != secao:
                secao = m["secao"]
                print(f"\n{secao}")
            contagem = f"{m['acertos']}/{m['n']}" if m["acertos"] != "" else f"n={m['n']}"
            print(f"  {m['recorte']:62} {contagem:>7} {m['proporcao']:>7.1%}  "
                  f"[{m['ic_inferior']:.1%}; {m['ic_superior']:.1%}]  {m['metodo']}"
                  if "kappa" not in m["recorte"] else
                  f"  {m['recorte']:62} {contagem:>7} {m['proporcao']:>7.3f}  "
                  f"[{m['ic_inferior']:.3f}; {m['ic_superior']:.3f}]  {m['metodo']}")
        print("\nerros da classificação automática (id: automático -> verdade)")
        for i in sorted((i for i in self.itens if not i.acerto_automatico), key=lambda i: (i.estrato, i.id)):
            print(f"  {i.id:>2} {i.estrato:13} {i.estado} {i.cargo_original}: {i.automatico} -> {i.verdade} "
                  f"({i.ocorrencias} folhas)")
        print(f"\n-> {SAIDA_ITENS.name}\n-> {SAIDA_METRICAS.name}\n-> {SAIDA_CONFUSAO.name}")


def main():
    itens = ConferenciaCargos().itens()
    relatorio = Relatorio(itens)
    relatorio.imprimir(relatorio.gravar())


if __name__ == "__main__":
    main()
