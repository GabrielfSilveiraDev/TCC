"""
montar_dicionario_rubricas.py — Dicionário de equivalências das rubricas (objetivo c do TCC 2).

Junta, para cada rubrica levantada, a categoria do gabarito humano quando existe e, nas demais, o voto
da maioria das execuções do LLM sobre o universo (classificar_rubricas_llm.py --escopo universo). A
concordância entre as execuções indica a confiança: rubricas sem unanimidade ficam marcadas para
revisão humana. O dicionário é a etapa aplicada antes do LLM no pipeline: rubrica conhecida não
precisa de nova chamada.

Antes de gravar, o voto do LLM é conferido nas rubricas que têm rótulo humano, o que estima a
precisão da parte do dicionário que veio do modelo.

Rubricas novas (coleta final): a normalização grava rubricas_fora_do_dicionario.csv, com as mesmas colunas da
planilha. Com --novas, elas entram no universo (dicionario_rubricas.UniversoRubricas). Rubrica sem rótulo humano
e sem nenhuma resposta do LLM fica FORA do dicionário e é listada como pendente: gravada com classe vazia, ela
deixaria de cair na regra de reserva e de ser avisada pela normalização, e iria calada para benefícios.

Linhas do Contracheque Único (fonte = "TRU/CNJ", estado = "TRU") não vêm da planilha nem do LLM: foram montadas a
partir da IN CN nº 35/2026 e do portal do TCE-RS (ver "Notas - normalizacao coleta final TCC2.md"). Elas são
lidas do dicionário atual e regravadas como estão. Precedência: gabarito humano > TRU/CNJ > LLM.

Uso:
    python montar_dicionario_rubricas.py [modelo] [--novas <rubricas_fora_do_dicionario.csv> ...]
        [--saida <csv>] [--saida-pipeline <csv>]
    (modelo padrão: gemini-3.5-flash-lite)
Ordem com rubricas novas: classificar_rubricas_llm.py <modelo> --escopo universo --novas <csv> --execucao 1, 2
e 3; depois este script com o mesmo --novas.
Gera:
    ../TCC Textos/Dicionario de rubricas TCC2.csv  — para revisão e para o texto
    referencia/dicionario_rubricas.csv             — versionado, lido por normalize_data.py
"""

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

from avaliar_classificacao import CLASSE_DA_CATEGORIA, PLANILHA, TEXTOS_DIR, ClassificacaoLLM, VotacaoLLM
from dicionario_rubricas import DicionarioRubricas as ConsultaDicionario
from dicionario_rubricas import UniversoRubricas

SAIDA = TEXTOS_DIR / "Dicionario de rubricas TCC2.csv"
SAIDA_PIPELINE = Path(__file__).parent / "referencia" / "dicionario_rubricas.csv"
COLUNAS = ["estado", "tipo", "rubrica", "categoria", "natureza_da_verba", "classe", "fonte", "concordancia",
           "revisar", "ocorrencias", "legenda_da_fonte"]
FONTE_TRU = "TRU/CNJ"
FONTE_HUMANA = "gabarito humano"


