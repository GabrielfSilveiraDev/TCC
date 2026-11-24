"""
validar_amostra.py — Validação amostral dos dados normalizados contra as fontes originais (objetivo h do TCC 2).

Sorteia, com semente fixa, uma amostra estratificada por tribunal e ano a partir de
Dados_Normalizados/remuneracoes_<uf>.json (somente leitura) e, para cada item, consulta de novo a fonte
original (portal ou API do tribunal; em MG, o próprio CSV publicado) e compara bruto, descontos e líquido
com tolerância de R$ 1,00. Quando a fonte publica um total, ele é preferido à soma das rubricas, de modo que
a comparação mede o pipeline inteiro (coleta + normalização) contra o número que o tribunal divulga.

Tamanho da amostra (statsmodels), calculado em PlanoAmostral:
  1. Estimativa global de uma proporção com IC 95% e margem de ±5 p.p., no pior caso p = 0,5:
     n = 385 (samplesize_confint_proportion).
  2. Por tribunal, critério de zero falhas: o menor n tal que, sem nenhuma divergência, o limite superior
     unilateral de 95% (Clopper-Pearson) da taxa de divergência fique abaixo de 5%: n = 59.
  O plano usa max(⌈385 / 7⌉, 59) = 59 por tribunal (413 no total), atendendo aos dois critérios.
  Dentro de cada tribunal, a amostra é repartida entre os anos proporcionalmente ao número de folhas
  (maiores restos, ao menos uma por ano).

Cada item recebe um status: concorda, diverge, nao_localizado (a fonte não devolve aquela folha) ou
fonte_indisponivel (o portal não permite a consulta individual); divergências trazem a diferença de
rubricas entre o JSON bruto da coleta (Scrapers/Dados_<UF>) e a fonte hoje, para explicar a causa.

TCE-SP: desde a coleta final, as tabelas complementares (indenizações, licença compensatória, ATS, PAE, PVTAC,
GECJAO) entram no bruto normalizado, mas o portal publica o Total Líquido só da tabela principal. Por isso o
SP é comparado com bruto e líquido normalizados menos valor_tabelas_complementares (rastro gravado por
normalize_data.py); a coluna ajuste_complementares_sp do CSV mostra quanto foi subtraído.

TCE-MG: a fonte são as exportações XLSX do portal (Scrapers/Dados_MG_exportacoes), lidas pelo mesmo
normalize_data.LeitorExportacoesMG da normalização (mesma regra do tipo de folha); só as competências
sorteadas são abertas.

Uso:
    python validar_amostra.py
    python validar_amostra.py --estados SP,RS --por-tribunal 3     # rodada curta de teste
    python validar_amostra.py --normalizados <pasta dos JSON normalizados> --entrada Scrapers/coleta_final
        [--pasta-mg Scrapers/Dados_MG_exportacoes] --saida <csv> --saida-resumo <csv>
--normalizados (padrão Dados_Normalizados) é só lido; --entrada (padrão Scrapers) é onde ficam os JSON brutos
Dados_<UF>/ usados para explicar divergências, como em normalize_data.py.
Gera:
    TCC Textos/Validacao amostral TCC2.csv           (um item por linha)
    TCC Textos/Validacao amostral - resumo TCC2.csv  (concordância por tribunal, com IC de Wilson)
"""

import argparse
import csv
import json
import math
import re
import sys
import time
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import urllib3
from bs4 import BeautifulSoup
from statsmodels.stats.proportion import proportion_confint, samplesize_confint_proportion

BASE_DIR = Path(__file__).parent
NORMALIZADOS = BASE_DIR / "Dados_Normalizados"
SCRAPERS = BASE_DIR / "Scrapers"
PASTA_MG = SCRAPERS / "Dados_MG_exportacoes"
TEXTOS_DIR = BASE_DIR.parent / "TCC Textos"
SAIDA = TEXTOS_DIR / "Validacao amostral TCC2.csv"
SAIDA_RESUMO = TEXTOS_DIR / "Validacao amostral - resumo TCC2.csv"

ESTADOS = ("ES", "MG", "PR", "RJ", "RS", "SC", "SP")
SEMENTE = 20261109
TOLERANCIA = 1.00
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"


# ----------------------------------------------------------------------
# Plano amostral
# ----------------------------------------------------------------------

class PlanoAmostral:
    """Tamanho da amostra justificado estatisticamente (ver docstring do módulo)."""

    def __init__(self, n_estratos: int = len(ESTADOS), margem: float = 0.05, confianca: float = 0.95,
                 taxa_maxima: float = 0.05):
        self.n_estratos = n_estratos
        self.margem = margem
        self.confianca = confianca
        self.taxa_maxima = taxa_maxima

    @property
    def n_global(self) -> int:
        """IC bilateral de 95% com meia-largura `margem` para p = 0,5 (pior caso)."""
        return math.ceil(samplesize_confint_proportion(0.5, self.margem, alpha=1 - self.confianca))

    @property
    def n_zero_falhas(self) -> int:
        """Menor n cujo limite superior unilateral (Clopper-Pearson) com 0 falhas fica ≤ taxa_maxima."""
        alpha_bilateral = 2 * (1 - self.confianca)   # IC bilateral 90% = limite unilateral de 95%
        n = 1
        while proportion_confint(0, n, alpha=alpha_bilateral, method="beta")[1] > self.taxa_maxima:
            n += 1
        return n

    @property
    def n_por_tribunal(self) -> int:
        return max(math.ceil(self.n_global / self.n_estratos), self.n_zero_falhas)

    def justificativa(self) -> str:
        return (f"n global (IC {self.confianca:.0%}, ±{self.margem:.0%}, p=0,5) = {self.n_global}; "
                f"n por tribunal com zero falhas para limite superior ≤ {self.taxa_maxima:.0%} = {self.n_zero_falhas}; "
                f"adotado max(⌈{self.n_global}/{self.n_estratos}⌉, {self.n_zero_falhas}) = {self.n_por_tribunal} por tribunal")


