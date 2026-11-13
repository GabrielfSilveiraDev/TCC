"""
levantar_rubricas.py — Universo de rubricas dos dados brutos e planilha de rotulação (objetivo b).

Percorre os arquivos coletados de cada tribunal e reúne cada descrição de rubrica com frequência,
valores, período e a classe que o pipeline atual atribui a ela. As colunas de rótulo (categoria,
natureza da verba e observação) ficam para preenchimento humano: são o gabarito da avaliação.

Ao ser executado de novo (por exemplo, depois de uma nova coleta), preserva os rótulos já feitos na
planilha existente (chave estado + rubrica) e marca como novas as rubricas que ainda não estavam nela.
Rubricas da planilha anterior que não aparecem na coleta lida continuam na planilha, com os valores e
rótulos de antes e nova = "ausente na coleta": o gabarito da avaliação (objetivo b) não perde itens quando
a coleta muda de formato (ex.: as 4 colunas do CSV antigo de MG).

Formatos lidos (os mesmos de normalize_data.py, coleta final de nov/2026):
    MG   exportações XLSX (Scrapers/Dados_MG_exportacoes), lidas por normalize_data.LeitorExportacoesMG: cada
         coluna de crédito, de desconto e de total é uma rubrica de MG.
    TRU  Contracheque Único (Res. CNJ nº 681/2026): códigos TRU-NNNN de MG (arquivo de autoridades) e do RS
         (rubricas_tru), registrados uma vez com estado = "TRU", como no dicionário.
    SP   tabelas complementares (verbas_tabelas_complementares) como créditos do SP.
    RS   vantagens_retroativas, liquido_sem_detalhamento (folhas sem nenhum crédito publicado) e as diárias e a
         indenização de veículo de adidos e cedidos.
    RJ   RHSys/ADMRH (Dados_RJ_RHSys): as categorias do `remuneracao` (rótulos do portal antigo, mais "13º Salário"
         e "Outros Valores Indenizatórios"), que é o que a normalização consulta no dicionário; membros no TRU.
    PR   natureza funcional pelo código (normalize_data._natureza_pr), igual nas coletas antiga e final.

Uso:
    python levantar_rubricas.py                                      # Scrapers/ → ../TCC Textos
    python levantar_rubricas.py --entrada Scrapers/coleta_final [--pasta-mg Scrapers/Dados_MG_exportacoes]
        [--saida <pasta>]
Os rótulos preservados são lidos da planilha .xlsx que já está em --saida. Para testar sem tocar na planilha
de trabalho, copie "Rubricas para rotulacao TCC2.xlsx" para uma pasta temporária e use --saida nela.
Gera, em --saida (padrão ../TCC Textos):
    Rubricas para rotulacao TCC2.csv   — exportação bruta
    Rubricas para rotulacao TCC2.xlsx  — planilha para rotular (Excel ou Google Planilhas)
"""

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from dicionario_rubricas import ESTADO_TRU
from normalize_data import (_CREDITOS_RS, _FORA_DO_LIQUIDO_RS, _RS_SO_LIQUIDO, PASTA_MG, ContrachequeTRU,
                            LeitorExportacoesMG, _classify_credito, _natureza_pr, _parse_brl)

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
    legenda: str = ""    # rótulo publicado junto do código (TRU: "Subsídio / Provento", no portal do TCE-RS)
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
            if nome.startswith("coluna "):
                return "beneficios"  # CSV antigo: coluna 4; o salário base era o bruto menos ela
            return _classify_credito(nome)  # XLSX: reserva de normalize_data (VENCIMENTO EFETIVO CARGO = base)
        if estado == ESTADO_TRU:
            return _classify_credito(rubrica.legenda or nome)  # reserva de ContrachequeTRU: palavras do rótulo
        return ""


