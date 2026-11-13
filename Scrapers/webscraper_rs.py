from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs, unquote
import collections
import glob
import json
import time
import re
import os

BASE_APEX = "https://portal.tce.rs.gov.br/aplicprod/"

# Página da lista (Oracle APEX, app 10202) → descrição. Terceirizados (8) e estagiários (9) não têm remuneração.
CATEGORIAS = {1: "Conselheiros", 4: "Conselheiros-Substitutos", 5: "Ministério Público de Contas",
              3: "Servidores Efetivos", 6: "Cargos em Comissão", 7: "Adidos/Cedidos"}

# Rótulo publicado no detalhe → campo gravado (o mesmo nome usado desde o app antigo, lido pela normalização).
# Nem toda página publica os sete: a de inativos não tem abono de permanência nem terço de férias.
CAMPOS_VALOR = {
    "Remuneração Total Bruta": "remuneracao_bruta",
    "Parcelas Indenizatórias": "parcelas_indenizatorias",
    "Abono de Permanência": "abono_permanencia",
    "Terço Constitucional de Férias": "terco_ferias",
    "Gratificação Natalina": "gratificacao_natalina",
    "Descontos Legais": "descontos_legais",
    "Total Líquido Após Descontos Legais": "liquido",
}
# Rótulos de valor que só aparecem em algumas folhas (a folha de retroativos publica só estes, mais descontos
# e líquido). Ficam fora de CAMPOS_VALOR para não gerar aviso de "campo não publicado" nas folhas comuns.
CAMPOS_VALOR_EVENTUAIS = {"Vantagens Retroativas": "vantagens_retroativas"}
# Seção "Diárias" da página de adidos/cedidos: vem depois do líquido e não entra nele (o líquido fecha sem ela,
# conferido em 09/2026). Gravada como informação, fora da conferência do líquido.
CAMPOS_VALOR_INFORMATIVOS = {"Total de Diárias Pagas": "total_diarias_pagas",
                             "Total de indenização por Veiculo Particular": "total_indenizacao_veiculo_particular"}
RE_VALOR_MONETARIO = re.compile(r"^R\$\s*-?[\d.]+,\d{2}$")
# Situações coletadas: ativos, inativos, exonerados, adidos, cedidos e pensionistas. Os exonerados ("CE") são
# lidos, mas a lista não traz link de remuneração (só nome, datas e cargo) — ficam registrados como aviso.
SITUACOES_COLETADAS = {"CA", "CI", "CE", "A", "C", "CP"}
SITUACAO_EXONERADOS = "CE"

CAMPOS_TEXTO = {"Nome": "nome", "Nome do(a) Beneficiário(a)": "nome", "Cargo": "cargo", "Classe": "classe",
                "Nível": "nivel", "Função Gratificada": "funcao_gratificada", "Função": "funcao_gratificada",
                "Lotação": "lotacao", "Data de Ingresso no TCE-RS": "data_ingresso",
                "Data de Aposentadoria": "data_aposentadoria", "Tempo de Serviço Público": "tempo_servico",
                "Instituidor(a) da Pensão": "instituidor_pensao", "Cargo do(a) Instituidor(a)": "cargo_instituidor",
                "Início do Benefício": "inicio_beneficio"}


def _brl(valor):
    """1234.5 → 'R$ 1.234,50' (o mesmo formato publicado, lido por limpar_numero_br e pela normalização)."""
    texto = f"{abs(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {'-' if valor < 0 else ''}{texto}"