@dataclass
class PastasValidacao:
    """De onde ler: JSON normalizados (amostra), JSON brutos da coleta (rubricas armazenadas) e XLSX de MG."""
    normalizados: Path = NORMALIZADOS
    entrada: Path = SCRAPERS
    pasta_mg: Path = PASTA_MG


class AmostraEstratificada:
    """Sorteio estratificado por ano dentro de cada tribunal, reprodutível pela semente."""

    # valor_tabelas_complementares só existe no SP a partir da coleta final; ausente = 0.
    COLUNAS = ["estado", "matricula", "nome", "situacao", "ano", "mes", "folha", "folha_origem",
               "salario_bruto", "descontos", "salario_liquido", "valor_tabelas_complementares"]

    def __init__(self, semente: int = SEMENTE, normalizados: Path = NORMALIZADOS):
        self.semente = semente
        self.normalizados = normalizados
        self.populacao: dict[str, int] = {}

    def _carregar(self, estado: str) -> pd.DataFrame:
        with open(self.normalizados / f"remuneracoes_{estado.lower()}.json", encoding="utf-8") as f:
            df = pd.DataFrame(json.load(f), columns=self.COLUNAS)
        df["valor_tabelas_complementares"] = df["valor_tabelas_complementares"].fillna(0.0)
        # Ordenar pelo conteúdo torna o sorteio independente da ordem em que a normalização gravou o arquivo.
        return df.sort_values(["ano", "mes", "matricula", "folha"], kind="stable").reset_index(drop=True)

    @staticmethod
    def _alocar(contagem: pd.Series, n: int) -> dict:
        """Partilha proporcional por maiores restos, com ao menos um item por ano quando n permitir."""
        minimo = 1 if n >= len(contagem) else 0
        cotas = contagem / contagem.sum() * (n - minimo * len(contagem))
        alocacao = {ano: minimo + int(c) for ano, c in cotas.items()}
        sobra = n - sum(alocacao.values())
        for ano in (cotas - cotas.astype(int)).sort_values(ascending=False).index[:sobra]:
            alocacao[ano] += 1
        return {ano: min(k, int(contagem[ano])) for ano, k in alocacao.items()}

    def sortear(self, estado: str, n: int) -> pd.DataFrame:
        df = self._carregar(estado)
        self.populacao[estado] = len(df)
        alocacao = self._alocar(df["ano"].value_counts().sort_index(), n)
        partes = [df[df["ano"] == ano].sample(n=k, random_state=self.semente) for ano, k in alocacao.items() if k]
        return pd.concat(partes).sort_values(["ano", "mes", "matricula"]).reset_index(drop=True)


# ----------------------------------------------------------------------
# Fontes
# ----------------------------------------------------------------------

class FonteIndisponivel(Exception):
    """O portal não permite consultar este item individualmente (limitação documentada)."""


class NaoLocalizado(Exception):
    """A fonte respondeu, mas não devolve esta folha para esta matrícula e competência."""


@dataclass
class ValoresFonte:
    bruto: float
    descontos: float
    liquido: float
    referencia: str
    rubricas: dict = field(default_factory=dict)   # rubricas como publicadas hoje, para comparar com a coleta


def valor_br(texto) -> float:
    """'R$ 1.234,56', '-1.234,56', 'R$ -5.449,86' ou número → float."""
    if texto is None:
        return 0.0
    if isinstance(texto, (int, float)):
        return float(texto)
    t = re.sub(r"[R$\s\xa0]", "", str(texto))
    negativo = t.startswith("-")
    t = t.lstrip("-").replace(".", "").replace(",", ".")
    try:
        return -float(t) if negativo else float(t)
    except ValueError:
        return 0.0


