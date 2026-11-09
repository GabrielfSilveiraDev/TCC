"""
Mede classificações de rubricas contra o gabarito humano (objetivo b do TCC 2).

O gabarito é a planilha gerada por levantar_rubricas.py, com nove categorias. O pipeline só distingue
três classes de verba (salário-base, benefícios e descontos) e os totais, por isso a comparação com a
regra atual é feita nessas classes. Os LLMs, que respondem nas nove categorias, são medidos também no
nível da categoria e da natureza da verba (fixa ou eventual).

Classificadores avaliados: a regra atual (coluna classe_regra_atual da planilha) e cada modelo de
linguagem, pelo voto da maioria das suas execuções repetidas ("Classificacao LLM <modelo> gabarito
exec<n> TCC2.json", geradas por classificar_rubricas_llm.py). Também mede a variação entre execuções e
testa, com o teste exato de McNemar, se as diferenças de acerto entre classificadores são significativas.

Uso: python avaliar_classificacao.py
"""
import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from statsmodels.stats.contingency_tables import mcnemar

TEXTOS_DIR = Path(__file__).parent.parent / "TCC Textos"
PLANILHA = TEXTOS_DIR / "Rubricas para rotulacao TCC2.csv"
REVISOES = TEXTOS_DIR / "Revisao do gabarito de rubricas TCC2.csv"
SAIDA_ERROS = TEXTOS_DIR / "Avaliacao da classificacao - divergencias TCC2.csv"

# Só remuneracao_basica conta como salário-base (decisão de 09/11/2026). O PR, cuja regra soma
# vantagens pessoais e cargo em comissão ao salário-base, erra essas rubricas por definição.
CLASSE_DA_CATEGORIA = {
    "remuneracao_basica": "salario_base",
    "vantagem_pessoal": "beneficios",
    "funcao_ou_comissao": "beneficios",
    "verba_eventual": "beneficios",
    "indenizatoria": "beneficios",
    "retroativo_passivo": "beneficios",
    "desconto_legal": "descontos",
    "desconto_outros": "descontos",
    "informativa": "total",
}
CLASSE_DA_REGRA = {"total (usado para conferir ou derivar)": "total"}


@dataclass
class Item:
    estado: str
    tipo: str
    rubrica: str
    esperado: str
    previsto: str
    ocorrencias: int
    valor_total: float
    revisado: bool

    @property
    def acerto(self):
        return self.esperado == self.previsto


class Gabarito:
    """Rubricas rotuladas, sem as que têm valor sempre zero (campos que a natureza não recebe)."""

    NIVEIS = {
        "classe": lambda l: CLASSE_DA_CATEGORIA[l["categoria"]],
        "categoria": lambda l: l["categoria"],
        "natureza": lambda l: l["natureza_da_verba"],
    }

    def __init__(self, planilha=PLANILHA, revisoes=REVISOES):
        with open(planilha, encoding="utf-8-sig", newline="") as f:
            self.linhas = [l for l in csv.DictReader(f, delimiter=";")
                           if l["categoria"] and float(l["valor_maximo"] or 0) > 0]
        self.revisadas = set()
        if revisoes.exists():
            with open(revisoes, encoding="utf-8-sig", newline="") as f:
                self.revisadas = {(l["estado"], l["rubrica"]) for l in csv.DictReader(f, delimiter=";")}

    def itens(self, classificador, nivel):
        """Natureza só é comparada em créditos que são verba, como pede o guia."""
        esperado = self.NIVEIS[nivel]
        for l in self.linhas:
            if nivel == "natureza" and (l["tipo"] != "credito" or l["categoria"] == "informativa"
                                        or not l["natureza_da_verba"]):
                continue
            yield Item(l["estado"], l["tipo"], l["rubrica"], esperado(l), classificador.prever(l, nivel),
                       int(l["ocorrencias"]), float(l["valor_medio"]) * int(l["ocorrencias"]),
                       (l["estado"], l["rubrica"]) in self.revisadas)


