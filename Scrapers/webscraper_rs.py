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
CAMPOS_VALOR = {
    "Remuneração Total Bruta": "remuneracao_bruta",
    "Parcelas Indenizatórias": "parcelas_indenizatorias",
    "Abono de Permanência": "abono_permanencia",
    "Terço Constitucional de Férias": "terco_ferias",
    "Gratificação Natalina": "gratificacao_natalina",
    "Descontos Legais": "descontos_legais",
    "Total Líquido Após Descontos Legais": "liquido",
}
# Situações coletadas. Pensionistas ("CP") ficam de fora, como no coletor antigo: o link deles identifica a
# pensão (P19_NUMFUNC, P19_NUMPENS), não uma matrícula. A contagem informada é registrada mesmo assim.
SITUACOES_COLETADAS = {"CA", "CI", "CE", "A", "C"}

CAMPOS_TEXTO = {"Nome": "nome", "Cargo": "cargo", "Classe": "classe", "Nível": "nivel",
                "Função Gratificada": "funcao_gratificada", "Função": "funcao_gratificada",
                "Data de Ingresso no TCE-RS": "data_ingresso", "Tempo de Serviço Público": "tempo_servico"}


class ScraperRS(RequestsScraper):
    """
    Coletor do TCE-RS (Informações Funcionais, Oracle APEX).

    Em 2026 o app 10200, lido com Selenium, foi desativado (ERR-7620) e substituído pelo app 10202, com uma
    lista por categoria e uma página de detalhe por categoria. O detalhe aceita matrícula e período na URL,
    o que dispensa o navegador: a lista é paginada pela mesma chamada AJAX do relatório interativo e o
    detalhe é lido por requests.

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_rs_*.jsonl:
      - contagem: "Total de Linhas" informado pelo relatório interativo x matrículas lidas, por categoria
        e situação;
      - competência: o período devolvido no detalhe (P<n>_PERIODO_TXT) é o período pedido;
      - campos obrigatórios: os sete valores publicados;
      - total: bruta + indenizatórias + abono + 1/3 férias + natalina + descontos (negativos) = líquido;
      - layout: membros passaram a publicar, a partir de 08/2026, o Contracheque Único Nacional (rubricas
        TRU), que o coletor ainda não interpreta — esses casos são registrados, não gravados.
    """

    RE_TOTAL_LINHAS = re.compile(r"Total de Linhas\s*=\s*(\d+)")

    # O portal responde 403 depois de ~100 consultas seguidas com 0,2 s de intervalo (teste de nov/2026).
    PAUSA_SEGUNDOS = 1.0
    ESPERA_BLOQUEIO_SEGUNDOS = 120
    TENTATIVAS = 5

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None):
        super().__init__("TCE-RS", pasta_saida or "Dados_RS")
        self.ano_limite = 2020
        self.competencia = competencia
        self.pausa_segundos = self.PAUSA_SEGUNDOS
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
            self.log(f"Portal respondeu {resposta.status_code}. Aguardando {espera}s (tentativa {tentativa})...")
            time.sleep(espera)

    def _get(self, url, **kwargs):
        return self._requisitar("GET", url, **kwargs)

    # ------------------------------------------------------------------
    # Listas
    # ------------------------------------------------------------------

    def _linhas(self, sopa):
        tabela = sopa.find("table", class_="a-IRR-table")
        total = self.RE_TOTAL_LINHAS.search(tabela.get("summary", "")) if tabela else None
        links = [(a.get_text(strip=True), a["href"]) for a in sopa.find_all("a", href=re.compile(r"P\d+_MATRICULA"))]
        if total:
            return links, int(total.group(1))
        # Relatório vazio: o APEX troca a tabela pela mensagem "sem dados", o que equivale a zero linhas.
        return links, 0 if sopa.find(class_="a-IRR-noDataMsg") else None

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
                resposta = self._get(f"f?p=10202:{pagina}:::NO:RP,{pagina}:P{pagina}_SITUACAO:{situacao}")
                sopa = BeautifulSoup(resposta.text, "html.parser")
                links, total = self._linhas(sopa)
                if situacao not in SITUACOES_COLETADAS:
                    self.validador.ocorrencia("situacao_fora_do_escopo",
                                              {"contexto": f"{categoria} / {opcao.get_text(strip=True)}", "informada": total})
                    continue
                vistos = list(links)
                while total is not None and len(vistos) < total and links:
                    links, _ = self._linhas(self._pagina_seguinte(sopa, resposta.text, pagina, situacao, len(vistos) + 1))
                    vistos.extend(links)
                contexto = f"{categoria} / {opcao.get_text(strip=True)}"
                self.validador.contagem(contexto, total, len({u for _, u in vistos}))
                self.log(f"{contexto}: {len(vistos)} de {total} informados")
                for nome, url in vistos:
                    yield categoria, opcao.get_text(strip=True), nome, url

    # ------------------------------------------------------------------
    # Detalhe
    # ------------------------------------------------------------------

    def _url_detalhe(self, url, periodo=None):
        """Acrescenta P<n>_PERIODO=AAAAMM aos itens do link do detalhe."""
        pagina = re.search(r"f\?p=10202:(\d+)", url).group(1)
        itens = self._itens_da_url(url)
        if periodo:
            itens[f"P{pagina}_PERIODO"] = periodo
        return pagina, f"f?p=10202:{pagina}:::NO:RP,{pagina}:{','.join(itens)}:{','.join(itens.values())}"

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

    def _ler_detalhe(self, url, periodo, categoria, situacao, nome_lista):
        """Lê um período do detalhe; devolve o registro ou None (com a falha registrada)."""
        pagina, url_periodo = self._url_detalhe(url, periodo)
        sopa = BeautifulSoup(self._get(url_periodo).text, "html.parser")
        matricula = self.matricula_da_url(url)
        contexto = f"{categoria} {matricula} {periodo}"

        eco = sopa.find(id=f"P{pagina}_PERIODO_TXT")
        mes_ano = eco.get("value") if eco else None
        esperado = (int(periodo[4:]), int(periodo[:4]))
        encontrado = tuple(int(x) for x in mes_ano.split("/")) if mes_ano and "/" in mes_ano else None
        if not self.validador.competencia(contexto, esperado, encontrado):
            return None

        pares = self._pares(sopa)
        if "Código TRU" in sopa.get_text(" ") and "Remuneração Total Bruta" not in pares:
            self.validador.ocorrencia("formato_contracheque_unico_nao_suportado", {"contexto": contexto}, descarte=True)
            return None
        registro = {"mes_ano": mes_ano, "nome_servidor": nome_lista, "matricula": matricula,
                    "categoria": categoria, "situacao": situacao}
        for rotulo, campo in CAMPOS_TEXTO.items():
            if rotulo in pares and campo not in registro:
                registro[campo] = "" if pares[rotulo] == "-" else pares[rotulo]
        for rotulo, campo in CAMPOS_VALOR.items():
            registro[campo] = pares.get(rotulo)
        folha = sopa.find(id=f"P{pagina}_FOLHA")
        folhas = [o.get_text(strip=True) for o in folha.find_all("option")] if folha else []
        registro["folha"] = folhas[0] if folhas else None
        if len(folhas) > 1:
            self.validador.ocorrencia("folhas_adicionais_nao_coletadas", {"contexto": contexto, "folhas": folhas})

        if not self.validador.campos(contexto, registro, list(CAMPOS_VALOR.values()) + ["nome"]):
            return None
        v = {c: self.limpar_numero_br(registro[c]) for c in CAMPOS_VALOR.values()}  # "R$ -5.449,86" → -5449.86
        self.validador.total(contexto, "liquido",
                             v["remuneracao_bruta"] + v["parcelas_indenizatorias"] + v["abono_permanencia"]
                             + v["terco_ferias"] + v["gratificacao_natalina"] + v["descontos_legais"], v["liquido"])
        return registro

    def _processar_servidor(self, categoria, situacao, nome, url):
        if self.competencia:
            periodos = [f"{self.competencia[1]}{self.competencia[0]:02d}"]
        else:
            pagina, url_detalhe = self._url_detalhe(url)
            sopa = BeautifulSoup(self._get(url_detalhe).text, "html.parser")
            periodos = [p for p in self._periodos(sopa, pagina) if int(p[:4]) >= self.ano_limite]
        registros = []
        for periodo in periodos:
            registro = self._ler_detalhe(url, periodo, categoria, situacao, nome)
            if registro:
                registros.append(registro)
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
            self.save_data_merge(lote_dados, self._mes_ano_para_filename(mes_ano), ['matricula', 'mes_ano', 'categoria'])
        buffer_por_mes.clear()

    def scrape(self):
        progress = self._load_progress()
        urls_processadas = set(progress.get('processed_urls', []))
        buffer_por_mes = collections.defaultdict(list)
        lote, tamanho_lote, com_dados = 0, 20, 0

        for categoria, situacao, nome, url in self._iterar_links_servidores():
            if url in urls_processadas:
                continue
            try:
                registros = self._processar_servidor(categoria, situacao, nome, url)
            except LayoutAlteradoError:
                raise
            except Exception as erro:
                self.log(f"[{nome}] erro: {type(erro).__name__}: {erro}. Não marcado como processado.")
                continue
            com_dados += bool(registros)
            for registro in registros:
                buffer_por_mes[registro["mes_ano"]].append(registro)
            urls_processadas.add(url)
            lote += 1
            if lote >= tamanho_lote:
                self.log(f"Lote atingido ({len(urls_processadas)} servidores). Salvando dados e progresso...")
                self._salvar_buffer(buffer_por_mes)
                lote = 0
                self._save_progress({'processed_urls': list(urls_processadas)})

        self._salvar_buffer(buffer_por_mes)
        self._save_progress({'processed_urls': list(urls_processadas)})
        self.log(f"Concluído: {len(urls_processadas)} servidores lidos, {com_dados} com dados gravados.")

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
    args = parser.parse_args()
    ScraperRS(args.pasta_saida, args.competencia, args.pasta_logs).run(enriquecer=args.enriquecer_matriculas)