def sem_acento(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()


class Fonte(ABC):
    """Consulta individual a uma fonte original. Subclasses implementam `consultar` e `armazenado`."""

    estado: str
    pausa_segundos = 0.5
    limitacao = ""   # o que a consulta individual não cobre neste portal

    def __init__(self, pastas: PastasValidacao | None = None):
        self.pastas = pastas or PastasValidacao()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT

    def comparavel(self, item) -> dict:
        """Valores normalizados na mesma base do total publicado pela fonte (bruto, descontos, líquido)."""
        return {"bruto": float(item.salario_bruto), "descontos": float(item.descontos),
                "liquido": float(item.salario_liquido)}

    def _requisitar(self, metodo, url, tentativas=4, **kwargs):
        for tentativa in range(1, tentativas + 1):
            try:
                resposta = self.session.request(metodo, url, timeout=120, **kwargs)
            except requests.exceptions.RequestException:
                if tentativa == tentativas:
                    raise
                time.sleep(15 * tentativa)
                continue
            time.sleep(self.pausa_segundos)
            if resposta.status_code in (403, 429, 502, 503, 504) and tentativa < tentativas:
                time.sleep(60 * tentativa)
                continue
            resposta.raise_for_status()
            return resposta

    @abstractmethod
    def consultar(self, item) -> ValoresFonte:
        ...

    def armazenado(self, item) -> dict:
        """Rubricas do JSON bruto gravado na coleta (Scrapers/Dados_<UF>), para explicar divergências."""
        return {}

    @staticmethod
    @lru_cache(maxsize=256)
    def _json_bruto(caminho: str):
        p = Path(caminho)
        if not p.exists():
            return []
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def _arquivo_bruto(self, item, prefixo):
        pasta = self.pastas.entrada / f"Dados_{self.estado}"
        return self._json_bruto(str(pasta / f"{prefixo}_{int(item.mes):02d}_{int(item.ano)}.json"))


class FonteMG(Fonte):
    """
    As exportações XLSX publicadas pelo TCE-MG são a própria fonte: TOTAL VENCIMENTOS, DESCONTOS TOTAIS e
    RENDIMENTO LIQUIDO de cada linha (no arquivo de autoridades, TotalBruto, Descontos e TotalLiquido). A
    leitura e o tipo de folha vêm de normalize_data.LeitorExportacoesMG, para casar com a chave "TIPO n".
    """

    estado = "MG"
    limitacao = ("Sem consulta individual on-line: as exportações XLSX baixadas (Scrapers/Dados_MG_exportacoes) "
                 "são a fonte. No Contracheque Único (membros, desde 08/2026) o TotalBruto exclui as indenizatórias.")

    def __init__(self, pastas: PastasValidacao | None = None):
        super().__init__(pastas)
        from normalize_data import LeitorExportacoesMG   # import tardio: só a validação de MG precisa dele
        self.leitor = LeitorExportacoesMG(self.pastas.pasta_mg)
        self._planilhas = {(ano, mes): caminho for ano, mes, caminho in self.leitor.competencias()}
        self._cache: dict[tuple, dict] = {}

    def _linhas(self, ano: int, mes: int) -> dict:
        if (ano, mes) not in self._cache:
            caminho = self._planilhas.get((ano, mes))
            registros = self.leitor.ler_competencia(ano, mes, caminho) if caminho else []
            self._cache[(ano, mes)] = {(r["matricula"], f"TIPO {r['tipo']}"): r for r in registros}
        return self._cache[(ano, mes)]

    def consultar(self, item):
        r = self._linhas(int(item.ano), int(item.mes)).get((str(item.matricula), item.folha))
        if r is None:
            raise NaoLocalizado("linha não encontrada na exportação XLSX")
        if r["formato"] == "TRU":
            publicados = r["publicados"]
            rubricas = {codigo: valor for codigo, valor, _ in r["contracheque"].rubricas if valor}
            return ValoresFonte(publicados["bruto"], publicados["descontos"], publicados["liquido"],
                                f"{r['arquivo']} (Contracheque Único)", rubricas)
        rubricas = {nome: valor for nome, valor in r["creditos"] + r["descontos_rubricas"] if valor}
        return ValoresFonte(r["bruto"], r["descontos"], r["liquido"], r["arquivo"], rubricas)


class FontePR(Fonte):
    """API JSON pública do TCE-PR; Total Bruto, Descontos Obrigatórios + Redutor e Valor Líquido publicados."""

    estado = "PR"
    URL_API = "https://www.tce.pr.gov.br/proxy/remuneracoes/api/remuneracoes"
    RE_VALOR = re.compile(r"^(-)?\s*R\$\s*([\d.]+,\d{2})$")
    EPOCA_EXCEL = datetime(1899, 12, 30)

    def __init__(self, pastas: PastasValidacao | None = None):
        super().__init__(pastas)
        self.session.headers.update({"Accept": "application/json",
                                     "Referer": "https://www.tce.pr.gov.br/transparencia-do-tce-pr/pessoal/remuneracao.htm"})
        self._cache = {}

    def _valor(self, texto):
        texto = str(texto or "").strip()
        m = self.RE_VALOR.match(texto)
        if m:
            numero = float(m.group(2).replace(".", "").replace(",", "."))
            return -numero if m.group(1) else numero
        if re.match(r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$", texto):   # valor serializado como data do Excel
            dias = (datetime.strptime(texto, "%d/%m/%Y %H:%M:%S") - self.EPOCA_EXCEL).total_seconds() / 86400
            return 0.0 if texto == "31/12/1899 00:00:00" else round(dias, 2)
        return 0.0

    def _itens(self, periodo, natureza):
        if (periodo, natureza) not in self._cache:
            itens, pagina = [], 1
            while True:
                # O servidor decodifica mesAno duas vezes: o rótulo legível vai codificado uma vez aqui e outra pelo
                # requests, como no coletor (ScraperPR._mes_ano); senão o "+" de "+ Suplementar" chega como espaço.
                corpo = self._requisitar("GET", self.URL_API, params={"limit": 500, "page": pagina, "ordered": "true",
                                                                      "mesAno": quote(periodo, safe=""),
                                                                      "natureza": natureza}).json()
                lote = corpo.get("data") or []
                itens.extend(lote)
                if not lote or len(itens) >= corpo.get("dataCount", 0):
                    break
                pagina += 1
            self._cache[(periodo, natureza)] = itens
        return self._cache[(periodo, natureza)]

    def consultar(self, item):
        natureza = item.folha.split(" | ")[-1]
        candidatos = [i for i in self._itens(item.folha_origem, natureza) if str(i.get("matricula")).strip() == str(item.matricula)]
        if not candidatos:
            raise NaoLocalizado(f"matrícula ausente em {item.folha_origem} / {natureza}")
        fin = {c["titulo"].strip(): self._valor(c.get("valor")) for c in candidatos[0].get("detalhesGrid") or []}
        pega = lambda trecho: next((v for k, v in fin.items() if trecho in k.lower()), None)
        # Até 2025 o líquido saía como "Valor Bruto (-Desc Obrig)"; a partir de 2026, "Valor Líquido".
        bruto = pega("total bruto")
        liquido = pega("valor líquido")
        liquido = pega("valor bruto (-desc") if liquido is None else liquido
        if bruto is None or liquido is None:
            raise NaoLocalizado("Total Bruto ou Valor Líquido ausente no grid")
        # Descontos com o sinal publicado (redutor positivo é devolução), como na normalização; a devolução que supera
        # os descontos vira crédito lá, e por isso soma-se ao bruto publicado aqui. O líquido é sempre o publicado.
        descontos = -sum(v for k, v in fin.items() if "descontos obrig" in k.lower() or "redutor constitucional" in k.lower())
        if descontos < 0:
            bruto, descontos = bruto - descontos, 0.0
        return ValoresFonte(bruto, descontos, liquido, f"API mesAno={item.folha_origem} natureza={natureza}", fin)

    def armazenado(self, item):
        natureza = item.folha.split(" | ")[-1]
        for r in self._arquivo_bruto(item, "tce_pr"):
            if r.get("periodo_folha") == item.folha_origem and r.get("natureza") == natureza and str(r.get("matricula")) == str(item.matricula):
                return {k: (v or 0.0) for k, v in r["financeiro"].items()}
        return {}


class FonteSP(Fonte):
    """Tabela do TCE-SP filtrada por nome, mês, ano, situação e identificação."""

    estado = "SP"
    URL = "https://www.tce.sp.gov.br/transparencia-tcesp/gestao-pessoas/remuneracao/tabela"
    limitacao = "O seletor de anos do portal só oferece 2021 em diante."
    PROVENTOS = {5: "Vencimentos", 6: "Vantagens Pessoais", 7: "Outras Verbas", 11: "Eventuais", 12: "Abono Permanencia",
                 13: "Auxilios", 14: "1/3 Ferias", 16: "13 Salario", 17: "13 Abono"}
    DESCONTOS = {8: "Redutor", 10: "Descontos Legais", 15: "Desconto Ferias", 18: "Desconto 13"}

    @property
    @lru_cache(maxsize=1)
    def mapa_anos(self):
        sopa = BeautifulSoup(self._requisitar("GET", self.URL).text, "html.parser")
        return {int(o.get_text(strip=True)): o["value"] for o in sopa.find("select", {"name": "vencimentos_ano"}).find_all("option")}

    def comparavel(self, item) -> dict:
        """
        O Total Líquido do portal não inclui as tabelas complementares, que a normalização soma ao bruto e ao
        líquido; subtraí-las põe os dois lados na mesma base (líquido publicado = salario_liquido − complementares).
        """
        valores = super().comparavel(item)
        complementares = float(getattr(item, "valor_tabelas_complementares", 0.0) or 0.0)
        return {**valores, "bruto": valores["bruto"] - complementares, "liquido": valores["liquido"] - complementares}

    def consultar(self, item):
        ano_id = self.mapa_anos.get(int(item.ano))
        if ano_id is None:
            raise FonteIndisponivel(f"ano {item.ano} fora do seletor do portal")
        # Tenta as duas situações (ativos e inativos): a busca é por nome, e a situação gravada na amostra pode
        # ser de outra competência ou de uma coleta anterior (antes de nov/2026, todo INATIVO saía "Ativo").
        for situacao, identificacao in [(s, i) for s in (1, 2) for i in (1, 2, 3)]:
            parametros = {"vencimentos_ano": ano_id, "Mes": int(item.mes), "Situacao": situacao,
                          "Nome": item.nome.upper(), "Identificacao": identificacao, "page": 0}
            resposta = self._requisitar("GET", self.URL, params=parametros)
            for tr in BeautifulSoup(resposta.text, "html.parser").select("div.table-responsive table tbody tr"):
                td = [c.get_text(strip=True) for c in tr.find_all("td")]
                if len(td) >= 22 and td[2] == str(item.matricula):
                    rubricas = {n: valor_br(td[i]) for i, n in {**self.PROVENTOS, **self.DESCONTOS}.items() if valor_br(td[i])}
                    liquido = valor_br(td[19])
                    descontos = abs(sum(valor_br(td[i]) for i in self.DESCONTOS))
                    rubricas["salario_liquido"] = liquido
                    return ValoresFonte(liquido + descontos, descontos, liquido, resposta.url, rubricas)
        raise NaoLocalizado("matrícula não encontrada pela busca por nome")

    def armazenado(self, item):
        for r in self._arquivo_bruto(item, "tce_sp"):
            if r.get("matricula") == str(item.matricula):
                rubricas = {p["descricao"]: valor_br(p["valor"]) for p in r["proventos"] + r["descontos"]}
                rubricas["salario_liquido"] = valor_br(r["salario_liquido"])
                return rubricas
        return {}


class FonteSC(Fonte):
    """Contracheque externo do TCE-SC: lista filtrada por nome + detalhe JSON da folha."""

    estado = "SC"
    URL_LISTA = "https://servicos.tcesc.tc.br/contracheque_externo/index.php"
    URL_DETALHE = "https://servicos.tcesc.tc.br/contracheque_externo/folha-individual.php"
    CATEGORIAS = {"ATIVO": "1,3,6,8,9,11,13,16,17,19", "INATIVO": "2,4,10,15,18", "PENSIONISTA": "51,52", "ESTAGIARIO": "5,12"}
    limitacao = ("Desde nov/2026 a lista não oferece mais a folha 5 (13º); ela é consultada no detalhe pelo identificador "
                 "matrícula##mês##ano##5, como no complemento da coleta final (webscraper_sc.ComplementoFolha5).")
    # Folha que a lista deixou de mostrar, mas que o detalhe ainda devolve pelo identificador montado à mão.
    FOLHAS_FORA_DA_LISTA = {"5"}

    def __init__(self, pastas: PastasValidacao | None = None):
        super().__init__(pastas)
        self.session.headers["Referer"] = self.URL_LISTA

    def _ordem_categorias(self, situacao):
        primeiro = {"Ativo": "ATIVO", "Estagiario": "ESTAGIARIO"}.get(situacao, "INATIVO")
        return [primeiro] + [c for c in self.CATEGORIAS if c != primeiro]

    def consultar(self, item):
        numero_folha = item.folha.replace("FOLHA ", "")
        alvo = f"{item.matricula}##{int(item.mes)}##{int(item.ano)}##{numero_folha}"
        ids_da_matricula = []
        for categoria in self._ordem_categorias(item.situacao):
            carga = {"mes": f"{int(item.mes):02d}", "ano": str(int(item.ano)), "categorias_string": self.CATEGORIAS[categoria],
                     "nome": item.nome}
            corpo = BeautifulSoup(self._requisitar("POST", self.URL_LISTA, data=carga).text, "html.parser").find("tbody", id="tabelaFolhasBody")
            ids = [tr.get("data-id-servidor") for tr in corpo.find_all("tr")] if corpo else []
            ids_da_matricula += [i for i in ids if i.startswith(f"{item.matricula}##")]
            if alvo in ids:
                break
        else:
            if numero_folha not in self.FOLHAS_FORA_DA_LISTA:
                raise NaoLocalizado(f"folha {numero_folha} não listada" + (f" (portal lista {ids_da_matricula})" if ids_da_matricula else ""))
        try:
            d = self._requisitar("POST", self.URL_DETALHE, json={"servidorId": alvo}).json()
        except requests.exceptions.HTTPError as erro:
            # O detalhe responde 404 com {"erro": "Servidor não encontrado."} quando a folha não existe.
            if erro.response is not None and erro.response.status_code == 404:
                raise NaoLocalizado(f"folha {numero_folha} não devolvida pelo detalhe ({alvo})") from erro
            raise
        if "erro" in d:
            raise NaoLocalizado(f"folha {numero_folha} não devolvida pelo detalhe ({alvo}): {d['erro']}")
        item_ = lambda i: (i["descricao"], i["valor"]) if isinstance(i, dict) else (i[0], i[1])
        rubricas = {f"P:{k}": valor_br(v) for k, v in map(item_, d.get("proventos", []))}
        rubricas.update({f"D:{k}": valor_br(v) for k, v in map(item_, d.get("descontos", []))})
        return ValoresFonte(valor_br(d["totalProventos"]), valor_br(d["totalDescontos"]), valor_br(d["salarioLiquido"]),
                            f"servidorId={alvo}", rubricas)

    def armazenado(self, item):
        numero_folha = item.folha.replace("FOLHA ", "")
        alvo = f"{item.matricula}##{int(item.mes)}##{int(item.ano)}##{numero_folha}"
        for r in self._arquivo_bruto(item, "tce_sc"):
            if r.get("ID_Servidor_Completo") == alvo and r.get("Detalhes_Remuneracao"):
                d = r["Detalhes_Remuneracao"]
                rubricas = {f"P:{p['descricao']}": valor_br(p["valor"]) for p in d.get("proventos", [])}
                rubricas.update({f"D:{p['descricao']}": valor_br(p["valor"]) for p in d.get("descontos", [])})
                return rubricas
        return {}


class FonteES(Fonte):
    """Detalhe do servidor no módulo RH do Acesso Identificado do TCE-ES (todo o histórico em JSON)."""

    estado = "ES"
    URL = "https://acessoidentificado.tcees.tc.br/Rh/Servidores/RecuperarDados"

    def __init__(self, pastas: PastasValidacao | None = None):
        super().__init__(pastas)
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self.session.headers.update({"X-Requested-With": "XMLHttpRequest",
                                     "Referer": "https://acessoidentificado.tcees.tc.br/rh/Servidores/"})

    def consultar(self, item):
        params = {"matricula": item.matricula, "mes": int(item.mes), "ano": int(item.ano)}
        sopa = BeautifulSoup(self._requisitar("GET", self.URL, params=params, verify=False).text, "html.parser")
        rubricas, creditos, descontos, achou = {}, 0.0, 0.0, False
        for campo in sopa.find_all("input", id=re.compile(r"^conteudo-table-")):
            desconto = campo["id"].endswith("Desconto")
            for ev in json.loads(campo.get("value") or "[]"):
                if (ev.get("MesReferencia"), ev.get("AnoReferencia")) != (int(item.mes), int(item.ano)):
                    continue
                achou = True
                chave = f"{'D' if desconto else 'C'}:{ev['DescricaoEvento']}"
                rubricas[chave] = round(rubricas.get(chave, 0.0) + ev["ValorEvento"], 2)
                if desconto:
                    descontos += abs(ev["ValorEvento"])
                else:
                    creditos += ev["ValorEvento"]
        if not achou:
            raise NaoLocalizado("sem lançamentos na competência")
        return ValoresFonte(creditos, descontos, creditos - descontos, f"RecuperarDados?matricula={item.matricula}", rubricas)

    def armazenado(self, item):
        for r in self._arquivo_bruto(item, "tce_es"):
            if str(r.get("matricula")) == str(item.matricula):
                rubricas = {}
                for tipo, prefixo in (("creditos", "C"), ("descontos", "D")):
                    for ev in r["financeiro"][tipo]:
                        chave = f"{prefixo}:{ev['descricao']}"
                        rubricas[chave] = round(rubricas.get(chave, 0.0) + valor_br(ev["valor"]), 2)
                return rubricas
        return {}


class FonteRJ(Fonte):
    """
    RHSys/ADMRH do TCE-RJ (a fonte oficial do RJ desde 13/11/2026): contracheque com rubricas, pela API JSON.

    O RHSys publica o mês consolidado, e o líquido publicado conta o IR do 13º duas vezes; por isso a fonte não é
    o total publicado, e sim o contracheque de hoje separado pelas mesmas regras da normalização
    (normalize_data.ContrachequeRHSysRJ): a folha MENSAL (ou ESTAGIO) e a do 13º. A comparação mede se a coleta
    gravou o que a fonte publica hoje e se a separação se reproduz.
    """

    estado = "RJ"
    BASE = "https://tcerjtransparencia.admrh.inf.br/rhsysportaltransp/api/"
    pausa_segundos = 0.3
    limitacao = ("O líquido publicado pelo RHSys conta o IR do 13º duas vezes e deixa a coluna (14) de fora; a fonte "
                 "é o contracheque de hoje, recomposto pelas rubricas. Membros desde 09/2026 (TRU) fora da amostra.")
    LIQUIDO_PUBLICADO = "vlrendimentoliquido"

    def __init__(self, pastas: PastasValidacao | None = None):
        super().__init__(pastas)
        self._aberta = False

    def _get(self, caminho, **params):
        for _ in range(3):
            if not self._aberta:
                self._requisitar("GET", self.BASE + "tracking/check-config")   # abre a sessão (cookie)
                self._aberta = True
            resposta = self.session.get(self.BASE + caminho, params=params, timeout=120)
            time.sleep(self.pausa_segundos)
            if resposta.status_code == 440:   # sessão expirada
                self._aberta = False
                continue
            resposta.raise_for_status()
            return resposta.json()
        raise FonteIndisponivel("sessão do RHSys expirada três vezes")

    @staticmethod
    def _folha(rubricas, folha):
        """Créditos e descontos da folha pedida (MENSAL/ESTAGIO ou 13º), pela regra da normalização."""
        from normalize_data import ContrachequeRHSysRJ
        folhas = ContrachequeRHSysRJ(rubricas).folhas()
        nome = ContrachequeRHSysRJ.DECIMO if folha == ContrachequeRHSysRJ.DECIMO else ContrachequeRHSysRJ.MES
        return folhas.get(nome)

    def consultar(self, item):
        if "TRU" in str(item.folha_origem):
            raise FonteIndisponivel("Contracheque Único (TRU) dos membros: fora do recorte desta fonte")
        referencia = f"{int(item.ano)}-{int(item.mes):02d}-01T03:00:00Z[UTC]"
        dados = (self._get("relacaoservidores/folha", matricula=int(item.matricula), referencia=referencia)
                 .get("dados") or {})
        rubricas = [{"conta": r["conta"], "descricao": r["descricao"], "sinal": r["sinal"], "valor": r["valor"],
                     "coluna": r["colunaMviewRemuneracao"]}
                    for r in dados.get("detalhesValorColuna") or []
                    if r.get("colunaMviewRemuneracao") != self.LIQUIDO_PUBLICADO]
        if not rubricas:
            raise NaoLocalizado("contracheque sem rubricas para a matrícula e a competência")
        folha = self._folha(rubricas, item.folha)
        if folha is None:
            raise NaoLocalizado(f"a fonte não tem hoje a folha {item.folha} nesta competência")
        bruto, descontos = sum(folha["creditos"].values()), sum(folha["descontos"].values())
        return ValoresFonte(bruto, descontos, bruto - descontos,
                            f"relacaoservidores/folha?matricula={int(item.matricula)}&referencia={referencia[:7]}",
                            {**folha["creditos"], **folha["descontos"]})

    def armazenado(self, item):
        rotulo = f"{int(item.mes):02d} - {int(item.ano)}"
        for r in self._arquivo_bruto(item, "tce_rj"):
            if r.get("matricula") == str(item.matricula) and r.get("mes_ano") == rotulo and r.get("rubricas"):
                folha = self._folha(r["rubricas"], item.folha) or {"creditos": {}, "descontos": {}}
                return {**folha["creditos"], **folha["descontos"]}
        return {}

    def _arquivo_bruto(self, item, prefixo):
        pasta = self.pastas.entrada / "Dados_RJ_RHSys"
        return self._json_bruto(str(pasta / f"{prefixo}_{int(item.mes):02d}_{int(item.ano)}.json"))


class FonteRS(Fonte):
    """
    Informações Funcionais do TCE-RS (APEX 10202): detalhe com matrícula, período e folha na URL.

    Desde a coleta final há várias folhas por competência (101 e 201 MENSAL, 156 RETROATIVOS-PODERES, 114 13o
    PAGAMENTO...), e o portal exibe a primeira por padrão; por isso a folha é pedida pelo código (P<n>_FOLHA) e
    conferida na página. Os valores da página de hoje passam pela mesma normalização (normalize_data._parse_rs:
    vantagens retroativas, terço já contido no bruto, folhas que só publicam o líquido), e a comparação mede se
    a coleta gravou o que o portal publica hoje.
    """

    estado = "RS"
    pausa_segundos = 1.0
    BASE = "https://portal.tce.rs.gov.br/aplicprod/"
    PAGINAS_DETALHE = (14, 15, 16, 10, 12, 13)   # efetivos, CCs, adidos, conselheiros, substitutos, MPC
    CAMPOS = {"Remuneração Total Bruta": "remuneracao_bruta", "Parcelas Indenizatórias": "parcelas_indenizatorias",
              "Abono de Permanência": "abono_permanencia", "Terço Constitucional de Férias": "terco_ferias",
              "Gratificação Natalina": "gratificacao_natalina", "Vantagens Retroativas": "vantagens_retroativas",
              "Descontos Legais": "descontos_legais", "Total Líquido Após Descontos Legais": "liquido",
              "Total de Diárias Pagas": "total_diarias_pagas",
              "Total de indenização por Veiculo Particular": "total_indenizacao_veiculo_particular"}
    limitacao = ("O app 10200 usado na coleta antiga foi desativado; a consulta usa o app 10202, folha a folha. "
                 "Membros e pensionistas no Contracheque Único Nacional (08–10/2026) ficam fora desta amostra.")

    @staticmethod
    def _codigo_folha(item):
        codigo = str(item.folha).split(" ", 1)[0]
        return codigo if codigo.isdigit() else None

    def consultar(self, item):
        from normalize_data import _parse_rs
        from registro_descartes import RegistroDescartes
        codigo = self._codigo_folha(item)
        if codigo is None or str(item.matricula).startswith("PENS-"):
            raise FonteIndisponivel("Contracheque Único (TRU) ou pensão: fora do recorte desta fonte")
        periodo = f"{int(item.ano)}{int(item.mes):02d}"
        for pagina in self.PAGINAS_DETALHE:
            itens = {f"P{pagina}_MATRICULA": str(item.matricula), f"P{pagina}_PERIODO": periodo,
                     f"P{pagina}_FOLHA": codigo}
            url = f"{self.BASE}f?p=10202:{pagina}:::NO:RP,{pagina}:{','.join(itens)}:{','.join(itens.values())}"
            sopa = BeautifulSoup(self._requisitar("GET", url).text, "html.parser")
            pares = {dt.get_text(" ", strip=True): (dt.find_next_sibling("dd").get_text(" ", strip=True)
                                                    if dt.find_next_sibling("dd") else "")
                     for dt in sopa.select("dl dt")}
            if not any(rotulo in pares for rotulo in self.CAMPOS):
                continue
            eco = sopa.find(id=f"P{pagina}_PERIODO_TXT")
            if not eco or eco.get("value") != f"{int(item.mes):02d}/{int(item.ano)}":
                raise NaoLocalizado(f"portal devolveu o período {eco.get('value') if eco else None}")
            select = sopa.find("select", id=f"P{pagina}_FOLHA")
            marcada = select.find("option", selected=True) if select else None
            exibida = marcada.get("value") if marcada else None
            if select and exibida != codigo:
                raise NaoLocalizado(f"portal exibiu a folha {exibida}, e não a {codigo}")
            da_pagina = {campo: pares[rotulo] for rotulo, campo in self.CAMPOS.items() if rotulo in pares}
            rotulo_folha = str(item.folha).split(" ", 1)[1] if " " in str(item.folha) else ""
            registro = {"mes_ano": f"{int(item.mes):02d}/{int(item.ano)}", "matricula": str(item.matricula),
                        "folha": rotulo_folha, "codigo_folha": codigo, **da_pagina}
            rec = _parse_rs([registro], RegistroDescartes("validacao", pasta=Path("nao_gravado")))[0]
            return ValoresFonte(rec["salario_bruto"], rec["descontos"], rec["salario_liquido"],
                                url.replace(self.BASE, ""), {c: valor_br(v) for c, v in da_pagina.items()})
        raise NaoLocalizado("matrícula sem detalhe financeiro em nenhuma categoria")

    def armazenado(self, item):
        mes_ano = f"{int(item.mes):02d}/{int(item.ano)}"
        codigo = self._codigo_folha(item)
        for r in self._arquivo_bruto(item, "tce_rs"):
            if (str(r.get("matricula")) == str(item.matricula) and r.get("mes_ano") == mes_ano
                    and str(r.get("codigo_folha")) == str(codigo)):
                return {c: valor_br(r.get(c)) for c in self.CAMPOS.values() if r.get(c) is not None}
        return {}


FONTES = {f.estado: f for f in (FonteES, FonteMG, FontePR, FonteRJ, FonteRS, FonteSC, FonteSP)}


# ----------------------------------------------------------------------
# Comparação e execução
# ----------------------------------------------------------------------

class Comparador:
    """Compara normalizado x fonte e explica divergências pela diferença de rubricas."""

    CAMPOS = (("bruto", "salario_bruto"), ("descontos", "descontos"), ("liquido", "salario_liquido"))

    @staticmethod
    def diferenca_rubricas(antes: dict, depois: dict) -> str:
        partes = []
        for chave in sorted(set(antes) | set(depois)):
            a, d = antes.get(chave), depois.get(chave)
            if a is None and d:
                partes.append(f"+{chave} {d:.2f}")
            elif d is None and a:
                partes.append(f"-{chave} {a:.2f}")
            elif a is not None and d is not None and abs(a - d) > 0.005:
                partes.append(f"~{chave} {a:.2f}->{d:.2f}")
        return "; ".join(partes)

    def comparar(self, item, valores: ValoresFonte, armazenado: dict, normalizado: dict | None = None) -> dict:
        """normalizado: valores na base da fonte (Fonte.comparavel); sem ele, os do JSON normalizado."""
        normalizado = normalizado or {nome: float(getattr(item, coluna)) for nome, coluna in self.CAMPOS}
        difs = {nome: round(getattr(valores, nome) - normalizado[nome], 2) for nome, _ in self.CAMPOS}
        divergentes = [n for n, d in difs.items() if abs(d) > TOLERANCIA]
        diferenca = self.diferenca_rubricas(armazenado, valores.rubricas) if (divergentes and armazenado) else ""
        return {"status": "diverge" if divergentes else "concorda", "campos_divergentes": ",".join(divergentes),
                "ajuste_complementares_sp": round(float(item.salario_bruto) - normalizado["bruto"], 2) or "",
                "dif_bruto": difs["bruto"], "dif_descontos": difs["descontos"], "dif_liquido": difs["liquido"],
                "bruto_fonte": round(valores.bruto, 2), "descontos_fonte": round(valores.descontos, 2),
                "liquido_fonte": round(valores.liquido, 2), "referencia": valores.referencia,
                "diferenca_rubricas": diferenca, "causa": self.causa(item, divergentes, diferenca, armazenado)}

    @staticmethod
    def causa(item, divergentes, diferenca, armazenado) -> str:
        if not divergentes:
            return ""
        if item.estado == "MG" and "Contracheque" in str(item.folha_origem) and "bruto" in divergentes:
            return "Contracheque Único do TCE-MG: o TotalBruto publicado exclui as indenizatórias (faixa 2NNN)"
        if item.estado == "MG" and divergentes == ["liquido"]:
            return "normalização recalcula o líquido (bruto − descontos); a exportação publica outro líquido"
        if diferenca:
            texto = sem_acento(diferenca)
            if "diaria" in texto:
                return "fonte republicada: passou a incluir diárias como crédito indenizatório"
            return "fonte republicada com rubricas diferentes das coletadas"
        if armazenado:
            return "rubricas iguais às coletadas: regra de derivação da normalização difere do total publicado"
        return "sem JSON bruto para comparar rubricas"


class ValidacaoAmostral:
    """Executa o plano: sorteia, consulta cada fonte, compara e grava o CSV e o resumo por tribunal."""

    COLUNAS_SAIDA = ["estado", "ano", "mes", "matricula", "folha", "status", "campos_divergentes",
                     "bruto_normalizado", "descontos_normalizado", "liquido_normalizado", "ajuste_complementares_sp",
                     "bruto_fonte", "descontos_fonte", "liquido_fonte", "dif_bruto", "dif_descontos", "dif_liquido",
                     "causa", "diferenca_rubricas", "referencia", "consultado_em"]

    def __init__(self, estados, por_tribunal=None, pastas: PastasValidacao | None = None):
        self.plano = PlanoAmostral()
        self.estados = estados
        self.n = por_tribunal or self.plano.n_por_tribunal
        self.pastas = pastas or PastasValidacao()
        self.amostra = AmostraEstratificada(normalizados=self.pastas.normalizados)
        self.comparador = Comparador()
        self.resultados: list[dict] = []

    def _validar_item(self, fonte: Fonte, item) -> dict:
        base = {"estado": item.estado, "ano": int(item.ano), "mes": int(item.mes), "matricula": item.matricula,
                "folha": item.folha, "bruto_normalizado": item.salario_bruto, "descontos_normalizado": item.descontos,
                "liquido_normalizado": item.salario_liquido, "consultado_em": datetime.now().isoformat(timespec="seconds")}
        try:
            valores = fonte.consultar(item)
        except FonteIndisponivel as e:
            return {**base, "status": "fonte_indisponivel", "causa": str(e)}
        except NaoLocalizado as e:
            return {**base, "status": "nao_localizado", "causa": str(e)}
        except Exception as e:  # erro de rede ou resposta inesperada: registrado, não interrompe a amostra
            return {**base, "status": "erro_consulta", "causa": f"{type(e).__name__}: {e}"[:300]}
        return {**base, **self.comparador.comparar(item, valores, fonte.armazenado(item), fonte.comparavel(item))}

    def executar(self):
        print(self.plano.justificativa())
        for estado in self.estados:
            amostra = self.amostra.sortear(estado, self.n)
            fonte = FONTES[estado](self.pastas)
            print(f"\n-- {estado}: {len(amostra)} itens de {self.amostra.populacao[estado]:,} folhas --")
            for numero, item in enumerate(amostra.itertuples(index=False), start=1):
                resultado = self._validar_item(fonte, item)
                self.resultados.append(resultado)
                print(f"  [{numero:>2}/{len(amostra)}] {item.ano}-{int(item.mes):02d} {item.matricula:<10} "
                      f"{resultado['status']:<18} {resultado.get('campos_divergentes', '') or ''} {resultado.get('causa', '')[:90]}")

    def resumo(self) -> list[dict]:
        linhas, df = [], pd.DataFrame(self.resultados)
        pesos = {e: self.amostra.populacao[e] for e in self.estados}
        for estado in self.estados:
            r = df[df["estado"] == estado]
            verificaveis = r[r["status"].isin(["concorda", "diverge", "nao_localizado"])]
            concordam = int((verificaveis["status"] == "concorda").sum())
            n = len(verificaveis)
            li, ls = proportion_confint(concordam, n, alpha=0.05, method="wilson") if n else (float("nan"),) * 2
            linhas.append({
                "estado": estado, "populacao_folhas": pesos[estado], "amostra": len(r), "verificaveis": n,
                "concorda": concordam, "diverge": int((r["status"] == "diverge").sum()),
                "nao_localizado": int((r["status"] == "nao_localizado").sum()),
                "fonte_indisponivel": int((r["status"] == "fonte_indisponivel").sum()),
                "erro_consulta": int((r["status"] == "erro_consulta").sum()),
                "concordancia": round(concordam / n, 4) if n else None,
                "ic95_inferior": round(li, 4) if n else None, "ic95_superior": round(ls, 4) if n else None,
                "causas": " | ".join(f"{c} ({q})" for c, q in r.loc[r["status"] != "concorda", "causa"].value_counts().items()),
                "limitacao_do_portal": FONTES[estado].limitacao,
            })
        validos = [l for l in linhas if l["verificaveis"]]
        if validos:
            total = sum(pesos[l["estado"]] for l in validos)
            ponderada = sum(l["concordancia"] * pesos[l["estado"]] for l in validos) / total
            linhas.append({"estado": "TOTAL (ponderado pela população)", "populacao_folhas": total,
                           "amostra": sum(l["amostra"] for l in linhas), "verificaveis": sum(l["verificaveis"] for l in validos),
                           "concorda": sum(l["concorda"] for l in validos), "concordancia": round(ponderada, 4),
                           "causas": self.plano.justificativa()})
        return linhas

    def gravar(self, saida: Path, saida_resumo: Path):
        saida.parent.mkdir(parents=True, exist_ok=True)
        with open(saida, "w", encoding="utf-8-sig", newline="") as f:
            escritor = csv.DictWriter(f, fieldnames=self.COLUNAS_SAIDA, delimiter=";", extrasaction="ignore")
            escritor.writeheader()
            escritor.writerows(self.resultados)
        resumo = self.resumo()
        with open(saida_resumo, "w", encoding="utf-8-sig", newline="") as f:
            escritor = csv.DictWriter(f, fieldnames=list(resumo[0]), delimiter=";")
            escritor.writeheader()
            escritor.writerows(resumo)
        print(f"\nResultados: {saida}\nResumo:     {saida_resumo}")
        for linha in resumo:
            print(f"  {linha['estado']:<34} concordância {linha.get('concordancia')}  "
                  f"(IC95% {linha.get('ic95_inferior')}–{linha.get('ic95_superior')})  "
                  f"verificáveis {linha.get('verificaveis')}/{linha.get('amostra')}")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    parser = argparse.ArgumentParser(description="Validação amostral contra as fontes originais (objetivo h).")
    parser.add_argument("--estados", default=",".join(ESTADOS), help="Ex.: SP,RS (padrão: todos).")
    parser.add_argument("--por-tribunal", type=int, help="Sobrepõe o n calculado (só para rodadas de teste).")
    parser.add_argument("--normalizados", type=Path, default=NORMALIZADOS,
                        help="pasta com remuneracoes_<uf>.json (só lida; padrão: Dados_Normalizados)")
    parser.add_argument("--entrada", type=Path, default=SCRAPERS,
                        help="pasta com Dados_<UF>/ brutos, para explicar divergências (padrão: Scrapers; "
                             "coleta final: Scrapers/coleta_final)")
    parser.add_argument("--pasta-mg", type=Path, default=PASTA_MG, help="exportações XLSX do TCE-MG")
    parser.add_argument("--saida", type=Path, default=SAIDA)
    parser.add_argument("--saida-resumo", type=Path, default=SAIDA_RESUMO)
    args = parser.parse_args()
    validacao = ValidacaoAmostral([e.strip().upper() for e in args.estados.split(",")], args.por_tribunal,
                                  PastasValidacao(args.normalizados, args.entrada, args.pasta_mg))
    validacao.executar()
    validacao.gravar(args.saida, args.saida_resumo)


if __name__ == "__main__":
    main()
