from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from datetime import datetime
import time
import requests
import json
import re
import unicodedata


class ScraperSC(RequestsScraper):
    """
    Coletor do TCE-SC (contracheque externo: lista por mês e categoria + detalhe JSON por folha).

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_sc_*.jsonl:
      - layout: colunas da lista lidas pelo nome do cabeçalho; categorias do formulário iguais às do coletor;
      - contagem: linhas da lista x detalhes obtidos; identificadores repetidos;
      - competência: mês/ano do identificador (matrícula##mês##ano##folha) e o texto "mesAno" do detalhe
        batem com o mês pedido;
      - campos obrigatórios do detalhe: proventos, descontos e os três totais;
      - totais: soma dos proventos = totalProventos; soma dos descontos = totalDescontos;
        totalProventos − totalDescontos = salarioLiquido; líquido da lista = líquido do detalhe.

    Em nov/2026 o portal trocou as colunas da lista (Nome | Cargo | Tipo de Folha | Salário Líquido para
    Matrícula | Servidor | Cargo | Folha Consolidada) e deixou de listar a folha 5 (13º), inclusive em meses
    antigos; as folhas 1, 7 (estagiários) e 90 (pensionistas) continuam listadas.
    O coletor antigo, que lia por posição, teria gravado a matrícula no campo Nome sem perceber.
    """

    COLUNAS = {"matricula": "Matrícula", "nome": "Servidor", "cargo": "Cargo", "liquido": "Folha Consolidada"}
    OBRIGATORIOS_DETALHE = ("proventos", "descontos", "totalProventos", "totalDescontos", "salarioLiquido", "mesAno")
    MESES = ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro"]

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
        self._categorias_conferidas = False

    def _limpar_salario_para_float(self, salario_str):
        if not salario_str: return 0.0
        str_limpa = salario_str.replace('.', '').replace(',', '.')
        try:
            return float(str_limpa)
        except ValueError:
            return 0.0

    def _mes_do_texto(self, texto):
        """'Setembro - Ano: 2026' → (9, 2026)."""
        sem_acento = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()
        m = re.match(r"\s*([a-z]+)\s*-\s*ano:\s*(\d{4})", sem_acento)
        if not m or m.group(1) not in self.MESES:
            return None
        return self.MESES.index(m.group(1)) + 1, int(m.group(2))

    def _conferir_categorias(self, sopa):
        """As categorias agrupadas pelo coletor precisam continuar sendo as opções do formulário."""
        if self._categorias_conferidas:
            return
        select = sopa.find("select", {"name": "categorias_string"})
        opcoes = [o.get("value") for o in select.find_all("option")] if select else []
        self.validador.layout("formulário: categorias", list(self.mapa_categorias.values()), opcoes)
        self._categorias_conferidas = True

    def _extrair_lista_servidores(self, conteudo_html, contexto):
        sopa = BeautifulSoup(conteudo_html, 'html.parser')
        self._conferir_categorias(sopa)
        corpo_tabela = sopa.find('tbody', id='tabelaFolhasBody')
        if not corpo_tabela:
            return []
        cabecalho = [th.get_text(" ", strip=True) for th in corpo_tabela.find_parent('table').select('thead th')]
        self.validador.layout(contexto, list(self.COLUNAS.values()), cabecalho)
        indice = {chave: cabecalho.index(rotulo) for chave, rotulo in self.COLUNAS.items()}

        lista_servidores = []
        for linha in corpo_tabela.find_all('tr'):
            celulas = [c.get_text(" ", strip=True) for c in linha.find_all('td')]
            if len(celulas) != len(cabecalho):
                self.validador.ocorrencia("linha_incompleta", {"contexto": contexto, "celulas": celulas}, descarte=True)
                continue
            lista_servidores.append({
                'ID_Servidor_Completo': linha.get('data-id-servidor'),
                'Matricula': celulas[indice["matricula"]],
                'Nome': celulas[indice["nome"]],
                'Cargo_Principal': celulas[indice["cargo"]],
                # A coluna "Tipo de Folha" deixou de ser publicada; o nº da folha segue no identificador.
                'Tipo_Folha': None,
                'Salario_Liquido_R$': self._limpar_salario_para_float(celulas[indice["liquido"]]),
            })
        return lista_servidores

    def _buscar_detalhes_persistente(self, id_servidor, nome_servidor):
        carga_dados = {'servidorId': id_servidor}
        while True:
            try:
                resposta = self.session.post(self.url_detalhes, json=carga_dados)
                resposta.raise_for_status()
                detalhes_brutos = resposta.json()
                if 'proventos' in detalhes_brutos:
                    detalhes_brutos['proventos'] = [self._item(i) for i in detalhes_brutos['proventos']]
                if 'descontos' in detalhes_brutos:
                    detalhes_brutos['descontos'] = [self._item(i) for i in detalhes_brutos['descontos']]
                return detalhes_brutos
            except requests.exceptions.HTTPError as erro_http:
                codigo_status = erro_http.response.status_code
                if codigo_status in [403, 429, 500, 502, 503, 504]:
                    self.log(f"Bloqueio/Erro ({codigo_status}). Aguardando {self.tempo_espera_bloqueio_segundos}s...")
                    time.sleep(self.tempo_espera_bloqueio_segundos)
                    continue
                else:
                    self.log(f"Erro irrecuperavel {codigo_status} para {nome_servidor}. Pulando.")
                    return None
            except requests.exceptions.RequestException:
                self.log("Erro de conexao. Aguardando 30s...")
                time.sleep(30)
                continue
            except json.JSONDecodeError:
                self.log(f"Resposta JSON invalida para {nome_servidor}. Pulando.")
                return None

    @staticmethod
    def _item(item):
        """O portal já publicou itens como [descrição, valor] e hoje publica {descricao, valor}."""
        if isinstance(item, dict):
            return {"descricao": item.get("descricao"), "valor": item.get("valor")}
        return {"descricao": item[0], "valor": item[1]}

    def _validar_detalhe(self, servidor, detalhes, competencia):
        """Confere identificador, competência, campos e totais de um detalhe; False se o registro não serve."""
        contexto = f"{servidor['ID_Servidor_Completo']} {servidor['Nome']}"
        partes = (servidor['ID_Servidor_Completo'] or "").split("##")
        try:
            pelo_id = (int(partes[1]), int(partes[2]))
        except (IndexError, ValueError):
            pelo_id = None
        if not self.validador.competencia(f"{contexto} [identificador]", competencia, pelo_id):
            return False
        if detalhes is None:
            self.validador.ocorrencia("detalhe_indisponivel", {"contexto": contexto})
            return True  # mantido como antes: a normalização descarta e registra "sem_detalhes_de_remuneracao"
        if not self.validador.campos(contexto, detalhes, self.OBRIGATORIOS_DETALHE):
            return False
        if not self.validador.competencia(f"{contexto} [mesAno]", competencia, self._mes_do_texto(detalhes["mesAno"])):
            return False

        valor = self._limpar_salario_para_float
        prov, desc, liq = valor(detalhes["totalProventos"]), valor(detalhes["totalDescontos"]), valor(detalhes["salarioLiquido"])
        self.validador.total(contexto, "total_proventos", sum(valor(i["valor"]) for i in detalhes["proventos"]), prov)
        self.validador.total(contexto, "total_descontos", sum(valor(i["valor"]) for i in detalhes["descontos"]), desc)
        self.validador.total(contexto, "salario_liquido", prov - desc, liq)
        self.validador.total(contexto, "liquido_lista_x_detalhe", servidor['Salario_Liquido_R$'], liq)
        return True

    def _coletar_mes(self, ano, mes):
        str_mes = str(mes).zfill(2)
        self.log(f"Processando: {str_mes}/{ano}")
        dados_consolidados_mes = []
        for situacao, ids_categorias in self.mapa_categorias.items():
            contexto = f"{str_mes}/{ano} {situacao}"
            self.log(f"Buscando categoria: {situacao}...")
            carga_principal = {'mes': str_mes, 'ano': str(ano), 'categorias_string': ids_categorias, 'nome': ''}
            try:
                resposta = self.session.post(self.url_principal, data=carga_principal)
                resposta.raise_for_status()
                lista_servidores = self._extrair_lista_servidores(resposta.text, contexto)
            except LayoutAlteradoError:
                raise
            except Exception as e:
                self.log(f"Erro ao buscar lista: {e}")
                self.validador.ocorrencia("lista_indisponivel", {"contexto": contexto, "erro": str(e)}, descarte=True)
                continue
            if not lista_servidores:
                self.log(f"Nenhum servidor encontrado para {situacao}.")
                continue

            ids = [s['ID_Servidor_Completo'] for s in lista_servidores]
            if len(ids) != len(set(ids)):
                self.validador.ocorrencia("identificador_repetido_na_lista",
                                          {"contexto": contexto, "repeticoes": len(ids) - len(set(ids))})
            aceitos, com_detalhe = 0, 0
            for i, servidor in enumerate(lista_servidores):
                self.log(f"    [{i+1}/{len(lista_servidores)}] {servidor['Nome']}...")
                detalhes = self._buscar_detalhes_persistente(servidor['ID_Servidor_Completo'], servidor['Nome'])
                if self._validar_detalhe(servidor, detalhes, (mes, ano)):
                    servidor['Detalhes_Remuneracao'] = detalhes
                    servidor['situacao'] = situacao
                    dados_consolidados_mes.append(servidor)
                    aceitos += 1
                    com_detalhe += detalhes is not None
                time.sleep(self.atraso_requisicao_segundos)
            # A lista é a única contagem que o portal informa: cada linha precisa virar um detalhe válido.
            self.validador.contagem(f"{contexto} detalhes", len(lista_servidores), com_detalhe)
            self.log(f"  {contexto}: {len(lista_servidores)} na lista, {aceitos} aceitos, {com_detalhe} com detalhe")

        if dados_consolidados_mes:
            self.save_data(dados_consolidados_mes, f"tce_sc_{str_mes}_{ano}.json")
        else:
            self.log(f"Sem dados encontrados para {str_mes}/{ano}")
        return len(dados_consolidados_mes)

    def scrape(self):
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


if __name__ == "__main__":
    args = ScraperSC.parser_cli("Coletor do TCE-SC").parse_args()
    ScraperSC(args.pasta_saida, args.competencia, args.pasta_logs).run()
