"""
levantar_rubricas.py — Universo de rubricas dos dados brutos e planilha de rotulação (objetivo b).

Percorre os arquivos coletados de cada tribunal e reúne cada descrição de rubrica com frequência,
valores, período e a classe que o pipeline atual atribui a ela. As colunas de rótulo (categoria,
natureza da verba e observação) ficam para preenchimento humano: são o gabarito da avaliação.

Ao ser executado de novo (por exemplo, depois de uma nova coleta), preserva os rótulos já feitos na
planilha existente e marca como novas as rubricas que ainda não estavam nela.

Uso:
    python levantar_rubricas.py
Gera, em ../TCC Textos:
    Rubricas para rotulacao TCC2.csv   — exportação bruta
    Rubricas para rotulacao TCC2.xlsx  — planilha para rotular (Excel ou Google Planilhas)
"""

import csv
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from normalize_data import _classify_credito, _parse_brl

BASE_DIR = Path(__file__).parent / "Scrapers"
RE_INDICE_PR = re.compile(r"\s*[\[(]([\d.]+)[\])]$")   # "Total Bruto [9]", "Abono de Permanência (7)"
SAIDA_DIR = Path(__file__).parent.parent / "TCC Textos"
NOME_SAIDA = "Rubricas para rotulacao TCC2"

# Tipos de campo publicados pelas fontes
CREDITO, DESCONTO, TOTAL = "credito", "desconto", "total"


@dataclass
class Rubrica:
    estado: str
    tipo: str
    nome: str            # como aparece na planilha
    campo: str = ""      # nome original do campo na fonte
    grupo: str = ""      # natureza funcional no TCE-PR (o mesmo campo muda de conteúdo entre naturezas)
    ocorrencias: int = 0
    soma: float = 0.0
    maximo: float = 0.0
    competencias: set = field(default_factory=set)

    def registrar(self, valor, competencia):
        self.ocorrencias += 1
        self.soma += valor
        self.maximo = max(self.maximo, valor)
        if competencia:
            self.competencias.add(competencia)

    @property
    def chave(self):
        return (self.estado, self.tipo, self.nome)


class RegraAtual:
    """
    Reproduz, rubrica a rubrica, a regra do TCC 1 (a de normalize_data.py antes do dicionário de
    rubricas). É a linha de base da avaliação, e cada tribunal tem sua regra: ES, SC e SP usam
    palavras-chave; RJ, PR, RS e MG usam campos fixos da fonte.
    """

    PR_BASE = ("vantagens fixas", "vantagens pessoais", "cargo em comiss")

    @classmethod
    def classe(cls, rubrica):
        estado, tipo, nome = rubrica.estado, rubrica.tipo, rubrica.campo or rubrica.nome
        if tipo == TOTAL:
            return "total (usado para conferir ou derivar)"
        if tipo == DESCONTO:
            return "descontos"
        minusculo = nome.lower()
        if estado in ("ES", "SC", "SP"):
            return _classify_credito(nome)
        if estado == "RJ":
            return "salario_base" if "cargo efetivo" in minusculo else "beneficios"
        if estado == "PR":
            return "salario_base" if any(p in minusculo for p in cls.PR_BASE) else "beneficios"
        if estado == "RS":
            return "salario_base" if nome == "remuneracao_bruta" else "beneficios"
        if estado == "MG":
            return "beneficios"  # coluna 4; o salário base é derivado do bruto menos ela
        return ""


