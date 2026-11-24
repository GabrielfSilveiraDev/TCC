"""
normalize_data.py — Normalização dos dados brutos de cada estado para o schema canônico.

Grão: uma linha por servidor × competência × folha. Tribunais que publicam uma única folha
consolidada por mês recebem folha = 'UNICA'.

Saída por registro:
    estado, matricula, nome, cargo, lotacao, situacao, mes, ano,
    folha, tipo_folha, folha_origem,
    salario_base, beneficios, descontos, salario_bruto, salario_liquido

Regra comum a todos os tribunais: salario_bruto = salario_base + beneficios = soma de todos os créditos
publicados (inclusive as indenizatórias), e salario_liquido = bruto − descontos quando a fonte não publica
o líquido. A divisão entre salário-base e benefícios segue o dicionário de rubricas
(referencia/dicionario_rubricas.csv, objetivo c do TCC 2) em todos os tribunais; rubrica fora do
dicionário cai numa regra de reserva, gera o aviso rubrica_fora_do_dicionario e entra na lista de rubricas
novas (rubricas_fora_do_dicionario.csv), que é a entrada da próxima rodada do LLM.

Formatos atendidos (coleta final, nov/2026):
    MG  exportações XLSX do portal (Scrapers/Dados_MG_exportacoes): 21 colunas, cada componente do bruto é
        tratado como uma rubrica; membros desde 08/2026 no arquivo de autoridades, no Contracheque Único (TRU).
    RS  várias folhas por competência (codigo_folha), inativos sem abono/terço, pensionistas PENS-…,
        membros e pensionistas no Contracheque Único (TRU) desde 08/2026; terço já contido no bruto, folhas que
        só publicam o líquido e diárias de adidos e cedidos.
    RJ  RHSys/ADMRH (Dados_RJ_RHSys): mês e 13º em folhas separadas pelas rubricas, estagiários em folha própria,
        pensão alimentícia e voluntários descartados, membros no Contracheque Único (TRU) desde 09/2026. O portal
        antigo (Dados_RJ) é a fonte alternativa RJ_PORTAL_ANTIGO, gravada à parte (--fontes-alternativas).
    SC  folha 5 (13º) reconsultada ou preservada da coleta anterior (origem_coleta).
    PR  registros que a API retirou (Membros de 2026.08), preservados da coleta anterior (origem_coleta).
    SP  tabelas complementares (indenizações, licença compensatória, ATS, PAE, PVTAC, GECJAO) somadas ao bruto.
    ES  natureza de cada lançamento (crédito remuneratório/indenizatório) usada na regra de reserva.

Descartes e avisos (sem matrícula, competência inválida, fora do recorte, duplicatas,
conflitos de chave, divergências aritméticas, rubricas fora do dicionário) são gravados em
<pasta de logs>/normalizacao_*.jsonl.

Uso:
    python normalize_data.py                                   # Scrapers/ → Dados_Normalizados/
    python normalize_data.py --entrada Scrapers/coleta_final --saida <pasta> [--estados ES PR MG]
        [--pasta-mg Scrapers/Dados_MG_exportacoes] [--pasta-logs logs] [--fontes-alternativas RJ_PORTAL_ANTIGO]
Com --entrada diferente do padrão, --saida é obrigatório (Dados_Normalizados/ só é escrito se pedido).
Gera, na pasta de saída:
    remuneracoes_<estado>.json, remuneracoes_consolidado.json (só quando os 7 estados são processados)
    rubricas_fora_do_dicionario.csv
"""

import argparse
import glob
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from dicionario_rubricas import ESTADO_TRU, DicionarioRubricas
from registro_descartes import LOG_DIR, RegistroDescartes
from Scrapers.consolidar_mg import ConsolidadorMG

RAIZ       = Path(__file__).parent
BASE_DIR   = RAIZ / "Scrapers"
OUTPUT_DIR = RAIZ / "Dados_Normalizados"
PASTA_MG   = BASE_DIR / "Dados_MG_exportacoes"

# Recorte temporal do trabalho: exercícios a partir de 2020 (TCC 1, Seção 4.1).
ANO_INICIAL = 2020
# Diferença aceita entre soma de componentes e totais publicados (arredondamento da fonte).
TOLERANCIA = 1.00

CAMPOS_VALOR = ("salario_base", "beneficios", "descontos")

FOLHA_UNICA = {"folha": "UNICA", "tipo_folha": "UNICA", "folha_origem": None}


