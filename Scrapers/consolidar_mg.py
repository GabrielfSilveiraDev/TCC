import argparse
import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

import openpyxl


class ConsolidadorMG:
    """
    Consolida as exportações mensais do TCE-MG em um único CSV no formato lido por normalize_data._parse_mg.

    Fonte: Portal da Transparência do TCE-MG, página "Relação e Remuneração de Servidores e Autoridades"
    (https://transparencia.tce.mg.gov.br/public/remuneracao-servidores), filtros Referência (mês) + Ano,
    botão "Exportar: XLSX". O portal exporta um mês por vez e o arquivo não traz a competência, por isso
    cada exportação é salva como Dados_MG_exportacoes/tce_mg_AAAA_MM.xlsx.

    Por que XLSX e não CSV: o CSV do portal usa vírgula como separador E como separador decimal, sem aspas
    ("32841,47,32972,81,0,..."), o que torna as colunas ambíguas, e grava os acentos como "?". O XLSX traz
    células numéricas tipadas e o texto em Unicode correto.

    Dois layouts:
      - REMUNERACAO.xlsx (todas as competências): 21 colunas, uma linha por folha paga ao servidor no mês.
        Desde 08/2026 (Res. CNJ nº 681/2026) não inclui mais os membros (conselheiros, conselheiros
        substitutos e procuradores), que passaram para o arquivo abaixo.
      - REMUNERACAO_AUTORIDADE.xlsx (a partir de 08/2026, salvo como tce_mg_AAAA_MM_autoridade.xlsx):
        uma linha por membro, com as rubricas da Tabela Remuneratória Unificada (TRU-xxxx) e valores em
        texto com vírgula decimal. TRU-9001 = abate-teto e TRU-9002 = IRRF (Provimento CNJ nº 241/2026).

    Formato de saída (sem cabeçalho, ";" como separador, ponto decimal), igual ao Remuneracao_mg.csv antigo:
      0 matrícula (5 dígitos, com zeros à esquerda)   5 imposto de renda
      1 tipo de folha (1 = folha mensal; 2, 3 = demais) 6 descontos totais
      2 cargo                                          7 rendimento líquido
      3 total bruto (TOTAL VENCIMENTOS)                8 ano
      4 retenção pelo teto constitucional (abate-teto)  9 mês

    O portal não informa o tipo de folha. Quando a mesma matrícula tem várias linhas no mês, a de maior
    VENCIMENTO EFETIVO CARGO (desempate: maiores descontos, depois maior bruto) recebe tipo 1 e as demais
    2, 3... As folhas complementares (13º, férias, indenizações) têm vencimento efetivo zero. No arquivo
    antigo, a regra acerta 100% dos pares tipo 1/tipo 2 casados (ver "Notas - download MG TCC2.md").
    """

    PADRAO_MENSAL = re.compile(r"tce_mg_(\d{4})_(\d{2})\.xlsx$")
    # Cabeçalhos do REMUNERACAO.xlsx, comparados sem acentos para tolerar variações de codificação.
    COLUNAS_PRINCIPAL = {
        "vencimento": "VENCIMENTO EFETIVO CARGO", "teto": "TETO RETENCAO CONSTITUCIONAL",
        "ir": "IMPOSTO DE RENDA", "descontos": "DESCONTOS TOTAIS", "liquido": "RENDIMENTO LIQUIDO",
        "matricula": "MATRICULA", "cargo": "CARGO", "bruto": "TOTAL VENCIMENTOS",
    }
    COMPONENTES_BRUTO = ["VENCIMENTO EFETIVO CARGO", "VANTAGENS PESSOAIS", "FUNCOES GRATIFICADAS",
                         "VANTAGENS EVENTUAIS", "PAGAMENTO RETROATIVO", "AUXILIOS INDENIZACOES"]
    COMPONENTES_DESCONTO = ["TETO RETENCAO CONSTITUCIONAL", "DEVOLUCOES", "CONTRIBUICAO PREVIDENCIARIA",
                            "IMPOSTO DE RENDA"]
    TOLERANCIA = 0.02
    ANO_INICIAL = 2017

    def __init__(self, pasta_exportacoes: Path, arquivo_saida: Path, arquivo_antigo: Path | None = None):
        self.pasta = Path(pasta_exportacoes)
        self.saida = Path(arquivo_saida)
        self.antigo = Path(arquivo_antigo) if arquivo_antigo else None
        self.avisos = Counter()
        self.linhas: list[list] = []

    @staticmethod
    def _sem_acento(texto) -> str:
        import unicodedata
        texto = unicodedata.normalize("NFKD", str(texto or ""))
        return "".join(c for c in texto if c.isascii()).upper().strip()

    @staticmethod
    def _num(valor) -> float:
        """Converte célula numérica ou texto com vírgula decimal ("1.234,56") em float."""
        if valor in (None, ""):
            return 0.0
        if isinstance(valor, (int, float)):
            return float(valor)
        return float(str(valor).replace(".", "").replace(",", "."))

    @staticmethod
    def _matricula(valor) -> str:
        return str(int(float(valor))).zfill(5) if str(valor).strip().replace(".", "").isdigit() else str(valor).strip()

    @staticmethod
    def _ler_planilha(caminho: Path) -> tuple[list, list]:
        planilha = openpyxl.load_workbook(caminho, read_only=True).worksheets[0]
        linhas = list(planilha.iter_rows(values_only=True))
        return list(linhas[0]), linhas[1:]

    def _ler_principal(self, caminho: Path, ano: int, mes: int) -> list[dict]:
        cabecalho, dados = self._ler_planilha(caminho)
        indice = {self._sem_acento(c): i for i, c in enumerate(cabecalho)}
        faltando = [c for c in list(self.COLUNAS_PRINCIPAL.values()) + self.COMPONENTES_BRUTO
                    + self.COMPONENTES_DESCONTO if c not in indice]
        if faltando:
            raise ValueError(f"{caminho.name}: layout alterado, colunas ausentes {faltando}")
        registros = []
        for linha in dados:
            valor = {chave: linha[indice[col]] for chave, col in self.COLUNAS_PRINCIPAL.items()}
            reg = {"matricula": self._matricula(valor["matricula"]), "cargo": (valor["cargo"] or "").strip(),
                   "vencimento": self._num(valor["vencimento"]), "bruto": self._num(valor["bruto"]),
                   "teto": self._num(valor["teto"]), "ir": self._num(valor["ir"]),
                   "descontos": self._num(valor["descontos"]), "liquido": self._num(valor["liquido"]),
                   "ano": ano, "mes": mes}
            soma_bruto = sum(self._num(linha[indice[c]]) for c in self.COMPONENTES_BRUTO)
            soma_desc = sum(self._num(linha[indice[c]]) for c in self.COMPONENTES_DESCONTO)
            if abs(soma_bruto - reg["bruto"]) > self.TOLERANCIA:
                self.avisos["bruto_diverge_da_soma_das_parcelas"] += 1
            if abs(soma_desc - reg["descontos"]) > self.TOLERANCIA:
                self.avisos["descontos_divergem_da_soma"] += 1
            if abs(reg["bruto"] - reg["descontos"] - reg["liquido"]) > self.TOLERANCIA:
                self.avisos["liquido_diverge_de_bruto_menos_descontos"] += 1
            registros.append(reg)
        return registros

    def _ler_autoridades(self, caminho: Path, ano: int, mes: int) -> list[dict]:
        """
        Converte o layout CNJ 681 para os mesmos campos do arquivo principal.

        O "TotalBruto" do portal soma só as rubricas remuneratórias (TRU-1xxx) e deixa de fora as
        indenizatórias (TRU-2xxx), enquanto o TOTAL VENCIMENTOS do arquivo principal inclui os auxílios.
        Para a série continuar comparável, o bruto aqui é a soma de todas as rubricas de crédito
        (todas as TRU que não são 9xxx) e o líquido é bruto − descontos.
        """
        cabecalho, dados = self._ler_planilha(caminho)
        registros = []
        for linha in dados:
            d = dict(zip(cabecalho, linha))
            creditos = sum(self._num(v) for k, v in d.items() if str(k).startswith("TRU-") and not str(k).startswith("TRU-9"))
            debitos = sum(self._num(v) for k, v in d.items() if str(k).startswith("TRU-9"))
            descontos = self._num(d["Descontos"])
            if abs(debitos - descontos) > self.TOLERANCIA:
                self.avisos["autoridade_descontos_divergem_das_rubricas_9xxx"] += 1
            if abs(creditos - self._num(d["TotalBruto"])) > self.TOLERANCIA:
                self.avisos["autoridade_totalbruto_sem_indenizatorias"] += 1
            registros.append({"matricula": self._matricula(d["Matricula"]), "cargo": (d["Cargo"] or "").strip(),
                              "vencimento": 0.0, "bruto": round(creditos, 2),
                              "teto": self._num(d.get("TRU-9001")), "ir": self._num(d.get("TRU-9002")),
                              "descontos": descontos, "liquido": round(creditos - descontos, 2),
                              "ano": ano, "mes": mes})
        return registros

    @staticmethod
    def _atribuir_tipos(registros: list[dict]) -> None:
        """Tipo 1 = linha de maior vencimento efetivo da matrícula no mês (desempate: descontos, bruto)."""
        por_matricula = defaultdict(list)
        for reg in registros:
            por_matricula[reg["matricula"]].append(reg)
        for grupo in por_matricula.values():
            grupo.sort(key=lambda r: (-r["vencimento"], -r["descontos"], -r["bruto"]))
            for posicao, reg in enumerate(grupo, start=1):
                reg["tipo"] = posicao

    def competencias(self) -> list[tuple[int, int, Path]]:
        encontradas = []
        for caminho in self.pasta.glob("tce_mg_*.xlsx"):
            casamento = self.PADRAO_MENSAL.search(caminho.name)
            if casamento:
                encontradas.append((int(casamento[1]), int(casamento[2]), caminho))
        return sorted(encontradas)

    def consolidar(self) -> list[list]:
        self.linhas = []
        for ano, mes, caminho in self.competencias():
            registros = self._ler_principal(caminho, ano, mes)
            autoridades = caminho.with_name(caminho.stem + "_autoridade.xlsx")
            if autoridades.exists():
                registros += self._ler_autoridades(autoridades, ano, mes)
            self._atribuir_tipos(registros)
            for r in sorted(registros, key=lambda r: (r["matricula"], r["tipo"])):
                self.linhas.append([r["matricula"], r["tipo"], r["cargo"], f"{r['bruto']:.2f}", f"{r['teto']:.2f}",
                                    f"{r['ir']:.2f}", f"{r['descontos']:.2f}", f"{r['liquido']:.2f}", ano, mes])
        with open(self.saida, "w", encoding="utf-8", newline="") as arquivo:
            csv.writer(arquivo, delimiter=";").writerows(self.linhas)
        return self.linhas

    def meses_ausentes(self) -> list[str]:
        presentes = {(a, m) for a, m, _ in self.competencias()}
        if not presentes:
            return []
        ultimo = max(presentes)
        return [f"{a}-{m:02d}" for a in range(self.ANO_INICIAL, ultimo[0] + 1) for m in range(1, 13)
                if (a, m) <= ultimo and (a, m) not in presentes]

    def comparar(self, arquivo_relatorio: Path | None = None) -> list[dict]:
        """Linhas e soma do bruto por competência: novo x antigo (bruto e sem duplicatas exatas)."""
        if not self.antigo or not self.antigo.exists():
            return []
        antigo = defaultdict(list)
        with open(self.antigo, encoding="utf-8", newline="") as arquivo:
            for r in csv.reader(arquivo, delimiter=";"):
                antigo[(int(r[8]), int(r[9]))].append(r)
        novo = defaultdict(list)
        for r in self.linhas:
            novo[(r[8], r[9])].append(r)
        chave = lambda r: (str(r[0]).zfill(5), str(r[1]), f"{float(r[3]):.2f}", f"{float(r[4]):.2f}",
                           f"{float(r[5]):.2f}", f"{float(r[6]):.2f}", f"{float(r[7]):.2f}")
        valores = lambda r: chave(r)[:1] + chave(r)[2:]
        resultado = []
        for ano, mes in sorted(set(antigo) | set(novo)):
            a, n = antigo.get((ano, mes), []), novo.get((ano, mes), [])
            a_dist = {chave(r): r for r in a}
            casadas = len(set(map(valores, a_dist.values())) & set(map(valores, n)))
            mesmo_tipo = len(set(a_dist) & set(map(chave, n)))
            resultado.append({
                "competencia": f"{ano}-{mes:02d}",
                "linhas_antigo": len(a), "linhas_antigo_sem_duplicatas": len(a_dist), "linhas_novo": len(n),
                "bruto_antigo": round(sum(float(r[3]) for r in a), 2),
                "bruto_antigo_sem_duplicatas": round(sum(float(r[3]) for r in a_dist.values()), 2),
                "bruto_novo": round(sum(float(r[3]) for r in n), 2),
                "linhas_antigo_achadas_no_novo": casadas, "mesmo_tipo_de_folha": mesmo_tipo,
            })
        if arquivo_relatorio:
            with open(arquivo_relatorio, "w", encoding="utf-8", newline="") as arquivo:
                escritor = csv.DictWriter(arquivo, fieldnames=list(resultado[0]), delimiter=";")
                escritor.writeheader()
                escritor.writerows(resultado)
        return resultado


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Consolida as exportações XLSX do TCE-MG no formato de 10 colunas.")
    parser.add_argument("--pasta", default=base / "Dados_MG_exportacoes", type=Path)
    parser.add_argument("--saida", default=base / "Remuneracao_mg_novo.csv", type=Path)
    parser.add_argument("--antigo", default=base / "Remuneracao_mg.csv", type=Path)
    args = parser.parse_args()

    consolidador = ConsolidadorMG(args.pasta, args.saida, args.antigo)
    linhas = consolidador.consolidar()
    print(f"{len(linhas)} linhas de {len(consolidador.competencias())} competências gravadas em {args.saida.name}")
    print("Competências sem exportação:", consolidador.meses_ausentes() or "nenhuma")
    print("Avisos:", dict(consolidador.avisos) or "nenhum")
    comparacao = consolidador.comparar(args.pasta / "comparacao_antigo_novo.csv")
    print(f"{'competência':<11} {'ant':>5} {'ant_dist':>8} {'novo':>5} {'bruto_ant_dist':>16} {'bruto_novo':>16} "
          f"{'achadas':>7} {'tipo=':>6}")
    for c in comparacao:
        print(f"{c['competencia']:<11} {c['linhas_antigo']:>5} {c['linhas_antigo_sem_duplicatas']:>8} "
              f"{c['linhas_novo']:>5} {c['bruto_antigo_sem_duplicatas']:>16,.2f} {c['bruto_novo']:>16,.2f} "
              f"{c['linhas_antigo_achadas_no_novo']:>7} {c['mesmo_tipo_de_folha']:>6}")