class LevantamentoRubricas:
    """Lê os dados brutos de cada tribunal e agrega as rubricas."""

    # Mesmos campos de crédito de normalize_data._parse_rs (inclui vantagens_retroativas).
    CAMPOS_RS = {**{campo: CREDITO for campo in _CREDITOS_RS + _FORA_DO_LIQUIDO_RS}, "descontos_legais": DESCONTO}
    # Totais publicados nas exportações de MG (os componentes vêm de LeitorExportacoesMG).
    TOTAIS_MG = {"bruto": "TOTAL VENCIMENTOS", "descontos": "DESCONTOS TOTAIS", "liquido": "RENDIMENTO LIQUIDO"}

    def __init__(self, entrada=BASE_DIR, pasta_mg=PASTA_MG):
        self.entrada = Path(entrada)
        self.pasta_mg = Path(pasta_mg)
        self.rubricas = {}
        self.ilegiveis = []   # JSON que não abriu (ex.: coletor ainda gravando o arquivo)
        # ordem dos campos publicada pelo TCE-PR, por natureza funcional -> competência mais recente
        self.leiautes_pr = defaultdict(dict)

    def _registrar(self, estado, tipo, nome, valor, competencia, campo="", grupo="", legenda=""):
        nome = " ".join(str(nome).split())
        if not nome:
            return
        chave = (estado, tipo, nome)
        if chave not in self.rubricas:
            self.rubricas[chave] = Rubrica(estado, tipo, nome, campo=campo, grupo=grupo)
        rubrica = self.rubricas[chave]
        if legenda and not rubrica.legenda:
            rubrica.legenda = " ".join(str(legenda).split())
        rubrica.registrar(valor, competencia)

    def _registrar_tru(self, codigo, valor, competencia, rotulo=""):
        """Rubrica do Contracheque Único: nacional, uma linha por código com estado = "TRU"."""
        tipo = DESCONTO if ContrachequeTRU.eh_desconto(codigo) else CREDITO
        self._registrar(ESTADO_TRU, tipo, codigo, abs(valor), competencia, legenda=rotulo)

    def _registros(self, pasta, padrao):
        for arquivo in sorted((self.entrada / pasta).glob(padrao)):
            try:
                registros = json.loads(arquivo.read_text(encoding="utf-8"))
            except json.JSONDecodeError as erro:
                # Com coletores em andamento, o arquivo do mês corrente pode estar pela metade: é pulado e
                # listado no fim, em vez de interromper o levantamento inteiro.
                self.ilegiveis.append(f"{arquivo}: {erro}")
                continue
            yield from (registros if isinstance(registros, list) else [registros])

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
            if estado == "SP":
                # Tabelas complementares: créditos que a normalização soma ao bruto, com o mesmo nome.
                for verba in r.get("verbas_tabelas_complementares") or []:
                    self._registrar("SP", CREDITO, verba.get("descricao") or verba.get("tabela") or "",
                                    abs(_parse_brl(verba.get("valor"))), competencia)

    def ler_por_posicao(self, estado, pasta, padrao, chave_valores, chave_competencia):
        for r in self._registros(pasta, padrao):
            self._ler_por_posicao_registro(estado, r, chave_valores, chave_competencia)

    def _ler_por_posicao_registro(self, estado, r, chave_valores, chave_competencia):
        valores = r.get(chave_valores) or {}
        competencia = self._competencia(r.get(chave_competencia))
        grupo, sufixo = "", ""
        if estado == "PR":
            # No PR o mesmo campo tem conteúdo diferente por natureza (ex.: "Vantagens Fixas [1]" é
            # vencimento para efetivos e subsídio para membros), então a natureza integra a rubrica.
            # Rótulo pelo código, como em normalize_data: a coleta final grava natureza_descricao "Efetivo",
            # a anterior "Efetivos"; o dicionário e os rótulos já feitos usam "Efetivos".
            grupo = r.get("natureza") or ""
            sufixo = f" — {_natureza_pr(r)}"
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
            if r.get("formato_contracheque") == "TRU" and r.get("rubricas_tru"):
                # Mesmo critério de normalize_data._parse_rs: com rubricas TRU, os campos antigos não são lidos.
                for codigo, valor, rotulo in ContrachequeTRU.de_rubricas_rs(r["rubricas_tru"]).rubricas:
                    self._registrar_tru(codigo, valor, competencia, rotulo)
                continue
            for campo, tipo in self.CAMPOS_RS.items():
                if campo in r:
                    self._registrar("RS", tipo, campo, abs(_parse_brl(r[campo])), competencia)
            if not any(_parse_brl(r.get(c)) for c in _CREDITOS_RS) and _parse_brl(r.get("liquido")):
                # Folha sem nenhum crédito publicado (RPM, MENSAL COMPL PODERES): crédito não detalhado na
                # normalização, igual a líquido + descontos.
                valor = _parse_brl(r.get("liquido")) + abs(_parse_brl(r.get("descontos_legais")))
                self._registrar("RS", CREDITO, _RS_SO_LIQUIDO, abs(valor), competencia)

    def ler_rj(self):
        """RHSys: categorias do `remuneracao` por posição (como no portal antigo) e, desde 09/2026, o TRU dos membros."""
        for r in self._registros("Dados_RJ_RHSys", "tce_rj_*.json"):
            if r.get("formato_contracheque") == "TRU":
                competencia = self._competencia(r.get("mes_ano"))
                for codigo, valor, rotulo in ContrachequeTRU.de_rubricas("RJ", r.get("rubricas_tru") or []).rubricas:
                    self._registrar_tru(codigo, valor, competencia, rotulo)
                continue
            self._ler_por_posicao_registro("RJ", r, "remuneracao", "mes_ano")

    def ler_mg(self):
        """Exportações XLSX pelo leitor da normalização: os mesmos nomes de rubrica que ela consulta no dicionário."""
        leitor = LeitorExportacoesMG(self.pasta_mg)
        for _, registros in leitor(self.pasta_mg):
            for r in registros:
                competencia = f"{r['ano']}-{r['mes']:02d}"
                if r["formato"] == "TRU":
                    for codigo, valor, rotulo in r["contracheque"].rubricas:
                        self._registrar_tru(codigo, valor, competencia, rotulo)
                    continue
                for nome, valor in r["creditos"]:
                    self._registrar("MG", CREDITO, nome, abs(valor), competencia)
                for nome, valor in r["descontos_rubricas"]:
                    self._registrar("MG", DESCONTO, nome, abs(valor), competencia)
                for campo, nome in self.TOTAIS_MG.items():
                    self._registrar("MG", TOTAL, nome, abs(r[campo]), competencia)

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
        self.ler_rj()
        self.ler_por_posicao("PR", "Dados_PR", "tce_pr_*.json", "financeiro", "periodo_folha")
        self.ler_rs()
        self.ler_mg()
        return list(self.rubricas.values())


