from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs
import requests
import urllib3
import json
import re


class ScraperES(RequestsScraper):
    """
    Coletor do TCE-ES (portal "Acesso Identificado", módulo RH, consulta pública sem login).

    O portal migrou em 2026 de /Servidores para /Rh/Servidores: o formulário passou a exigir o token
    antifalsificação do ASP.NET e ganhou filtros de mês e ano; o detalhe passou a separar créditos
    remuneratórios e indenizatórios. O coletor antigo recebia 404 na lista e, se a lista voltasse,
    gravaria históricos vazios porque os campos ocultos do detalhe mudaram de nome — sem nenhum aviso.

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_es_*.jsonl:
      - layout: cabeçalhos da lista e os três campos ocultos (JSON) do detalhe;
      - contagem: servidores na lista x servidores com lançamentos na competência;
      - competência: a coluna "Competência" da lista e a referência dos lançamentos batem com o mês pedido;
      - campos obrigatórios: matrícula e nome;
      - total: "Remuneração" exibida na lista = créditos − descontos do detalhe.
    """

    URL_RAIZ = "https://acessoidentificado.tcees.tc.br"
    URL_LISTA = URL_RAIZ + "/Rh/Servidores"
    COLUNAS = ["Membro / Procurador / Servidor", "Lotação", "Cargo / Função", "Exercício", "Afastamento",
               "Carga hr.", "Competência", "Remuneração", "Situação"]
    CAMPOS_DETALHE = {"conteudo-table-CreditoRemuneratorio": "creditos",
                      "conteudo-table-CreditoIndenizatorio": "creditos",
                      "conteudo-table-Desconto": "descontos"}
    MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro"]

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None):
        super().__init__("TCE-ES", pasta_saida or "Dados_ES")
        self.ano_limite = 2020
        self.competencia = competencia
        self.situacoes = [("Ativo", "0"), ("Inativo", "1"), ("Exonerado", "2")]
        self.session.headers.update({"Origin": self.URL_RAIZ, "Referer": self.URL_LISTA + "/"})
        self.validador = ValidadorColeta("ES", pasta_logs)
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def _limpar_texto(self, texto):
        if not texto: return ""
        return " ".join(texto.split())

    def _mes_do_texto(self, texto):
        """'Outubro / 2026' → (10, 2026)."""
        m = re.match(r"\s*(\S+)\s*/\s*(\d{4})", texto or "")
        if not m or m.group(1).lower() not in self.MESES:
            return None
        return self.MESES.index(m.group(1).lower()) + 1, int(m.group(2))

    # ------------------------------------------------------------------
    # Lista
    # ------------------------------------------------------------------

    def _token(self):
        resposta = self.session.get(self.URL_LISTA + "/", verify=False, timeout=60)
        resposta.raise_for_status()
        campo = BeautifulSoup(resposta.text, "html.parser").find("input", {"name": "__RequestVerificationToken"})
        if not campo:
            self.validador.ocorrencia("layout_alterado", {"contexto": "token do formulário ausente"}, descarte=True)
            raise LayoutAlteradoError("Formulário do TCE-ES sem __RequestVerificationToken")
        return campo["value"]

    def _listar(self, nome_situacao, id_situacao):
        carga = {"NomeFiltro": "", "MatriculaFiltro": "", "IdSetorFiltro": "", "IdCargoOuFuncaoFiltro": "",
                 "IdcSituacaoEnum": id_situacao, "__RequestVerificationToken": self._token()}
        if self.competencia:
            carga.update({"MesFiltro": str(self.competencia[0]), "AnoFiltro": str(self.competencia[1])})
        resposta = self.session.post(self.URL_LISTA, data=carga, verify=False, timeout=120)
        resposta.raise_for_status()
        sopa = BeautifulSoup(resposta.text, "html.parser")
        contexto = f"lista {nome_situacao}"
        self.validador.layout(contexto, self.COLUNAS, [th.get_text(" ", strip=True) for th in sopa.select("thead th")], ordem=True)

        servidores = []
        for linha in sopa.select("tbody tr"):
            colunas = linha.find_all("td")
            link = colunas[0].find("a") if colunas else None
            if len(colunas) < len(self.COLUNAS) or not link:
                continue
            consulta = parse_qs(urlparse(link["href"]).query)
            servidor = {
                "url": link["href"],
                "matricula": (consulta.get("matricula") or [""])[0],
                "nome": self._limpar_texto(link.get_text()),
                "lotacao": self._limpar_texto(colunas[1].get_text()),
                "cargo": self._limpar_texto(colunas[2].get_text()),
                "competencia_lista": self._mes_do_texto(colunas[6].get_text(" ", strip=True)),
                "liquido_lista": self.limpar_numero_br(colunas[7].get_text(" ", strip=True)),
                "situacao": nome_situacao,
            }
            if self.validador.campos(f"{contexto} {servidor['nome']}", servidor, ("matricula", "nome")):
                servidores.append(servidor)
        return servidores

    # ------------------------------------------------------------------
    # Detalhe
    # ------------------------------------------------------------------

    def _historico(self, url_relativa):
        """Lançamentos do servidor (todo o histórico), separados em créditos e descontos."""
        resposta = self.session.get(self.URL_RAIZ + url_relativa, verify=False, timeout=120,
                                    headers={"X-Requested-With": "XMLHttpRequest"})
        resposta.raise_for_status()
        sopa = BeautifulSoup(resposta.text, "html.parser")
        campos = {c.get("id"): c.get("value") for c in sopa.find_all("input") if c.get("id") in self.CAMPOS_DETALHE}
        # Cada campo só aparece se o servidor tem lançamentos daquela natureza; nenhum deles = layout mudou.
        if not campos:
            self.validador.layout(f"detalhe {url_relativa}", list(self.CAMPOS_DETALHE), [])
        lancamentos = {"creditos": [], "descontos": []}
        for campo, valor in campos.items():
            natureza = campo.rsplit("-", 1)[-1]
            for item in json.loads(valor or "[]"):
                lancamentos[self.CAMPOS_DETALHE[campo]].append({**item, "Natureza": natureza})
        return lancamentos

    def _registros_mensais(self, lancamentos, servidor):
        """Agrupa os lançamentos por competência no formato já consumido pela normalização."""
        info_base = {k: servidor[k] for k in ("matricula", "nome", "cargo", "lotacao", "situacao")}
        mapa = {}
        for tipo, itens in lancamentos.items():
            for item in itens:
                ano, mes = item.get("AnoReferencia"), item.get("MesReferencia")
                if not ano or int(ano) < self.ano_limite:
                    continue
                if self.competencia and (int(mes), int(ano)) != tuple(self.competencia):
                    continue
                registro = mapa.setdefault((int(ano), int(mes)), {
                    **info_base, "ano": int(ano), "mes": int(mes), "mes_ano": f"{int(mes):02d}/{ano}",
                    "financeiro": {"creditos": [], "descontos": []},
                })
                registro["financeiro"][tipo].append({"descricao": item.get("DescricaoEvento"),
                                                     "valor": item.get("ValorEvento"),
                                                     "natureza": item.get("Natureza")})
        return list(mapa.values())

    def _conferir_competencia(self, servidor, registros):
        """Com --competencia: o detalhe tem lançamentos do mês pedido e o líquido exibido na lista confere."""
        contexto = f"{servidor['matricula']} {servidor['nome']}"
        if not registros:
            self.validador.ocorrencia("sem_lancamentos_na_competencia", {"contexto": contexto})
            return False
        fin = registros[0]["financeiro"]
        liquido = sum(c["valor"] for c in fin["creditos"]) - sum(abs(d["valor"]) for d in fin["descontos"])
        self.validador.total(contexto, "liquido_lista_x_detalhe", liquido, servidor["liquido_lista"])
        return True

    # ------------------------------------------------------------------
    # Coleta
    # ------------------------------------------------------------------

    def _salvar_buffer(self, buffer_por_mes):
        for mes_ano, registros in buffer_por_mes.items():
            self.save_data_merge(registros, f"tce_es_{mes_ano.replace('/', '_')}.json", ['matricula', 'mes_ano'])
        buffer_por_mes.clear()

    def scrape(self):
        progress = self._load_progress()
        processed_matriculas = set(progress.get('processed_matriculas', []))
        buffer_por_mes, lote, tamanho_lote = {}, 0, 50

        for nome_situacao, id_situacao in self.situacoes:
            self.log(f"Processando Situacao: {nome_situacao}")
            try:
                servidores = self._listar(nome_situacao, id_situacao)
            except LayoutAlteradoError:
                raise
            except Exception as e:
                self.log(f"Erro ao buscar lista para {nome_situacao}: {e}")
                self.validador.ocorrencia("lista_indisponivel", {"situacao": nome_situacao, "erro": str(e)}, descarte=True)
                continue
            self.log(f"Encontrados {len(servidores)} servidores na lista.")

            if self.competencia:
                # Mesmo filtrada pelo mês, a lista de inativos e exonerados traz cada um com a última competência
                # que tem. Só as linhas do mês pedido entram; as demais são contadas em um aviso agregado.
                outras = [s for s in servidores if s["competencia_lista"] != tuple(self.competencia)]
                servidores = [s for s in servidores if s["competencia_lista"] == tuple(self.competencia)]
                if outras:
                    self.validador.ocorrencia("lista_com_outra_competencia",
                                              {"situacao": nome_situacao, "linhas": len(outras)})
                self.log(f"Na competência pedida: {len(servidores)} (outras competências: {len(outras)}).")

            com_dados = 0
            for i, servidor in enumerate(servidores):
                matricula = servidor["matricula"]
                if matricula in processed_matriculas:
                    continue
                self.log(f"  [{i+1}/{len(servidores)}] {servidor['nome']}...")
                try:
                    registros = self._registros_mensais(self._historico(servidor["url"]), servidor)
                except LayoutAlteradoError:
                    raise
                except requests.exceptions.RequestException as e:
                    self.log(f"  Erro de rede. Servidor {matricula} NAO marcado como processado: {e}")
                    continue
                if self.competencia and not self._conferir_competencia(servidor, registros):
                    processed_matriculas.add(matricula)
                    continue
                com_dados += bool(registros)
                for registro in registros:
                    buffer_por_mes.setdefault(registro["mes_ano"], []).append(registro)

                processed_matriculas.add(matricula)
                lote += 1
                if lote >= tamanho_lote:
                    self.log("Limite do lote atingido. Salvando e atualizando progresso...")
                    self._salvar_buffer(buffer_por_mes)
                    lote = 0
                    self._save_progress({'processed_matriculas': list(processed_matriculas)})

            if self.competencia:
                # A lista filtrada pelo mês é a contagem informada pelo portal para aquela competência.
                self.validador.contagem(f"{self.competencia[0]:02d}/{self.competencia[1]} {nome_situacao}",
                                        len(servidores), com_dados)
            self.log(f"Concluido {nome_situacao}: {com_dados} servidor(es) com lançamentos.")

        self.log("Salvando buffer final e atualizando progresso...")
        self._salvar_buffer(buffer_por_mes)
        self._save_progress({'processed_matriculas': list(processed_matriculas)})


if __name__ == "__main__":
    args = ScraperES.parser_cli("Coletor do TCE-ES").parse_args()
    ScraperES(args.pasta_saida, args.competencia, args.pasta_logs).run()
