from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import random
import time
import requests
import json
import re
import unicodedata


class ScraperSC(RequestsScraper):
    """
    Coletor do TCE-SC (contracheque externo: lista por mês e categoria + detalhe JSON por folha).

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_sc_*.jsonl:
      - layout: colunas da lista lidas pelo nome do cabeçalho; categorias do formulário iguais às do coletor
        (categoria sumida interrompe; categoria nova vira aviso e é coletada também);
      - contagem: linhas da tabela x linhas lidas x registros gravados x registros com detalhe;
        identificadores repetidos;
      - competência: mês/ano do identificador (matrícula##mês##ano##folha) e o texto "mesAno" do detalhe
        batem com o mês pedido;
      - folha: o nº da folha no identificador é uma das folhas que o portal lista hoje (1, 7 e 90);
      - totais: soma dos proventos = totalProventos; soma dos descontos = totalDescontos;
        totalProventos − totalDescontos = salarioLiquido; líquido da lista = líquido do detalhe.

    Política de descarte (coleta final, decisão do autor: todos os registros entram, inclusive aposentados):
    só são obrigatórios a matrícula, a competência e algum valor publicado (líquido da lista ou valores do
    detalhe). Falta de qualquer outro campo, detalhe indisponível, folha inesperada ou mesAno ilegível vira
    aviso e o registro é gravado. Descarte só quando falta matrícula, quando a competência publicada
    contradiz a pedida (o registro seria de outro mês) ou quando não há nenhum valor publicado.

    Em nov/2026 o portal trocou as colunas da lista (Nome | Cargo | Tipo de Folha | Salário Líquido para
    Matrícula | Servidor | Cargo | Folha Consolidada) e deixou de listar a folha 5 (13º), inclusive em meses
    antigos; as folhas 1, 7 (estagiários) e 90 (pensionistas) continuam listadas. O detalhe da folha 5 ainda
    responde quando o identificador é montado à mão (verificado em 09/11/2026), mas a lista não o oferece.
    O coletor antigo, que lia por posição, teria gravado a matrícula no campo Nome sem perceber.
    """

    COLUNAS = {"matricula": "Matrícula", "nome": "Servidor", "cargo": "Cargo", "liquido": "Folha Consolidada"}
    # Campos que o detalhe costuma trazer; a ausência é só aviso (ver política de descarte acima).
    CAMPOS_DETALHE = ("proventos", "descontos", "totalProventos", "totalDescontos", "salarioLiquido", "mesAno")
    CAMPOS_VALOR = ("proventos", "descontos", "totalProventos", "totalDescontos", "salarioLiquido")
    FOLHAS_LISTADAS = {"1", "7", "90"}
    MESES = ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro"]
    TENTATIVAS_JSON_INVALIDO = 3

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None):
        super().__init__("TCE-SC", pasta_saida or "Dados_SC")
        self.url_principal = 'https://servicos.tcesc.tc.br/contracheque_externo/index.php'
        self.url_detalhes = 'https://servicos.tcesc.tc.br/contracheque_externo/folha-individual.php'
        self.ano_inicio = 2020
        self.ano_fim = datetime.now().year
        self.competencia = competencia
        self.mapa_categorias = {
            "ATIVO": "1,3,6,8,9,11,13,16,17,19",
            "INATIVO": "2,4,10,15,18",
            "PENSIONISTA": "51,52",
            "ESTAGIARIO": "5,12"
        }
        self.atraso_requisicao_segundos = 0.25
        self.tempo_espera_bloqueio_segundos = 300
        self.session.headers.update({'Referer': self.url_principal})
        self.validador = ValidadorColeta("SC", pasta_logs)
        self.pasta_logs = Path(pasta_logs) if pasta_logs else Path(self.output_folder)
        self.ultimo_status = None
        self.complemento_folha5 = None  # ComplementoFolha5, quando o coletor roda nesse modo

    # ------------------------------------------------------------------
    # Conversões
    # ------------------------------------------------------------------

    def _limpar_salario_para_float(self, salario_str):
        if not salario_str: return 0.0
        str_limpa = salario_str.replace('.', '').replace(',', '.')
        try:
            return float(str_limpa)
        except ValueError:
            return 0.0

    def _valor_ou_none(self, texto):
        """Como _limpar_salario_para_float, mas distingue "não publicado" (None) de zero."""
        if texto is None or str(texto).strip() == "":
            return None
        try:
            return float(str(texto).strip().replace('.', '').replace(',', '.'))
        except ValueError:
            return None

    @staticmethod
    def _sem_acento(texto):
        return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()

    def _mes_do_texto(self, texto):
        """'Setembro - Ano: 2026' → (9, 2026)."""
        m = re.match(r"\s*([a-z]+)\s*-\s*ano:\s*(\d{4})", self._sem_acento(texto).lower())
        if not m or m.group(1) not in self.MESES:
            return None
        return self.MESES.index(m.group(1)) + 1, int(m.group(2))

    @staticmethod
    def _partes_id(id_servidor):
        """'4512154##12##2025##5' → ('4512154', (12, 2025), '5'); partes ilegíveis viram None."""
        partes = (id_servidor or "").split("##")
        matricula = partes[0].strip() if partes and partes[0].strip() else None
        try:
            competencia = (int(partes[1]), int(partes[2]))
        except (IndexError, ValueError):
            competencia = None
        folha = partes[3].strip() if len(partes) > 3 and partes[3].strip() else None
        return matricula, competencia, folha

    @staticmethod
    def _item(item):
        """O portal já publicou itens como [descrição, valor] e hoje publica {descricao, valor}."""
        if isinstance(item, dict):
            return {"descricao": item.get("descricao"), "valor": item.get("valor")}
        if isinstance(item, (list, tuple)):
            return {"descricao": item[0] if len(item) > 0 else None, "valor": item[1] if len(item) > 1 else None}
        return {"descricao": str(item), "valor": None}

    # ------------------------------------------------------------------
    # Formulário e lista
    # ------------------------------------------------------------------

    def _preparar_categorias(self):
        """
        Confere as categorias do formulário antes de coletar. As agrupadas pelo coletor precisam continuar
        existindo (senão o layout mudou e a coleta para); uma categoria nova não pode ser pulada em silêncio:
        vira aviso e entra no mapa com o rótulo do próprio portal como situação.
        """
        resposta = self.session.get(self.url_principal)
        resposta.raise_for_status()
        select = BeautifulSoup(resposta.text, 'html.parser').find("select", {"name": "categorias_string"})
        opcoes = {o.get("value"): o.get_text(" ", strip=True) for o in select.find_all("option")} if select else {}
        self.validador.layout("formulário: categorias", list(self.mapa_categorias.values()), list(opcoes))
        conhecidas = set(self.mapa_categorias.values())
        for valor, rotulo in opcoes.items():
            if valor not in conhecidas:
                situacao = re.sub(r"[^A-Z0-9]+", "_", self._sem_acento(rotulo).upper()).strip("_") or f"CATEGORIA_{valor}"
                self.validador.ocorrencia("categoria_nao_mapeada", {"valor": valor, "rotulo": rotulo, "situacao": situacao})
                self.log(f"Categoria nova no formulário: {rotulo} ({valor}) — coletada como {situacao}.")
                self.mapa_categorias[situacao] = valor

    def _extrair_lista_servidores(self, conteudo_html, contexto):
        """Devolve (linhas lidas, nº de <tr> na tabela)."""
        sopa = BeautifulSoup(conteudo_html, 'html.parser')
        corpo_tabela = sopa.find('tbody', id='tabelaFolhasBody')
        if not corpo_tabela:
            return [], 0
        cabecalho = [th.get_text(" ", strip=True) for th in corpo_tabela.find_parent('table').select('thead th')]
        self.validador.layout(contexto, list(self.COLUNAS.values()), cabecalho)
        indice = {chave: cabecalho.index(rotulo) for chave, rotulo in self.COLUNAS.items()}

        linhas = corpo_tabela.find_all('tr')
        lista_servidores = []
        for linha in linhas:
            celulas = [c.get_text(" ", strip=True) for c in linha.find_all('td')]
            id_servidor = linha.get('data-id-servidor')
            completa = len(celulas) == len(cabecalho)
            # Linha incompleta: a posição das células não é confiável, então nada é lido delas; a matrícula
            # vem do identificador e nome/cargo do detalhe (ver _coletar_mes). Antes a linha era descartada.
            celula = lambda chave: celulas[indice[chave]] if completa else None
            if not completa:
                self.validador.ocorrencia("linha_incompleta",
                                          {"contexto": contexto, "id": id_servidor, "celulas": celulas})
            matricula = celula("matricula") or self._partes_id(id_servidor)[0]
            if not matricula and not id_servidor:
                self.validador.ocorrencia("linha_sem_matricula_nem_identificador",
                                          {"contexto": contexto, "celulas": celulas}, descarte=True)
                continue
            lista_servidores.append({
                'ID_Servidor_Completo': id_servidor,
                'Matricula': matricula,
                'Nome': celula("nome"),
                'Cargo_Principal': celula("cargo"),
                # A coluna "Tipo de Folha" deixou de ser publicada; o nº da folha segue no identificador.
                'Tipo_Folha': None,
                'Salario_Liquido_R$': self._valor_ou_none(celula("liquido")),
            })
        return lista_servidores, len(linhas)

    # ------------------------------------------------------------------
    # Detalhe
    # ------------------------------------------------------------------

    def _buscar_detalhes_persistente(self, id_servidor, nome_servidor):
        """Devolve o JSON do detalhe ou None; o motivo do None fica em self.ultimo_status ('ok', 404, 'json_invalido'...)."""
        self.ultimo_status = None
        if not id_servidor:
            return None
        carga_dados = {'servidorId': id_servidor}
        json_invalido = 0
        while True:
            try:
                resposta = self.session.post(self.url_detalhes, json=carga_dados)
                resposta.raise_for_status()
                detalhes_brutos = resposta.json()
                for chave in ('proventos', 'descontos'):
                    if isinstance(detalhes_brutos.get(chave), list):
                        detalhes_brutos[chave] = [self._item(i) for i in detalhes_brutos[chave]]
                self.ultimo_status = "ok"
                return detalhes_brutos
            except requests.exceptions.HTTPError as erro_http:
                codigo_status = erro_http.response.status_code
                if codigo_status in [403, 429, 500, 502, 503, 504]:
                    self.log(f"Bloqueio/Erro ({codigo_status}). Aguardando {self.tempo_espera_bloqueio_segundos}s...")
                    time.sleep(self.tempo_espera_bloqueio_segundos)
                    continue
                else:
                    self.log(f"Erro irrecuperavel {codigo_status} para {nome_servidor}. Pulando.")
                    self.ultimo_status = codigo_status
                    return None
            except requests.exceptions.RequestException:
                self.log("Erro de conexao. Aguardando 30s...")
                time.sleep(30)
                continue
            except (json.JSONDecodeError, ValueError):
                # Uma página de bloqueio pode chegar com HTTP 200 e HTML no corpo: tenta de novo antes de desistir.
                json_invalido += 1
                if json_invalido >= self.TENTATIVAS_JSON_INVALIDO:
                    self.log(f"Resposta JSON invalida para {nome_servidor} ({json_invalido}x). Pulando.")
                    self.ultimo_status = "json_invalido"
                    return None
                self.log(f"Resposta JSON invalida para {nome_servidor}. Aguardando 30s...")
                time.sleep(30)

    def _avaliar_registro(self, servidor, detalhes, competencia, folhas_aceitas=None):
        """
        Confere identificador, competência, folha, campos e totais. Devolve False só nos descartes da política
        (sem matrícula, competência contraditória, nenhum valor publicado); o resto vira aviso.
        """
        folhas_aceitas = folhas_aceitas or self.FOLHAS_LISTADAS
        id_servidor = servidor['ID_Servidor_Completo']
        contexto = f"{id_servidor} {servidor['Nome']}"
        matricula_id, competencia_id, folha = self._partes_id(id_servidor)

        if not (servidor['Matricula'] or matricula_id):
            self.validador.ocorrencia("matricula_ausente", {"contexto": contexto}, descarte=True)
            return False
        if competencia_id is None:
            self.validador.ocorrencia("identificador_ilegivel", {"contexto": contexto, "id": id_servidor})
        elif not self.validador.competencia(f"{contexto} [identificador]", competencia, competencia_id):
            return False
        if servidor['Matricula'] and matricula_id and servidor['Matricula'] != matricula_id:
            self.validador.ocorrencia("matricula_lista_difere_do_identificador",
                                      {"contexto": contexto, "lista": servidor['Matricula'], "identificador": matricula_id})
        if folha not in folhas_aceitas:
            self.validador.ocorrencia("folha_nao_esperada", {"contexto": contexto, "folha": folha})

        if detalhes is None or "erro" in detalhes:
            self.validador.ocorrencia("detalhe_indisponivel",
                                      {"contexto": contexto, "erro": (detalhes or {}).get("erro")})
            if servidor['Salario_Liquido_R$'] is None:
                self.validador.ocorrencia("sem_valores_publicados", {"contexto": contexto}, descarte=True)
                return False
            return True

        ausentes = [c for c in self.CAMPOS_DETALHE if detalhes.get(c) is None or detalhes.get(c) == ""]
        if ausentes:
            self.validador.ocorrencia("campo_ausente_no_detalhe", {"contexto": contexto, "campos": ausentes})
        if all(detalhes.get(c) in (None, "", []) for c in self.CAMPOS_VALOR) and servidor['Salario_Liquido_R$'] is None:
            self.validador.ocorrencia("sem_valores_publicados", {"contexto": contexto}, descarte=True)
            return False

        if detalhes.get("mesAno"):
            pelo_texto = self._mes_do_texto(detalhes["mesAno"])
            if pelo_texto is None:
                self.validador.ocorrencia("mes_ano_ilegivel", {"contexto": contexto, "mesAno": detalhes["mesAno"]})
            elif not self.validador.competencia(f"{contexto} [mesAno]", competencia, pelo_texto):
                return False

        valor = self._valor_ou_none
        prov, desc, liq = (valor(detalhes.get(c)) for c in ("totalProventos", "totalDescontos", "salarioLiquido"))
        itens = lambda chave: detalhes.get(chave) if isinstance(detalhes.get(chave), list) else None
        if prov is not None and itens("proventos") is not None:
            self.validador.total(contexto, "total_proventos", sum(valor(i["valor"]) or 0 for i in itens("proventos")), prov)
        if desc is not None and itens("descontos") is not None:
            self.validador.total(contexto, "total_descontos", sum(valor(i["valor"]) or 0 for i in itens("descontos")), desc)
        if None not in (prov, desc, liq):
            self.validador.total(contexto, "salario_liquido", prov - desc, liq)
        if None not in (servidor['Salario_Liquido_R$'], liq):
            self.validador.total(contexto, "liquido_lista_x_detalhe", servidor['Salario_Liquido_R$'], liq)
        return True

    # ------------------------------------------------------------------
    # Coleta
    # ------------------------------------------------------------------

    def _coletar_mes(self, ano, mes):
        str_mes = str(mes).zfill(2)
        self.log(f"Processando: {str_mes}/{ano}")
        dados_consolidados_mes = []
        for situacao, ids_categorias in list(self.mapa_categorias.items()):
            contexto = f"{str_mes}/{ano} {situacao}"
            self.log(f"Buscando categoria: {situacao}...")
            carga_principal = {'mes': str_mes, 'ano': str(ano), 'categorias_string': ids_categorias, 'nome': ''}
            try:
                resposta = self.session.post(self.url_principal, data=carga_principal)
                resposta.raise_for_status()
                lista_servidores, linhas_tabela = self._extrair_lista_servidores(resposta.text, contexto)
            except LayoutAlteradoError:
                raise
            except Exception as e:
                self.log(f"Erro ao buscar lista: {e}")
                self.validador.ocorrencia("lista_indisponivel", {"contexto": contexto, "erro": str(e)}, descarte=True)
                continue
            if not lista_servidores:
                self.log(f"Nenhum servidor encontrado para {situacao}.")
                continue
            self.validador.contagem(f"{contexto} linhas_lidas", linhas_tabela, len(lista_servidores))

            ids = [s['ID_Servidor_Completo'] for s in lista_servidores]
            if len(ids) != len(set(ids)):
                self.validador.ocorrencia("identificador_repetido_na_lista",
                                          {"contexto": contexto, "repeticoes": len(ids) - len(set(ids))})
            aceitos, com_detalhe = 0, 0
            for i, servidor in enumerate(lista_servidores):
                self.log(f"    [{i+1}/{len(lista_servidores)}] {servidor['Nome']}...")
                detalhes = self._buscar_detalhes_persistente(servidor['ID_Servidor_Completo'], servidor['Nome'])
                if self._avaliar_registro(servidor, detalhes, (mes, ano)):
                    tem_detalhe = detalhes is not None and "erro" not in detalhes
                    servidor['Detalhes_Remuneracao'] = detalhes if tem_detalhe else None
                    servidor['situacao'] = situacao
                    if tem_detalhe:  # só preenche o que a lista não trouxe (linha incompleta)
                        servidor['Nome'] = servidor['Nome'] or detalhes.get('nome')
                        servidor['Cargo_Principal'] = servidor['Cargo_Principal'] or detalhes.get('cargo')
                    dados_consolidados_mes.append(servidor)
                    aceitos += 1
                    com_detalhe += tem_detalhe
                time.sleep(self.atraso_requisicao_segundos)
            # A lista é a única contagem que o portal informa: cada linha precisa virar um registro gravado.
            self.validador.contagem(f"{contexto} gravados", len(lista_servidores), aceitos)
            self.validador.contagem(f"{contexto} detalhes", len(lista_servidores), com_detalhe)
            folhas = Counter(self._partes_id(s)[2] for s in ids)
            self.log(f"  {contexto}: {len(lista_servidores)} na lista, {aceitos} gravados, "
                     f"{com_detalhe} com detalhe, folhas {dict(folhas)}")

        if dados_consolidados_mes:
            self.save_data(dados_consolidados_mes, f"tce_sc_{str_mes}_{ano}.json")
        else:
            self.log(f"Sem dados encontrados para {str_mes}/{ano}")
        return len(dados_consolidados_mes)

    def scrape(self):
        if self.complemento_folha5:
            self.complemento_folha5.executar()
            return
        self._preparar_categorias()
        if self.competencia:
            mes, ano = self.competencia
            self._coletar_mes(ano, mes)
            return

        progress = self._load_progress()
        last_processed_year = progress.get('year', self.ano_inicio)
        last_processed_month = progress.get('month', 0)

        total_registros_salvos = 0
        now = datetime.now()

        for ano in range(last_processed_year, self.ano_fim + 1):
            start_month = last_processed_month + 1 if ano == last_processed_year else 1
            ultimo_mes = now.month if ano == now.year else 12
            for mes in range(start_month, ultimo_mes + 1):
                total_registros_salvos += self._coletar_mes(ano, mes)
                self._save_progress({'year': ano, 'month': mes})
        self.log(f"Total de registros processados: {total_registros_salvos}")