def _parse_brl(value) -> float:
    """Converte qualquer representação monetária em float."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    text = re.sub(r"R\$\s*", "", text)
    text = text.replace(" ", "").replace("\xa0", "")
    negative = text.startswith("-")
    text = text.lstrip("-").replace(".", "").replace(",", ".")
    try:
        result = float(text)
        return -result if negative else result
    except ValueError:
        return 0.0


class SituacaoFuncional:
    """
    Vocabulário comum da situação funcional: Ativo, Inativo/Aposentado, Pensionista, Exonerado, Estagiario e
    Desconhecido (fonte que não publica a situação). Valor publicado fora dessas regras segue em Title Case,
    para que um valor novo apareça na contagem em vez de ser escondido numa categoria errada.

    Pensionista é categoria própria: o pensionista não é o servidor que se aposentou, e sim o beneficiário da
    pensão deixada por ele (RS: matrículas PENS-…). Exonerado (TCE-ES) é a situação ATUAL do vínculo publicada
    pelo portal, não a da competência: o servidor recebia como ativo nos meses anteriores à exoneração.

    TCE-PR: a fonte não publica situação, e sim a natureza funcional da folha. Efetivos, Cargos Comissionados,
    Membros e Assessoria Militar são vínculos em atividade, logo Ativo; Aposentados é Inativo/Aposentado.
    A natureza continua no identificador da folha ("ORDINARIA | Membros"), de onde levantar_cargos.py a lê.
    """

    # A ordem importa: "inativo" contém "ativo", e "Aposentado/Pensionista" deve ser lido antes de "pensionista".
    REGRAS = (
        (("aposentado/pensionista",), "Inativo/Aposentado"),
        (("pensionista",), "Pensionista"),
        (("inativo", "reformado", "aposentado"), "Inativo/Aposentado"),
        (("exonerad",), "Exonerado"),
        (("ativo", "active"), "Ativo"),
    )
    NATUREZAS_ATIVAS_PR = {"efetivos", "efetivo", "cargos comissionados", "cargo comissao", "membros",
                           "assessoria militar"}

    @classmethod
    def normalizar(cls, publicado) -> str:
        if not publicado or not str(publicado).strip():
            return "Desconhecido"
        texto = str(publicado).strip().lower()
        if texto in cls.NATUREZAS_ATIVAS_PR:
            return "Ativo"
        for chaves, categoria in cls.REGRAS:
            if any(k in texto for k in chaves):
                return categoria
        return str(publicado).strip().title()


def _normalize_situacao(raw: str) -> str:
    return SituacaoFuncional.normalizar(raw)


def _mes_ano_to_int(mes_ano: str):
    """'01/2024' → (1, 2024). Retorna (0, 0) se inválido."""
    try:
        parts = mes_ano.strip().split("/")
        return int(parts[0]), int(parts[1])
    except Exception:
        return 0, 0


def _competencia(mes, ano) -> str:
    """Rótulo AAAA-MM usado na lista de rubricas novas (mesmo formato da planilha de rotulação)."""
    try:
        return f"{int(ano)}-{int(mes):02d}"
    except (TypeError, ValueError):
        return ""


_KEYWORDS_SALARIO = re.compile(
    r"vencimento|subsid|salari|ordenado|remuneracao|remuneração|piso|"
    r"cargo em comiss[aã]o|cargo efetivo|tabela vencimento",
    re.IGNORECASE,
)

def _classify_credito(descricao: str) -> str:
    if _KEYWORDS_SALARIO.search(str(descricao)):
        return "salario_base"
    return "beneficios"


# Regra por palavras-chave do TCC 1: agora só a reserva para rubricas que ainda não estão no dicionário.
_DICIONARIO = DicionarioRubricas()
_PR_BASE = ("vantagens fixas", "vantagens pessoais", "cargo em comiss")


def _eh_salario_base(estado: str, descricao: str, registro: RegistroDescartes, reserva=None,
                     valor: float | None = None, competencia: str = "", legenda: str = "") -> bool:
    reserva = reserva or (lambda d: _classify_credito(d) == "salario_base")
    return _DICIONARIO.eh_salario_base(estado, descricao, reserva, registro,
                                       valor=valor, competencia=competencia, legenda=legenda)


def _conferir_desconto(estado: str, descricao: str, registro: RegistroDescartes,
                       valor: float | None = None, competencia: str = "") -> None:
    _DICIONARIO.conferir_desconto(estado, descricao, registro, valor=valor, competencia=competencia)


def _separar_creditos(estado: str, creditos, registro: RegistroDescartes, competencia: str, reserva=None):
    """
    Soma os créditos [(rubrica, valor)] em (salário-base, benefícios) pelo dicionário. A soma dos dois é sempre
    a soma de todos os créditos: o dicionário só decide de que lado cada um fica.
    """
    base = beneficios = 0.0
    for rubrica, valor in creditos:
        if _eh_salario_base(estado, rubrica, registro, reserva, valor=valor, competencia=competencia):
            base += valor
        else:
            beneficios += valor
    return base, beneficios


# ---------------------------------------------------------------------------------------------------------
# Contracheque Único Nacional (Res. CNJ nº 681/2026) — MG e RS desde 08/2026
# ---------------------------------------------------------------------------------------------------------

class ContrachequeTRU:
    """
    Um contracheque no formato da Tabela Remuneratória Unificada: rubricas TRU-NNNN, cuja faixa numérica dá o
    grupo (IN CN nº 35/2026, Anexo I, item 2): 1NNN remuneratórias, 2NNN indenizatórias, 3NNN retroativos e
    acessórios, 8NNN transitórias e 9NNN deduções. A faixa 4NNN ("Verbas Compensatórias") aparece no portal do
    TCE-RS, mas não na IN. Todo código fora de 9NNN é crédito.

    Por que o bruto é a soma dos créditos e não o "TotalBruto" publicado: no TCE-MG, o TotalBruto soma só a
    faixa 1NNN e deixa de fora as indenizatórias, enquanto o TOTAL VENCIMENTOS do arquivo dos servidores (e o
    bruto de todos os outros tribunais) as inclui. Somar todos os créditos mantém a série comparável antes e
    depois de 08/2026 e entre tribunais; a diferença em relação ao total publicado vira aviso.

    Classes das rubricas: dicionário com estado = "TRU" (as rubricas são nacionais). Código fora do
    dicionário cai na regra por palavras-chave aplicada ao rótulo e entra na lista de rubricas novas.
    """

    def __init__(self, estado: str, rubricas: list[tuple[str, float, str]]):
        self.estado = estado
        self.rubricas = [(codigo.strip().upper(), valor, rotulo) for codigo, valor, rotulo in rubricas]

    @classmethod
    def de_planilha_mg(cls, linha: dict) -> "ContrachequeTRU":
        """Colunas TRU-xxxx do arquivo de autoridades do TCE-MG (texto com vírgula decimal)."""
        return cls("MG", [(str(k), _parse_brl(v), "") for k, v in linha.items()
                          if str(k).upper().startswith("TRU-") and v not in (None, "")])

    @classmethod
    def de_rubricas(cls, estado: str, rubricas: list[dict]) -> "ContrachequeTRU":
        """Lista rubricas_tru gravada pelos coletores do TCE-RS e do RHSys do TCE-RJ (código, rótulo, valor)."""
        return cls(estado, [(r.get("codigo") or "", _parse_brl(r.get("valor")), r.get("rubrica") or "")
                            for r in rubricas if r.get("codigo")])

    @classmethod
    def de_rubricas_rs(cls, rubricas: list[dict]) -> "ContrachequeTRU":
        return cls.de_rubricas("RS", rubricas)

    @staticmethod
    def eh_desconto(codigo: str) -> bool:
        return codigo.startswith("TRU-9")

    def eh_devolucao(self, codigo: str, valor: float) -> bool:
        """
        Dedução negativa: no TCE-RS, "Abate Teto" (TRU-9001) negativo, devolução de abate-teto retido antes (8
        rubricas em 08–10/2026, até −24.442,08). O total de descontos publicado é a soma com sinal e chega a sair
        negativo, o que o banco não aceita (CHK_fato_descontos) nem faz sentido como desconto. Pelo efeito no líquido,
        é um valor pago: entra como crédito (benefício). O líquido não muda; o bruto e os descontos sobem no mesmo
        valor. Mesma regra, com o sinal trocado, das devoluções em coluna de crédito do RHSys do TCE-RJ.
        """
        return self.eh_desconto(codigo) and valor < 0

    @property
    def creditos(self) -> float:
        return sum(abs(v) if self.eh_devolucao(c, v) else v for c, v, _ in self.rubricas
                   if not self.eh_desconto(c) or self.eh_devolucao(c, v))

    @property
    def descontos(self) -> float:
        return sum(v for c, v, _ in self.rubricas if self.eh_desconto(c) and not self.eh_devolucao(c, v))

    def separar(self, registro: RegistroDescartes, competencia: str) -> tuple[float, float, float]:
        """(salário-base, benefícios, descontos)."""
        base = beneficios = descontos = 0.0
        for codigo, valor, rotulo in self.rubricas:
            if self.eh_devolucao(codigo, valor):
                beneficios += -valor
                continue
            if self.eh_desconto(codigo):
                descontos += valor
                if valor:
                    _DICIONARIO.conferir_desconto(ESTADO_TRU, codigo, registro, valor=valor,
                                                  competencia=competencia, legenda=rotulo)
                continue
            if not valor:
                continue  # rubrica publicada zerada: não muda nada e não precisa de classificação
            reserva = lambda _c, r=rotulo: _classify_credito(r) == "salario_base"
            if _DICIONARIO.eh_salario_base(ESTADO_TRU, codigo, reserva, registro, valor=valor,
                                           competencia=competencia, legenda=rotulo):
                base += valor
            else:
                beneficios += valor
        return base, beneficios, descontos


def _registro_tru(estado: str, chave: dict, contracheque: ContrachequeTRU, publicados: dict,
                  registro: RegistroDescartes, competencia: str) -> dict:
    """Valores de um contracheque TRU, com as conferências contra os totais publicados."""
    base, beneficios, descontos = contracheque.separar(registro, competencia)
    bruto = base + beneficios
    # Devoluções (deduções negativas) entram como crédito; nas conferências, voltam para o lado publicado.
    devolucoes = sum(-v for c, v, _ in contracheque.rubricas if contracheque.eh_devolucao(c, v))
    if devolucoes:
        registro.aviso(estado, "tru_desconto_negativo_tratado_como_credito",
                       {**chave, "devolucoes": round(devolucoes, 2)})
    total_bruto, total_desc, total_liq = (publicados.get(k) for k in ("bruto", "descontos", "liquido"))
    if total_bruto is not None and abs(total_bruto - (bruto - devolucoes)) > TOLERANCIA:
        # Esperado no TCE-MG e no RHSys do TCE-RJ: o TotalBruto exclui as indenizatórias (faixa 2NNN).
        registro.aviso(estado, "tru_total_bruto_difere_da_soma_dos_creditos",
                       {**chave, "total_bruto_publicado": total_bruto, "soma_creditos": round(bruto, 2)})
    if total_desc is not None and abs(total_desc - (descontos - devolucoes)) > TOLERANCIA:
        registro.aviso(estado, "tru_descontos_divergem_das_rubricas_9xxx",
                       {**chave, "descontos_publicados": total_desc, "soma_9xxx": round(descontos, 2)})
    if total_liq is not None and total_bruto is not None:
        # Líquido publicado + créditos fora do TotalBruto deve fechar com bruto − descontos.
        esperado = total_liq + (bruto - devolucoes - total_bruto)
        if abs(esperado - (bruto - descontos)) > TOLERANCIA:
            registro.aviso(estado, "tru_liquido_diverge", {**chave, "liquido_publicado": total_liq,
                                                          "bruto_menos_descontos": round(bruto - descontos, 2)})
    return {"salario_base": round(base, 2), "beneficios": round(beneficios, 2), "descontos": round(descontos, 2),
            "salario_bruto": round(bruto, 2), "salario_liquido": round(bruto - descontos, 2)}


# ---------------------------------------------------------------------------------------------------------
# Parsers por tribunal
# ---------------------------------------------------------------------------------------------------------

class CargoES:
    """
    O TCE-ES publica, no campo do cargo, o cargo efetivo (caixa mista) e a função ou comissão (MAIÚSCULAS),
    separados por 84 espaços: 'Auditor De Controle Externo' + 84 espaços + 'FUNÇÃO GRATIFICADA FG1'. Desde
    a coleta final o coletor colapsa os espaços, e a fronteira só sobrevive na mudança de caixa. Restaurar o
    separador antigo mantém as descrições iguais às do banco e às de referencia/cargos_padronizados.csv, e
    o levantar_cargos.DecompositorCargo volta a separar a função (ele divide em 5+ espaços).

    A função precisa ter uma palavra de 3+ maiúsculas, para não cortar "Assessor De Nível Superior I" nem
    "Desenvolvedor Web C#". Conferido em 11/11/2026 nas 43.093 matrículas × competências comuns às duas
    coletas: a descrição reconstruída é igual à antiga em todas, salvo 525 em que a fonte mudou a função
    (sempre o mesmo servidor em todos os meses, porque o ES publica o cargo atual).
    """

    SEPARADOR = " " * 84
    _MINUSCULAS = "a-zß-öø-ÿ"
    _FUNCAO = re.compile(rf"^(.*[{_MINUSCULAS}].*?) ([^{_MINUSCULAS}]*[A-ZÀ-ÖØ-Þ]{{3}}[^{_MINUSCULAS}]*)$")

    @classmethod
    def normalizar(cls, publicado) -> str:
        texto = " ".join((publicado or "").split())  # aceita os dois formatos (84 espaços ou colapsado)
        m = cls._FUNCAO.match(texto)
        if m:
            texto = f"{m.group(1)}{cls.SEPARADOR}{m.group(2)}"
        return texto.title()


def _parse_es(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        financeiro = r.get("financeiro", {})
        creditos   = financeiro.get("creditos", [])
        descontos  = financeiro.get("descontos", [])

        mes = r.get("mes") or _mes_ano_to_int(r.get("mes_ano", ""))[0]
        ano = r.get("ano") or _mes_ano_to_int(r.get("mes_ano", ""))[1]
        comp = _competencia(mes, ano)

        # Desde a coleta final, cada lançamento traz a natureza publicada pelo portal. Ela só entra na regra de
        # reserva: um crédito indenizatório (diárias, auxílio-saúde) nunca é salário-base.
        sal_base = beneficios = 0.0
        for c in creditos:
            valor = _parse_brl(c.get("valor"))
            indenizatorio = c.get("natureza") == "CreditoIndenizatorio"
            reserva = (lambda d, ind=indenizatorio: not ind and _classify_credito(d) == "salario_base")
            if _eh_salario_base("ES", c.get("descricao", ""), registro, reserva, valor=valor, competencia=comp):
                sal_base += valor
            else:
                beneficios += valor
        for d in descontos:
            _conferir_desconto("ES", d.get("descricao", ""), registro, _parse_brl(d.get("valor")), comp)
        total_desc = sum(abs(_parse_brl(d["valor"])) for d in descontos)

        bruto   = sal_base + beneficios
        liquido = bruto - total_desc

        out.append({
            "estado": "ES",
            "matricula": str(r.get("matricula", "") or ""),
            "nome": (r.get("nome") or "").strip().title(),
            "cargo": CargoES.normalizar(r.get("cargo")),
            "lotacao": (r.get("lotacao") or "").strip(),
            "situacao": _normalize_situacao(r.get("situacao", "")),
            "mes": mes, "ano": ano,
            **FOLHA_UNICA,
            "salario_base": round(sal_base, 2),
            "beneficios": round(beneficios, 2),
            "descontos": round(total_desc, 2),
            "salario_bruto": round(bruto, 2),
            "salario_liquido": round(liquido, 2),
        })
    return out


# SP: as tabelas complementares do portal (Indenizações e PAI, Licença Compensatória, ATS, PAE, PVTAC e GECJAO)
# ficam FORA do Total Líquido da tabela principal. Somá-las ao bruto segue a regra comum (bruto = todos os
# créditos); com False, o SP volta ao bruto só da tabela principal (comparável com a coleta anterior).
# Sem dupla contagem (conferido em 10/11/2026 nos 4.296 registros da coleta final que as têm): o líquido da
# tabela principal fecha sem elas em 4.286; nos 10 restantes ele também não fecharia com elas. As classes
# dessas verbas não são decididas aqui: caem em rubrica_fora_do_dicionario até o dicionário recebê-las.
INCLUIR_COMPLEMENTARES_SP = True

def _parse_sp(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        proventos  = r.get("proventos", [])
        mes, ano = _mes_ano_to_int(r.get("mes_ano", ""))
        comp = _competencia(mes, ano)

        # Usar campos pré-calculados do JSON
        # salario_liquido já considera TODOS os proventos (inclusive Auxilios, etc.)
        # total_descontos é negativo no JSON
        total_desc = abs(_parse_brl(r.get("total_descontos", 0)))
        liquido    = _parse_brl(r.get("salario_liquido", 0))
        # bruto = liquido + descontos = soma real de todos os proventos
        bruto      = round(liquido + total_desc, 2)

        # Salario_base: itens classificados como base no array de proventos
        sal_base   = sum(_parse_brl(p["valor"]) for p in proventos
                         if _eh_salario_base("SP", p.get("descricao", ""), registro,
                                             valor=_parse_brl(p["valor"]), competencia=comp))
        for d in r.get("descontos", []):
            _conferir_desconto("SP", d.get("descricao", ""), registro, _parse_brl(d.get("valor")), comp)

        complementares_total = 0.0
        if INCLUIR_COMPLEMENTARES_SP:
            complementares = [(v.get("descricao") or v.get("tabela") or "", _parse_brl(v.get("valor")))
                              for v in r.get("verbas_tabelas_complementares") or []]
            base_c, benef_c = _separar_creditos("SP", complementares, registro, comp)
            complementares_total = base_c + benef_c
            sal_base += base_c
            bruto     = round(bruto + complementares_total, 2)
            liquido   = liquido + complementares_total

        beneficios = round(bruto - sal_base, 2)

        out.append({
            "estado": "SP",
            "matricula": str(r.get("matricula", "") or ""),
            "nome": (r.get("nome") or "").strip().title(),
            "cargo": (r.get("cargo") or "").strip().title(),
            "lotacao": (r.get("lotacao") or "").strip(),
            "situacao": _normalize_situacao(r.get("tipo", "")),
            "mes": mes, "ano": ano,
            **FOLHA_UNICA,
            "salario_base": round(sal_base, 2),
            "beneficios": beneficios,
            "descontos": round(total_desc, 2),
            "salario_bruto": bruto,
            "salario_liquido": round(liquido, 2),
            # Rastro para a validação amostral: o portal publica o Total Líquido sem as complementares, então
            # líquido publicado = salario_liquido − este valor. Campo extra: o load_data.py não o lê.
            "valor_tabelas_complementares": round(complementares_total, 2),
        })
    return out


# MG: exportações XLSX do portal, lidas por LeitorExportacoesMG. O tipo de folha não é publicado: dentro de
# cada matrícula e mês, a linha de maior VENCIMENTO EFETIVO recebe tipo 1 (folha mensal) e as demais 2, 3...
# (folhas complementares: 13º, férias, indenizações). Regra de ConsolidadorMG ("Notas - download MG TCC2.md").
_TIPOS_FOLHA_MG = {1: "NORMAL", 2: "COMPLEMENTAR"}


class LeitorExportacoesMG:
    """
    Lê Dados_MG_exportacoes/tce_mg_AAAA_MM.xlsx (servidores, 21 colunas) e, quando existe,
    tce_mg_AAAA_MM_autoridade.xlsx (membros desde 08/2026, no Contracheque Único). Cada competência é lida
    inteira de uma vez porque o tipo de folha depende de todas as linhas da matrícula no mês.

    Reaproveita de ConsolidadorMG (Scrapers/consolidar_mg.py) a leitura das planilhas, a conversão dos números
    e a regra do tipo de folha, para que o CSV consolidado e a normalização não divirjam.

    Por que não o CSV de 10 colunas (Remuneracao_mg.csv): a coluna 4 dele, tratada como "benefícios", é o
    abate-teto (um desconto), e o CSV não traz os componentes do bruto, o nome nem a lotação.
    """

    CREDITOS = ConsolidadorMG.COMPONENTES_BRUTO        # cada coluna é uma "rubrica" de crédito de MG
    DESCONTOS = ConsolidadorMG.COMPONENTES_DESCONTO
    DESCRITIVOS = {"nome": "NOME", "matricula": "MATRICULA", "cargo": "CARGO", "lotacao": "NOME LOTACAO",
                   "desligamento": "DATA DO DESLIGAMENTO", "bruto": "TOTAL VENCIMENTOS",
                   "descontos": "DESCONTOS TOTAIS", "liquido": "RENDIMENTO LIQUIDO"}

    def __init__(self, pasta: Path):
        self.consolidador = ConsolidadorMG(pasta, arquivo_saida=pasta / "_nao_gravado.csv")

    def _ler_principal(self, caminho: Path, ano: int, mes: int) -> list[dict]:
        cabecalho, linhas = ConsolidadorMG._ler_planilha(caminho)
        indice = {ConsolidadorMG._sem_acento(c): i for i, c in enumerate(cabecalho)}
        rotulo = {ConsolidadorMG._sem_acento(c): " ".join(str(c).split()) for c in cabecalho}
        faltando = [c for c in list(self.DESCRITIVOS.values()) + self.CREDITOS + self.DESCONTOS if c not in indice]
        if faltando:
            raise ValueError(f"{caminho.name}: layout alterado, colunas ausentes {faltando}")
        num = ConsolidadorMG._num
        registros = []
        for linha in linhas:
            campo = {k: linha[indice[c]] for k, c in self.DESCRITIVOS.items()}
            registros.append({
                "formato": "principal", "arquivo": caminho.name, "ano": ano, "mes": mes,
                "matricula": ConsolidadorMG._matricula(campo["matricula"]) if campo["matricula"] is not None else "",
                "nome": campo["nome"], "cargo": campo["cargo"], "lotacao": campo["lotacao"],
                "creditos": [(rotulo[c], num(linha[indice[c]])) for c in self.CREDITOS],
                "descontos_rubricas": [(rotulo[c], num(linha[indice[c]])) for c in self.DESCONTOS],
                "vencimento": num(linha[indice["VENCIMENTO EFETIVO CARGO"]]),
                "bruto": num(campo["bruto"]), "descontos": num(campo["descontos"]),
                "liquido": num(campo["liquido"]),
            })
        return registros

    def _ler_autoridades(self, caminho: Path, ano: int, mes: int) -> list[dict]:
        cabecalho, linhas = ConsolidadorMG._ler_planilha(caminho)
        registros = []
        for linha in linhas:
            d = dict(zip(cabecalho, linha))
            contracheque = ContrachequeTRU.de_planilha_mg(d)
            registros.append({
                "formato": "TRU", "arquivo": caminho.name, "ano": ano, "mes": mes,
                "matricula": ConsolidadorMG._matricula(d.get("Matricula")) if d.get("Matricula") else "",
                "nome": d.get("Nome"), "cargo": d.get("Cargo"), "lotacao": d.get("Lotacao"),
                "contracheque": contracheque,
                "publicados": {"bruto": _parse_brl(d.get("TotalBruto")), "descontos": _parse_brl(d.get("Descontos")),
                               "liquido": _parse_brl(d.get("TotalLiquido"))},
                # campos usados pela regra do tipo de folha
                "vencimento": 0.0, "bruto": contracheque.creditos, "descontos": contracheque.descontos,
            })
        return registros

    def competencias(self) -> list[tuple[int, int, Path]]:
        """(ano, mês, planilha principal) de cada exportação dentro do recorte temporal."""
        # Fora do recorte nem abre a planilha (as de 2017–2019 são ~25% do tempo de leitura).
        return [(ano, mes, caminho) for ano, mes, caminho in self.consolidador.competencias() if ano >= ANO_INICIAL]

    def ler_competencia(self, ano: int, mes: int, caminho: Path) -> list[dict]:
        """Servidores e, se houver, autoridades de uma competência, já com o tipo de folha atribuído."""
        registros = self._ler_principal(caminho, ano, mes)
        autoridades = caminho.with_name(caminho.stem + "_autoridade.xlsx")
        if autoridades.exists():
            registros += self._ler_autoridades(autoridades, ano, mes)
        ConsolidadorMG._atribuir_tipos(registros)
        return registros

    def __call__(self, pasta: Path, pattern: str = ""):
        competencias = self.competencias()
        if not competencias:
            raise FileNotFoundError(f"nenhuma exportação tce_mg_AAAA_MM.xlsx em {pasta}")
        for ano, mes, caminho in competencias:
            yield caminho.name, self.ler_competencia(ano, mes, caminho)


def _situacao_mg(cargo: str, lotacao: str) -> str:
    # O portal não tem campo de situação, mas aposentados e pensionistas vêm com lotação "Aposentado/Pensionista"
    # ou "Aposentado" (ou cargo "Aposentado"). Nos demais, a situação na competência não é publicada.
    # "Aposentado/Pensionista" não separa um do outro: fica Inativo/Aposentado, como antes. Só o cargo ou a
    # lotação que digam apenas "Pensionista" vão para a categoria própria.
    texto = f"{cargo or ''} {lotacao or ''}".lower()
    if "pensionist" in texto and "aposentad" not in texto:
        return "Pensionista"
    return "Inativo/Aposentado" if ("aposentad" in texto or "pensionist" in texto) else "Desconhecido"


def _parse_mg(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        ano, mes, tipo = r["ano"], r["mes"], r["tipo"]
        comp = _competencia(mes, ano)
        chave = {"matricula": r["matricula"], "ano": ano, "mes": mes, "tipo": tipo}
        if r["formato"] == "TRU":
            valores = _registro_tru("MG", chave, r["contracheque"], r["publicados"], registro, comp)
            origem = f"{r['arquivo']} (Contracheque Único, TRU)"
        else:
            base, beneficios = _separar_creditos("MG", r["creditos"], registro, comp)
            for rubrica, valor in r["descontos_rubricas"]:
                if valor:
                    _conferir_desconto("MG", rubrica, registro, valor, comp)
            bruto, total_desc = base + beneficios, r["descontos"]
            if abs(bruto - r["bruto"]) > TOLERANCIA:
                registro.aviso("MG", "bruto_diverge_da_soma_das_parcelas",
                               {**chave, "total_vencimentos": r["bruto"], "soma_parcelas": round(bruto, 2)})
            if abs(sum(v for _, v in r["descontos_rubricas"]) - total_desc) > TOLERANCIA:
                registro.aviso("MG", "descontos_divergem_da_soma", {**chave, "descontos_totais": total_desc})
            if abs(bruto - total_desc - r["liquido"]) > TOLERANCIA:
                registro.aviso("MG", "liquido_diverge_de_bruto_menos_descontos",
                               {**chave, "bruto": bruto, "descontos": total_desc, "liquido_publicado": r["liquido"]})
            valores = {"salario_base": round(base, 2), "beneficios": round(beneficios, 2),
                       "descontos": round(total_desc, 2), "salario_bruto": round(bruto, 2),
                       "salario_liquido": round(bruto - total_desc, 2)}
            origem = f"{r['arquivo']}; tipo {tipo} pela ordem do vencimento efetivo"

        out.append({
            "estado": "MG",
            "matricula": r["matricula"],
            "nome": (r.get("nome") or "").strip().title() or None,
            "cargo": (r.get("cargo") or "").strip().title(),
            "lotacao": (r.get("lotacao") or "").strip() or None,
            "situacao": _situacao_mg(r.get("cargo"), r.get("lotacao")),
            "mes": mes, "ano": ano,
            "folha": f"TIPO {tipo}",
            "tipo_folha": _TIPOS_FOLHA_MG.get(tipo, "OUTRA"),
            "folha_origem": origem,
            **valores,
        })
    return out


# RS: rótulo da folha publicado pelo portal (app 10202) → tipo do schema (CHK_fato_tipo_folha). O mesmo rótulo
# pode ter dois códigos ("MENSAL" 101 e 201, com valores diferentes); por isso o código compõe o identificador.
#   RETROATIVOS-PODERES → SUPLEMENTAR: folha extra do mês só com diferenças retroativas, como as "Suplementar I/II"
#                         do PR (o schema não tem tipo RETROATIVO; o rótulo original fica em folha_origem);
#   13o PAGAMENTO → DECIMO_TERCEIRO; MENSAL COMPL PODERES → COMPLEMENTAR; MENSAL → NORMAL;
#   RPM (102, 106; só líquido, conselheiros e servidores) → OUTRA: o portal não explica a sigla.
_TIPOS_FOLHA_RS = (("RETROATIVO", "SUPLEMENTAR"), ("13", "DECIMO_TERCEIRO"), ("COMPL", "COMPLEMENTAR"),
                   ("MENSAL", "NORMAL"))
# Campos do formato antigo: créditos, na ordem em que entram na conferência do líquido.
_CREDITOS_RS = ("remuneracao_bruta", "parcelas_indenizatorias", "abono_permanencia", "terco_ferias",
                "gratificacao_natalina", "vantagens_retroativas")
_RS_SO_LIQUIDO = "liquido_sem_detalhamento"
# Seção "Diárias" de adidos e cedidos: publicada depois do líquido, uma vez por mês, e repetida pelo portal em
# todas as folhas da página. Entra no bruto (regra comum: todo crédito pago; decisão de 11/11/2026, como as
# diárias do ES), uma vez por matrícula e competência, na folha MENSAL de menor código.
_FORA_DO_LIQUIDO_RS = ("total_diarias_pagas", "total_indenizacao_veiculo_particular")
# Listas do portal que não são situação funcional: adidos (de outro órgão, em exercício no TCE-RS) e cedidos (do
# TCE-RS, em exercício em outro órgão) estão em atividade. A situação é a da lista de nov/2026, não a da época.
_SITUACOES_RS = {"servidores adidos": "Ativo", "servidores cedidos": "Ativo"}


def _folha_rs(r: dict) -> dict:
    codigo, rotulo = r.get("codigo_folha"), (r.get("folha") or "").strip()
    if r.get("formato_contracheque") == "TRU" and not codigo:
        # Contracheque Único: uma folha por competência (Res. CNJ nº 681/2026, art. 7º do Provimento 241).
        return {"folha": "UNICA", "tipo_folha": "UNICA", "folha_origem": "Contracheque Único (TRU)"}
    if not codigo and not rotulo:
        return FOLHA_UNICA  # formato da coleta anterior (só a primeira folha exibida pelo portal)
    tipo = next((t for chave, t in _TIPOS_FOLHA_RS if chave in rotulo.upper()), "OUTRA")
    return {"folha": f"{codigo or 'SEM CODIGO'} {rotulo or 'SEM ROTULO'}", "tipo_folha": tipo,
            "folha_origem": f"codigo_folha={codigo}; folha={rotulo}"}


def _cargo_rs(r: dict) -> str:
    if r.get("cargo"):
        return r["cargo"].strip().title()
    if r.get("cargo_instituidor"):
        return f"Pensionista ({r['cargo_instituidor'].strip().title()})"
    return ""


def _diarias_rs(records: list) -> dict:
    """
    (matrícula, competência) → (código da folha que recebe, [(campo, valor)]) das diárias e da indenização de
    veículo. Vão para a MENSAL de menor código (ou, sem MENSAL, a de menor código), porque o portal repete a seção
    "Diárias" em todas as folhas da página. O cedido aparece também na lista de efetivos, com as mesmas folhas e
    sem a seção "Diárias"; aplicar os valores pela chave, e não pelo registro, mantém as duas cópias idênticas, e
    a deduplicação fica com uma só.
    """
    destino = {}
    for r in records:
        valores = [(k, _parse_brl(r.get(k))) for k in _FORA_DO_LIQUIDO_RS if _parse_brl(r.get(k))]
        if not valores:
            continue
        chave = (r.get("matricula"), r.get("mes_ano"))
        candidato = ((r.get("folha") or "").upper() != "MENSAL", str(r.get("codigo_folha") or ""))
        if chave not in destino or candidato < destino[chave][0]:
            destino[chave] = (candidato, valores)
    return {k: (v[0][1], v[1]) for k, v in destino.items()}


def _terco_ja_no_bruto(creditos: list, descontos: float, liquido) -> bool:
    """
    Em ~375 folhas MENSAL (sobretudo de inativos) o 1/3 de férias publicado à parte já está dentro da remuneração
    bruta: o líquido publicado só fecha sem ele (ex.: 34.550,59 + 838,64 − 13.782,82 = 21.606,41, com terço de
    3.455,05). Somá-lo de novo inflaria o bruto. Só é reconhecido quando o líquido fecha sem o terço e não fecha com ele.
    """
    terco = dict(creditos).get("terco_ferias", 0.0)
    if not terco or liquido is None:
        return False
    bruto = sum(v for _, v in creditos)
    return (abs(bruto - terco - descontos - liquido) <= TOLERANCIA
            and abs(bruto - descontos - liquido) > TOLERANCIA)


def _parse_rs(records: list, registro: RegistroDescartes) -> list:
    out = []
    diarias = _diarias_rs(records)
    for r in records:
        mes, ano = _mes_ano_to_int(r.get("mes_ano", ""))
        comp = _competencia(mes, ano)
        chave = {"matricula": r.get("matricula"), "mes_ano": r.get("mes_ano"), "codigo_folha": r.get("codigo_folha")}

        if r.get("formato_contracheque") == "TRU" and r.get("rubricas_tru"):
            publicados = {k: _parse_brl(r[f"total_{k}"]) if r.get(f"total_{k}") is not None else None
                          for k in ("bruto", "descontos", "liquido")}
            valores = _registro_tru("RS", chave, ContrachequeTRU.de_rubricas_rs(r["rubricas_tru"]),
                                    publicados, registro, comp)
        else:
            # Ausente (None ou chave inexistente) = zero: a página de inativo não publica abono nem 1/3 de férias.
            creditos = [(campo, _parse_brl(r.get(campo))) for campo in _CREDITOS_RS]
            total_desc = abs(_parse_brl(r.get("descontos_legais", 0)))
            liquido_publicado = _parse_brl(r.get("liquido"))
            if not any(v for _, v in creditos) and liquido_publicado:
                # Folhas RPM (102, 106), MENSAL COMPL PODERES (131) e algumas de 13º e retroativos: o portal não
                # publica nenhum crédito, só o líquido (e, em 28 delas, os descontos). Sem esta regra o registro
                # sairia zerado (descartado como competencia_sem_valores) ou com líquido negativo, e um valor pago
                # sumiria. O crédito não detalhado é líquido + descontos publicados, para bruto − descontos fechar
                # com o líquido: o total recebido fica certo; quando os descontos não são publicados, o bruto e os
                # descontos ficam subestimados no valor (desconhecido) deles.
                creditos.append((_RS_SO_LIQUIDO, liquido_publicado + total_desc))
                registro.aviso("RS", "folha_publica_so_o_liquido", {**chave, "folha": r.get("folha"),
                                                                    "liquido_publicado": liquido_publicado,
                                                                    "descontos_publicados": total_desc})
            elif _terco_ja_no_bruto(creditos, total_desc, _parse_brl(r["liquido"]) if r.get("liquido") else None):
                terco = dict(creditos)["terco_ferias"]
                creditos = [(c, v) for c, v in creditos if c != "terco_ferias"]
                registro.aviso("RS", "terco_ferias_ja_contido_no_bruto", {**chave, "terco_ferias": terco})
            codigo_diarias, valores_diarias = diarias.get((r.get("matricula"), r.get("mes_ano")), (None, []))
            if codigo_diarias == str(r.get("codigo_folha") or ""):
                creditos += valores_diarias
            fora = sum(v for c, v in creditos if c in _FORA_DO_LIQUIDO_RS)
            falta = liquido_publicado - (sum(v for _, v in creditos) - fora - total_desc)
            if r.get("liquido") is not None and falta > TOLERANCIA:
                # O líquido publicado tem um crédito que a página não detalha: 239 folhas, 235 de quem hoje está na
                # lista de inativos. A página de inativo não publica abono de permanência nem terço de férias, nem
                # nos meses em que a pessoa ainda estava na ativa, mas o líquido os inclui (ex.: 13073915, 04/2023:
                # a página de efetivos mostra o abono de 5.626,52 que falta). Como nas folhas que só publicam o
                # líquido, a diferença entra como crédito não detalhado e o líquido fica igual ao publicado.
                creditos.append((_RS_SO_LIQUIDO, falta))
                registro.aviso("RS", "credito_nao_detalhado_inferido_do_liquido",
                               {**chave, "folha": r.get("folha"), "diferenca": round(falta, 2),
                                "liquido_publicado": liquido_publicado})
            sal_base, beneficios = _separar_creditos(
                "RS", creditos, registro, comp, reserva=lambda campo: campo == "remuneracao_bruta")
            _conferir_desconto("RS", "descontos_legais", registro, _parse_brl(r.get("descontos_legais")), comp)
            bruto = sal_base + beneficios
            if r.get("liquido") is not None and abs(bruto - fora - total_desc - liquido_publicado) > TOLERANCIA:
                registro.aviso("RS", "liquido_diverge_de_bruto_menos_descontos",
                               {**chave, "bruto": round(bruto, 2), "descontos": total_desc,
                                "liquido_publicado": liquido_publicado})
            outros = {k: v for k, v in (r.get("outros_valores") or {}).items() if _parse_brl(v)}
            if outros:
                registro.aviso("RS", "valor_fora_do_contracheque_nao_somado", {**chave, "outros": outros})
            valores = {"salario_base": round(sal_base, 2), "beneficios": round(beneficios, 2),
                       "descontos": round(total_desc, 2), "salario_bruto": round(bruto, 2),
                       "salario_liquido": round(bruto - total_desc, 2)}

        situacao = r.get("situacao", "")
        out.append({
            "estado": "RS",
            "matricula": str(r.get("matricula") or ""),
            "nome": (r.get("nome") or r.get("nome_servidor") or "").strip().title(),
            "cargo": _cargo_rs(r),
            "lotacao": (r.get("lotacao") or r.get("funcao_gratificada") or "").strip(),
            "situacao": _SITUACOES_RS.get(str(situacao).strip().lower()) or _normalize_situacao(situacao),
            "mes": mes, "ano": ano,
            **_folha_rs(r),
            **valores,
        })
    return out


# PR: o rótulo do período identifica a folha ('2025.12', '2025.12 Suplementar I', '2021.04 1ª parcela 13º',
# '2020.01 + Suplementar I', '2020.13 2ª parcela 13º'). A competência 13 é o 13º pago em dezembro.
_RE_PERIODO_PR = re.compile(r"^(\d{4})\.(\d{2})\s*(.*)$")

def _folha_pr(periodo: str):
    m = _RE_PERIODO_PR.match(periodo.strip())
    if not m:
        return None
    ano, mes_rotulo = int(m.group(1)), int(m.group(2))
    resto = re.sub(r"\s+", " ", m.group(3).replace("°", "º")).strip().upper()
    resto = re.sub(r"^\+\s*", "+ ", resto)

    if "13" in resto or mes_rotulo == 13:
        parcela = re.search(r"([12])\s*ª?\s*PARCELA", resto)
        folha, tipo = (f"13º {parcela.group(1)}ª PARCELA" if parcela else "13º"), "DECIMO_TERCEIRO"
    elif resto.startswith("+"):
        folha, tipo = f"ORDINARIA {resto}", "NORMAL_COM_SUPLEMENTAR"
    elif "SUPLEMENTAR" in resto:
        folha, tipo = resto, "SUPLEMENTAR"
    elif not resto:
        folha, tipo = "ORDINARIA", "NORMAL"
    else:
        folha, tipo = resto, "OUTRA"

    if mes_rotulo == 13:
        folha += " [COMPETENCIA 13]"
    mes = 12 if mes_rotulo == 13 else mes_rotulo
    return ano, mes, {"folha": folha, "tipo_folha": tipo, "folha_origem": periodo}


# Rótulo da natureza funcional usado no dicionário (e na situação), pelo código da API. A coleta de set/2026
# gravava natureza_descricao = "Efetivos", "Cargos Comissionados"...; a coleta final grava "Efetivo",
# "Cargo Comissao"... para as mesmas naturezas. O código ("Efetivo", "CargoComissao"...) é o mesmo nas duas.
_NATUREZAS_PR = {"Efetivo": "Efetivos", "CargoComissao": "Cargos Comissionados", "Membros": "Membros",
                 "AssessoriaMilitar": "Assessoria Militar", "Aposentados": "Aposentados"}


def _natureza_pr(r: dict) -> str:
    return _NATUREZAS_PR.get(r.get("natureza")) or r.get("natureza_descricao") or r.get("natureza") or ""


def _parse_pr(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        competencia = _folha_pr(r.get("periodo_folha", ""))
        if competencia is None:
            registro.registrar("PR", "competencia_invalida", {"periodo_folha": r.get("periodo_folha")})
            continue
        ano, mes, folha = competencia
        comp = _competencia(mes, ano)
        # O TCE-PR publica cada folha por natureza funcional; a mesma matrícula pode receber em duas
        # naturezas na mesma folha (ex.: 2022.11), então a natureza compõe o identificador da folha.
        folha = {**folha, "folha": f"{folha['folha']} | {r.get('natureza') or 'SEM NATUREZA'}"}
        if r.get("origem_coleta"):
            # Registro que a API retirou, preservado da coleta anterior (webscraper_pr --preservar-retirados),
            # marcado como a folha 5 do SC; a chave da folha não muda.
            folha["folha_origem"] = f"{folha['folha_origem']} | origem_coleta={r['origem_coleta']}"

        if r.get("valores_ausentes"):
            registro.aviso("PR", "valor_ausente_na_fonte",
                           {"matricula": r.get("matricula"), "periodo_folha": r["periodo_folha"],
                            "campos": r["valores_ausentes"]})
        # Campos sem valor na fonte (None) entram como zero; o aviso acima preserva o rastro.
        fin = {k: (v or 0.0) for k, v in r.get("financeiro", {}).items()}
        chave_bruto = next((k for k in fin if "total bruto" in k.lower()), None)
        if chave_bruto is None:
            registro.registrar("PR", "sem_total_bruto", {"matricula": r.get("matricula"), "periodo_folha": r["periodo_folha"]})
            continue

        # Total Bruto publicado é a fonte de verdade; confere-se a soma das rubricas que o antecedem no
        # grid (pela ordem, pois há rubricas publicadas sem o índice [n]).
        bruto = fin[chave_bruto]
        rubricas = list(fin)
        componentes = sum(fin[k] for k in rubricas[:rubricas.index(chave_bruto)])
        if abs(componentes - bruto) > TOLERANCIA:
            registro.aviso("PR", "componentes_divergem_do_total_bruto",
                           {"matricula": r.get("matricula"), "periodo_folha": r["periodo_folha"],
                            "total_bruto": bruto, "soma_componentes": round(componentes, 2)})
        for campo, motivo in (("valores_originais_em_data", "valor_publicado_como_data"),
                              ("valores_originais_em_traco", "valor_publicado_como_traco"),
                              # "00/01/1900" em 2026.10: fração de série do Excel perdida; o Total Bruto não é afetado.
                              ("valores_nao_interpretados", "valor_nao_interpretado")):
            if r.get(campo):
                registro.aviso("PR", motivo, {"matricula": r.get("matricula"), "periodo_folha": r["periodo_folha"],
                                              "campos": r[campo]})

        # No dicionário, a rubrica do PR inclui a natureza funcional: o mesmo campo muda de conteúdo
        # conforme a natureza (ex.: "Vantagens Fixas [1]" é vencimento para efetivos, subsídio para membros).
        # Créditos são os campos antes do Total Bruto; depois dele vêm descontos e totais.
        sufixo = f" — {_natureza_pr(r)}"
        posicao_bruto = rubricas.index(chave_bruto)
        sal_base = sum(v for k, v in fin.items()
                       if rubricas.index(k) < posicao_bruto
                       and _eh_salario_base("PR", k + sufixo, registro,
                                            reserva=lambda d: any(p in d.lower() for p in _PR_BASE),
                                            valor=v, competencia=comp))
        eh_desconto = lambda k: "descontos obrig" in k.lower() or "redutor constitucional" in k.lower()
        for k in rubricas[posicao_bruto:]:
            _DICIONARIO.conferir("PR", k + sufixo, "desconto" if eh_desconto(k) else "total", registro,
                                 valor=fin[k], competencia=comp)
        # Descontos com o sinal publicado: a fonte os publica negativos, e o Redutor Constitucional positivo é
        # devolução de abate-teto, que o Valor Líquido publicado soma de volta (386 folhas na coleta final, sobretudo
        # 2026.08-09; até 24/11/2026 o abs() as tirava do líquido). Se a devolução supera os descontos, o desconto
        # fica zero e o excesso entra como crédito (benefício), como no TRU do RS; o bruto passa do Total Bruto
        # publicado pelo mesmo excesso, e o líquido bate com o publicado.
        total_desc = -sum(v for k, v in fin.items() if eh_desconto(k))
        devolucao_excedente = 0.0
        if total_desc < -0.005:   # meio centavo: abaixo disso é arredondamento
            devolucao_excedente = -total_desc
            registro.aviso("PR", "devolucao_supera_descontos_tratada_como_credito",
                           {"matricula": r.get("matricula"), "periodo_folha": r["periodo_folha"],
                            "excedente": round(devolucao_excedente, 2)})
        total_desc = max(total_desc, 0.0)
        bruto += devolucao_excedente

        out.append({
            "estado": "PR",
            "matricula": str(r.get("matricula") or "").strip(),
            "nome": (r.get("nome") or "").strip().title(),
            "cargo": (r.get("cargo") or r.get("cargo_comissionado") or "").strip().title(),
            "lotacao": (r.get("lotacao") or "").strip(),
            "situacao": _normalize_situacao(_natureza_pr(r)),
            "mes": mes, "ano": ano,
            **folha,
            "salario_base": round(sal_base, 2),
            "beneficios": round(bruto - sal_base, 2),
            "descontos": round(total_desc, 2),
            "salario_bruto": round(bruto, 2),
            "salario_liquido": round(bruto - total_desc, 2),
        })
    return out


# SC: ID_Servidor_Completo = 'matricula##mes##ano##nº da folha'.
_TIPOS_FOLHA_SC = {"1": "NORMAL", "5": "DECIMO_TERCEIRO", "7": "ESTAGIARIOS", "90": "PENSIONISTAS"}

def _folha_origem_sc(r: dict):
    """
    Rótulo da folha publicado (coleta anterior) e, na folha 5 da coleta final, a origem do registro:
    "detalhe_por_identificador" (reconsultado na fonte em nov/2026) ou "anterior_a_2026-11" (a fonte não o
    devolve mais; valores copiados da coleta de abril/2026). A chave da folha não muda com a origem.
    """
    partes = [p for p in (r.get("Tipo_Folha"), r.get("origem_coleta") and f"origem_coleta={r['origem_coleta']}") if p]
    return " | ".join(partes) or None


def _parse_sc(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        detalhes = r.get("Detalhes_Remuneracao")
        if not detalhes:
            # Sem detalhe não há como separar base, benefícios e descontos (a lista só publica o líquido).
            registro.registrar("SC", "sem_detalhes_de_remuneracao",
                               {"id": r.get("ID_Servidor_Completo"), "liquido_lista": r.get("Salario_Liquido_R$")})
            continue
        proventos = detalhes.get("proventos", [])
        descontos = detalhes.get("descontos", [])

        partes = (r.get("ID_Servidor_Completo") or "").split("##")
        try:
            matricula, mes, ano, numero_folha = partes[0], int(partes[1]), int(partes[2]), partes[3]
        except (IndexError, ValueError):
            registro.registrar("SC", "identificador_invalido", {"id": r.get("ID_Servidor_Completo")})
            continue
        comp = _competencia(mes, ano)

        sal_base, beneficios = _separar_creditos(
            "SC", [(p.get("descricao", ""), _parse_brl(p["valor"])) for p in proventos], registro, comp)
        for d in descontos:
            _conferir_desconto("SC", d.get("descricao", ""), registro, _parse_brl(d.get("valor")), comp)
        total_desc = sum(abs(_parse_brl(d["valor"])) for d in descontos)

        bruto   = sal_base + beneficios
        liquido = bruto - total_desc

        out.append({
            "estado": "SC",
            "matricula": matricula,
            "nome": (r.get("Nome") or "").strip().title(),
            "cargo": (r.get("Cargo_Principal") or "").strip().title(),
            "lotacao": None,
            "situacao": _normalize_situacao(r.get("situacao", "")),
            "mes": mes, "ano": ano,
            "folha": f"FOLHA {numero_folha}",
            "tipo_folha": _TIPOS_FOLHA_SC.get(numero_folha, "OUTRA"),
            "folha_origem": _folha_origem_sc(r),
            "salario_base": round(sal_base, 2),
            "beneficios": round(beneficios, 2),
            "descontos": round(total_desc, 2),
            "salario_bruto": round(bruto, 2),
            "salario_liquido": round(liquido, 2),
        })
    return out


def _parse_rj(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        remuneracao = r.get("remuneracao", {})

        def _get_val(partial: str):
            """Retorna o primeiro valor cuja chave contenha partial (case-insensitive); None se não publicado."""
            for key, val in remuneracao.items():
                if partial.lower() in key.lower():
                    return _parse_brl(val)
            return None

        try:
            partes = r.get("mes_ano", "").split("-")
            mes = int(partes[0].strip())
            ano = int(partes[1].strip())
        except Exception:
            mes, ano = 0, 0
        comp = _competencia(mes, ano)

        # salario_base = campos que o dicionário classifica como remuneração básica (hoje, só a
        # remuneração do cargo efetivo); totais e descontos do grid nunca entram aqui
        sal_base   = sum(_parse_brl(v) for k, v in remuneracao.items()
                         if _eh_salario_base("RJ", k, registro, reserva=lambda d: "cargo efetivo" in d.lower(),
                                             valor=_parse_brl(v), competencia=comp))
        # bruto = total bruto pré-calculado (fonte de verdade)
        bruto      = _get_val("total bruto") or round(sal_base, 2)
        # beneficios = tudo no bruto que não é salário base
        # (outras verbas, função gratificada, cargo em comissão, indenizações, etc.)
        beneficios = round(bruto - sal_base, 2)
        # descontos = total descontos pré-calculado (fonte de verdade)
        total_desc = _get_val("total descontos")
        # liquido = total líquido pré-calculado; fallback = bruto - descontos
        liquido    = _get_val("total liquido")
        if total_desc is None and liquido is not None and remuneracao:
            # Total Descontos não publicado (aviso total_publicado_ausente do coletor): deriva do líquido.
            total_desc = bruto - liquido
            if abs(total_desc) > TOLERANCIA:  # sem descontos no mês o portal omite o total; não é aviso
                registro.aviso("RJ", "total_descontos_derivado_do_liquido",
                               {"matricula": r.get("matricula"), "mes_ano": r.get("mes_ano"),
                                "descontos_derivados": round(total_desc, 2)})
        total_desc = abs(total_desc or 0.0)
        liquido    = liquido or round(bruto - total_desc, 2)

        out.append({
            "estado":          "RJ",
            "matricula":       str(r.get("matricula", "") or ""),
            "nome":            (r.get("nome") or "").strip().title(),
            "cargo":           (r.get("cargo") or "").strip().title(),
            "lotacao":         (r.get("localizacao") or "").strip(),
            "situacao":        "Desconhecido",
            "mes":             mes,
            "ano":             ano,
            **FOLHA_UNICA,
            "salario_base":    round(sal_base, 2),
            "beneficios":      beneficios,
            "descontos":       round(total_desc, 2),
            "salario_bruto":   round(bruto, 2),
            "salario_liquido": round(liquido, 2),
        })
    return out


class ContrachequeRHSysRJ:
    """
    Contracheque da consulta geral do RHSys/ADMRH do TCE-RJ (Scrapers/webscraper_rj_rhsys.py), separado em duas
    folhas: o mês e o 13º salário (decisão do autor em 13/11/2026: 13º em folha própria, como no PR, SC, RS e MG).

    O RHSys publica o mês consolidado. O 13º (dezembro e a antecipação de junho) vem na coluna (7) "13º salário",
    cujas rubricas são o crédito do 13º e os descontos dele (IR, previdência, consignações), estes repetidos na
    coluna própria (IR, Previdência...). A separação usa as rubricas, não as colunas:
      - cada rubrica conta uma vez: a cópia repetida (mesma conta, sinal e valor) em outra coluna é descartada,
        ficando a que está fora da coluna do 13º (mesma regra do coletor, que recompõe o `remuneracao`);
      - vai para a folha do 13º toda rubrica cuja (conta, sinal, valor) aparece na coluna do 13º; o resto é o mês;
      - a categoria de cada rubrica é a do coletor (rótulos do portal antigo): devolução (sinal −) em coluna de
        crédito vai para "Outros Descontos"; desconto que só aparece na coluna do 13º vai pelo nome da rubrica.
    Férias e a coluna (14) "Outros Valores Indenizatórios" (licença especial em pecúnia, licença retributiva,
    vale-refeição, acúmulo de função, diárias...) ficam no mês: nenhum tribunal separa esses tipos de verba em
    folha própria (SP soma as complementares ao bruto; ES e RS, as diárias).

    A divisão base × benefícios segue o dicionário pelas categorias (os rótulos do portal antigo, com rótulo
    humano no gabarito), e não pelas ~300 rubricas individuais: mantém o gabarito e a continuidade com 2020–2023.
    As rubricas individuais ficam no bruto, para uma reclassificação futura.
    """

    COLUNA_13 = "vlr13"
    CREDITOS = {"vlremuneracaoefetivo": "Remuneração Cargo Efetivo", "vlroutrasrem": "Outras Verbas Remuneratórias",
                "vlrfgcc": "Função Gratificada/Cargo em Comissão", "vlrabonopermanencia": "Abono de Permanência",
                "vlrindenizacoes": "Indenizações", "vlrferias": "Férias", "vlr13": "13º Salário",
                "vlroutrosindeniz": "Outros Valores Indenizatórios"}
    DESCONTOS = {"vlrredutor": "Redutor", "vlrirrf": "Imposto de Renda", "vlrprevidencia": "Previdência",
                 "vlrpensao": "Pensão Alimentícia", "vlroutrosdesc": "Outros Descontos"}
    DESCONTO_13_POR_NOME = (("RENDA", "vlrirrf"), ("IRRF", "vlrirrf"), ("PREV", "vlrprevidencia"),
                            ("INSS", "vlrprevidencia"), ("PENS", "vlrpensao"))
    MES, DECIMO = "MENSAL", "13º SALARIO"

    def __init__(self, rubricas: list[dict]):
        self.rubricas = rubricas

    @staticmethod
    def _chave(r: dict) -> tuple:
        return r["conta"], r["sinal"], r["valor"]

    def _unicas(self) -> list[dict]:
        colunas = {}
        for r in self.rubricas:
            colunas.setdefault(self._chave(r), []).append(r["coluna"])
        escolhida = {k: next((c for c in cols if c != self.COLUNA_13), cols[0])
                     for k, cols in colunas.items() if len(set(cols)) > 1}
        unicas, usadas = [], set()
        for r in self.rubricas:
            k = self._chave(r)
            if k in escolhida:
                if r["coluna"] != escolhida[k] or k in usadas:
                    continue
                usadas.add(k)
            unicas.append(r)
        return unicas

    def _categoria(self, r: dict) -> str:
        coluna = r["coluna"]
        if r["sinal"] == "-" and coluna == self.COLUNA_13:
            nome = r["descricao"].upper()
            coluna = next((c for chave, c in self.DESCONTO_13_POR_NOME if chave in nome), "vlroutrosdesc")
        elif r["sinal"] == "-" and coluna in self.CREDITOS:
            coluna = "vlroutrosdesc"
        return coluna

    def folhas(self) -> dict:
        """
        {MENSAL | 13º SALARIO: {"creditos": {rótulo: valor}, "descontos": {rótulo: valor}}}, só as com valor.

        Só há folha do 13º quando a coluna do 13º tem crédito. Em meses sem pagamento do 13º, a coluna traz só
        consignações do 13º descontadas do salário do mês (ex.: "CLUBE MUNICIPAL 13ºSAL" em novembro, 157 casos em
        11/2023); elas ficam no mês, e não numa folha de 13º só com desconto.
        """
        tem_13 = any(r["coluna"] == self.COLUNA_13 and r["sinal"] == "+" for r in self.rubricas)
        do_13 = {self._chave(r) for r in self.rubricas if r["coluna"] == self.COLUNA_13} if tem_13 else set()
        saida = {}
        for r in self._unicas():
            folha = saida.setdefault(self.DECIMO if self._chave(r) in do_13 else self.MES,
                                     {"creditos": Counter(), "descontos": Counter()})
            coluna = self._categoria(r)
            if r["sinal"] == "+" and coluna in self.CREDITOS:
                folha["creditos"][self.CREDITOS[coluna]] += float(r["valor"])
            else:
                folha["descontos"][self.DESCONTOS.get(coluna, "Outros Descontos")] += float(r["valor"])
        return {nome: f for nome, f in saida.items()
                if any(round(v, 2) for v in (*f["creditos"].values(), *f["descontos"].values()))}

    def rra_repetida(self) -> list[dict]:
        """
        Rubrica de RRA (rendimentos recebidos acumuladamente) com o mesmo sinal e valor de outra rubrica de conta
        diferente: possível duplicidade na própria fonte (ex.: 004329 em 08/2021, "DIF VENCIMENTO" e "DIF VENC RRA
        EX ANT", ambas 77.717,70). Não é deduplicada, porque a conta é diferente; só registrada.
        """
        return [r for r in self.rubricas if "RRA" in r["descricao"].upper() and r["sinal"] == "+"
                and any(o["conta"] != r["conta"] and o["sinal"] == "+" and o["valor"] == r["valor"]
                        and "RRA" not in o["descricao"].upper() for o in self.rubricas)]


class VinculoRJ:
    """
    Vínculo publicado pelo RHSys → situação funcional e destino do registro. Os campos `inativo` e `pensionista` da
    lista vêm sempre falsos; o vínculo é que diz. Como o resto do cadastro (o sistema avisa que órgão, lotação e
    cargo são os atuais), o vínculo é o de nov/2026: nenhuma matrícula muda de vínculo nas 106 competências, então
    quem se aposentou aparece como aposentado também nos meses em que estava na ativa (mesma limitação do RS).

    Descartados (com registro): pensão alimentícia (o beneficiário é terceiro e o valor já aparece como desconto no
    servidor; contá-lo de novo duplicaria a despesa) e voluntários (não são servidores nem estagiários).
    """

    DESCARTES = (("PENSAO ALIMENTO", "beneficiario_de_pensao_alimenticia"), ("VOLUNT", "voluntario"))

    @staticmethod
    def _sem_acento(texto) -> str:
        return DicionarioRubricas.rotulo_normalizado(texto)

    @classmethod
    def descarte(cls, vinculo: str) -> str | None:
        texto = str(vinculo or "").upper()
        return next((motivo for chave, motivo in cls.DESCARTES if chave in texto), None)

    @classmethod
    def eh_estagiario(cls, vinculo: str) -> bool:
        return "estagiari" in cls._sem_acento(vinculo)

    @classmethod
    def situacao(cls, vinculo: str) -> str:
        texto = cls._sem_acento(vinculo)
        if "pensionista" in texto:
            return "Pensionista"
        if "aposentad" in texto:
            return "Inativo/Aposentado"
        if "estagiari" in texto:
            return "Estagiario"
        return "Ativo" if texto else "Desconhecido"


class CargoRJ:
    """
    Cargo do RHSys: o campo cargo quando informado; para comissionados ("Não se aplica"), o cargo em comissão
    (ex.: "Assessor CCDAL-4"); sem nenhum dos dois (pensionistas, alguns cedidos), o vínculo — que é o que o portal
    antigo publicava como cargo ("Ocupante Exclusivamente De Cargo Em Comissao", "Pensionista De Conselheiro").
    """

    VAZIOS = {"naoseaplica", "naoinformado", ""}

    @classmethod
    def normalizar(cls, r: dict) -> str:
        for campo in ("cargo", "cargo_comissao", "vinculo"):
            texto = " ".join(str(r.get(campo) or "").split())
            if DicionarioRubricas.rotulo_normalizado(texto) not in cls.VAZIOS:
                return texto.title()
        return ""


def _parse_rj_rhsys(records: list, registro: RegistroDescartes) -> list:
    out = []
    for r in records:
        mes, ano = _mes_ano_to_int(str(r.get("mes_ano", "")).replace(" - ", "/"))
        comp = _competencia(mes, ano)
        vinculo = r.get("vinculo") or ""
        chave = {"matricula": r.get("matricula"), "mes_ano": r.get("mes_ano"), "vinculo": vinculo}
        motivo = VinculoRJ.descarte(vinculo)
        if motivo:
            registro.registrar("RJ", motivo, {**chave, "liquido": (r.get("remuneracao") or {}).get("Total Liquido")})
            continue
        comum = {
            "estado": "RJ",
            "matricula": str(r.get("matricula") or ""),
            "nome": (r.get("nome") or "").strip().title(),
            "cargo": CargoRJ.normalizar(r),
            "lotacao": (r.get("lotacao") or "").strip() or None,
            "situacao": VinculoRJ.situacao(vinculo),
            "mes": mes, "ano": ano,
        }

        if r.get("formato_contracheque") == "TRU":
            # Membros desde 09/2026: o total publicado deixa as indenizatórias (TRU-2xxx) de fora; o bruto é a soma
            # de todos os créditos, como em MG e no RS (aviso tru_total_bruto_difere_da_soma_dos_creditos).
            t = r.get("totais_publicados") or {}
            publicados = {"bruto": t.get("total_bruto"), "descontos": t.get("total_descontos"),
                          "liquido": t.get("total_liquido")}
            valores = _registro_tru("RJ", chave, ContrachequeTRU.de_rubricas("RJ", r.get("rubricas_tru") or []),
                                    publicados, registro, comp)
            out.append({**comum, "folha": ContrachequeRHSysRJ.MES, "tipo_folha": "NORMAL",
                        "folha_origem": f"RHSys | Contracheque Único (TRU) | vinculo={vinculo}", **valores})
            continue

        contracheque = ContrachequeRHSysRJ(r.get("rubricas") or [])
        for rra in contracheque.rra_repetida():
            registro.aviso("RJ", "rra_com_valor_igual_a_outra_rubrica",
                           {**chave, "rubrica": rra["descricao"], "conta": rra["conta"], "valor": rra["valor"]})
        folhas = contracheque.folhas()
        if not folhas:
            # Contracheque publicado só com rubricas zeradas (95 em 2020–2026, quase todos de estagiários, como
            # "AUXILIO REFEIÇÃO ESTAGIÁRIO" 0,00): sai uma folha zerada, que _validar descarta e registra como
            # competencia_sem_valores, a mesma regra dos outros tribunais, em vez de sumir sem registro.
            folhas = {ContrachequeRHSysRJ.MES: {"creditos": Counter(), "descontos": Counter()}}
        liquido_total = 0.0
        for nome, f in folhas.items():
            base, beneficios = _separar_creditos("RJ", list(f["creditos"].items()), registro, comp,
                                                 reserva=lambda d: "cargo efetivo" in d.lower())
            for rotulo, valor in f["descontos"].items():
                _conferir_desconto("RJ", rotulo, registro, valor, comp)
            descontos = sum(f["descontos"].values())
            bruto = base + beneficios
            liquido_total += bruto - descontos
            if nome == ContrachequeRHSysRJ.DECIMO:
                folha, tipo = nome, "DECIMO_TERCEIRO"
            elif VinculoRJ.eh_estagiario(vinculo):
                folha, tipo = "ESTAGIO", "ESTAGIARIOS"
            else:
                folha, tipo = nome, "NORMAL"
            parte = "13º (rubricas da coluna 13)" if nome == ContrachequeRHSysRJ.DECIMO else "mês sem o 13º"
            out.append({**comum, "folha": folha, "tipo_folha": tipo,
                        "folha_origem": f"RHSys | {parte} | vinculo={vinculo}",
                        "salario_base": round(base, 2), "beneficios": round(beneficios, 2),
                        "descontos": round(descontos, 2), "salario_bruto": round(bruto, 2),
                        "salario_liquido": round(bruto - descontos, 2)})
        # As duas folhas somadas têm de fechar com o líquido recomposto pelo coletor (remuneracao["Total Liquido"]).
        recomposto = _parse_brl((r.get("remuneracao") or {}).get("Total Liquido"))
        if folhas and abs(liquido_total - recomposto) > 0.011:
            registro.aviso("RJ", "folhas_nao_fecham_com_o_liquido_recomposto",
                           {**chave, "soma_das_folhas": round(liquido_total, 2), "liquido_recomposto": recomposto})
    return out


class ArquivoIlegivel(Exception):
    """Arquivo bruto ausente ou que não pode ser lido (ex.: JSON truncado por um coletor ainda gravando)."""


def _ler_jsons(pasta: Path, pattern: str):
    """Gera (nome do arquivo, lista de registros) para cada JSON bruto da pasta."""
    for filepath in sorted(glob.glob(str(pasta / pattern))):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except json.JSONDecodeError as erro:
            raise ArquivoIlegivel(f"{filepath}: {erro}") from erro
        yield os.path.basename(filepath), (raw if isinstance(raw, list) else [raw])


ESTADO_CONFIG = {
    "ES": {"pasta": "Dados_ES", "leitor": _ler_jsons,  "parser": _parse_es, "pattern": "tce_es_*.json"},
    "SP": {"pasta": "Dados_SP", "leitor": _ler_jsons,  "parser": _parse_sp, "pattern": "tce_sp_*.json"},
    "MG": {"pasta": None,       "leitor": None,        "parser": _parse_mg, "pattern": "tce_mg_*.xlsx"},
    "RS": {"pasta": "Dados_RS", "leitor": _ler_jsons,  "parser": _parse_rs, "pattern": "tce_rs_*.json"},
    "PR": {"pasta": "Dados_PR", "leitor": _ler_jsons,  "parser": _parse_pr, "pattern": "tce_pr_*.json"},
    "SC": {"pasta": "Dados_SC", "leitor": _ler_jsons,  "parser": _parse_sc, "pattern": "tce_sc_*.json"},
    "RJ": {"pasta": "Dados_RJ_RHSys", "leitor": _ler_jsons, "parser": _parse_rj_rhsys, "pattern": "tce_rj_*.json"},
}

# Fontes guardadas à parte (decisão do autor em 13/11/2026): normalizadas para comparação e consulta, mas fora do
# fato e das análises. O RJ oficial é o RHSys (01/2018–10/2026); o portal antigo (01/2020–12/2023, coletor
# webscraper_rj.py) fica aqui. Saída: <saida>/fontes_alternativas/remuneracoes_<fonte>.json, que o load_data.py só
# lê com --fonte-alternativa (o glob remuneracoes_??.json da carga normal não desce à subpasta).
FONTES_ALTERNATIVAS = {
    "RJ_PORTAL_ANTIGO": {"estado": "RJ", "pasta": "Dados_RJ", "leitor": _ler_jsons, "parser": _parse_rj,
                         "pattern": "tce_rj_*.json"},
}
PASTA_FONTES_ALTERNATIVAS = "fontes_alternativas"


def _config_da_fonte(nome: str) -> dict:
    return ESTADO_CONFIG.get(nome) or FONTES_ALTERNATIVAS[nome]


@dataclass
class ConfiguracaoNormalizacao:
    """De onde ler e para onde escrever. MG tem pasta própria: as exportações XLSX não ficam em Dados_<UF>."""
    entrada: Path = BASE_DIR
    saida: Path = OUTPUT_DIR
    pasta_mg: Path = PASTA_MG
    pasta_logs: Path = LOG_DIR
    estados: list = field(default_factory=lambda: list(ESTADO_CONFIG))
    fontes_alternativas: list = field(default_factory=list)

    def pasta(self, estado: str) -> Path:
        return self.pasta_mg if estado == "MG" else self.entrada / _config_da_fonte(estado)["pasta"]

    def leitor(self, estado: str):
        return LeitorExportacoesMG(self.pasta_mg) if estado == "MG" else _config_da_fonte(estado)["leitor"]

    @classmethod
    def da_linha_de_comando(cls, argv=None) -> "ConfiguracaoNormalizacao":
        p = argparse.ArgumentParser(description="Normaliza os dados brutos dos TCEs para o schema canônico.")
        p.add_argument("--entrada", type=Path, default=BASE_DIR,
                       help="pasta com Dados_<UF>/ (padrão: Scrapers; coleta final: Scrapers/coleta_final)")
        p.add_argument("--saida", type=Path, default=None,
                       help="pasta dos JSON normalizados (obrigatória quando --entrada não é o padrão)")
        p.add_argument("--pasta-mg", type=Path, default=PASTA_MG, help="exportações XLSX do TCE-MG")
        p.add_argument("--pasta-logs", type=Path, default=LOG_DIR)
        p.add_argument("--estados", nargs="*", choices=list(ESTADO_CONFIG), default=list(ESTADO_CONFIG))
        p.add_argument("--fontes-alternativas", nargs="*", choices=list(FONTES_ALTERNATIVAS), default=[],
                       help="fontes guardadas à parte (ex.: RJ_PORTAL_ANTIGO), gravadas em "
                            f"<saida>/{PASTA_FONTES_ALTERNATIVAS}/; use --estados sem valor para só elas")
        a = p.parse_args(argv)
        if a.saida is None:
            if a.entrada.resolve() != BASE_DIR.resolve():
                p.error("com --entrada diferente de Scrapers/, informe --saida (Dados_Normalizados/ só é "
                        "escrito quando pedido explicitamente)")
            a.saida = OUTPUT_DIR
        return cls(a.entrada, a.saida, a.pasta_mg, a.pasta_logs, a.estados, a.fontes_alternativas)


def _validar(estado: str, registros: list, registro: RegistroDescartes) -> list:
    """Descarta registros sem chave válida, fora do recorte ou sem nenhum valor, registrando cada caso."""
    validos, fora_do_recorte, sem_valores = [], Counter(), Counter()
    for rec in registros:
        chave = {"matricula": rec["matricula"], "ano": rec["ano"], "mes": rec["mes"], "folha": rec["folha"]}
        if not rec["matricula"]:
            registro.registrar(estado, "sem_matricula", {**chave, "nome": rec.get("nome")})
        elif not (1 <= (rec["mes"] or 0) <= 12) or (rec["ano"] or 0) < 2000:
            registro.registrar(estado, "competencia_invalida", chave)
        elif rec["ano"] < ANO_INICIAL:
            fora_do_recorte[rec["ano"]] += 1
        elif all(rec[c] == 0 for c in CAMPOS_VALOR):
            # Competência gravada sem nenhum valor (ex.: servidores desligados no RJ).
            sem_valores[rec["ano"]] += 1
        else:
            validos.append(rec)
    # Casos esperados e volumosos são registrados de forma agregada, por ano.
    for ano, qtd in sorted(fora_do_recorte.items()):
        registro.registrar(estado, "fora_do_recorte_temporal", {"ano": ano, "quantidade": qtd})
    for ano, qtd in sorted(sem_valores.items()):
        registro.registrar(estado, "competencia_sem_valores", {"ano": ano, "quantidade": qtd})
    return validos


def _deduplicar(estado: str, registros: list, registro: RegistroDescartes) -> list:
    """Mantém um registro por (matrícula, ano, mês, folha); duplicatas idênticas e conflitos são registrados."""
    vistos, saida, repeticoes = {}, [], Counter()
    for rec in registros:
        chave = (rec["matricula"], rec["ano"], rec["mes"], rec["folha"])
        anterior = vistos.get(chave)
        if anterior is None:
            vistos[chave] = rec
            saida.append(rec)
        elif all(abs(anterior[c] - rec[c]) < 0.005 for c in CAMPOS_VALOR):
            repeticoes[chave] += 1
        else:
            registro.registrar(estado, "conflito_de_chave", {
                "chave": chave,
                "mantido": {c: anterior[c] for c in CAMPOS_VALOR},
                "descartado": {c: rec[c] for c in CAMPOS_VALOR},
            })
    for chave, qtd in repeticoes.items():
        registro.registrar(estado, "duplicata_identica", {"chave": chave, "repeticoes": qtd})
    return saida


def _conferir_identidades(estado: str, registros: list, registro: RegistroDescartes) -> None:
    """
    O banco guarda só base, benefícios e descontos (o bruto é base + benefícios), então essa identidade tem de
    valer em todo registro. O líquido gravado no JSON também é conferido contra bruto − descontos.
    """
    for rec in registros:
        if abs(rec["salario_base"] + rec["beneficios"] - rec["salario_bruto"]) > 0.011:
            registro.aviso(estado, "bruto_diferente_de_base_mais_beneficios",
                           {k: rec[k] for k in ("matricula", "ano", "mes", "folha", "salario_base",
                                                "beneficios", "salario_bruto")})
        if abs(rec["salario_bruto"] - rec["descontos"] - rec["salario_liquido"]) > TOLERANCIA:
            registro.aviso(estado, "liquido_gravado_diferente_de_bruto_menos_descontos",
                           {k: rec[k] for k in ("matricula", "ano", "mes", "folha", "salario_bruto",
                                                "descontos", "salario_liquido")})


def normalize_estado(estado: str, registro: RegistroDescartes, config: ConfiguracaoNormalizacao | None = None) -> list:
    config = config or ConfiguracaoNormalizacao()
    cfg    = _config_da_fonte(estado)
    pasta  = config.pasta(estado)
    parser = cfg["parser"]

    all_records = []
    try:
        for nome_arquivo, raw in config.leitor(estado)(pasta, cfg["pattern"]):
            parsed = parser(raw, registro)
            all_records.extend(parsed)
            print(f"  ✓ {nome_arquivo}: {len(parsed):,} registros")
    except (FileNotFoundError, ArquivoIlegivel) as erro:
        registro.registrar(estado, "arquivo_ilegivel", {"erro": str(erro)})
        print(f"  [ERRO] {estado}: {erro}")

    if not all_records:
        print(f"  [AVISO] Nenhum registro obtido para {estado}")
        return []

    validos = _validar(estado, all_records, registro)
    saida = _deduplicar(estado, validos, registro)
    _conferir_identidades(estado, saida, registro)
    return saida


def run(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = ConfiguracaoNormalizacao.da_linha_de_comando(argv)
    config.saida.mkdir(parents=True, exist_ok=True)
    print(f"Entrada: {config.entrada}  |  MG: {config.pasta_mg}  |  Saída: {config.saida}")

    registro = RegistroDescartes("normalizacao", pasta=config.pasta_logs)
    todos = []
    for estado in config.estados:
        print(f"\n-- Processando {estado} --")
        registros = normalize_estado(estado, registro, config)
        todos.extend(registros)

        out_file = config.saida / f"remuneracoes_{estado.lower()}.json"
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(registros, f, ensure_ascii=False, indent=2)
        print(f"  -> Salvo: {out_file.name}  ({len(registros):,} registros)")

    for fonte in config.fontes_alternativas:
        print(f"\n-- Processando a fonte alternativa {fonte} (fora do fato) --")
        registros = normalize_estado(fonte, registro, config)
        pasta = config.saida / PASTA_FONTES_ALTERNATIVAS
        pasta.mkdir(parents=True, exist_ok=True)
        with open(pasta / f"remuneracoes_{fonte.lower()}.json", "w", encoding="utf-8") as f:
            json.dump(registros, f, ensure_ascii=False, indent=2)
        print(f"  -> Salvo: {PASTA_FONTES_ALTERNATIVAS}/remuneracoes_{fonte.lower()}.json  ({len(registros):,} registros)")

    if set(config.estados) == set(ESTADO_CONFIG):
        consolidado = config.saida / "remuneracoes_consolidado.json"
        with open(consolidado, "w", encoding="utf-8") as f:
            json.dump(todos, f, ensure_ascii=False, indent=2)
        print(f"\nTOTAL CONSOLIDADO: {len(todos):,} registros")
        print(f"Arquivo: {consolidado}")
    else:
        print(f"\nTOTAL ({', '.join(config.estados)}): {len(todos):,} registros (consolidado não gravado: "
              "só com os 7 estados)")

    novas = _DICIONARIO.gravar_novas(config.saida / "rubricas_fora_do_dicionario.csv")
    print(f"Rubricas fora do dicionário: {novas} (lista em {config.saida / 'rubricas_fora_do_dicionario.csv'})")
    registro.imprimir_resumo()
    caminho_log = registro.salvar()
    if caminho_log:
        print(f"Log de descartes: {caminho_log}")


if __name__ == "__main__":
    run()
