from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from datetime import datetime
from urllib.parse import urlparse, parse_qs
import csv
import io
import requests
import time


class ScraperSP(RequestsScraper):
    """
    Coletor do TCE-SP (tabela de remuneração paginada do portal de transparência).

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_sp_*.jsonl:
      - layout: os 22 cabeçalhos da tabela continuam os mesmos e na mesma ordem lida pelo coletor;
      - contagem: páginas informadas pelo link "Última" x páginas lidas, e registros esperados
        (tamanho da página × páginas cheias + linhas da última) x registros gravados;
      - competência: as colunas Ano e Mês de cada linha batem com o mês pedido;
      - contagem informada: linhas do CSV oficial do portal ("Download CSV", mesma consulta) x registros
        gravados — fonte independente da paginação, que antes só permitia uma estimativa;
      - campos obrigatórios: matrícula e total líquido (nome, cargo e lotação ausentes viram aviso);
      - totais: Total de Rendimentos = base + vantagens + outras verbas + redutor; e
        Total Líquido = rendimentos + descontos + verbas fora dos rendimentos (eventuais, abono, auxílios, férias, 13º).

    Tabelas complementares: o portal publica, em abas separadas da mesma consulta, Indenizações (e PAI),
    Licença Compensatória, ATS, PAE, PVTAC e GECJAO. Esses valores NÃO estão no Total Líquido da tabela
    principal (ex.: 09/2026, servidor com R$ 24.059,81 de indenizações e líquido 0,00; membros com PVTAC,
    GECJAO e licença compensatória à parte). Cada registro recebe "verbas_tabelas_complementares" com as
    parcelas não nulas, lidas dos CSVs dessas abas; a decisão de somá-las ao bruto fica na normalização.

    A paginação do portal começa em page=0. Até nov/2026 o coletor começava em page=1 e perdia a primeira
    página (15 servidores) de cada combinação situação × identificação — a conferência de contagem foi o
    que revelou a perda.
    """

    URL_BASE = "https://www.tce.sp.gov.br/transparencia-tcesp/gestao-pessoas/remuneracao/tabela"
    COLUNAS = [
        "Ano", "Mês", "Matrícula", "Nome", "Situação", "Salário Base/Subsídio", "Vantagens Pessoais",
        "Outras Verbas Remuneratórias, Legais ou Judiciais", "Redutor", "Total de Rendimentos",
        "Descontos Legais", "Eventuais", "Abono de Permanência", "Auxílios", "1/3 sobre Férias",
        "1/3 sobre Férias - Descontos", "13º Salário", "13º Salário - Abono de Permanência",
        "13º Salário - Descontos", "Total Líquido", "Cargo", "Lotação",
    ]
    OBRIGATORIOS = ("matricula", "salario_liquido")
    DESCRITIVOS = ("nome", "cargo", "lotacao")
    MIN_COLUNAS = 20   # até "Total Líquido" (índice 19); Cargo e Lotação podem faltar sem perder valores
    URL_CSV = URL_BASE + "/{tipo}/csv"
    # nome do CSV de cada aba; "remuneracao" é a tabela principal
    TABELAS_COMPLEMENTARES = ("indenizacao", "licenca_compensatoria", "ats", "pae", "pvtac", "gecjao")
    # caminho da aba HTML de cada CSV (só "indenizacao" difere), usado quando o CSV vem vazio
    ABAS_HTML = {"indenizacao": "indenizacoes"}
    COLUNAS_ID_CSV = {"Ano", "Mes", "Matricula", "Nome", "Situacao", "Identificacao"}

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None):
        super().__init__("TCE-SP", pasta_saida or "Dados_SP")
        self.url_base = self.URL_BASE
        self.competencia = competencia
        self.situacoes = {1: "ATIVO", 2: "INATIVO"}
        self.identificacoes = {1: "Servidor", 2: "Membro", 3: "Residente-Bolsista"}
        self.validador = ValidadorColeta("SP", pasta_logs)
        self.mapa_anos = self._mapa_anos_do_portal()

    def _mapa_anos_do_portal(self):
        """
        Lê do próprio formulário a correspondência ano → código (2026 → 1, 2025 → 2, ...). O código antes
        ficava fixo no coletor e deslocaria todos os anos sem aviso quando o portal acrescentasse um ano novo.
        """
        resposta = self.session.get(self.url_base, timeout=60)
        resposta.raise_for_status()
        select = BeautifulSoup(resposta.text, "html.parser").find("select", {"name": "vencimentos_ano"})
        mapa = {int(o.get_text(strip=True)): int(o["value"]) for o in select.find_all("option")} if select else {}
        if not mapa:
            self.validador.ocorrencia("layout_alterado", {"contexto": "select vencimentos_ano ausente"}, descarte=True)
            raise LayoutAlteradoError("Seletor de anos não encontrado no portal do TCE-SP")
        self.log(f"Anos disponíveis no portal: {sorted(mapa)}")
        return mapa

    @staticmethod
    def _ultima_pagina(sopa):
        """Índice (base 0) informado pelo link 'Última página'; None se não houver paginação."""
        for link in sopa.select(".pagination a"):
            if "ltima" in link.get_text():
                return int(parse_qs(urlparse(link["href"]).query)["page"][0])
        return None

    def _conferir_totais(self, contexto, td):
        v = [self.limpar_numero_br(td[i].text) for i in range(5, 20)]
        venc, vant, outras, redutor, rend, desc, event, abono, aux, ferias, desc_fer, dec, dec_abono, desc_dec, liq = v
        self.validador.total(contexto, "total_rendimentos", venc + vant + outras + redutor, rend)
        self.validador.total(contexto, "total_liquido",
                             rend + desc + event + abono + aux + ferias + desc_fer + dec + dec_abono + desc_dec, liq)

    def _registro(self, td, ano_rotulo, mes, nome_situacao, nome_id, url):
        proventos_brutos = [
            ("Vencimentos", td[5].text.strip()),
            ("Vantagens Pessoais", td[6].text.strip()),
            ("Outras Verbas", td[7].text.strip()),
            ("Eventuais", td[11].text.strip()),
            ("Abono Permanencia", td[12].text.strip()),
            ("Auxilios", td[13].text.strip()),
            ("1/3 Ferias", td[14].text.strip()),
            ("13 Salario", td[16].text.strip()),
            ("13 Abono", td[17].text.strip()),
        ]
        proventos = [{"descricao": d, "valor": v} for d, v in proventos_brutos if self.limpar_numero_br(v) != 0]
        descontos_brutos = [
            ("Redutor", td[8].text.strip()),
            ("Descontos Legais", td[10].text.strip()),
            ("Desconto Ferias", td[15].text.strip()),
            ("Desconto 13", td[18].text.strip()),
        ]
        descontos = [{"descricao": d, "valor": v} for d, v in descontos_brutos if self.limpar_numero_br(v) != 0]
        total_desc_float = sum(self.limpar_numero_br(d["valor"]) for d in descontos)
        total_desc_str = f"{total_desc_float:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return {
            "matricula": td[2].text.strip(),
            "nome": td[3].text.strip(),
            "cargo": td[20].text.strip() if len(td) > 20 else "",
            "lotacao": td[21].text.strip() if len(td) > 21 else "",
            "mes_ano": f"{mes:02d}/{ano_rotulo}",
            "tipo": nome_situacao,
            "identificacao": nome_id,
            "proventos": proventos,
            "descontos": descontos,
            "total_proventos": td[9].text.strip(),
            "total_descontos": total_desc_str,
            "salario_liquido": td[19].text.strip(),
            "url_origem": url,
        }

    @staticmethod
    def _valor_br(texto):
        """'24059.81' (CSV) → '24.059,81', o mesmo formato textual da tabela HTML."""
        return f"{float(texto):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

    def _csv(self, tipo, ano_id, mes, cod_situacao, cod_id):
        """Linhas do CSV oficial de uma aba para a consulta; None se o download falhar três vezes."""
        parametros = {"vencimentos_ano": ano_id, "Mes": mes, "Situacao": cod_situacao, "Nome": "",
                      "Identificacao": cod_id, "page": "", "_format": "csv"}
        for tentativa in range(3):
            try:
                resposta = self.session.get(self.URL_CSV.format(tipo=tipo), params=parametros, timeout=120)
                resposta.raise_for_status()
                time.sleep(0.2)
                texto = resposta.content.decode("utf-8-sig")
                return list(csv.DictReader(io.StringIO(texto), delimiter=";")) if texto.strip() else []
            except Exception as e:
                self.log(f"  CSV {tipo} indisponível (tentativa {tentativa + 1}): {e}")
                time.sleep(30)
        return None

    def _linhas_html(self, tipo, ano_id, mes, cod_situacao, cod_id):
        """
        Mesma consulta lida da aba HTML, no formato das linhas do CSV (valores com ponto decimal). Usado porque
        o "Download CSV" do portal vem vazio para Residentes-Bolsistas (09/2026: 3 linhas no HTML, 0 no CSV).
        """
        url = f"{self.url_base}/{self.ABAS_HTML.get(tipo, tipo)}"
        linhas, pagina = [], 0
        while True:
            parametros = {"vencimentos_ano": ano_id, "Mes": mes, "Situacao": cod_situacao,
                          "Nome": "", "Identificacao": cod_id, "page": pagina}
            resposta = self.session.get(url, params=parametros, timeout=60)
            resposta.raise_for_status()
            sopa = BeautifulSoup(resposta.text, "html.parser")
            tabela = sopa.find("table")
            corpo = tabela.find("tbody") if tabela else None
            trs = corpo.find_all("tr") if corpo else []
            if not trs:
                break
            cabecalho = [th.get_text(" ", strip=True) for th in tabela.select("thead th")]
            for tr in trs:
                celulas = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                linha = {"Matricula": celulas[2] if len(celulas) > 2 else ""}
                for coluna, valor in zip(cabecalho[5:], celulas[5:]):
                    linha[coluna] = str(self.limpar_numero_br(valor))
                linhas.append(linha)
            if not sopa.find("a", {"rel": "next"}):
                break
            pagina += 1
            time.sleep(0.1)
        return linhas

    def _anexar_complementares(self, contexto, registros, ano_id, mes, cod_situacao, cod_id, via_html=False):
        """Acrescenta a cada registro as parcelas não nulas das abas complementares (ver docstring da classe)."""
        por_matricula = {}
        for r in registros:
            por_matricula.setdefault(r["matricula"], r)
        for tipo in self.TABELAS_COMPLEMENTARES:
            linhas = None if via_html else self._csv(tipo, ano_id, mes, cod_situacao, cod_id)
            if via_html or (linhas == [] and registros):
                try:
                    linhas = self._linhas_html(tipo, ano_id, mes, cod_situacao, cod_id)
                except Exception as e:
                    self.log(f"  Aba {tipo} (HTML) indisponível: {e}")
                    linhas = None
            if linhas is None:
                self.validador.ocorrencia("tabela_complementar_indisponivel", {"contexto": contexto, "tabela": tipo},
                                          descarte=True)
                continue
            for linha in linhas:
                verbas = []
                for coluna, valor in linha.items():
                    if coluna is None or coluna in self.COLUNAS_ID_CSV:
                        continue
                    try:
                        numero = float(valor or 0)
                    except (TypeError, ValueError):
                        self.validador.ocorrencia("valor_complementar_nao_interpretado",
                                                  {"contexto": contexto, "tabela": tipo, "coluna": coluna, "valor": valor})
                        continue
                    if numero:
                        verbas.append({"tabela": tipo, "descricao": coluna, "valor": self._valor_br(valor)})
                if not verbas:
                    continue
                destino = por_matricula.get((linha.get("Matricula") or "").strip())
                if destino is None:
                    # Sem linha correspondente na tabela principal: o valor fica preservado no log.
                    self.validador.ocorrencia("matricula_so_em_tabela_complementar",
                                              {"contexto": contexto, "tabela": tipo, "linha": linha})
                    continue
                destino.setdefault("verbas_tabelas_complementares", []).extend(verbas)

    def _buscar_grupo(self, ano_rotulo, ano_id, mes, cod_situacao, nome_situacao, cod_id, nome_id):
        """Lê todas as páginas de uma combinação situação × identificação e confere a contagem."""
        contexto = f"{mes:02d}/{ano_rotulo} {nome_situacao}/{nome_id}"
        registros, pagina, ultima, paginas_lidas = [], 0, None, 0
        while True:
            parametros = {"vencimentos_ano": ano_id, "Mes": mes, "Situacao": cod_situacao,
                          "Nome": "", "Identificacao": cod_id, "page": pagina}
            try:
                resposta = self.session.get(self.url_base, params=parametros, timeout=30)
                resposta.raise_for_status()
            except requests.exceptions.ConnectionError as e:
                self.log(f"Erro de conexao (Pagina {pagina}): {e}. Aguardando 30s...")
                time.sleep(30)
                continue
            except Exception as e:
                self.log(f"Erro na requisicao (Pagina {pagina}): {e}")
                break
            sopa = BeautifulSoup(resposta.text, "html.parser")
            tabela = sopa.select_one("div.table-responsive table.table-hover.table-striped")
            corpo = tabela.find("tbody") if tabela else None
            linhas = corpo.find_all("tr") if corpo else []
            if not linhas:
                break
            if pagina == 0:
                self.validador.layout(contexto, self.COLUNAS, [th.get_text(" ", strip=True) for th in tabela.select("thead th")], ordem=True)
                ultima = self._ultima_pagina(sopa)
            paginas_lidas += 1
            for numero, tr in enumerate(linhas):
                td = tr.find_all("td")
                ctx_linha = f"{contexto} p{pagina} l{numero}"
                if len(td) < self.MIN_COLUNAS:
                    self.validador.ocorrencia("linha_incompleta", {"contexto": ctx_linha, "colunas": len(td)}, descarte=True)
                    continue
                encontrada = (int(td[1].text.strip() or 0), int(td[0].text.strip() or 0))
                if not self.validador.competencia(ctx_linha, (mes, ano_rotulo), encontrada):
                    continue
                registro = self._registro(td, ano_rotulo, mes, nome_situacao, nome_id, resposta.url)
                if not self.validador.campos(ctx_linha, registro, self.OBRIGATORIOS):
                    continue
                faltantes = [c for c in self.DESCRITIVOS if not registro.get(c)]
                if faltantes:
                    self.validador.ocorrencia("campo_descritivo_ausente",
                                              {"contexto": f"{ctx_linha} mat {registro['matricula']}", "campos": faltantes})
                self._conferir_totais(f"{ctx_linha} mat {registro['matricula']}", td)
                registros.append(registro)
            if not sopa.find("a", {"rel": "next"}):
                break
            pagina += 1
            time.sleep(0.1)

        if paginas_lidas:
            # Esperado pelo portal: páginas 0..ultima, todas cheias exceto a última.
            paginas_informadas = (ultima + 1) if ultima is not None else 1
            self.validador.contagem(f"{contexto} páginas", paginas_informadas, paginas_lidas)
            duplicadas = len(registros) - len({r["matricula"] for r in registros})
            if duplicadas:
                self.validador.ocorrencia("matricula_repetida_no_grupo", {"contexto": contexto, "repeticoes": duplicadas})
        # Contagem informada: o CSV oficial da mesma consulta. Também acusa grupo que a paginação HTML não
        # devolveu (tabela vazia com CSV com linhas).
        linhas_csv = self._csv("remuneracao", ano_id, mes, cod_situacao, cod_id)
        csv_vazio = linhas_csv == [] and bool(registros)
        if csv_vazio:
            # Defeito do export do portal, não perda do coletor: a contagem fica "não informada".
            self.validador.ocorrencia("csv_oficial_vazio", {"contexto": contexto, "linhas_html": len(registros)})
        if linhas_csv is None or csv_vazio:
            self.validador.contagem(f"{contexto} registros", None, len(registros))
        elif linhas_csv or registros:
            self.validador.contagem(f"{contexto} registros", len(linhas_csv), len(registros))
        if registros or linhas_csv:
            self._anexar_complementares(contexto, registros, ano_id, mes, cod_situacao, cod_id, via_html=csv_vazio)
        n_csv = "?" if linhas_csv is None else len(linhas_csv)
        self.log(f"  {contexto}: {len(registros)} registros em {paginas_lidas} página(s); CSV informa {n_csv}")
        return registros

    def _buscar_dados_mes(self, ano_rotulo, ano_id, mes):
        dados_mes = []
        for cod_situacao, nome_situacao in self.situacoes.items():
            for cod_id, nome_id in self.identificacoes.items():
                dados_mes.extend(self._buscar_grupo(ano_rotulo, ano_id, mes, cod_situacao, nome_situacao, cod_id, nome_id))
        return dados_mes

    def _coletar_mes(self, ano_rotulo, mes):
        ano_id = self.mapa_anos.get(ano_rotulo)
        if ano_id is None:
            self.validador.ocorrencia("competencia_indisponivel_no_portal", {"ano": ano_rotulo, "mes": mes}, descarte=True)
            self.log(f"Ano {ano_rotulo} não está disponível no portal.")
            return
        self.log(f"Iniciando extracao: {mes:02d}/{ano_rotulo} (ID Ano: {ano_id})")
        dados = self._buscar_dados_mes(ano_rotulo, ano_id, mes)
        if not dados:
            self.log(f"Nenhum dado encontrado para {mes:02d}/{ano_rotulo}.")
        else:
            self.save_data(dados, f"tce_sp_{mes:02d}_{ano_rotulo}.json")

    def scrape(self):
        if self.competencia:
            mes, ano = self.competencia
            self._coletar_mes(ano, mes)
            return

        progress = self._load_progress()
        last_processed_year = progress.get('year', 0)
        last_processed_month = progress.get('month', 0)
        now = datetime.now()

        for ano_rotulo in sorted(self.mapa_anos, reverse=True):
            if last_processed_year > 0 and ano_rotulo > last_processed_year:
                continue
            start_month = last_processed_month + 1 if ano_rotulo == last_processed_year else 1
            ultimo_mes = now.month if ano_rotulo == now.year else 12
            for mes in range(start_month, ultimo_mes + 1):
                self._coletar_mes(ano_rotulo, mes)
                self._save_progress({'year': ano_rotulo, 'month': mes})
                time.sleep(0.5)


if __name__ == "__main__":
    args = ScraperSP.parser_cli("Coletor do TCE-SP").parse_args()
    ScraperSP(args.pasta_saida, args.competencia, args.pasta_logs).run()