class ContrachequeUnico:
    """
    Leitura do Contracheque Único Nacional (rubricas TRU), publicado para membros desde 08/2026 e para
    pensionistas (que só têm competências nesse formato). A página traz um relatório interativo por grupo
    ("Parcelas Remuneratórias", "Descontos", "Parcelas Indenizatórias", "Retroativos e Acessórios", ...),
    com código, rubrica e valor, e dois relatórios de uma linha: "Totais" e "Bases de Cálculo".

    Além das rubricas brutas, o registro recebe os sete campos do formato antigo, derivados pelos rótulos do
    próprio portal, para que a normalização atual leia bruto, descontos e líquido sem mudança:
      - abono_permanencia     = TRU-1014 + TRU-1018 + TRU-1019 (abono, inclusive por decisão judicial);
      - terco_ferias          = TRU-1011;
      - gratificacao_natalina = TRU-1006 + TRU-1007 (13º e antecipação);
      - remuneracao_bruta     = demais rubricas do grupo "Parcelas Remuneratórias";
      - parcelas_indenizatorias = Total Bruto − grupo remuneratório (indenizatórias, retroativos, verbas
        compensatórias e transitórias, que o formato antigo não separava);
      - descontos_legais      = −Descontos; liquido = Total Líquido.
    A soma das sete parcelas reproduz o Total Líquido publicado, o que é conferido.
    """

    RE_REGIAO = re.compile(r"Regi[aã]o\s*=\s*([^,]+)")
    RE_EXIBIDAS = re.compile(r"Fim das Linhas Exibidas\s*=\s*(\d+).*?Total de Linhas\s*=\s*(\d+)")
    GRUPO_REMUNERATORIO = "Parcelas Remuneratórias"
    GRUPO_DESCONTOS = "Descontos"
    ABONO = {"TRU-1014", "TRU-1018", "TRU-1019"}
    TERCO = {"TRU-1011"}
    NATALINA = {"TRU-1006", "TRU-1007"}
    TOTAIS = {"Total Bruto": "total_bruto", "Descontos": "total_descontos", "Total Líquido": "total_liquido"}
    BASES = {"Base de cálculo (Previdência)": "base_calculo_previdencia", "Base de cálculo (IRRF)": "base_calculo_irrf"}

    def __init__(self, sopa, numero, validador, contexto):
        self.numero = numero              # limpar_numero_br do coletor
        self.validador = validador
        self.contexto = contexto
        self.rubricas, self.totais = [], {}
        for tabela in sopa.find_all("table", class_="a-IRR-table"):
            self._ler_tabela(tabela)

    @staticmethod
    def presente(sopa):
        return "Código TRU" in sopa.get_text(" ")

    def _ler_tabela(self, tabela):
        resumo = tabela.get("summary", "")
        regiao = self.RE_REGIAO.search(resumo)
        grupo = regiao.group(1).strip() if regiao else ""
        exibidas = self.RE_EXIBIDAS.search(resumo)
        if exibidas and exibidas.group(1) != exibidas.group(2):
            self.validador.ocorrencia("rubricas_tru_paginadas",
                                      {"contexto": self.contexto, "grupo": grupo, "exibidas": int(exibidas.group(1)),
                                       "total": int(exibidas.group(2))})
        cabecalho = [th.get_text(" ", strip=True) for th in tabela.find_all("th")]
        linhas = [[td.get_text(" ", strip=True) for td in tr.find_all("td")] for tr in tabela.find_all("tr")]
        linhas = [l for l in linhas if l]
        if cabecalho[:1] == ["Código TRU"]:
            for codigo, rubrica, valor, *_ in (l for l in linhas if len(l) >= 3):
                self.rubricas.append({"grupo": grupo, "codigo": codigo, "rubrica": rubrica, "valor": valor})
        elif linhas:
            mapa = self.TOTAIS if grupo == "Totais" else self.BASES if grupo == "Bases de Cálculo" else {}
            for rotulo, valor in zip(cabecalho, linhas[0]):
                if rotulo in mapa:
                    self.totais[mapa[rotulo]] = " ".join(valor.split())

    def _soma(self, condicao):
        return sum(self.numero(r["valor"]) for r in self.rubricas if condicao(r))

    def campos(self):
        """Campos gravados: rubricas brutas, totais publicados e os sete campos do formato antigo derivados."""
        if not self.rubricas and not self.totais:
            return None
        remuneratorio = self._soma(lambda r: r["grupo"] == self.GRUPO_REMUNERATORIO)
        descontos_rubricas = self._soma(lambda r: r["grupo"] == self.GRUPO_DESCONTOS)
        creditos_rubricas = self._soma(lambda r: r["grupo"] != self.GRUPO_DESCONTOS)
        bruto = self.numero(self.totais["total_bruto"]) if "total_bruto" in self.totais else creditos_rubricas
        descontos = self.numero(self.totais["total_descontos"]) if "total_descontos" in self.totais else descontos_rubricas
        liquido = self.numero(self.totais["total_liquido"]) if "total_liquido" in self.totais else bruto - descontos
        if "total_bruto" not in self.totais:
            self.validador.ocorrencia("totais_tru_ausentes", {"contexto": self.contexto, "totais": self.totais})
        self.validador.total(self.contexto, "total_bruto_tru", creditos_rubricas, bruto)
        self.validador.total(self.contexto, "total_descontos_tru", descontos_rubricas, descontos)
        self.validador.total(self.contexto, "total_liquido_tru", bruto - descontos, liquido)

        abono = self._soma(lambda r: r["codigo"] in self.ABONO)
        terco = self._soma(lambda r: r["codigo"] in self.TERCO)
        natalina = self._soma(lambda r: r["codigo"] in self.NATALINA)
        return {
            "formato_contracheque": "TRU",
            "rubricas_tru": self.rubricas,
            **self.totais,
            "remuneracao_bruta": _brl(remuneratorio - abono - terco - natalina),
            "parcelas_indenizatorias": _brl(bruto - remuneratorio),
            "abono_permanencia": _brl(abono),
            "terco_ferias": _brl(terco),
            "gratificacao_natalina": _brl(natalina),
            "descontos_legais": _brl(-abs(descontos)),
            "liquido": _brl(liquido),
        }


