"""
montar_dicionario_rubricas.py — Dicionário de equivalências das rubricas (objetivo c do TCC 2).

Junta, para cada rubrica levantada, a categoria do gabarito humano quando existe e, nas demais, o voto
da maioria das execuções do LLM sobre o universo (classificar_rubricas_llm.py --escopo universo). A
concordância entre as execuções indica a confiança: rubricas sem unanimidade ficam marcadas para
revisão humana. O dicionário é a etapa aplicada antes do LLM no pipeline: rubrica conhecida não
precisa de nova chamada.

Antes de gravar, o voto do LLM é conferido nas rubricas que têm rótulo humano, o que estima a
precisão da parte do dicionário que veio do modelo.

Uso:
    python montar_dicionario_rubricas.py [modelo]      (padrão: gemini-3.5-flash-lite)
Gera:
    ../TCC Textos/Dicionario de rubricas TCC2.csv  — para revisão e para o texto
    referencia/dicionario_rubricas.csv             — versionado, lido por normalize_data.py
"""

import csv
import sys
from collections import Counter
from pathlib import Path

from avaliar_classificacao import CLASSE_DA_CATEGORIA, PLANILHA, TEXTOS_DIR, ClassificacaoLLM, VotacaoLLM

SAIDA = TEXTOS_DIR / "Dicionario de rubricas TCC2.csv"
SAIDA_PIPELINE = Path(__file__).parent / "referencia" / "dicionario_rubricas.csv"
COLUNAS = ["estado", "tipo", "rubrica", "categoria", "natureza_da_verba", "classe", "fonte", "concordancia",
           "revisar", "ocorrencias", "legenda_da_fonte"]


class DicionarioRubricas:
    def __init__(self, modelo):
        arquivos = sorted(TEXTOS_DIR.glob(f"Classificacao LLM {modelo} universo exec* TCC2.json"))
        if not arquivos:
            raise SystemExit(f"Nenhuma execução de {modelo} no escopo universo.")
        self.votacao = VotacaoLLM([ClassificacaoLLM(a) for a in arquivos])
        with open(PLANILHA, encoding="utf-8-sig", newline="") as f:
            self.linhas = list(csv.DictReader(f, delimiter=";"))

    def entrada(self, linha):
        base = {c: linha[c] for c in ("estado", "tipo", "rubrica", "ocorrencias", "legenda_da_fonte")}
        if linha["categoria"]:
            categoria, natureza = linha["categoria"], linha["natureza_da_verba"]
            fonte, concordancia, revisar = "gabarito humano", "", ""
        else:
            categoria = self.votacao.prever(linha, "categoria")
            natureza = self.votacao.prever(linha, "natureza")
            votos = Counter(e.prever(linha, "categoria") for e in self.votacao.execucoes)
            n, total = votos.most_common(1)[0][1], len(self.votacao.execucoes)
            fonte, concordancia, revisar = "LLM", f"{n}/{total}", "" if n == total else "sim"
        return {**base, "categoria": categoria, "natureza_da_verba": natureza,
                "classe": CLASSE_DA_CATEGORIA.get(categoria, ""), "fonte": fonte,
                "concordancia": concordancia, "revisar": revisar}

    def conferencia(self):
        """Voto do LLM x rótulo humano, nas rubricas que têm os dois."""
        rotuladas = [l for l in self.linhas if l["categoria"]]
        acerto = {nivel: sum(self.votacao.prever(l, nivel) == esperado(l) for l in rotuladas) / len(rotuladas)
                  for nivel, esperado in (("categoria", lambda l: l["categoria"]),
                                          ("classe", lambda l: CLASSE_DA_CATEGORIA[l["categoria"]]))}
        return len(rotuladas), acerto

    def gravar(self):
        entradas = [self.entrada(l) for l in self.linhas]
        SAIDA_PIPELINE.parent.mkdir(exist_ok=True)
        for destino in (SAIDA, SAIDA_PIPELINE):
            with open(destino, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUNAS, delimiter=";")
                w.writeheader()
                w.writerows(entradas)
        return entradas


def main():
    modelo = sys.argv[1] if len(sys.argv) > 1 else "gemini-3.5-flash-lite"
    dicionario = DicionarioRubricas(modelo)
    n, acerto = dicionario.conferencia()
    print(f"{dicionario.votacao.nome} nas {n} rubricas com rótulo humano: categoria {acerto['categoria']:.1%}, "
          f"classe {acerto['classe']:.1%}")
    entradas = dicionario.gravar()
    total_oc = sum(int(e["ocorrencias"]) for e in entradas)
    for rotulo, grupo in (("gabarito humano", [e for e in entradas if e["fonte"] == "gabarito humano"]),
                          ("LLM unânime", [e for e in entradas if e["fonte"] == "LLM" and not e["revisar"]]),
                          ("LLM a revisar", [e for e in entradas if e["revisar"]])):
        oc = sum(int(e["ocorrencias"]) for e in grupo)
        print(f"  {rotulo:16} {len(grupo):>4} rubricas, {oc / total_oc:6.2%} das ocorrências")
    print(f"{len(entradas)} rubricas -> {SAIDA.name}")


if __name__ == "__main__":
    main()