class DicionarioRubricas:
    def __init__(self, modelo, planilha=PLANILHA, novas=(), pasta_execucoes=TEXTOS_DIR, preservar_de=SAIDA_PIPELINE):
        arquivos = sorted(Path(pasta_execucoes).glob(f"Classificacao LLM {modelo} universo exec* TCC2.json"))
        if not arquivos:
            raise SystemExit(f"Nenhuma execução de {modelo} no escopo universo.")
        self.votacao = VotacaoLLM([ClassificacaoLLM(a) for a in arquivos])
        self.linhas = UniversoRubricas(planilha, novas).linhas()
        self.preservar_de = Path(preservar_de)
        self.pendentes: list[dict] = []
        self.conflitos_tru: list[tuple[dict, dict]] = []

    def _sem_resposta(self, linha) -> bool:
        return all((linha["estado"], linha["rubrica"]) not in e.previsoes for e in self.votacao.execucoes)

    def entrada(self, linha):
        """Linha do dicionário, ou None se a rubrica ainda não tem rótulo humano nem voto do LLM."""
        base = {c: linha.get(c, "") for c in ("estado", "tipo", "rubrica", "ocorrencias", "legenda_da_fonte")}
        if linha.get("categoria"):
            categoria, natureza = linha["categoria"], linha.get("natureza_da_verba", "")
            fonte, concordancia, revisar = FONTE_HUMANA, "", ""
        elif self._sem_resposta(linha):
            return None
        else:
            categoria = self.votacao.prever(linha, "categoria")
            natureza = self.votacao.prever(linha, "natureza")
            votos = Counter(e.prever(linha, "categoria") for e in self.votacao.execucoes)
            n, total = votos.most_common(1)[0][1], len(self.votacao.execucoes)
            fonte, concordancia, revisar = "LLM", f"{n}/{total}", "" if n == total else "sim"
        return {**base, "categoria": categoria, "natureza_da_verba": natureza,
                "classe": CLASSE_DA_CATEGORIA.get(categoria, ""), "fonte": fonte,
                "concordancia": concordancia, "revisar": revisar}

    def linhas_tru(self) -> list[dict]:
        """Linhas TRU/CNJ do dicionário atual, exatamente como estão."""
        if not self.preservar_de.exists():
            return []
        return [{c: l.get(c, "") for c in COLUNAS} for l in ConsultaDicionario.ler_csv(self.preservar_de)
                if l.get("fonte") == FONTE_TRU]

    def entradas(self) -> list[dict]:
        entradas, self.pendentes, self.conflitos_tru = [], [], []
        for linha in self.linhas:
            entrada = self.entrada(linha)
            if entrada is None:
                self.pendentes.append(linha)
            else:
                entradas.append(entrada)
        por_chave = {ConsultaDicionario.chave(e["estado"], e["rubrica"]): i for i, e in enumerate(entradas)}
        tru_no_fim = []
        for tru in self.linhas_tru():
            i = por_chave.get(ConsultaDicionario.chave(tru["estado"], tru["rubrica"]))
            if i is None:
                tru_no_fim.append(tru)
            elif entradas[i]["fonte"] == FONTE_HUMANA:
                if entradas[i]["categoria"] != tru["categoria"]:
                    self.conflitos_tru.append((entradas[i], tru))   # vale o humano; a divergência é listada
            else:
                entradas[i] = tru   # TRU/CNJ prevalece sobre o voto do LLM para o mesmo código
        return entradas + tru_no_fim

    def conferencia(self):
        """Voto do LLM x rótulo humano, nas rubricas que têm os dois."""
        rotuladas = [l for l in self.linhas if l.get("categoria")]
        acerto = {nivel: sum(self.votacao.prever(l, nivel) == esperado(l) for l in rotuladas) / len(rotuladas)
                  for nivel, esperado in (("categoria", lambda l: l["categoria"]),
                                          ("classe", lambda l: CLASSE_DA_CATEGORIA[l["categoria"]]))}
        return len(rotuladas), acerto

    def gravar(self, destinos=(SAIDA, SAIDA_PIPELINE)):
        entradas = self.entradas()
        for destino in destinos:
            destino = Path(destino)
            destino.parent.mkdir(parents=True, exist_ok=True)
            with open(destino, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUNAS, delimiter=";")
                w.writeheader()
                w.writerows(entradas)
        return entradas


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Monta o dicionário de rubricas (gabarito humano + LLM + TRU/CNJ).")
    parser.add_argument("modelo", nargs="?", default="gemini-3.5-flash-lite")
    parser.add_argument("--novas", type=Path, nargs="+", default=[],
                        help="rubricas_fora_do_dicionario.csv gravado(s) por normalize_data.py")
    parser.add_argument("--saida", type=Path, default=SAIDA)
    parser.add_argument("--saida-pipeline", type=Path, default=SAIDA_PIPELINE)
    args = parser.parse_args(argv)

    dicionario = DicionarioRubricas(args.modelo, novas=args.novas)
    n, acerto = dicionario.conferencia()
    print(f"{dicionario.votacao.nome} nas {n} rubricas com rótulo humano: categoria {acerto['categoria']:.1%}, "
          f"classe {acerto['classe']:.1%}")
    entradas = dicionario.gravar((args.saida, args.saida_pipeline))
    ocorrencias = lambda grupo: sum(int(e["ocorrencias"] or 0) for e in grupo)
    total_oc = ocorrencias(entradas) or 1
    for rotulo, grupo in ((FONTE_HUMANA, [e for e in entradas if e["fonte"] == FONTE_HUMANA]),
                          ("LLM unânime", [e for e in entradas if e["fonte"] == "LLM" and not e["revisar"]]),
                          ("LLM a revisar", [e for e in entradas if e["fonte"] == "LLM" and e["revisar"]]),
                          (FONTE_TRU, [e for e in entradas if e["fonte"] == FONTE_TRU])):
        print(f"  {rotulo:16} {len(grupo):>4} rubricas, {ocorrencias(grupo) / total_oc:6.2%} das ocorrências")
    for humano, tru in dicionario.conflitos_tru:
        print(f"  [AVISO] {humano['rubrica']}: gabarito humano ({humano['categoria']}) difere da TRU/CNJ ({tru['categoria']}); "
              "vale o humano")
    if dicionario.pendentes:
        print(f"  {len(dicionario.pendentes)} rubricas sem rótulo nem voto do LLM ficaram FORA do dicionário "
              f"(rode classificar_rubricas_llm.py {args.modelo} --escopo universo --novas ... e monte de novo):")
        for linha in dicionario.pendentes[:20]:
            print(f"    {linha['estado']} | {linha['tipo']} | {linha['rubrica']}")
    print(f"{len(entradas)} rubricas -> {args.saida.name} e {args.saida_pipeline}")


if __name__ == "__main__":
    main()
