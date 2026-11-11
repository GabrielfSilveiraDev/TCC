from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta
from bs4 import BeautifulSoup
import requests
import re
import time


class ScraperRJ(RequestsScraper):
    """
    Coletor do TCE-RJ (portal de transparência ASP.NET com token de sessão na URL).

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_rj_*.jsonl:
      - layout: cabeçalhos da lista completa (SemPaginacao), lidos pela posição;
      - contagem: linhas da lista x servidores com matrícula; com --competencia igual ao mês mais recente,
        servidores com "Remuneração Líquida" na lista x servidores com remuneração obtida;
      - competência: o mês pedido consta do seletor de meses do portal;
      - totais publicados: Total Bruto, Total Descontos e Total Liquido (ausência é aviso, não descarte);
      - totais: soma das parcelas antes do Total Bruto = Total Bruto; Bruto − Descontos = Líquido; e, no mês
        mais recente, o líquido exibido na lista = Total Liquido do detalhe;
      - contagem final: servidores da lista x servidores com todas as competências gravadas.

    Política de inclusão (coleta final): todo servidor da lista entra — ativos, inativos/aposentados,
    pensionistas, comissionados e cedidos. Só matrícula, competência e a resposta reconhecível do portal são
    obrigatórias. Competência sem nenhum valor ("Não possui dados para este mês/ano") é gravada como está, com
    remuneracao = {}, e a normalização decide o que fazer com ela.

    Em nov/2026 o portal ainda publica até a competência 12/2023 (o mês mais recente no seletor).
    """

    COLUNAS = ["Nome", "Carreira", "Comissão", "Localização", "Núcleo", "Data de Admissão",
               "Data de Exoneração/Inativação", "Remuneração Líquida", "Carga Horária Semanal"]
    TOTAIS = ("Total Bruto", "Total Descontos", "Total Liquido")
    # Resposta do detalhe para competência sem pagamento ao servidor (desligado, ainda não admitido etc.).
    SEM_DADOS = "Não possui dados para este mês/ano"
    RODADAS_REPESCAGEM = 2
    PAUSA_REPESCAGEM = 60
    TENTATIVAS_PORTAL_FORA = 6
    PAUSA_PORTAL_FORA = 300

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None):
        super().__init__("TCE-RJ", pasta_saida or "Dados_RJ")
        self.url_portal = "https://www.tcerj.tc.br/portlet-portaltransparencia/"
        self.ano_limite = 2020
        self.tamanho_lote = 50
        self.competencia = competencia
        self.validador = ValidadorColeta("RJ", pasta_logs)
        self.session_base = None  # Ex: "https://www.tcerj.tc.br/portlet-portaltransparencia/(S(abc123))/"
        self.sem_pag_html = None
        self._estabelecer_sessao()

    # ------------------------------------------------------------------
    # Sessão
    # ------------------------------------------------------------------

    def _extrair_session_base(self, url):
        """Extrai a parte base da URL de sessão (inclusive a barra final)."""
        m = re.match(r'(https?://[^/]*/portlet-portaltransparencia/\(S\([^)]+\)\)/)', url)
        return m.group(1) if m else None

    def _estabelecer_sessao(self):
        """
        Navega pela sequência obrigatória do portal:
          1. GET página inicial  → obtém redirect com token de sessão
          2. POST vazio          → simula clique em "Filtrar" e inicializa a listagem
          3. GET SemPaginacao    → carrega todos os servidores de uma vez
        """
        for tentativa in range(3):
            try:
                # ── Etapa 1: obter token de sessão via redirect ───────────────
                r = self.session.get(self.url_portal, timeout=30)
                r.raise_for_status()

                base = self._extrair_session_base(r.url)
                if not base:
                    # Token pode estar no corpo da página (meta-refresh, link, etc.)
                    m = re.search(r'/portlet-portaltransparencia/\(S\([^)]+\)\)/', r.text)
                    if m:
                        base = "https://www.tcerj.tc.br" + m.group(0)
                if not base:
                    self.log("Token de sessão não encontrado na resposta inicial.")
                    time.sleep(5)
                    continue

                self.session_base = base
                self.log(f"Token de sessão: {self.session_base}")

                # ── Etapa 2: POST "Filtrar" com filtros vazios ────────────────
                # Alguns portais ASP.NET exigem __RequestVerificationToken
                soup0 = BeautifulSoup(r.text, 'html.parser')
                csrf_input = soup0.find('input', {'name': '__RequestVerificationToken'})
                form_data = {
                    'NomeMatricula': '', 'CargoSelected': '', 'CarreiraSelected': '',
                    'OrgaoSelected': '', 'LocalSelected': '',
                    'DataAdmissaoSelected': '', 'DataDesligamentoSelected': '',
                    '-': 'Filtrar',
                }
                if csrf_input:
                    form_data['__RequestVerificationToken'] = csrf_input.get('value', '')

                r2 = self.session.post(self.session_base, data=form_data, timeout=60)
                # Não exigimos sucesso: se falhar continuamos e tentamos SemPaginacao diretamente

                # Atualizar session_base se o servidor devolveu nova URL de sessão
                novo_base = self._extrair_session_base(r2.url)
                if novo_base:
                    self.session_base = novo_base

                # ── Etapa 3: Localizar e carregar SemPaginacao ────────────────
                soup2 = BeautifulSoup(r2.text, 'html.parser')
                link_sem_pag = (
                    soup2.find('a', string=re.compile(r'Remover Pagina', re.I))
                    or soup2.find('a', href=re.compile(r'SemPaginacao', re.I))
                )
                if link_sem_pag:
                    href = link_sem_pag['href']
                    sem_pag_url = ("https://www.tcerj.tc.br" + href
                                   if href.startswith('/') else href)
                    # Atualizar session_base com token da href
                    novo_base = self._extrair_session_base(sem_pag_url)
                    if novo_base:
                        self.session_base = novo_base
                else:
                    sem_pag_url = self.session_base + "Home/SemPaginacao"

                self.log(f"Carregando lista completa: {sem_pag_url}")
                r3 = self.session.get(
                    sem_pag_url, timeout=300,
                    headers={'Referer': r2.url},
                )
                r3.raise_for_status()

                novo_base = self._extrair_session_base(r3.url)
                if novo_base:
                    self.session_base = novo_base

                self.sem_pag_html = r3.text
                self.log("Sessão estabelecida e lista completa carregada.")
                return

            except Exception as e:
                self.log(f"Tentativa {tentativa + 1} de sessão falhou: {e}")
                time.sleep(10)

        raise RuntimeError("Não foi possível estabelecer sessão com o portal TCE-RJ")

    # ------------------------------------------------------------------
    # Lista de servidores
    # ------------------------------------------------------------------

    def _obter_lista_servidores(self):
        """
        Extrai a lista de servidores do HTML da página SemPaginacao.
        Armazena `modal_path` — caminho após o token de sessão — para
        que possa ser reconstruído após eventual renovação de sessão.
        """
        self.log("Parseando lista de servidores...")
        servidores = []
        soup = BeautifulSoup(self.sem_pag_html, 'html.parser')
        self.validador.layout("lista SemPaginacao", self.COLUNAS,
                              [th.get_text(" ", strip=True) for th in soup.select('table thead th')], ordem=True)
        linhas = soup.select('table tbody tr')

        if not linhas:
            self.log("Nenhuma linha encontrada na tabela de servidores.")
            return servidores

        for linha in linhas:
            link = (linha.find('a', class_='btnAbrirModal')
                    or linha.find('a', attrs={'data-matricula': True}))
            if not link:
                continue
            cols = linha.find_all('td')
            matricula = link.get('data-matricula', '').strip()
            # O link usa heaf="#" (typo no HTML do site) acionado por JS.
            # A URL do modal é sempre Home/Visualizar?matricula=<matricula>.
            modal_path = f"Home/Visualizar?matricula={matricula}" if matricula else None

            nome_completo = link.get_text(strip=True)
            nome = re.sub(r'^\d+/\d+\s*-\s*', '', nome_completo).strip()

            servidores.append({
                'matricula': matricula,
                'modal_path': modal_path,
                'nome': nome,
                'cargo': cols[1].get_text(strip=True) if len(cols) > 1 else '',
                'cargo_comissao': cols[2].get_text(strip=True) if len(cols) > 2 else '',
                'localizacao': cols[3].get_text(strip=True) if len(cols) > 3 else '',
                'data_admissao': cols[5].get_text(strip=True) if len(cols) > 5 else '',
                'data_exoneracao': cols[6].get_text(strip=True) if len(cols) > 6 else '',
                'remuneracao_liquida_atual': cols[7].get_text(strip=True) if len(cols) > 7 else '',
            })

        self.log(f"Lista completa: {len(servidores)} servidores encontrados.")
        self.validador.contagem("lista: linhas x servidores com matrícula", len(linhas),
                                sum(1 for s in servidores if s['matricula']))
        return servidores

    # ------------------------------------------------------------------
    # Meses disponíveis
    # ------------------------------------------------------------------

    def _obter_meses_disponiveis(self, servidor):
        """
        Carrega a página modal do servidor (via modal_path) e extrai as
        opções do select de meses filtradas pelo ano_limite.
        Retorna [] se não houver dados, None em caso de falha irrecuperável.
        """
        modal_path = servidor.get('modal_path')
        matricula = servidor['matricula']

        if not modal_path:
            self.log(f"  Sem modal_path para {matricula}. Pulando.")
            return []

        for tentativa in range(3):
            url = self.session_base + modal_path
            try:
                r = self.session.get(url, timeout=30)

                if r.status_code == 404:
                    self.log(f"  404 ao carregar modal de {matricula}. Renovando sessão...")
                    self._estabelecer_sessao()
                    time.sleep(2)
                    continue

                r.raise_for_status()

                soup = BeautifulSoup(r.text, 'html.parser')
                select = soup.find('select', {'id': 'myselect'})
                if not select:
                    # Sem o seletor a página não é o modal (sessão perdida devolve a página inicial com 200).
                    # Antes isso virava "sem competências" e o servidor era dado como processado sem dados.
                    self.log(f"  Select de meses não encontrado para {matricula}. Renovando sessão...")
                    self._estabelecer_sessao()
                    continue

                meses = []
                for opt in select.find_all('option'):
                    texto = opt.get_text(strip=True)
                    try:
                        ano = int(texto.split('-')[1].strip())
                        if ano >= self.ano_limite:
                            meses.append(texto)
                    except Exception:
                        continue
                return meses

            except requests.exceptions.Timeout as e:
                self.log(
                    f"  Timeout ao carregar modal {matricula}: {e}. Tentando renovar sessão em 10s..."
                )
                time.sleep(10)
                try:
                    self._estabelecer_sessao()
                except Exception as sessao_err:
                    self.log(f"  Falha ao renovar sessão após timeout: {sessao_err}")

            except requests.exceptions.ConnectionError as e:
                self.log(f"  Conexão recusada ao carregar modal {matricula}: {e}. Aguardando 30s...")
                time.sleep(30)

            except requests.exceptions.RequestException as e:
                self.log(
                    f"  Erro HTTP ao carregar modal {matricula}: {e}. Nova tentativa em 10s..."
                )
                time.sleep(10)

        self.log(f"  Falha irrecuperável ao carregar modal de {matricula}.")
        return None

    # ------------------------------------------------------------------
    # Remuneração
    # ------------------------------------------------------------------

    def _obter_remuneracao(self, matricula, mes_ano):
        """
        Faz POST para Home/Pesquisar?Length=4 com a matrícula e o mês/ano
        e retorna um dict com os campos de remuneração.
        Retorna None em caso de falha irrecuperável.
        """
        for tentativa in range(3):
            url = self.session_base + "Home/Pesquisar?Length=4"
            try:
                r = self.session.post(
                    url,
                    data={'Funcionario.Matricula': matricula, 'Ano': mes_ano},
                    headers={'X-Requested-With': 'XMLHttpRequest'},
                    timeout=30,
                )

                if r.status_code == 404:
                    self.log(
                        f"  404 ao buscar remuneração {matricula} / {mes_ano}. Renovando sessão..."
                    )
                    self._estabelecer_sessao()
                    time.sleep(2)
                    continue

                r.raise_for_status()

                dados = self._ler_detalhe(r.text)
                if dados is not None:
                    return dados
                # Matrícula/mês não aceitos ou sessão perdida: o portal responde 200 com a página inicial.
                # Antes isso era lido como {} e gravado como competência sem valores.
                self.log(f"  Resposta não reconhecida para {matricula}/{mes_ano} ({r.url}). Renovando sessão...")
                self._estabelecer_sessao()
                continue

            except requests.exceptions.Timeout as e:
                self.log(
                    f"  Timeout ao buscar remuneração {matricula}/{mes_ano}: {e}. Tentando renovar sessão em 10s..."
                )
                time.sleep(10)
                try:
                    self._estabelecer_sessao()
                except Exception as sessao_err:
                    self.log(f"  Falha ao renovar sessão após timeout: {sessao_err}")

            except requests.exceptions.ConnectionError as e:
                self.log(
                    f"  Conexão recusada ao buscar remuneração {matricula}/{mes_ano}: {e}. Aguardando 30s..."
                )
                time.sleep(30)

            except requests.exceptions.RequestException as e:
                self.log(
                    f"  Erro HTTP ao buscar remuneração {matricula}/{mes_ano}: {e}. Nova tentativa em 10s..."
                )
                time.sleep(10)

        self.log(f"  Falha irrecuperável ao buscar remuneração {matricula}/{mes_ano}.")
        return None

    def _ler_detalhe(self, html):
        """
        Rubricas do detalhe como {descrição: 'R$ ...'}. Devolve {} quando o portal informa que não há dados
        para o mês e None quando a página não é um detalhe reconhecível (redirecionamento, erro, layout novo).
        """
        soup = BeautifulSoup(html, 'html.parser')
        dados = {}
        spans = soup.find_all('span')
        i = 0
        while i < len(spans) - 1:
            descricao = spans[i].get_text(strip=True)
            valor = spans[i + 1].get_text(strip=True)
            if valor.startswith('R$') and descricao:
                dados[descricao] = valor
                i += 2
                continue
            i += 1
        if dados:
            return dados
        if self.SEM_DADOS in soup.get_text(" ", strip=True):
            return {}
        return None

    # ------------------------------------------------------------------
    # Validação
    # ------------------------------------------------------------------

    def _conferir_remuneracao(self, servidor, mes_ano, dados):
        """
        Totais publicados e sua aritmética. Nada aqui descarta: a falta de um total vira aviso e só as contas
        que dependem dele deixam de ser feitas — o registro é gravado com as rubricas que o portal publicou.
        """
        if not dados:
            return
        contexto = f"{servidor['matricula']} {mes_ano}"
        self.validador.conferencias += 1
        ausentes = [t for t in self.TOTAIS if not dados.get(t)]
        if ausentes:
            self.validador.ocorrencia("total_publicado_ausente", {"contexto": contexto, "campos": ausentes})
        valores = {k: self.limpar_numero_br(v) for k, v in dados.items()}
        rubricas = list(valores)
        if "Total Bruto" in valores:
            parcelas = sum(valores[k] for k in rubricas[:rubricas.index("Total Bruto")])
            self.validador.total(contexto, "total_bruto", parcelas, valores["Total Bruto"])
        if not ausentes:
            self.validador.total(contexto, "total_liquido",
                                 valores["Total Bruto"] - valores["Total Descontos"], valores["Total Liquido"])

    @staticmethod
    def _rotulo_mes(competencia):
        mes, ano = competencia
        return f"{mes:02d} - {ano}"

    def _mes_mais_recente(self, servidores):
        """Mês mais recente do seletor, lido no modal de um servidor sem data de exoneração."""
        for servidor in servidores:
            if servidor['matricula'] and not servidor['data_exoneracao']:
                meses = self._obter_meses_disponiveis(servidor)
                if meses:
                    return meses[0], meses
        return None, []

    def _scrape_competencia(self, servidores):
        """Coleta um único mês: uma consulta por servidor, sem abrir o modal de cada um."""
        rotulo = self._rotulo_mes(self.competencia)
        mais_recente, meses = self._mes_mais_recente(servidores)
        self.log(f"Mês mais recente publicado: {mais_recente}")
        if not self.validador.competencia(f"seletor de meses (mais recente {mais_recente})",
                                          self.competencia,
                                          self.competencia if rotulo in meses else None):
            return
        conferir_lista = rotulo == mais_recente

        registros, sem_remuneracao, informados, com_valores = [], 0, 0, 0
        for i, servidor in enumerate(servidores):
            if not servidor['matricula']:
                continue
            informados += bool(servidor['remuneracao_liquida_atual'])
            dados = self._obter_remuneracao(servidor['matricula'], rotulo)
            if dados is None:
                self.validador.ocorrencia("detalhe_indisponivel", {"matricula": servidor['matricula'], "mes_ano": rotulo},
                                          descarte=True)
                continue
            if not dados:
                sem_remuneracao += 1   # gravado como está, igual à coleta completa
            else:
                com_valores += 1
            self._conferir_remuneracao(servidor, rotulo, dados)
            if conferir_lista and servidor['remuneracao_liquida_atual'] and dados.get("Total Liquido"):
                self.validador.total(f"{servidor['matricula']} {rotulo}", "liquido_lista_x_detalhe",
                                     self.limpar_numero_br(dados["Total Liquido"]),
                                     self.limpar_numero_br(servidor['remuneracao_liquida_atual']))
            registro = {k: v for k, v in servidor.items() if k != 'modal_path'}
            registro.update({'mes_ano': rotulo, 'remuneracao': dados})
            registros.append(registro)
            if (i + 1) % 250 == 0:
                self.log(f"  {i + 1}/{len(servidores)} consultados, {com_valores} com remuneração")
            time.sleep(0.1)

        if sem_remuneracao:
            self.validador.ocorrencia("sem_remuneracao_na_competencia", {"mes_ano": rotulo, "servidores": sem_remuneracao})
        if conferir_lista:
            self.validador.contagem(f"{rotulo}: líquido na lista x remuneração obtida", informados, com_valores)
        mes, ano = self.competencia
        self.save_data(registros, f"tce_rj_{mes:02d}_{ano}.json")

    # ------------------------------------------------------------------
    # Scrape principal
    # ------------------------------------------------------------------

    def scrape(self):
        todos_servidores = self._obter_lista_servidores()
        if self.competencia:
            self._scrape_competencia(todos_servidores)
            return

        progress = self._load_progress()
        self.processadas = set(progress.get('processed_matriculas', []))
        self.buffer_por_mes = {}
        self.mais_recente = None

        pendentes = [s for s in todos_servidores if s['matricula'] not in self.processadas]
        self._percorrer(pendentes)

        # Repescagem: servidores que falharam (rede, sessão, resposta não reconhecida) voltam ao fim, em vez
        # de ficarem de fora até alguém rodar o coletor de novo.
        for rodada in range(1, self.RODADAS_REPESCAGEM + 1):
            pendentes = [s for s in todos_servidores if s['matricula'] not in self.processadas]
            if not pendentes:
                break
            self.log(f"Repescagem {rodada}: {len(pendentes)} servidores pendentes; aguardando {self.PAUSA_REPESCAGEM}s...")
            time.sleep(self.PAUSA_REPESCAGEM)
            self._estabelecer_sessao()
            self._percorrer(pendentes)

        for servidor in todos_servidores:
            if servidor['matricula'] not in self.processadas:
                self.validador.ocorrencia("detalhe_indisponivel", {"matricula": servidor['matricula'],
                                                                   "nome": servidor['nome']}, descarte=True)
        self.validador.contagem("lista x servidores com todas as competências gravadas",
                                len(todos_servidores),
                                sum(1 for s in todos_servidores if s['matricula'] in self.processadas))
        self.log(f"Mês mais recente no seletor: {self.mais_recente}")
        self.log(f"Concluído. Servidores processados: {len(self.processadas)} de {len(todos_servidores)} na lista.")

    def _percorrer(self, servidores):
        """Coleta cada servidor e grava em lotes; quem falhar não entra em progress.json."""
        lote = 0
        for servidor in servidores:
            registros = self._coletar_com_espera(servidor)
            if registros is None:
                continue
            for registro in registros:
                mes, ano = (p.strip() for p in registro['mes_ano'].split(' - '))
                self.buffer_por_mes.setdefault(f"{mes}_{ano}", []).append(registro)
            self.processadas.add(servidor['matricula'])
            lote += 1
            if lote >= self.tamanho_lote:
                self._gravar_lote()
                lote = 0
        self._gravar_lote()

    def _coletar_com_espera(self, servidor):
        """
        Se o portal sair do ar a ponto de nem a sessão ser restabelecida, espera e tenta o mesmo servidor de
        novo, em vez de derrubar uma coleta de muitas horas; persistindo, interrompe (progress.json permite
        retomar de onde parou).
        """
        for tentativa in range(1, self.TENTATIVAS_PORTAL_FORA + 1):
            try:
                return self._coletar_servidor(servidor)
            except RuntimeError as e:
                self.log(f"  Portal indisponível ({e}); tentativa {tentativa}/{self.TENTATIVAS_PORTAL_FORA}, "
                         f"aguardando {self.PAUSA_PORTAL_FORA}s...")
                time.sleep(self.PAUSA_PORTAL_FORA)
        raise RuntimeError(f"Portal indisponível por {self.TENTATIVAS_PORTAL_FORA} tentativas seguidas")

    def _coletar_servidor(self, servidor):
        """Todas as competências >= ano_limite de um servidor; None se alguma não pôde ser obtida."""
        matricula = servidor['matricula']
        self.log(f"[{matricula}] {servidor['nome']}")
        meses = self._obter_meses_disponiveis(servidor)
        if meses is None:
            self.log(f"  Falha no modal. {matricula} NÃO marcado como processado.")
            return None
        if not meses:
            self.validador.ocorrencia("sem_competencias_no_periodo",
                                      {"matricula": matricula, "ano_limite": self.ano_limite})
            return []
        if self.mais_recente is None:
            self.mais_recente = meses[0]
            self.log(f"  Mês mais recente no seletor: {self.mais_recente}")
        self.log(f"  {len(meses)} competências a extrair")

        registros = []
        base = {k: v for k, v in servidor.items() if k != 'modal_path'}
        for mes_ano in meses:
            remuneracao = self._obter_remuneracao(matricula, mes_ano)
            if remuneracao is None:
                self.log(f"  Falha na remuneração de {mes_ano}. {matricula} NÃO marcado como processado.")
                return None
            self._conferir_remuneracao(servidor, mes_ano, remuneracao)
            registros.append({**base, 'mes_ano': mes_ano, 'remuneracao': remuneracao})
            time.sleep(0.1)
        return registros

    def _gravar_lote(self):
        """Grava os dados antes do progresso: uma interrupção entre os dois só faz recoletar o lote."""
        if self.buffer_por_mes:
            self.log("Salvando lote...")
            for chave, registros in self.buffer_por_mes.items():
                self.save_data_merge(registros, f"tce_rj_{chave}.json", ['matricula', 'mes_ano'])
            self.buffer_por_mes.clear()
        self._save_progress({'processed_matriculas': sorted(self.processadas)})


if __name__ == "__main__":
    args = ScraperRJ.parser_cli("Coletor do TCE-RJ").parse_args()
    ScraperRJ(args.pasta_saida, args.competencia, args.pasta_logs).run()
