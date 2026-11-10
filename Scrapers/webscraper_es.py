from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta, LayoutAlteradoError
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs
import requests
import urllib3
import json
import os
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
      - campos obrigatórios: só a matrícula (nome ausente vira aviso; lançamento sem mês/ano de referência
        também vira aviso, pois não há competência onde gravá-lo);
      - total: "Remuneração" exibida na lista = créditos − descontos do detalhe;
      - contagem por competência na coleta completa: registros gravados x servidores da lista filtrada
        pelo mês (situação "Todos") cuja coluna "Competência" é o próprio mês.

    Detalhe sem nenhum dos três campos ocultos não derruba mais a coleta: se a ficha do servidor está lá
    (texto "Matrícula:"), é servidor sem lançamentos (ex.: posse e vacância no mesmo mês) e vira aviso;
    só a ausência da ficha caracteriza mudança de layout.

    Desde a migração o portal publica DIÁRIAS como crédito indenizatório. O coletor guarda a natureza de
    cada lançamento ("CreditoRemuneratorio", "CreditoIndenizatorio", "Desconto") para que a normalização
    possa separá-las; aqui nada é excluído.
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
        # As três situações somam a opção "Todos" do portal (528 + 275 + 819 = 1.622 em nov/2026).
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

    def _listar(self, nome_situacao, id_situacao, competencia=None):
        competencia = competencia or self.competencia
        carga = {"NomeFiltro": "", "MatriculaFiltro": "", "IdSetorFiltro": "", "IdCargoOuFuncaoFiltro": "",
                 "IdcSituacaoEnum": id_situacao, "__RequestVerificationToken": self._token()}
        if competencia:
            carga.update({"MesFiltro": str(competencia[0]), "AnoFiltro": str(competencia[1])})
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
            if not self.validador.campos(f"{contexto} {servidor['nome']}", servidor, ("matricula",)):
                continue
            if not servidor["nome"]:
                self.validador.ocorrencia("campo_descritivo_ausente",
                                          {"contexto": f"{contexto} {servidor['matricula']}", "campos": ["nome"]})
            servidores.append(servidor)
        return servidores

    # ------------------------------------------------------------------
    # Detalhe
    # ------------------------------------------------------------------

    # A "situacao" vem da lista e é a ATUAL (o filtro de situação do portal não é histórico): quem era ativo em
    # 2021 e se aposentou depois aparece como "Inativo" em todos os meses. As datas da ficha permitem à
    # normalização derivar a situação na competência (vacância posterior ao mês = ainda ativo naquele mês).
    _RE_FICHA = {
        "vinculo":            re.compile(r"Vínculo:\s*(.+?)\s+Situação:"),
        "situacao_ficha":     re.compile(r"Situação:\s*(\S+)"),
        "entrada_exercicio":  re.compile(r"Entrada em exercício:\s*(\d{2}/\d{2}/\d{4})"),
        "vacancia":           re.compile(r"Vacância:\s*(\d{2}/\d{2}/\d{4})"),
    }

    def _ficha(self, texto):
        """Atributos do cabeçalho do detalhe: vínculo, situação atual e datas de exercício e vacância."""
        ficha = {}
        for campo, regex in self._RE_FICHA.items():
            m = regex.search(texto)
            ficha[campo] = m.group(1) if m else None
        return ficha

    def _historico(self, url_relativa):
        """Lançamentos do servidor (todo o histórico), separados em créditos e descontos."""
        resposta = self.session.get(self.URL_RAIZ + url_relativa, verify=False, timeout=120,
                                    headers={"X-Requested-With": "XMLHttpRequest"})
        resposta.raise_for_status()
        sopa = BeautifulSoup(resposta.text, "html.parser")
        campos = {c.get("id"): c.get("value") for c in sopa.find_all("input") if c.get("id") in self.CAMPOS_DETALHE}
        texto = " ".join(sopa.get_text(" ").split())
        lancamentos = {"creditos": [], "descontos": [], "ficha": self._ficha(texto)}
        # Cada campo só aparece se o servidor tem lançamentos daquela natureza.
        if not campos:
            if "Matrícula:" in texto:
                self.validador.ocorrencia("servidor_sem_lancamentos", {"contexto": url_relativa})
            elif "não encontrado" in texto:
                self.validador.ocorrencia("servidor_nao_encontrado_no_detalhe", {"contexto": url_relativa})
            else:
                self.validador.layout(f"detalhe {url_relativa}", list(self.CAMPOS_DETALHE), [])
            return lancamentos
        for campo, valor in campos.items():
            natureza = campo.rsplit("-", 1)[-1]
            for item in json.loads(valor or "[]"):
                lancamentos[self.CAMPOS_DETALHE[campo]].append({**item, "Natureza": natureza})
        return lancamentos

    def _registros_mensais(self, lancamentos, servidor):
        """Agrupa os lançamentos por competência no formato já consumido pela normalização."""
        info_base = {k: servidor[k] for k in ("matricula", "nome", "cargo", "lotacao", "situacao")}
        info_base.update(lancamentos.get("ficha") or {})
        mapa = {}
        for tipo in ("creditos", "descontos"):
            for item in lancamentos[tipo]:
                ano, mes = item.get("AnoReferencia"), item.get("MesReferencia")
                if not ano or not mes:
                    self.validador.ocorrencia("lancamento_sem_competencia",
                                              {"matricula": servidor["matricula"], "item": item})
                    continue
                if int(ano) < self.ano_limite:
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
        if not self.competencia:
            self._conferir_contagens_mensais()

    def _conferir_contagens_mensais(self):
        """
        Na coleta completa a lista não é filtrada por mês, então a contagem é conferida no fim: para cada
        arquivo gravado, a lista do portal filtrada pelo mês (situação "Todos") dá quantos servidores têm
        aquela competência na coluna "Competência"; o número de registros gravados no mês deve bater.
        """
        for nome in sorted(os.listdir(self.output_folder)):
            m = re.fullmatch(r"tce_es_(\d{2})_(\d{4})\.json", nome)
            if not m:
                continue
            mes, ano = int(m.group(1)), int(m.group(2))
            with open(os.path.join(self.output_folder, nome), encoding="utf-8") as f:
                gravados = len(json.load(f))
            try:
                lista = self._listar("Todos", "", (mes, ano))
            except LayoutAlteradoError:
                raise
            except Exception as e:
                self.validador.ocorrencia("lista_indisponivel", {"contexto": f"contagem {mes:02d}/{ano}", "erro": str(e)})
                continue
            informada = sum(1 for s in lista if s["competencia_lista"] == (mes, ano))
            ok = self.validador.contagem(f"{mes:02d}/{ano} Todos", informada, gravados)
            self.log(f"Contagem {mes:02d}/{ano}: portal {informada}, gravados {gravados}{'' if ok else '  <-- DIVERGE'}")


if __name__ == "__main__":
    args = ScraperES.parser_cli("Coletor do TCE-ES").parse_args()
    ScraperES(args.pasta_saida, args.competencia, args.pasta_logs).run()