class LevantamentoRubricas:
    """Lê os dados brutos de cada tribunal e agrega as rubricas."""

    CAMPOS_RS = {
        "remuneracao_bruta": CREDITO, "parcelas_indenizatorias": CREDITO, "abono_permanencia": CREDITO,
        "terco_ferias": CREDITO, "gratificacao_natalina": CREDITO, "descontos_legais": DESCONTO,
    }
    CAMPOS_MG = {  # posição no CSV -> (nome, tipo)
        3: ("coluna 3 (total bruto)", TOTAL),
        4: ("coluna 4 (benefícios, hipótese)", CREDITO),
        6: ("coluna 6 (descontos)", DESCONTO),
        7: ("coluna 7 (líquido)", TOTAL),
    }

    def __init__(self):
        self.rubricas = {}
        # ordem dos campos publicada pelo TCE-PR, por natureza funcional -> competência mais recente
        self.leiautes_pr = defaultdict(dict)

    def _registrar(self, estado, tipo, nome, valor, competencia, campo="", grupo=""):
        nome = " ".join(str(nome).split())
        if not nome:
            return
        chave = (estado, tipo, nome)
        if chave not in self.rubricas:
            self.rubricas[chave] = Rubrica(estado, tipo, nome, campo=campo, grupo=grupo)
        self.rubricas[chave].registrar(valor, competencia)

    @staticmethod
    def _registros(pasta, padrao):
        for arquivo in sorted((BASE_DIR / pasta).glob(padrao)):
            yield from json.loads(arquivo.read_text(encoding="utf-8"))

    @staticmethod
    def _competencia(texto):
        texto = str(texto or "")
        m = re.search(r"(\d{2})\s*[/-]\s*(\d{4})", texto)
        if m:
            return f"{m.group(2)}-{m.group(1)}"
        m = re.match(r"(\d{4})\.(\d{2})", texto)
        return f"{m.group(1)}-{m.group(2)}" if m else None

    @staticmethod
    def _tipos_por_posicao(campos):
        """
        RJ e PR publicam as verbas, depois o Total Bruto e, em seguida, os descontos. A posição em
        relação ao Total Bruto define o tipo; totais e líquidos não são verba.
        """
        tipos, depois_do_bruto = {}, False
        for campo in campos:
            minusculo = campo.lower()
            if "total" in minusculo or "valor bruto" in minusculo or "liquido" in minusculo or "líquido" in minusculo:
                tipos[campo] = TOTAL
                if "total bruto" in minusculo:
                    depois_do_bruto = True
            else:
                tipos[campo] = DESCONTO if depois_do_bruto else CREDITO
        return tipos

    def ler_listas(self, estado, pasta, padrao, caminho_creditos, caminho_descontos):
        for r in self._registros(pasta, padrao):
            competencia = self._competencia(r.get("mes_ano"))
            for caminho, tipo in ((caminho_creditos, CREDITO), (caminho_descontos, DESCONTO)):
                alvo = r
                for chave in caminho:
                    alvo = alvo.get(chave) if isinstance(alvo, dict) else None
                for item in alvo or []:
                    self._registrar(estado, tipo, item.get("descricao", ""),
                                    abs(_parse_brl(item.get("valor", 0))), competencia)

    def ler_por_posicao(self, estado, pasta, padrao, chave_valores, chave_competencia):
        for r in self._registros(pasta, padrao):
            valores = r.get(chave_valores) or {}
            competencia = self._competencia(r.get(chave_competencia))
            grupo, sufixo = "", ""
            if estado == "PR":
                # No PR o mesmo campo tem conteúdo diferente por natureza (ex.: "Vantagens Fixas [1]" é
                # vencimento para efetivos e subsídio para membros), então a natureza integra a rubrica.
                grupo = r.get("natureza") or ""
                sufixo = f" — {r.get('natureza_descricao') or grupo}"
                leiaute = tuple(valores)
                self.leiautes_pr[grupo][leiaute] = max(self.leiautes_pr[grupo].get(leiaute, ""), competencia or "")
            for campo, tipo in self._tipos_por_posicao(valores).items():
                valor = valores[campo]
                if valor is None:
                    continue
                numero = abs(float(valor)) if isinstance(valor, (int, float)) else abs(_parse_brl(valor))
                self._registrar(estado, tipo, campo + sufixo, numero, competencia, campo=campo, grupo=grupo)

    def ler_rs(self):
        for r in self._registros("Dados_RS", "tce_rs_*.json"):
            competencia = self._competencia(r.get("mes_ano"))
            for campo, tipo in self.CAMPOS_RS.items():
                if campo in r:
                    self._registrar("RS", tipo, campo, abs(_parse_brl(r[campo])), competencia)

    def ler_mg(self):
        with open(BASE_DIR / "Remuneracao_mg.csv", encoding="utf-8", newline="") as f:
            for linha in csv.reader(f, delimiter=";"):
                if len(linha) < 10 or not (linha[8].isdigit() and linha[9].isdigit()):
                    continue
                competencia = f"{linha[8]}-{int(linha[9]):02d}"
                for posicao, (nome, tipo) in self.CAMPOS_MG.items():
                    self._registrar("MG", tipo, nome, abs(float(linha[posicao])), competencia)  # ponto decimal, como em normalize_data._parse_mg

    def indices_pr(self):
        """
        Por natureza: título da rubrica (sem o índice) -> índices candidatos, do leiaute mais recente para
        o mais antigo. As legendas oficiais seguem um único leiaute por natureza, mas a fonte alterna
        numerações (Efetivos: [7] em 2026-09, [7.1] em 2026-08) e às vezes omite o índice. Por isso a
        legenda é casada pelo título, usando o candidato mais recente que tem legenda.
        """
        mapa = {}
        for grupo, leiautes in self.leiautes_pr.items():
            indices = {}
            for leiaute in sorted(leiautes, key=leiautes.get, reverse=True):
                for campo in leiaute:
                    m = RE_INDICE_PR.search(campo)
                    if m:
                        candidatos = indices.setdefault(RE_INDICE_PR.sub("", campo).strip().casefold(), [])
                        if m.group(1) not in candidatos:
                            candidatos.append(m.group(1))
            mapa[grupo] = indices
        return mapa

    def executar(self):
        self.ler_listas("ES", "Dados_ES", "tce_es_*.json", ("financeiro", "creditos"), ("financeiro", "descontos"))
        self.ler_listas("SP", "Dados_SP", "tce_sp_*.json", ("proventos",), ("descontos",))
        self.ler_listas("SC", "Dados_SC", "tce_sc_*.json",
                        ("Detalhes_Remuneracao", "proventos"), ("Detalhes_Remuneracao", "descontos"))
        self.ler_por_posicao("RJ", "Dados_RJ", "tce_rj_*.json", "remuneracao", "mes_ano")
        self.ler_por_posicao("PR", "Dados_PR", "tce_pr_*.json", "financeiro", "periodo_folha")
        self.ler_rs()
        self.ler_mg()
        return list(self.rubricas.values())