class ComplementoFolha5:
    """
    Recupera a folha 5 (13º) que a lista do portal deixou de oferecer em nov/2026. O detalhe continua
    respondendo ao identificador matrícula##mês##ano##5, então:
      - competências cobertas pela coleta anterior (cuja lista ainda mostrava a folha 5): reconsulta cada
        identificador ##5 antigo; o que a fonte devolve é gravado com os valores atuais
        (origem_coleta = "detalhe_por_identificador"); o que ela não devolve mais é copiado da coleta anterior
        (origem_coleta = "anterior_a_2026-11");
      - competências sem coleta anterior: sonda ##5 para cada matrícula listada no mês;
      - modo amostra (tamanho_amostra): só confere, sem gravar, se há folha 5 em meses cobertos que a lista
        antiga não trouxe — serve para decidir se a sondagem precisa ir além dos meses descobertos.
    Retomável: as competências concluídas ficam em progress_folha5.json na pasta da coleta nova.

    Por que dentro do coletor: reaproveita sessão, atrasos, espera em bloqueio e o validador, e o modo fica
    documentado junto do portal que o exige. Trade-off: o arquivo cresce, mas a lógica fica numa classe à parte.
    """

    ORIGEM_PRESERVADA = "anterior_a_2026-11"
    ORIGEM_DETALHE = "detalhe_por_identificador"
    PADRAO_ARQUIVO = re.compile(r"tce_sc_(\d{2})_(\d{4})\.json$")

    def __init__(self, coletor, pasta_anterior, tamanho_amostra=None):
        self.coletor = coletor
        self.anterior = Path(pasta_anterior)
        self.nova = Path(coletor.output_folder)
        self.tamanho_amostra = tamanho_amostra
        self.arquivo_progresso = self.nova / "progress_folha5.json"
        self.resumo = {"reconsultados": 0, "reconsultados_devolvidos": 0, "reconsultados_valores_diferentes": 0,
                       "preservados_por_ano": Counter(), "devolvidos_por_ano": Counter(),
                       "sondados": 0, "sondagem_encontrados_por_competencia": Counter(), "inconclusivos": 0}

    # ---------------------------------------------------------------- leitura

    def _competencia(self, caminho):
        m = self.PADRAO_ARQUIVO.search(caminho.name)
        return (int(m.group(1)), int(m.group(2))) if m else None

    @staticmethod
    def _ler(caminho):
        return json.loads(caminho.read_text(encoding="utf-8")) if caminho.exists() else []

    def _arquivos(self, pasta):
        return {c: p for p in pasta.glob("tce_sc_*_*.json") if (c := self._competencia(p))}

    def _folhas5_anteriores(self):
        por_competencia = defaultdict(list)
        for competencia, caminho in self._arquivos(self.anterior).items():
            for r in self._ler(caminho):
                if ScraperSC._partes_id(r.get("ID_Servidor_Completo"))[2] == "5":
                    por_competencia[competencia].append(r)
        return por_competencia

    @staticmethod
    def _ordem(competencia):
        return competencia[1], competencia[0]

    # ---------------------------------------------------------------- consulta

    def _consultar(self, id_servidor, base, competencia):
        """Detalhe ##5 → (registro, status). registro None quando a fonte não devolve ou o detalhe é descartado."""
        c = self.coletor
        detalhes = c._buscar_detalhes_persistente(id_servidor, base.get("Nome"))
        status = c.ultimo_status
        time.sleep(c.atraso_requisicao_segundos)
        if detalhes is None or "erro" in detalhes:
            return None, status if detalhes is None else detalhes.get("codigo", "erro")
        registro = {
            "ID_Servidor_Completo": id_servidor,
            "Matricula": ScraperSC._partes_id(id_servidor)[0],
            "Nome": base.get("Nome") or detalhes.get("nome"),
            "Cargo_Principal": base.get("Cargo_Principal") or detalhes.get("cargo"),
            "Tipo_Folha": base.get("Tipo_Folha"),
            "Salario_Liquido_R$": None,  # a lista não publica mais a folha 5
            "Detalhes_Remuneracao": detalhes,
            "situacao": base.get("situacao"),
            "origem_coleta": self.ORIGEM_DETALHE,
        }
        if not c._avaliar_registro(registro, detalhes, competencia, folhas_aceitas={"5"}):
            return None, "descartado"
        return registro, "ok"

    def _inconclusivo(self, status, contexto):
        """404 é a resposta normal para "não existe"; qualquer outra falha precisa ficar registrada."""
        if status in (404, "descartado"):
            return
        self.resumo["inconclusivos"] += 1
        self.coletor.validador.ocorrencia("folha5_consulta_inconclusiva", {"contexto": contexto, "status": str(status)})

    # ---------------------------------------------------------------- modos

    def _reconsultar(self, competencia, antigos, existentes):
        novos = []
        for antigo in antigos:
            id_servidor = antigo["ID_Servidor_Completo"]
            if id_servidor in existentes:
                continue
            self.resumo["reconsultados"] += 1
            registro, status = self._consultar(id_servidor, antigo, competencia)
            if registro:
                self.resumo["reconsultados_devolvidos"] += 1
                self.resumo["devolvidos_por_ano"][str(competencia[1])] += 1
                campos = ("totalProventos", "totalDescontos", "salarioLiquido")
                if any((antigo.get("Detalhes_Remuneracao") or {}).get(k) != registro["Detalhes_Remuneracao"].get(k)
                       for k in campos):
                    self.resumo["reconsultados_valores_diferentes"] += 1
                    self.coletor.validador.ocorrencia("folha5_valor_mudou_desde_coleta_anterior", {"id": id_servidor})
                novos.append(registro)
            else:
                self._inconclusivo(status, id_servidor)
                novos.append({**antigo, "origem_coleta": self.ORIGEM_PRESERVADA})
                self.resumo["preservados_por_ano"][str(competencia[1])] += 1
        return novos

    def _candidatos_sondagem(self, competencia, registros):
        """Uma consulta ##5 por matrícula listada no mês (o identificador ##5 usa o mesmo prefixo)."""
        mes, ano = competencia
        bases = {}
        for r in registros:
            matricula, _, folha = ScraperSC._partes_id(r.get("ID_Servidor_Completo"))
            if matricula and folha in ScraperSC.FOLHAS_LISTADAS:
                bases.setdefault(matricula, r)
        return [(f"{m}##{mes}##{ano}##5", base) for m, base in bases.items()]

    def _sondar(self, competencia, registros, existentes):
        novos = []
        for id_servidor, base in self._candidatos_sondagem(competencia, registros):
            if id_servidor in existentes:
                continue
            self.resumo["sondados"] += 1
            registro, status = self._consultar(id_servidor, base, competencia)
            if registro:
                novos.append(registro)
                self.resumo["sondagem_encontrados_por_competencia"][f"{competencia[0]:02d}/{competencia[1]}"] += 1
            else:
                self._inconclusivo(status, id_servidor)
        return novos

    def _amostrar_cobertas(self, cobertas, antigas):
        """Sem gravar: procura ##5 em meses cobertos para matrículas que a lista antiga não mostrou com folha 5."""
        rng = random.Random(20261110)
        candidatos = defaultdict(list)  # estrato → [(id, base, competencia)]
        for competencia in cobertas:
            ids_antigos = {r["ID_Servidor_Completo"] for r in antigas.get(competencia, [])}
            registros = self._ler(self.nova / f"tce_sc_{competencia[0]:02d}_{competencia[1]}.json")
            for id_servidor, base in self._candidatos_sondagem(competencia, registros):
                if id_servidor not in ids_antigos:
                    estrato = ("dezembro" if competencia[0] == 12 else "outros_meses", base.get("situacao"))
                    candidatos[estrato].append((id_servidor, base, competencia))
        por_estrato = max(1, self.tamanho_amostra // max(1, len(candidatos)))
        achados, consultados = [], Counter()
        for estrato, lista in sorted(candidatos.items(), key=lambda x: str(x[0])):
            for id_servidor, base, competencia in rng.sample(lista, min(por_estrato, len(lista))):
                consultados[" ".join(map(str, estrato))] += 1
                registro, status = self._consultar(id_servidor, base, competencia)
                if registro:
                    achados.append({"id": id_servidor, "situacao": base.get("situacao"),
                                    "liquido": registro["Detalhes_Remuneracao"].get("salarioLiquido")})
                else:
                    self._inconclusivo(status, id_servidor)
        resultado = {"consultados_por_estrato": dict(consultados), "encontrados": achados,
                     "candidatos_por_estrato": {" ".join(map(str, k)): len(v) for k, v in candidatos.items()}}
        self._gravar_json(self.coletor.pasta_logs / "folha5_amostra_meses_cobertos.json", resultado)
        self.coletor.log(f"Amostra em meses cobertos: {sum(consultados.values())} consultas, {len(achados)} folhas 5 encontradas.")

    # ---------------------------------------------------------------- execução

    @staticmethod
    def _gravar_json(caminho, conteudo):
        Path(caminho).write_text(json.dumps(conteudo, ensure_ascii=False, indent=4, default=dict), encoding="utf-8")

    def executar(self):
        antigas = self._folhas5_anteriores()
        cobertas = set(self._arquivos(self.anterior))
        novas = self._arquivos(self.nova)
        if self.tamanho_amostra:
            self._amostrar_cobertas(sorted(cobertas & set(novas), key=self._ordem), antigas)
            return
        concluidas = {tuple(c) for c in self._ler(self.arquivo_progresso)}
        caminho_resumo = self.coletor.pasta_logs / "folha5_resumo.json"
        if caminho_resumo.exists():  # retomada: soma ao que já foi feito
            anterior = self._ler(caminho_resumo)
            for chave, v in anterior.items():
                self.resumo[chave] = Counter(v) if isinstance(self.resumo.get(chave), Counter) else v
        for competencia in sorted(set(novas) | set(antigas), key=self._ordem):
            if competencia in concluidas:
                continue
            destino = self.nova / f"tce_sc_{competencia[0]:02d}_{competencia[1]}.json"
            registros = self._ler(destino)
            existentes = {r.get("ID_Servidor_Completo") for r in registros}
            if competencia in cobertas:
                self.coletor.log(f"Folha 5 {competencia[0]:02d}/{competencia[1]}: reconsulta de {len(antigas.get(competencia, []))} ids antigos")
                novos = self._reconsultar(competencia, antigas.get(competencia, []), existentes)
            else:
                self.coletor.log(f"Folha 5 {competencia[0]:02d}/{competencia[1]}: sondagem")
                novos = self._sondar(competencia, registros, existentes)
            if novos:
                self.coletor.save_data(registros + novos, destino.name)
            concluidas.add(competencia)
            self._gravar_json(self.arquivo_progresso, sorted(concluidas, key=self._ordem))
            self._gravar_json(caminho_resumo, self.resumo)
            self.coletor.log(f"  {competencia[0]:02d}/{competencia[1]}: {len(novos)} folhas 5 acrescentadas")
        self.coletor.log(f"Resumo folha 5: {json.dumps(self.resumo, ensure_ascii=False, default=dict)}")


if __name__ == "__main__":
    parser = ScraperSC.parser_cli("Coletor do TCE-SC")
    parser.add_argument("--complementar-folha5", metavar="PASTA_ANTERIOR",
                        help="Depois da coleta: reconsulta/preserva a folha 5 da coleta anterior e sonda ##5 "
                             "nas competências que ela não cobre (grava em --pasta-saida).")
    parser.add_argument("--amostra-folha5", type=int, metavar="N",
                        help="Com --complementar-folha5: só confere N ##5 em meses cobertos, sem gravar.")
    args = parser.parse_args()
    coletor = ScraperSC(args.pasta_saida, args.competencia, args.pasta_logs)
    if args.complementar_folha5:
        coletor.complemento_folha5 = ComplementoFolha5(coletor, args.complementar_folha5, args.amostra_folha5)
    coletor.run()