def legendas_pr(entrada=BASE_DIR):
    """Notas explicativas do TCE-PR: {natureza: {"[n]": texto}}, cada natureza com a sua numeração."""
    arquivo = Path(entrada) / "Dados_PR" / "legendas.json"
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

    AUSENTE = "ausente na coleta"

    def __init__(self, pasta, indices_pr=None, entrada=BASE_DIR):
        pasta = Path(pasta)
        self.csv = pasta / f"{NOME_SAIDA}.csv"
        self.xlsx = pasta / f"{NOME_SAIDA}.xlsx"
        self.indices_pr = indices_pr or {}
        self.entrada = entrada

    @staticmethod
    def chave_rotulo(estado, rubrica):
        # Sem o tipo: uma correção do tipo (ex.: imposto de renda do RJ, antes marcado como crédito)
        # não pode descartar o rótulo já feito para a mesma rubrica.
        return (str(estado), " ".join(str(rubrica).split()))

    def linhas_existentes(self):
        """Linhas completas da planilha atual, se houver, pela chave estado + rubrica (a primeira, se repetir)."""
        if not self.xlsx.exists():
            return {}
        wb = load_workbook(self.xlsx, read_only=True)
        try:
            linhas = wb["Rotular"].iter_rows(values_only=True)
            cabecalho = list(next(linhas))
            existentes = {}
            for linha in linhas:
                registro = {c: v for c, v in zip(cabecalho, linha) if c}
                if not registro.get("rubrica"):
                    continue
                chave = self.chave_rotulo(registro.get("estado"), registro["rubrica"])
                existentes.setdefault(chave, registro)
            return existentes
        finally:
            wb.close()

    def rotulos_existentes(self):
        """Rótulos já feitos e o conjunto de rubricas da planilha atual, pela chave estado + rubrica."""
        existentes = self.linhas_existentes()
        rotulos = {}
        for chave, registro in existentes.items():
            valores = {c: (registro.get(c) or "") for c in self.ROTULOS if c in registro}
            if any(valores.values()):
                rotulos[chave] = valores
        return rotulos, set(existentes)

    def linhas_ausentes(self, existentes, atuais):
        """
        Linhas da planilha anterior cuja rubrica não aparece na coleta lida: mantidas como estavam (valores,
        rótulos e classe da regra atual), com nova = "ausente na coleta". Remover uma delas da planilha é decisão
        de quem rotula, não efeito colateral de trocar a pasta de entrada.
        """
        saida = []
        for chave, registro in existentes.items():
            if chave in atuais:
                continue
            linha = {c: ("" if registro.get(c) is None else registro.get(c)) for c, _ in self.COLUNAS
                     if c != "prioridade"}
            linha["nova"] = self.AUSENTE
            saida.append(linha)
        return sorted(saida, key=lambda l: -int(l.get("ocorrencias") or 0))

    def linhas(self, rubricas, rotulos, chaves_anteriores):
        notas = legendas_pr(self.entrada)
        saida = []
        for r in sorted(rubricas, key=lambda x: -x.ocorrencias):
            legenda = r.legenda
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
        existentes = self.linhas_existentes()
        rotulos, chaves_anteriores = self.rotulos_existentes()
        linhas = self.linhas(rubricas, rotulos, chaves_anteriores)
        atuais = {self.chave_rotulo(l["estado"], l["rubrica"]) for l in linhas}
        # Rubricas que sumiram da coleta lida continuam na planilha (com os rótulos), no fim da lista.
        ausentes = self.linhas_ausentes(existentes, atuais)
        linhas += ausentes
        self.gravar_csv(linhas)
        self.gravar_xlsx(linhas)
        preservados = sum(1 for chave in rotulos if chave in atuais)
        return linhas, preservados, ausentes


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Levanta as rubricas dos dados brutos e grava a planilha de rotulação.")
    parser.add_argument("--entrada", type=Path, default=BASE_DIR,
                        help="pasta com Dados_<UF>/ (padrão: Scrapers; coleta final: Scrapers/coleta_final)")
    parser.add_argument("--pasta-mg", type=Path, default=PASTA_MG, help="exportações XLSX do TCE-MG")
    parser.add_argument("--saida", type=Path, default=SAIDA_DIR,
                        help="pasta da planilha; os rótulos preservados vêm do .xlsx que já está nela")
    args = parser.parse_args(argv)
    args.saida.mkdir(parents=True, exist_ok=True)

    levantamento = LevantamentoRubricas(args.entrada, args.pasta_mg)
    rubricas = levantamento.executar()
    planilha = PlanilhaRotulacao(args.saida, levantamento.indices_pr(), args.entrada)
    linhas, preservados, ausentes = planilha.gerar(rubricas)
    por_estado = defaultdict(int)
    por_tipo = defaultdict(int)
    for linha in linhas:
        por_estado[linha["estado"]] += 1
        por_tipo[linha["tipo"]] += 1
    novas = sum(1 for l in linhas if l["nova"] == "sim")
    rotulados_ausentes = sum(1 for l in ausentes if l.get("categoria"))
    print(f"{len(linhas)} rubricas | rótulos preservados: {preservados + rotulados_ausentes} "
          f"({rotulados_ausentes} em rubricas ausentes da coleta) | novas: {novas} | ausentes na coleta: {len(ausentes)}")
    print("por tribunal:", dict(sorted(por_estado.items())))
    print("por tipo:", dict(por_tipo))
    for linha in ausentes:
        print(f"  ausente na coleta (mantida): {linha['estado']} | {linha['rubrica']} | {linha.get('categoria') or '-'}")
    for erro in levantamento.ilegiveis:
        print(f"  [AVISO] arquivo ilegível, pulado: {erro}")
    print(f"-> {planilha.xlsx}")


if __name__ == "__main__":
    main()