def legendas_pr():
    """Notas explicativas do TCE-PR: {natureza: {"[n]": texto}}, cada natureza com a sua numeração."""
    arquivo = BASE_DIR / "Dados_PR" / "legendas.json"
    if not arquivo.exists():
        return {}
    notas = {}
    for natureza, corpo in json.loads(arquivo.read_text(encoding="utf-8")).items():
        notas[natureza] = {}
        for texto in (corpo or {}).get("legendas") or []:
            m = re.match(r"\s*\[([\d.]+)\]\s*(.+)", texto)
            if m:
                notas[natureza][m.group(1)] = m.group(2).strip()
    return notas


class PlanilhaRotulacao:
    """Grava o CSV e a planilha .xlsx, preservando os rótulos de uma planilha anterior."""

    CATEGORIAS = [
        ("remuneracao_basica", "Parcela paga pelo exercício do cargo e suas diferenças",
         "SUBSÍDIO AUDITOR (ES), VENCIMENTO (SC), Vencimentos (SP), Remuneração Cargo Efetivo (RJ)"),
        ("vantagem_pessoal", "Vantagens incorporadas à pessoa, como tempo de serviço",
         "Vantagens Pessoais [2] (PR), adicionais por tempo de serviço, abono de permanência"),
        ("funcao_ou_comissao", "Exercício de função ou cargo em comissão e substituições",
         "Cargo em Comissão [3] (PR), Função Gratificada/Cargo em Comissão (RJ), VENCIMENTO (SUBSTITUIÇÃO) (ES)"),
        ("verba_eventual", "Depende de um fato do período",
         "13º salário e adiantamento, terço e abono de férias, férias não gozadas, plantões, jeton"),
        ("indenizatoria", "Recompõe gasto efetivo, sem incidir no teto",
         "AUXÍLIO SAÚDE (ES), auxílio-alimentação, diárias, ajuda de custo, Indenizações (RJ)"),
        ("retroativo_passivo", "Valores de períodos anteriores, por decisão judicial ou administrativa",
         "Pagamentos retroativos, juros, correção monetária"),
        ("desconto_legal", "Descontos obrigatórios", "Imposto de renda, previdência, abate-teto, Redutor (RJ)"),
        ("desconto_outros", "Demais descontos", "Consignações, pensão alimentícia, sindicato, faltas"),
        ("informativa", "Campos que não são verba: totais e bases de cálculo (evita dupla contagem)",
         "Total Bruto (PR e RJ), Total Descontos, líquido, bases de cálculo"),
    ]
    ROTULOS = ("categoria", "natureza_da_verba", "observacao")
    PRIORITARIAS = 100
    COLUNAS = [  # (cabeçalho, largura)
        ("prioridade", 10), ("estado", 8), ("tipo", 10), ("rubrica", 46), ("categoria", 22),
        ("natureza_da_verba", 17), ("observacao", 34), ("ocorrencias", 12), ("valor_medio", 13),
        ("valor_maximo", 14), ("legenda_da_fonte", 40), ("primeira_competencia", 12),
        ("ultima_competencia", 12), ("nova", 8), ("classe_regra_atual", 24),
    ]

    def __init__(self, pasta, indices_pr=None):
        self.csv = pasta / f"{NOME_SAIDA}.csv"
        self.xlsx = pasta / f"{NOME_SAIDA}.xlsx"
        self.indices_pr = indices_pr or {}

    @staticmethod
    def chave_rotulo(estado, rubrica):
        # Sem o tipo: uma correção do tipo (ex.: imposto de renda do RJ, antes marcado como crédito)
        # não pode descartar o rótulo já feito para a mesma rubrica.
        return (str(estado), " ".join(str(rubrica).split()))

    def rotulos_existentes(self):
        """Lê da planilha atual, se houver, os rótulos e o conjunto de rubricas, pela chave estado + rubrica."""
        if not self.xlsx.exists():
            return {}, set()
        ws = load_workbook(self.xlsx, read_only=True)["Rotular"]
        linhas = ws.iter_rows(values_only=True)
        cabecalho = list(next(linhas))
        idx = {c: cabecalho.index(c) for c in cabecalho if c}
        rotulos, chaves = {}, set()
        for linha in linhas:
            if not linha or linha[idx["rubrica"]] is None:
                continue
            chave = self.chave_rotulo(linha[idx["estado"]], linha[idx["rubrica"]])
            chaves.add(chave)
            valores = {c: (linha[idx[c]] or "") for c in self.ROTULOS if c in idx}
            if any(valores.values()):
                rotulos[chave] = valores
        return rotulos, chaves

    def linhas(self, rubricas, rotulos, chaves_anteriores):
        notas = legendas_pr()
        saida = []
        for r in sorted(rubricas, key=lambda x: -x.ocorrencias):
            legenda = ""
            if r.estado == "PR":
                titulo = RE_INDICE_PR.sub("", r.campo).strip().casefold()
                notas_grupo = notas.get(r.grupo, {})
                candidatos = self.indices_pr.get(r.grupo, {}).get(titulo, [])
                legenda = next((notas_grupo[i] for i in candidatos if i in notas_grupo), "")
            competencias = sorted(r.competencias)
            chave = self.chave_rotulo(r.estado, r.nome)
            anterior = rotulos.get(chave, {})
            saida.append({
                "estado": r.estado, "tipo": r.tipo, "rubrica": r.nome,
                "categoria": anterior.get("categoria", ""),
                "natureza_da_verba": anterior.get("natureza_da_verba", ""),
                "observacao": anterior.get("observacao", ""),
                "ocorrencias": r.ocorrencias,
                "valor_medio": round(r.soma / r.ocorrencias, 2),
                "valor_maximo": round(r.maximo, 2),
                "legenda_da_fonte": legenda,
                "primeira_competencia": competencias[0] if competencias else "",
                "ultima_competencia": competencias[-1] if competencias else "",
                "nova": "sim" if chaves_anteriores and chave not in chaves_anteriores else "",
                "classe_regra_atual": RegraAtual.classe(r),
            })
        return saida

    def gravar_csv(self, linhas):
        with open(self.csv, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
            w.writeheader()
            w.writerows(linhas)

    def gravar_xlsx(self, linhas):
        wb = Workbook()
        ws = wb.active
        ws.title = "Rotular"
        negrito = Font(bold=True)
        ws.append([c for c, _ in self.COLUNAS])
        for i, (_, largura) in enumerate(self.COLUNAS, 1):
            celula = ws.cell(row=1, column=i)
            celula.font = negrito
            celula.fill = PatternFill("solid", fgColor="D9E2F3")
            ws.column_dimensions[celula.column_letter].width = largura
        for posicao, linha in enumerate(linhas, 1):
            ws.append([posicao if c == "prioridade" else linha[c] for c, _ in self.COLUNAS])

        ultima = len(linhas) + 1
        letra = {c: ws.cell(row=1, column=i).column_letter for i, (c, _) in enumerate(self.COLUNAS, 1)}
        for c in ("valor_medio", "valor_maximo"):
            for (celula,) in ws[f"{letra[c]}2:{letra[c]}{ultima}"]:
                celula.number_format = "#,##0.00"
        for (celula,) in ws[f"{letra['ocorrencias']}2:{letra['ocorrencias']}{ultima}"]:
            celula.number_format = "#,##0"
        quebra = {letra["rubrica"], letra["observacao"], letra["legenda_da_fonte"]}
        fim = letra["classe_regra_atual"]
        for linha in ws[f"A2:{fim}{ultima}"]:
            for celula in linha:
                celula.alignment = Alignment(vertical="top", wrap_text=celula.column_letter in quebra)

        # Listas embutidas (sem referência a outra aba): o formato que o Google Planilhas importa sem falhar.
        lista = ",".join(c[0] for c in self.CATEGORIAS)
        assert len(lista) <= 255, len(lista)
        dv_categoria = DataValidation(type="list", formula1=f'"{lista}"', allow_blank=True, showErrorMessage=True,
                                      errorTitle="Categoria inválida",
                                      error="Escolha uma das nove categorias da lista (veja a aba Categorias).")
        dv_natureza = DataValidation(type="list", formula1='"fixa,eventual"', allow_blank=True,
                                     showErrorMessage=True, errorTitle="Natureza inválida",
                                     error="Use fixa ou eventual (apenas para créditos).")
        ws.add_data_validation(dv_categoria)
        ws.add_data_validation(dv_natureza)
        dv_categoria.add(f"{letra['categoria']}2:{letra['categoria']}{ultima}")
        dv_natureza.add(f"{letra['natureza_da_verba']}2:{letra['natureza_da_verba']}{ultima}")

        cat = letra["categoria"]
        ws.conditional_formatting.add(f"A2:{fim}{ultima}", FormulaRule(
            formula=[f'${cat}2<>""'], fill=PatternFill("solid", fgColor="E2EFDA")))
        ws.conditional_formatting.add(f"A2:A{ultima}", FormulaRule(
            formula=[f"$A2<={self.PRIORITARIAS}"], fill=PatternFill("solid", fgColor="FFF2CC"), font=negrito))
        ws.freeze_panes = cat + "2"
        ws.auto_filter.ref = f"A1:{fim}{ultima}"

        referencia = wb.create_sheet("Categorias")
        referencia.append(["categoria", "o que entra", "exemplos nos dados"])
        for linha in self.CATEGORIAS:
            referencia.append(list(linha))
        for i, largura in enumerate((22, 60, 80), 1):
            referencia.cell(row=1, column=i).font = negrito
            referencia.column_dimensions[referencia.cell(row=1, column=i).column_letter].width = largura

        oc = letra["ocorrencias"]
        progresso = wb.create_sheet("Progresso")
        progresso.append(["", "rotuladas", "total", "%"])
        progresso.append([f"{self.PRIORITARIAS} prioritárias",
                          f'=COUNTIFS(Rotular!A2:A{ultima},"<={self.PRIORITARIAS}",Rotular!{cat}2:{cat}{ultima},"<>")',
                          self.PRIORITARIAS, "=B2/C2"])
        progresso.append(["todas", f'=COUNTIF(Rotular!{cat}2:{cat}{ultima},"<>")', len(linhas), "=B3/C3"])
        progresso.append(["ocorrências cobertas", f'=SUMIFS(Rotular!{oc}2:{oc}{ultima},Rotular!{cat}2:{cat}{ultima},"<>")',
                          f"=SUM(Rotular!{oc}2:{oc}{ultima})", "=B4/C4"])
        for c in ("D2", "D3", "D4"):
            progresso[c].number_format = "0.0%"
        for c in ("B4", "C4"):
            progresso[c].number_format = "#,##0"
        progresso.column_dimensions["A"].width = 22
        for celula in progresso[1]:
            celula.font = negrito
        wb.save(self.xlsx)

    def gerar(self, rubricas):
        rotulos, chaves_anteriores = self.rotulos_existentes()
        linhas = self.linhas(rubricas, rotulos, chaves_anteriores)
        # Rótulos cuja rubrica não existe mais (ex.: as do PR antes da separação por natureza) não
        # cabem na planilha nova; são listados para serem refeitos, e não descartados em silêncio.
        atuais = {self.chave_rotulo(l["estado"], l["rubrica"]) for l in linhas}
        orfaos = {chave: valores for chave, valores in rotulos.items() if chave not in atuais}
        self.gravar_csv(linhas)
        self.gravar_xlsx(linhas)
        return linhas, len(rotulos) - len(orfaos), orfaos


def main():
    levantamento = LevantamentoRubricas()
    rubricas = levantamento.executar()
    linhas, preservados, orfaos = PlanilhaRotulacao(SAIDA_DIR, levantamento.indices_pr()).gerar(rubricas)
    por_estado = defaultdict(int)
    por_tipo = defaultdict(int)
    for linha in linhas:
        por_estado[linha["estado"]] += 1
        por_tipo[linha["tipo"]] += 1
    print(f"{len(linhas)} rubricas distintas | rótulos preservados: {preservados} | "
          f"novas: {sum(1 for l in linhas if l['nova'])}")
    print("por tribunal:", dict(sorted(por_estado.items())))
    print("por tipo:", dict(por_tipo))
    for (estado, rubrica), valores in orfaos.items():
        print(f"rótulo não aproveitado (rubrica não existe mais): {estado} | {rubrica} | {valores}")


if __name__ == "__main__":
    main()