class Avaliacao:
    """Acurácia por rubrica, ponderada por ocorrências e por valor, no geral e por tribunal."""

    def __init__(self, itens):
        self.itens = list(itens)

    @staticmethod
    def metricas(itens):
        if not itens:
            return None
        ocorrencias = sum(i.ocorrencias for i in itens)
        valor = sum(i.valor_total for i in itens)
        return {
            "rubricas": len(itens),
            "acuracia": sum(i.acerto for i in itens) / len(itens),
            "acuracia_por_ocorrencia": sum(i.ocorrencias for i in itens if i.acerto) / ocorrencias,
            "acuracia_por_valor": sum(i.valor_total for i in itens if i.acerto) / valor if valor else 0.0,
        }

    def recortes(self, por_estado=True):
        """Créditos são o recorte principal: descontos e totais já vêm separados pela fonte."""
        creditos = [i for i in self.itens if i.tipo == "credito"]
        yield "todas as rubricas", self.itens
        yield "créditos", creditos
        yield "créditos sem as revisadas", [i for i in creditos if not i.revisado]
        if por_estado:
            grupos = defaultdict(list)
            for i in creditos:
                grupos[i.estado].append(i)
            for estado in sorted(grupos):
                yield f"créditos — {estado}", grupos[estado]

    def divergencias(self):
        return sorted((i for i in self.itens if not i.acerto), key=lambda i: -i.ocorrencias)


class RegraAtual:
    """A classe que o pipeline atribui hoje, já calculada na coluna classe_regra_atual da planilha."""

    nome = "regra atual"
    niveis = ("classe",)

    def prever(self, linha, nivel):
        return CLASSE_DA_REGRA.get(linha["classe_regra_atual"], linha["classe_regra_atual"])


class ClassificacaoLLM:
    """Uma execução gravada por classificar_rubricas_llm.py; rubrica sem resposta conta como erro."""

    niveis = ("classe", "categoria", "natureza")

    def __init__(self, arquivo):
        dados = json.loads(arquivo.read_text(encoding="utf-8"))
        self.modelo = dados["modelo"]
        self.nome = f"{dados['modelo']} exec{dados['execucao']}"
        self.lotes = dados["lotes"]
        self.previsoes = {(p["estado"], p["rubrica"]): p for p in dados["previsoes"]}

    def prever(self, linha, nivel):
        p = self.previsoes.get((linha["estado"], linha["rubrica"]))
        if p is None:
            return "(sem resposta)"
        if nivel == "classe":
            return CLASSE_DA_CATEGORIA[p["categoria"]]
        return p[nivel]

    def custo(self):
        return {"chamadas": len(self.lotes), "segundos": sum(l["segundos"] for l in self.lotes),
                "tokens": sum(l["tokens_total"] for l in self.lotes)}



class VotacaoLLM:
    """
    O modelo representado pelo voto da maioria das execuções. Temperatura 0 não garante a mesma resposta
    a cada chamada; a maioria reduz o efeito de uma resposta isolada. Sem maioria (três respostas
    diferentes), vale a da primeira execução.
    """

    niveis = ClassificacaoLLM.niveis

    def __init__(self, execucoes):
        self.execucoes = execucoes
        self.nome = f"{execucoes[0].modelo} (maioria de {len(execucoes)})"

    def prever(self, linha, nivel):
        votos = Counter(e.prever(linha, nivel) for e in self.execucoes)
        resposta, n = votos.most_common(1)[0]
        return resposta if n > 1 else self.execucoes[0].prever(linha, nivel)

    def estabilidade(self, linhas, nivel):
        """Fração das rubricas em que todas as execuções deram a mesma resposta."""
        iguais = sum(len({e.prever(l, nivel) for e in self.execucoes}) == 1 for l in linhas)
        return iguais / len(linhas)

    def custo_medio(self):
        custos = [e.custo() for e in self.execucoes]
        return {k: sum(c[k] for c in custos) / len(custos) for k in custos[0]}

    @staticmethod
    def todos():
        por_modelo = defaultdict(list)
        for arquivo in sorted(TEXTOS_DIR.glob("Classificacao LLM * gabarito exec* TCC2.json")):
            execucao = ClassificacaoLLM(arquivo)
            por_modelo[execucao.modelo].append(execucao)
        return [VotacaoLLM(e) for _, e in sorted(por_modelo.items())]