class ScraperRS(RequestsScraper):
    """
    Coletor do TCE-RS (Informações Funcionais, Oracle APEX).

    Em 2026 o app 10200, lido com Selenium, foi desativado (ERR-7620) e substituído pelo app 10202, com uma
    lista por categoria e uma página de detalhe por categoria. O detalhe aceita matrícula e período na URL,
    o que dispensa o navegador: a lista é paginada pela mesma chamada AJAX do relatório interativo e o
    detalhe é lido por requests.

    Escopo (coleta final, nov/2026): todos os vínculos com remuneração publicada — ativos, inativos,
    adidos, cedidos e pensionistas. Pensionistas não têm matrícula própria: o link identifica a pensão por
    (P19_NUMFUNC, P19_NUMPENS, P19_ORIGEM); o registro recebe matricula = "PENS-<numfunc>-<numpens>",
    estável entre competências e impossível de colidir com uma matrícula numérica, e situacao = "Pensionista".
    Exonerados nos últimos 3 anos aparecem só como lista (nome, datas, cargo), sem link de remuneração.
    Competências com mais de uma folha (ex.: RETROATIVOS-PODERES e MENSAL) geram um registro por folha; o
    portal exibe a primeira por padrão, e até nov/2026 o coletor gravava só essa, perdendo a MENSAL.

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_rs_*.jsonl:
      - contagem: "Total de Linhas" informado pelo relatório interativo x vínculos lidos, por categoria
        e situação;
      - competência: o período devolvido no detalhe (P<n>_PERIODO_TXT ou "Pagamento referente a") é o pedido;
      - folha: a folha selecionada na página devolvida é a pedida;
      - campos obrigatórios: matrícula e competência. Valores que a página não publica (abono e 1/3 de férias
        dos inativos) ficam None e viram um aviso por vínculo, nunca descarte;
      - total: bruta + indenizatórias + abono + 1/3 férias + natalina + descontos (negativos) = líquido;
      - contracheque único (TRU): soma das rubricas x totais publicados.
    """

    RE_TOTAL_LINHAS = re.compile(r"Total de Linhas\s*=\s*(\d+)")
    RE_LINK_DETALHE = re.compile(r"^f\?p=10202:\d+:")

    # O portal responde 403 depois de ~100 consultas seguidas com 0,2 s de intervalo (teste de nov/2026). Com
    # 0,35 s houve dois 403 em 09/11/2026 e a pausa se estabilizou em 0,79 s sem novos bloqueios; por isso a
    # coleta final parte de 0,8 s. Se o portal bloquear mesmo assim, a pausa cresce (×1,5, até 2 s) e não
    # volta a cair: a coleta desacelera em vez de insistir.
    PAUSA_SEGUNDOS = 0.8
    PAUSA_MAXIMA_SEGUNDOS = 2.0
    FATOR_DESACELERACAO = 1.5
    ESPERA_BLOQUEIO_SEGUNDOS = 120
    TENTATIVAS = 5

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None, pausa=None):
        super().__init__("TCE-RS", pasta_saida or "Dados_RS")
        self.ano_limite = 2020
        self.competencia = competencia
        self.pausa_segundos = pausa if pausa is not None else self.PAUSA_SEGUNDOS
        self.validador = ValidadorColeta("RS", pasta_logs)

    @staticmethod
    def matricula_da_url(url):
        """
        Extrai a matrícula do link do servidor. O Oracle APEX codifica os itens da página no parâmetro p:
        '10202:14:::NO:RP,14:P14_MATRICULA:17000890' (app novo) ou '10200:7:::NO:7:P7_MATRICULA,...' (antigo).
        """
        itens = ScraperRS._itens_da_url(url)
        return next((v for k, v in itens.items() if k.endswith("_MATRICULA")), None)

    @staticmethod
    def identificador_da_url(url):
        """Matrícula do servidor ou, para pensionista, 'PENS-<numfunc>-<numpens>' (a pensão, não a pessoa)."""
        matricula = ScraperRS.matricula_da_url(url)
        if matricula:
            return matricula
        itens = ScraperRS._itens_da_url(url)
        numfunc = next((v for k, v in itens.items() if k.endswith("_NUMFUNC")), None)
        numpens = next((v for k, v in itens.items() if k.endswith("_NUMPENS")), None)
        return f"PENS-{numfunc}-{numpens}" if numfunc and numpens else None

    @staticmethod
    def _itens_da_url(url):
        p = parse_qs(urlparse(unquote(url)).query).get("p", [""])[0].split(":")
        if len(p) < 8:
            return {}
        return dict(zip(p[6].split(","), p[7].split(",")))

    def _requisitar(self, metodo, url, **kwargs):
        """GET/POST com pausa entre consultas e espera progressiva quando o portal bloqueia (403/429)."""
        url = url if url.startswith("http") else BASE_APEX + url
        for tentativa in range(1, self.TENTATIVAS + 1):
            resposta = self.session.request(metodo, url, timeout=90, **kwargs)
            time.sleep(self.pausa_segundos)
            if resposta.status_code not in (403, 429) or tentativa == self.TENTATIVAS:
                resposta.raise_for_status()
                return resposta
            espera = self.ESPERA_BLOQUEIO_SEGUNDOS * tentativa
            anterior = self.pausa_segundos
            self.pausa_segundos = min(self.PAUSA_MAXIMA_SEGUNDOS, anterior * self.FATOR_DESACELERACAO)
            self.validador.ocorrencia("pausa_aumentada_por_bloqueio",
                                      {"status": resposta.status_code, "pausa_anterior": round(anterior, 3),
                                       "pausa_nova": round(self.pausa_segundos, 3), "espera": espera})
            self.log(f"Portal respondeu {resposta.status_code}. Aguardando {espera}s (tentativa {tentativa}); "
                     f"pausa entre consultas {anterior:.2f}s → {self.pausa_segundos:.2f}s.")
            time.sleep(espera)

    def _get(self, url, **kwargs):
        return self._requisitar("GET", url, **kwargs)

    # ------------------------------------------------------------------
    # Listas
    # ------------------------------------------------------------------

    def _linhas(self, sopa):
        tabela = sopa.find("table", class_="a-IRR-table")
        total = self.RE_TOTAL_LINHAS.search(tabela.get("summary", "")) if tabela else None
        links = [(a.get_text(strip=True), a["href"])
                 for a in (tabela.find_all("a", href=self.RE_LINK_DETALHE) if tabela else [])]
        if total:
            return links, int(total.group(1))
        # Relatório vazio: o APEX troca a tabela pela mensagem "sem dados", o que equivale a zero linhas.
        return links, 0 if sopa.find(class_="a-IRR-noDataMsg") else None

    @staticmethod
    def _linhas_sem_link(sopa):
        """Linhas de dados de uma lista que não publica link (exonerados): [{coluna: valor}]."""
        tabela = sopa.find("table", class_="a-IRR-table")
        if not tabela:
            return []
        cabecalho = [th.get_text(" ", strip=True) for th in tabela.find_all("th")]
        return [dict(zip(cabecalho, [td.get_text(" ", strip=True) for td in tr.find_all("td")]))
                for tr in tabela.find_all("tr") if tr.find("td")]

    def _pagina_seguinte(self, sopa, html, pagina, situacao, inicio):
        """Próxima página do relatório interativo, pela mesma chamada AJAX que o botão 'Próximo' faz."""
        valor = lambda id_: sopa.find(id=id_).get("value")
        regiao = re.search(r'"regionId":"(R\d+)"', html).group(1)
        ajax = re.search(r'interactiveReport\(\{.*?"ajaxIdentifier":"([^"]+)"', html).group(1)
        dados = {
            "p_flow_id": "10202", "p_flow_step_id": str(pagina), "p_instance": valor("pInstance"), "p_debug": "",
            "p_request": "PLUGIN=" + ajax, "p_widget_name": "worksheet", "p_widget_mod": "ACTION",
            "p_widget_action": "PAGE", "p_widget_action_mod": f"pgR_min_row={inicio}max_rows=15rows_fetched=15",
            "x01": valor(f"{regiao}_worksheet_id"), "x02": valor(f"{regiao}_report_id"),
            "p_json": json.dumps({"pageItems": {"itemsToSubmit": [{"n": f"P{pagina}_SITUACAO", "v": situacao}],
                                                "protected": valor("pPageItemsProtected"), "rowVersion": ""},
                                  "salt": valor("pSalt")}),
        }
        resposta = self._requisitar("POST", "wwv_flow.ajax", data=dados)
        return BeautifulSoup(resposta.text, "html.parser")

    def _iterar_links_servidores(self):
        """Gera (categoria, situação, nome, url do detalhe) e confere cada lista contra o 'Total de Linhas'."""
        for pagina, categoria in CATEGORIAS.items():
            inicial = BeautifulSoup(self._get(f"f?p=10202:{pagina}:::NO:{pagina}::").text, "html.parser")
            select = inicial.find("select", id=f"P{pagina}_SITUACAO")
            if not select:
                self.validador.layout(f"lista {categoria}", [f"P{pagina}_SITUACAO"], [])
            for opcao in select.find_all("option"):
                situacao = opcao["value"]
                contexto = f"{categoria} / {opcao.get_text(strip=True)}"
                resposta = self._get(f"f?p=10202:{pagina}:::NO:RP,{pagina}:P{pagina}_SITUACAO:{situacao}")
                sopa = BeautifulSoup(resposta.text, "html.parser")
                links, total = self._linhas(sopa)
                if situacao not in SITUACOES_COLETADAS:
                    self.validador.ocorrencia("situacao_fora_do_escopo", {"contexto": contexto, "informada": total})
                    continue
                if situacao == SITUACAO_EXONERADOS and not links:
                    linhas = self._linhas_sem_link(sopa)
                    self.validador.ocorrencia("lista_sem_detalhe_de_remuneracao",
                                              {"contexto": contexto, "informada": total, "linhas_na_pagina": len(linhas),
                                               "vinculos": linhas})
                    self.log(f"{contexto}: {total} informados, lista sem link de remuneração (não coletáveis)")
                    continue
                vistos = list(links)
                while total is not None and len(vistos) < total and links:
                    links, _ = self._linhas(self._pagina_seguinte(sopa, resposta.text, pagina, situacao, len(vistos) + 1))
                    vistos.extend(links)
                self.validador.contagem(contexto, total, len({u for _, u in vistos}))
                self.log(f"{contexto}: {len(vistos)} de {total} informados")
                for nome, url in vistos:
                    yield categoria, opcao.get_text(strip=True), nome, url

    # ------------------------------------------------------------------
    # Detalhe
    # ------------------------------------------------------------------

    def _url_detalhe(self, url, periodo=None, folha=None):
        """Acrescenta P<n>_PERIODO=AAAAMM (e P<n>_FOLHA=<código>) aos itens do link do detalhe."""
        pagina = re.search(r"f\?p=10202:(\d+)", url).group(1)
        itens = self._itens_da_url(url)
        if periodo:
            itens[f"P{pagina}_PERIODO"] = periodo
        if folha:
            itens[f"P{pagina}_FOLHA"] = folha
        return pagina, f"f?p=10202:{pagina}:::NO:RP,{pagina}:{','.join(itens)}:{','.join(itens.values())}"

    @staticmethod
    def _folhas(sopa, pagina):
        """
        Folhas da competência exibida, [(código, rótulo)], e a folha selecionada. Quando a competência tem mais
        de uma folha (ex.: RETROATIVOS-PODERES e MENSAL), o portal exibe a primeira; as demais são pedidas com
        P<n>_FOLHA na URL. Página sem seletor (contracheque único) tem uma folha só, sem rótulo.
        """
        select = sopa.find("select", id=f"P{pagina}_FOLHA")
        opcoes = [(o.get("value"), o.get_text(strip=True)) for o in select.find_all("option")] if select else []
        marcada = select.find("option", selected=True) if select else None
        selecionada = (marcada.get("value"), marcada.get_text(strip=True)) if marcada else (opcoes[0] if opcoes else None)
        return opcoes, selecionada

    @staticmethod
    def _pares(sopa):
        pares = {}
        for dt in sopa.select("dl dt"):
            dd = dt.find_next_sibling("dd")
            pares[dt.get_text(" ", strip=True)] = " ".join(dd.get_text(" ", strip=True).split()) if dd else ""
        return pares

    def _periodos(self, sopa, pagina):
        select = sopa.find("select", id=f"P{pagina}_PERIODO")
        return [o["value"] for o in select.find_all("option")] if select else []

    @staticmethod
    def _competencia_exibida(sopa, pagina, pares):
        """
        (mês, ano) que a página exibe: o eco P<n>_PERIODO_TXT ou, na página de pensionista, que não tem esse
        item, o campo "Pagamento referente a".
        """
        eco = sopa.find(id=f"P{pagina}_PERIODO_TXT")
        mes_ano = (eco.get("value") if eco else None) or pares.get("Pagamento referente a")
        if mes_ano and re.fullmatch(r"\d{1,2}/\d{4}", mes_ano.strip()):
            mes, ano = mes_ano.strip().split("/")
            return f"{int(mes):02d}/{ano}", (int(mes), int(ano))
        return None, None

    def _ler_detalhe(self, sopa, pagina, url, periodo, categoria, situacao, nome_lista, ausentes, folha_pedida=None):
        """Interpreta um período (e uma folha) do detalhe; devolve o registro ou None (com a falha registrada)."""
        identificador = self.identificador_da_url(url)
        contexto = f"{categoria} {identificador} {periodo}"
        pares = self._pares(sopa)
        mes_ano, encontrado = self._competencia_exibida(sopa, pagina, pares)
        if not self.validador.competencia(contexto, (int(periodo[4:]), int(periodo[:4])), encontrado):
            return None
        _, folha = self._folhas(sopa, pagina)
        if folha_pedida and (folha is None or folha[0] != folha_pedida):
            self.validador.ocorrencia("folha_incoerente", {"contexto": contexto, "pedida": folha_pedida,
                                                           "exibida": list(folha) if folha else None}, descarte=True)
            return None

        registro = {"mes_ano": mes_ano, "nome_servidor": nome_lista, "matricula": identificador,
                    "categoria": categoria, "situacao": situacao}
        if situacao == "Pensionista":
            itens = self._itens_da_url(url)
            registro["pensao"] = {k.split("_", 1)[1].lower(): v for k, v in itens.items()
                                  if k.endswith(("_NUMFUNC", "_NUMPENS", "_ORIGEM"))}
        for rotulo, campo in CAMPOS_TEXTO.items():
            if rotulo in pares and campo not in registro:
                registro[campo] = "" if pares[rotulo] == "-" else pares[rotulo]
        registro["folha"] = folha[1] if folha else None
        registro["codigo_folha"] = folha[0] if folha else None

        if ContrachequeUnico.presente(sopa) and "Remuneração Total Bruta" not in pares:
            valores = ContrachequeUnico(sopa, self.limpar_numero_br, self.validador, contexto).campos()
        else:
            valores = self._valores_formato_antigo(pares, contexto)
        if valores is None:
            self.validador.ocorrencia("detalhe_sem_valores", {"contexto": contexto}, descarte=True)
            return None
        registro.update(valores)
        if not self.validador.campos(contexto, registro, ["matricula", "mes_ano"]):
            return None
        faltantes = tuple(c for c in CAMPOS_VALOR.values() if registro.get(c) is None)
        if faltantes:
            ausentes[(registro["folha"], faltantes)].append(mes_ano)
        return registro

    def _valores_formato_antigo(self, pares, contexto):
        """
        Os sete valores do formato antigo (os não publicados ficam None), os eventuais (vantagens retroativas),
        os informativos (diárias) e qualquer outro rótulo monetário desconhecido, guardado em outros_valores com
        aviso — assim um rótulo novo do portal não some em silêncio. Rótulos desconhecidos ficam fora da
        conferência do líquido; se fizerem parte dele, o aviso liquido_diverge aparece junto e mostra isso.
        None se a página não publica valor nenhum.
        """
        valores = {campo: pares.get(rotulo) for rotulo, campo in CAMPOS_VALOR.items()}
        if all(v is None for v in valores.values()) and not any(r in pares for r in CAMPOS_VALOR_EVENTUAIS):
            return None
        valores.update({campo: pares[rotulo] for rotulo, campo in CAMPOS_VALOR_EVENTUAIS.items() if rotulo in pares})
        valores.update({campo: pares[rotulo] for rotulo, campo in CAMPOS_VALOR_INFORMATIVOS.items() if rotulo in pares})
        conhecidos = set(CAMPOS_VALOR) | set(CAMPOS_VALOR_EVENTUAIS) | set(CAMPOS_VALOR_INFORMATIVOS)
        outros = {r: v for r, v in pares.items() if r not in conhecidos and RE_VALOR_MONETARIO.match(v)}
        if outros:
            valores["outros_valores"] = outros
            self.validador.ocorrencia("rotulo_de_valor_nao_mapeado", {"contexto": contexto, "rotulos": outros})
        n = lambda texto: self.limpar_numero_br(texto)  # "R$ -5.449,86" → -5449.86
        creditos = sum(n(valores.get(c)) for c in CAMPOS_VALOR.values() if c not in ("descontos_legais", "liquido"))
        creditos += sum(n(valores.get(c)) for c in CAMPOS_VALOR_EVENTUAIS.values())
        self.validador.total(contexto, "liquido", creditos + n(valores["descontos_legais"]), n(valores["liquido"]))
        return valores

    def _ler_periodo(self, sopa, pagina, url, periodo, categoria, situacao, nome, ausentes):
        """Registros de todas as folhas de um período: a exibida por padrão e as demais, pedidas pela URL."""
        registros = []
        registro = self._ler_detalhe(sopa, pagina, url, periodo, categoria, situacao, nome, ausentes)
        if registro:
            registros.append(registro)
        opcoes, exibida = self._folhas(sopa, pagina)
        for codigo, _ in opcoes:
            if exibida and codigo == exibida[0]:
                continue
            _, url_folha = self._url_detalhe(url, periodo, codigo)
            outra = BeautifulSoup(self._get(url_folha).text, "html.parser")
            registro = self._ler_detalhe(outra, pagina, url, periodo, categoria, situacao, nome, ausentes, codigo)
            if registro:
                registros.append(registro)
        return registros

    def _processar_servidor(self, categoria, situacao, nome, url):
        """
        Lê todos os períodos (ou só a competência pedida) de um vínculo. A primeira consulta, sem período, já
        traz a lista de períodos e o mais recente; ela é reaproveitada para não repetir a consulta.
        """
        if self.competencia:
            periodo = f"{self.competencia[1]}{self.competencia[0]:02d}"
            pagina, url_periodo = self._url_detalhe(url, periodo)
            sopa = BeautifulSoup(self._get(url_periodo).text, "html.parser")
            if periodo not in self._periodos(sopa, pagina):
                self.validador.ocorrencia("competencia_nao_publicada_para_o_vinculo",
                                          {"contexto": f"{categoria} {self.identificador_da_url(url)}",
                                           "competencia": periodo})
                return []
            paginas_lidas = {periodo: sopa}
            periodos = [periodo]
        else:
            pagina, url_detalhe = self._url_detalhe(url)
            sopa = BeautifulSoup(self._get(url_detalhe).text, "html.parser")
            periodos = [p for p in self._periodos(sopa, pagina) if int(p[:4]) >= self.ano_limite]
            if not periodos:
                # Sem seletor de competências o vínculo terminaria "lido" sem registro e sem rastro. Na coleta
                # de 11–13/11/2026 isso ocorreu com um vínculo cujo detalhe tinha dados quando consultado depois.
                self.validador.ocorrencia("vinculo_sem_competencias",
                                          {"contexto": f"{categoria} / {situacao} {self.identificador_da_url(url)}",
                                           "periodos_no_seletor": len(self._periodos(sopa, pagina))})
            _, exibida = self._competencia_exibida(sopa, pagina, self._pares(sopa))
            paginas_lidas = {f"{exibida[1]}{exibida[0]:02d}": sopa} if exibida else {}
        registros, ausentes = [], collections.defaultdict(list)
        for periodo in periodos:
            sopa = paginas_lidas.get(periodo)
            if sopa is None:
                pagina, url_periodo = self._url_detalhe(url, periodo)
                sopa = BeautifulSoup(self._get(url_periodo).text, "html.parser")
            registros.extend(self._ler_periodo(sopa, pagina, url, periodo, categoria, situacao, nome, ausentes))
        for (folha, campos), competencias in ausentes.items():
            # Um aviso por vínculo, folha e conjunto de campos, não por registro: inativos não publicam abono nem
            # 1/3 de férias em nenhuma competência, e um aviso por mês só repetiria a mesma informação.
            self.validador.ocorrencia("campo_nao_publicado",
                                      {"contexto": f"{categoria} / {situacao} {self.identificador_da_url(url)}",
                                       "folha": folha, "campos": list(campos), "competencias": len(competencias),
                                       "primeira": competencias[-1], "ultima": competencias[0]})
        return registros

    # ------------------------------------------------------------------
    # Coleta
    # ------------------------------------------------------------------

    def _mes_ano_para_filename(self, mes_ano_texto):
        """Converte '03/2025' para 'tce_rs_03_2025.json'."""
        mes, ano = mes_ano_texto.strip().split("/")
        return f"tce_rs_{mes.zfill(2)}_{ano}.json"

    def _salvar_buffer(self, buffer_por_mes):
        for mes_ano, lote_dados in buffer_por_mes.items():
            self.save_data_merge(lote_dados, self._mes_ano_para_filename(mes_ano),
                                 ['matricula', 'mes_ano', 'categoria', 'codigo_folha'])
        buffer_por_mes.clear()

    def scrape(self):
        progress = self._load_progress()
        urls_processadas = set(progress.get('processed_urls', []))
        buffer_por_mes = collections.defaultdict(list)
        lote, tamanho_lote, com_dados, falhas = 0, 20, 0, 0

        for categoria, situacao, nome, url in self._iterar_links_servidores():
            if url in urls_processadas:
                continue
            try:
                registros = self._processar_servidor(categoria, situacao, nome, url)
            except LayoutAlteradoError:
                raise
            except Exception as erro:
                falhas += 1
                self.validador.ocorrencia("vinculo_nao_lido", {"contexto": f"{categoria} / {situacao} {url}",
                                                                "erro": f"{type(erro).__name__}: {erro}"})
                self.log(f"[{nome}] erro: {type(erro).__name__}: {erro}. Não marcado como processado.")
                continue
            com_dados += bool(registros)
            for registro in registros:
                buffer_por_mes[registro["mes_ano"]].append(registro)
            urls_processadas.add(url)
            lote += 1
            if lote >= tamanho_lote:
                self.log(f"Lote atingido ({len(urls_processadas)} vínculos). Salvando dados e progresso...")
                self._salvar_buffer(buffer_por_mes)
                lote = 0
                self._save_progress({'processed_urls': list(urls_processadas)})

        self._salvar_buffer(buffer_por_mes)
        self._save_progress({'processed_urls': list(urls_processadas)})
        self.log(f"Concluído: {len(urls_processadas)} vínculos lidos, {com_dados} com dados gravados, "
                 f"{falhas} com erro (rode de novo para retomá-los).")

    def enriquecer_matriculas(self):
        """
        Preenche a matrícula nos arquivos coletados pelo app antigo, que só guardavam o nome. O mapa
        nome → matrícula vem das listas atuais; nomes associados a mais de uma matrícula (homônimos) ficam
        sem preenchimento e são relatados, para não atribuir a remuneração à pessoa errada.
        """
        mapa = collections.defaultdict(set)
        for _, _, nome, url in self._iterar_links_servidores():
            matricula = self.matricula_da_url(url)
            if matricula:
                mapa[nome.strip().upper()].add(matricula)
        homonimos = {n for n, m in mapa.items() if len(m) > 1}
        self.log(f"Mapa nome → matrícula: {len(mapa)} nomes, {len(homonimos)} homônimos.")

        sem_correspondencia, ambiguos, preenchidos = collections.Counter(), collections.Counter(), 0
        for caminho in sorted(glob.glob(os.path.join(self.output_folder, "tce_rs_*.json"))):
            with open(caminho, encoding="utf-8") as f:
                registros = json.load(f)
            alterado = False
            for registro in registros:
                if registro.get("matricula"):
                    continue
                nome = (registro.get("nome_servidor") or registro.get("nome") or "").strip().upper()
                matriculas = mapa.get(nome, set())
                if len(matriculas) == 1:
                    registro["matricula"] = next(iter(matriculas))
                    preenchidos += 1
                    alterado = True
                elif matriculas:
                    ambiguos[nome] += 1
                else:
                    sem_correspondencia[nome] += 1
            if alterado:
                with open(caminho, "w", encoding="utf-8") as f:
                    json.dump(registros, f, ensure_ascii=False, indent=4)

        self.save_data({
            "registros_preenchidos": preenchidos,
            "nomes_homonimos": {n: sorted(mapa[n]) for n in sorted(ambiguos)},
            "nomes_sem_correspondencia": dict(sem_correspondencia.most_common()),
        }, "relatorio_matriculas.json")
        self.log(f"Matrículas preenchidas: {preenchidos}. Registros ambíguos: {sum(ambiguos.values())}. "
                 f"Sem correspondência: {sum(sem_correspondencia.values())}.")

    def run(self, enriquecer=False):
        if enriquecer:
            try:
                self.enriquecer_matriculas()
            finally:
                self.shutdown()
        else:
            super().run()


if __name__ == "__main__":
    parser = ScraperRS.parser_cli("Coletor do TCE-RS")
    parser.add_argument("--enriquecer-matriculas", action="store_true",
                        help="Preenche a matrícula nos arquivos já coletados, sem recoletar os meses.")
    parser.add_argument("--pausa", type=float, default=ScraperRS.PAUSA_SEGUNDOS,
                        help=f"Pausa inicial entre consultas, em segundos (padrão {ScraperRS.PAUSA_SEGUNDOS}).")
    args = parser.parse_args()
    ScraperRS(args.pasta_saida, args.competencia, args.pasta_logs, args.pausa).run(enriquecer=args.enriquecer_matriculas)