class ComparacaoMcNemar:
    """
    Teste exato de McNemar entre dois classificadores sobre as mesmas rubricas. Só os pares discordantes
    pesam: as rubricas que só o primeiro acerta e as que só o segundo acerta.
    """

    def __init__(self, gabarito, a, b, nivel="classe", tipo="credito"):
        self.a, self.b = a, b
        acertos_a = [i.acerto for i in gabarito.itens(a, nivel) if i.tipo == tipo]
        acertos_b = [i.acerto for i in gabarito.itens(b, nivel) if i.tipo == tipo]
        pares = Counter(zip(acertos_a, acertos_b))
        self.tabela = [[pares[(True, True)], pares[(True, False)]], [pares[(False, True)], pares[(False, False)]]]
        self.p = mcnemar(self.tabela, exact=True).pvalue

    def __str__(self):
        return (f"  {self.a.nome} x {self.b.nome}: só o 1º acerta {self.tabela[0][1]}, "
                f"só o 2º acerta {self.tabela[1][0]}, p = {self.p:.3f}")


class Relatorio:
    """Tabelas comparativas no terminal e o CSV de divergências de todos os classificadores."""

    def __init__(self, gabarito, classificadores):
        self.gabarito = gabarito
        self.classificadores = classificadores

    @staticmethod
    def linha(rotulo, m):
        return (f"  {rotulo:30} {m['rubricas']:>4} {m['acuracia']:>9.1%} {m['acuracia_por_ocorrencia']:>10.1%} "
                f"{m['acuracia_por_valor']:>9.1%}")

    def imprimir(self):
        cabecalho = f"  {'recorte':30} {'n':>4} {'acurácia':>9} {'p/ ocorr.':>10} {'p/ valor':>9}"
        for nivel, titulo in (("classe", "Classes do pipeline (salário-base, benefícios, descontos, total)"),
                              ("categoria", "Nove categorias do gabarito"),
                              ("natureza", "Natureza da verba (fixa/eventual), créditos que são verba")):
            print(f"\n{titulo}")
            for c in (c for c in self.classificadores if nivel in c.niveis):
                print(f" {c.nome}\n{cabecalho}")
                avaliacao = Avaliacao(self.gabarito.itens(c, nivel))
                for rotulo, itens in avaliacao.recortes(por_estado=nivel == "classe"):
                    print(self.linha(rotulo, Avaliacao.metricas(itens)))
        llms = [c for c in self.classificadores if isinstance(c, VotacaoLLM)]
        if not llms:
            return
        creditos = [l for l in self.gabarito.linhas if l["tipo"] == "credito"]
        print("\nVariação entre execuções (créditos)")
        for c in llms:
            acuracias = [Avaliacao.metricas([i for i in self.gabarito.itens(e, "categoria") if i.tipo == "credito"])
                         ["acuracia"] for e in c.execucoes]
            print(f"  {c.nome}: acurácia nas categorias por execução "
                  + " / ".join(f"{a:.1%}" for a in acuracias)
                  + f"; mesma categoria em todas: {c.estabilidade(creditos, 'categoria'):.1%}"
                  + f"; mesma classe em todas: {c.estabilidade(creditos, 'classe'):.1%}")
        print("\nTeste exato de McNemar (créditos, classes do pipeline)")
        for a, b in combinations(self.classificadores, 2):
            print(ComparacaoMcNemar(self.gabarito, a, b))
        print("\nCusto médio por execução (95 rubricas)")
        for c in llms:
            k = c.custo_medio()
            print(f"  {c.nome:36} {k['chamadas']:.0f} chamadas, {k['segundos']:.0f} s, {k['tokens']:.0f} tokens")

    def gravar_divergencias(self):
        with open(SAIDA_ERROS, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["classificador", "nivel", "estado", "tipo", "rubrica", "esperado", "previsto",
                        "ocorrencias", "revisada"])
            total = 0
            for c in self.classificadores:
                for nivel in c.niveis:
                    for i in Avaliacao(self.gabarito.itens(c, nivel)).divergencias():
                        w.writerow([c.nome, nivel, i.estado, i.tipo, i.rubrica, i.esperado, i.previsto,
                                    i.ocorrencias, "sim" if i.revisado else ""])
                        total += 1
        print(f"\n{total} divergências em {SAIDA_ERROS.name}")


def main():
    relatorio = Relatorio(Gabarito(), [RegraAtual(), *VotacaoLLM.todos()])
    relatorio.imprimir()
    relatorio.gravar_divergencias()


if __name__ == "__main__":
    main()
