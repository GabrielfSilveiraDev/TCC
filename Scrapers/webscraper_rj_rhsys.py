from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta
from concurrent.futures import ThreadPoolExecutor
import threading
import requests
import json
import time


class FormatoRJ:
    """Utilitários de formato compartilhados pelas duas leituras de contracheque."""

    @staticmethod
    def brl(valor):
        """41885.94 → 'R$41.885,94' (o formato do portal antigo do RJ, lido por limpar_numero_br)."""
        texto = f"{abs(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"R${'-' if valor < 0 else ''}{texto}"

    @staticmethod
    def json_meta(texto):
        try:
            return json.loads(texto)
        except (TypeError, ValueError):
            return {}


class ContrachequeRHSys:
    """
    Contracheque da consulta geral do RHSys (servidores e, até 08/2026, membros).

    A API devolve colunas agregadas (numeradas como no antigo Anexo VIII do CNJ) e a lista de rubricas que as
    compõem (`detalhesValorColuna`). As colunas publicadas não servem como totais, por dois motivos vistos em
    nov/2026:
      - descontos do 13º (IR e previdência) aparecem em duas colunas ao mesmo tempo, na do 13º, que já vem
        líquida, e na de IR/Previdência, de modo que "Remuneração após deduções (13)" desconta duas vezes;
      - a coluna (14) "Outros Valores Indenizatórios" (vale-refeição, licença retributiva...) fica fora do líquido
        publicado, embora seja paga.
      - a mesma rubrica (mesma conta, sinal e valor) pode estar em duas colunas: além do 13º (IR, previdência,
        abono e consignações do 13º), devoluções como "DEV G EXTEMP MAG" em Indenizações e Outras Verbas.
    Por isso as categorias e os totais são recompostos pelas rubricas, cada rubrica contada uma vez: a cópia
    repetida em outra coluna é descartada, mantendo-se a que não está na coluna do 13º. Devoluções (sinal −) em
    coluna de crédito ("DEV. CCDAL ISENTO" em FG/CC, "DEV REP GAB"...) vão para "Outros Descontos", como fazia o
    portal antigo. As colunas e o líquido publicados são gravados à parte, sem alteração.

    O `remuneracao` segue os rótulos e a ordem do portal antigo (créditos, Total Bruto, descontos, Total Descontos,
    Total Liquido), com valores 'R$...' e só as categorias com valor, para a normalização do RJ ler os dois do
    mesmo jeito. As categorias novas são "13º Salário" e "Outros Valores Indenizatórios".
    """

    CREDITOS = {
        "vlremuneracaoefetivo": "Remuneração Cargo Efetivo",
        "vlroutrasrem": "Outras Verbas Remuneratórias",
        "vlrfgcc": "Função Gratificada/Cargo em Comissão",
        "vlrabonopermanencia": "Abono de Permanência",
        "vlrindenizacoes": "Indenizações",
        "vlrferias": "Férias",
        "vlr13": "13º Salário",
        "vlroutrosindeniz": "Outros Valores Indenizatórios",
    }
    DESCONTOS = {
        "vlrredutor": "Redutor",
        "vlrirrf": "Imposto de Renda",
        "vlrprevidencia": "Previdência",
        "vlrpensao": "Pensão Alimentícia",
        "vlroutrosdesc": "Outros Descontos",
    }
    LIQUIDO_PUBLICADO = "vlrendimentoliquido"
    COLUNA_13 = "vlr13"
    # Desconto que só aparece na coluna do 13º vai para a categoria pelo nome da rubrica (ex.: "RIO PREV. 13 SAL").
    DESCONTO_13_POR_NOME = (("RENDA", "vlrirrf"), ("IRRF", "vlrirrf"), ("PREV", "vlrprevidencia"),
                            ("INSS", "vlrprevidencia"), ("PENS", "vlrpensao"))
    CABECALHO = {"admissao": "data_admissao", "dt_exoneracao": "data_exoneracao", "nmfuncao": "cargo_comissao",
                 "nmsetor": "lotacao", "nmdivisao": "localizacao", "nmcategoriapadrao": "categoria",
                 "nmtipmov": "situacao_atual", "hrsemanais": "carga_horaria_semanal"}
    COLUNAS_ESPERADAS = (set(CREDITOS) | set(DESCONTOS) | {LIQUIDO_PUBLICADO})

    def __init__(self, dados):
        self.colunas = {k: v for k, v in dados["valoresColunas"].items()}
        self.rubricas = [r for r in dados.get("detalhesValorColuna", [])
                         if r.get("colunaMviewRemuneracao") != self.LIQUIDO_PUBLICADO]
        self.repetidas = 0

    @staticmethod
    def _num(texto):
        try:
            return float(texto)
        except (TypeError, ValueError):
            return 0.0

    def _rubricas_unicas(self):
        """Uma rubrica por (conta, sinal, valor) entre colunas diferentes, preferindo a cópia fora da coluna do 13º."""
        colunas = {}
        for r in self.rubricas:
            colunas.setdefault((r["conta"], r["sinal"], r["valor"]), []).append(r["colunaMviewRemuneracao"])
        escolhida = {chave: next((c for c in cols if c != self.COLUNA_13), cols[0])
                     for chave, cols in colunas.items() if len(set(cols)) > 1}
        unicas, ja_usada = [], set()
        for r in self.rubricas:
            chave = (r["conta"], r["sinal"], r["valor"])
            if chave in escolhida:
                if r["colunaMviewRemuneracao"] != escolhida[chave] or chave in ja_usada:
                    self.repetidas += 1
                    continue
                ja_usada.add(chave)
            unicas.append(r)
        return unicas

    def _categoria(self, rubrica):
        coluna = rubrica["colunaMviewRemuneracao"]
        if rubrica["sinal"] == "-" and coluna == self.COLUNA_13:
            nome = rubrica["descricao"].upper()
            coluna = next((c for chave, c in self.DESCONTO_13_POR_NOME if chave in nome), "vlroutrosdesc")
        elif rubrica["sinal"] == "-" and coluna in self.CREDITOS:
            coluna = "vlroutrosdesc"   # devolução em coluna de crédito
        return coluna

    @classmethod
    def de_registro(cls, registro):
        """Leitor a partir de um registro já gravado (rubricas e colunas publicadas), para recompor sem o portal."""
        valores = dict(registro.get("colunas_publicadas", {}))
        valores[cls.LIQUIDO_PUBLICADO] = registro.get("liquido_publicado", 0.0)
        detalhes = [{"conta": r["conta"], "descricao": r["descricao"], "sinal": r["sinal"], "valor": r["valor"],
                     "colunaMviewRemuneracao": r["coluna"]} for r in registro.get("rubricas", [])]
        return cls({"valoresColunas": valores, "detalhesValorColuna": detalhes})

    def campos(self):
        """Campos do registro; None quando a folha veio vazia."""
        if not self.colunas or not self.rubricas:
            return None
        creditos = {c: 0.0 for c in self.CREDITOS}
        descontos = {c: 0.0 for c in self.DESCONTOS}
        sem_categoria = []
        for r in self._rubricas_unicas():
            coluna, valor = self._categoria(r), float(r["valor"])
            if r["sinal"] == "+" and coluna in creditos:
                creditos[coluna] += valor
            elif r["sinal"] == "-" and coluna in descontos:
                descontos[coluna] += valor
            else:
                sem_categoria.append(r)
        bruto, total_descontos = sum(creditos.values()), sum(descontos.values())
        remuneracao = {self.CREDITOS[c]: FormatoRJ.brl(v) for c, v in creditos.items() if round(v, 2)}
        remuneracao["Total Bruto"] = FormatoRJ.brl(bruto)
        remuneracao.update({self.DESCONTOS[c]: FormatoRJ.brl(v) for c, v in descontos.items() if round(v, 2)})
        remuneracao["Total Descontos"] = FormatoRJ.brl(total_descontos)
        remuneracao["Total Liquido"] = FormatoRJ.brl(bruto - total_descontos)
        return {
            "formato_contracheque": "RHSYS",
            "remuneracao": remuneracao,
            "rubricas": [{"conta": r["conta"], "descricao": r["descricao"], "sinal": r["sinal"], "valor": r["valor"],
                          "coluna": r["colunaMviewRemuneracao"]} for r in self.rubricas],
            "colunas_publicadas": {k: self._num(self.colunas.get(k))
                                   for k in list(self.CREDITOS) + list(self.DESCONTOS)},
            "liquido_publicado": self._num(self.colunas.get(self.LIQUIDO_PUBLICADO)),
            "_sem_categoria": sem_categoria,
            "_liquido_recalculado": bruto - total_descontos,
        }

    def cabecalho(self):
        """Dados cadastrais do contracheque (o sistema avisa que são os da situação atual, não da competência)."""
        return {destino: str(self.colunas.get(origem, "")).strip() for origem, destino in self.CABECALHO.items()}


class ContrachequeTRURHSys:
    """
    Contracheque dos membros no modelo TRU (Contracheque Único), publicado à parte desde 09/2026.

    As colunas são TRU-xxxx com rótulo ("TRU-1001   Subsídio / Provento"), mais TOTAL BRUTO, DESCONTOS e
    TOTAL LÍQUIDO. Os totais publicados deixam de fora as parcelas indenizatórias (TRU-2xxx): em nov/2026,
    TOTAL BRUTO = só as parcelas remuneratórias. Como na consulta geral, os totais do `remuneracao` são recompostos
    por todas as rubricas com valor (créditos = códigos 1xxx a 8xxx; descontos = 9xxx), e os publicados ficam em
    `totais_publicados`.
    """

    TOTAIS = {"TOTAL BRUTO": "total_bruto", "DESCONTOS": "total_descontos", "TOTAL LÍQUIDO": "total_liquido"}
    GRUPOS = {"1": "Parcelas remuneratórias", "2": "Parcelas indenizatórias", "3": "Retroativos e acessórios",
              "4": "Verbas compensatórias", "8": "Verbas transitórias (em extinção)", "9": "Descontos"}

    def __init__(self, dados):
        self.colunas = dados["valoresColunas"]
        self.rotulos = {k: " ".join(FormatoRJ.json_meta(v).get("label", k).split())
                        for k, v in dados["metadadosColunas"].items()}

    def campos(self):
        codigos = sorted(k for k in self.colunas if k.startswith("TRU-"))
        if not codigos:
            return None
        rubricas = [{"codigo": c, "rubrica": self.rotulos.get(c, c), "grupo": self.GRUPOS.get(c[4], "?"),
                     "valor": float(self.colunas[c])} for c in codigos if float(self.colunas[c] or 0)]
        creditos = [r for r in rubricas if r["grupo"] != "Descontos"]
        descontos = [r for r in rubricas if r["grupo"] == "Descontos"]
        bruto, total_descontos = sum(r["valor"] for r in creditos), sum(r["valor"] for r in descontos)
        remuneracao = {r["rubrica"]: FormatoRJ.brl(r["valor"]) for r in creditos}
        remuneracao["Total Bruto"] = FormatoRJ.brl(bruto)
        remuneracao.update({r["rubrica"]: FormatoRJ.brl(r["valor"]) for r in descontos})
        remuneracao["Total Descontos"] = FormatoRJ.brl(total_descontos)
        remuneracao["Total Liquido"] = FormatoRJ.brl(bruto - total_descontos)
        # A chave do líquido vem com caractere quebrado na API ("TOTAL L\udc8dQUIDO"); procura pelo início.
        publicados = {}
        for chave, valor in self.colunas.items():
            for rotulo, destino in self.TOTAIS.items():
                if chave[:7] == rotulo[:7] and (chave == rotulo or destino == "total_liquido"):
                    publicados[destino] = float(valor)
        return {
            "formato_contracheque": "TRU",
            "remuneracao": remuneracao,
            "rubricas_tru": rubricas,
            "totais_publicados": publicados,
            "_liquido_recalculado": bruto - total_descontos,
            "_sem_categoria": [],
        }

    def cabecalho(self):
        return {"cargo": str(self.colunas.get("NMCARGO", "")).strip(),
                "lotacao": str(self.colunas.get("NMSETOR", "")).strip()}


class ScraperRJRHSys(RequestsScraper):
    """
    Coletor do TCE-RJ pelo RHSys Portal Transparência (ADMRH), a fonte que continua publicando depois de 12/2023.

    https://tcerjtransparencia.admrh.inf.br/rhsysportaltransp/ — linkado no menu "Portal Transparência" do site do
    tribunal. API JSON sem login e sem captcha (configuração pública `exigeCaptcha: "N"`); a primeira chamada abre
    a sessão por cookie e, sem ele, o contracheque responde HTTP 440. Em nov/2026 publica de 01/2018 a 10/2026.

    Percurso, competência por competência:
      1. `lov/referencia` — competências publicadas;
      2. `relacaoservidores?referencia=…&page=N` — quem tem folha no mês (25 por página, com `count`);
      3. `relacaoservidores/folha?matricula=…&referencia=…` — contracheque com rubricas;
      4. a partir de 09/2026 os membros (conselheiros, procuradores, aposentados e pensionistas) saem da consulta
         geral e vão para a TRU: `relacaomagistrados` e `relacaomagistradostru/folha`.

    Política de inclusão: todo nome da lista do mês entra (ativos, aposentados, pensionistas, comissionados,
    cedidos, membros e o que mais o sistema listar), com o vínculo gravado para a normalização decidir. Diferente do
    portal antigo, a lista só traz quem tem folha no mês; folha vazia para quem está na lista é aviso e é gravada
    com remuneracao = {}.

    Validações (logs/coleta_rj_rhsys_*.jsonl):
      - layout: colunas esperadas nos metadados do contracheque;
      - competência: o mês pedido consta de `lov/referencia`;
      - contagem: `count` da lista x matrículas distintas lidas x registros gravados, por competência;
      - totais: líquido publicado x líquido recomposto pelas rubricas (aviso; diverge em meses com 13º e quando há
        "Outros Valores Indenizatórios") e soma das colunas publicadas x líquido publicado;
      - rubrica sem categoria conhecida (aviso).

    Saída: um JSON por competência, `tce_rj_MM_AAAA.json`, no mesmo formato de registro do coletor antigo
    (matricula com 6 dígitos, nome, cargo, mes_ano 'MM - AAAA', remuneracao), mais vínculo, rubricas e colunas
    publicadas. Progresso por competência concluída: uma interrupção só recoleta o mês em andamento.
    """

    BASE = "https://tcerjtransparencia.admrh.inf.br/rhsysportaltransp/api/"
    INICIO_TRU = (2026, 9)
    PAUSA = 0.05
    TENTATIVAS = 6
    PAUSA_FALHA = 30

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None, workers=4, limite=None):
        super().__init__("TCE-RJ RHSys", pasta_saida or "Dados_RJ_RHSys")
        self.competencia = competencia
        self.workers = workers
        self.limite = limite
        self.validador = ValidadorColeta("RJ_RHSYS", pasta_logs)
        self._local = threading.local()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Requisições
    # ------------------------------------------------------------------

    def _sessao(self):
        """Uma sessão por thread, cada uma com o próprio cookie."""
        if getattr(self._local, "sessao", None) is None:
            self._local.sessao = self._setup_session()
            self._abrir_sessao(self._local.sessao)
        return self._local.sessao

    def _abrir_sessao(self, sessao):
        r = sessao.get(self.BASE + "tracking/check-config", timeout=60)
        r.raise_for_status()
        return r.json()

    def _get(self, caminho, **params):
        """GET com renovação do cookie (HTTP 440) e espera em falha de rede; persistindo, levanta RuntimeError."""
        for tentativa in range(1, self.TENTATIVAS + 1):
            sessao = self._sessao()
            try:
                r = sessao.get(self.BASE + caminho, params=params, timeout=60)
                if r.status_code == 440:
                    self._abrir_sessao(sessao)
                    continue
                r.raise_for_status()
                time.sleep(self.PAUSA)
                return r.json()
            except (requests.exceptions.RequestException, ValueError) as e:
                self.log(f"  Falha em {caminho} {params} ({e}); tentativa {tentativa}/{self.TENTATIVAS}, "
                         f"aguardando {self.PAUSA_FALHA}s...")
                time.sleep(self.PAUSA_FALHA)
                self._local.sessao = None
        raise RuntimeError(f"{caminho} {params}: sem resposta após {self.TENTATIVAS} tentativas")

    @staticmethod
    def _referencia(competencia):
        mes, ano = competencia
        return f"{ano}-{mes:02d}-01T03:00:00Z[UTC]"

    # ------------------------------------------------------------------
    # Competências e listas
    # ------------------------------------------------------------------

    def _competencias(self):
        """[(mes, ano)] publicadas, da mais antiga para a mais recente."""
        competencias, pagina = [], 1
        while True:
            resp = self._get("lov/referencia", busca="", page=pagina)
            for item in resp["dados"]:
                mes, ano = (int(p) for p in item["descricao"].split("/"))
                competencias.append((mes, ano))
            if not resp.get("hasMore"):
                break
            pagina += 1
        return sorted(competencias, key=lambda c: (c[1], c[0]))

    def _lista(self, caminho, competencia):
        """Lista paginada de um mês; devolve (count declarado, itens)."""
        itens, pagina, declarado = [], 1, None
        while True:
            resp = self._get(caminho, page=pagina, referencia=self._referencia(competencia))
            declarado = resp.get("count", declarado)
            itens += resp.get("dados") or []
            if not resp.get("dados") or len(itens) >= (declarado or 0):
                break
            pagina += 1
        return declarado, itens

    # ------------------------------------------------------------------
    # Contracheques
    # ------------------------------------------------------------------

    def _registro(self, item, competencia, tru):
        matricula = item["matricula"]
        rotulo = f"{competencia[0]:02d} - {competencia[1]}"
        caminho = "relacaomagistradostru/folha" if tru else "relacaoservidores/folha"
        resp = self._get(caminho, matricula=matricula, referencia=self._referencia(competencia))
        dados = resp.get("dados") or {}
        registro = {
            "matricula": f"{matricula:06d}",
            "nome": item.get("nmfuncionario", "").strip(),
            "cargo": (item.get("nmcargo") or "").strip(),
            "vinculo": (item.get("nmvinculo") or "").strip(),
            "orgao": (item.get("nmorgao") or "").strip(),
            "padrao": item.get("padrao"),
            "inativo": item.get("inativo"),
            "pensionista": item.get("pensionista"),
            "mes_ano": rotulo,
        }
        if not dados.get("valoresColunas"):
            registro["remuneracao"] = {}
            return registro, None
        if not tru:
            faltantes = ContrachequeRHSys.COLUNAS_ESPERADAS - set(dados.get("metadadosColunas", {}))
            if faltantes:
                self.validador.layout(f"contracheque {matricula} {rotulo}", sorted(ContrachequeRHSys.COLUNAS_ESPERADAS),
                                      sorted(dados.get("metadadosColunas", {})))
        leitor = ContrachequeTRURHSys(dados) if tru else ContrachequeRHSys(dados)
        campos = leitor.campos()
        if campos is None:
            registro["remuneracao"] = {}
            return registro, None
        registro.update({k: v for k, v in leitor.cabecalho().items() if v})
        registro.update({k: v for k, v in campos.items() if not k.startswith("_")})
        return registro, (campos, getattr(leitor, "repetidas", 0))

    def _conferir(self, registro, extras, tru):
        if extras is None:
            return
        campos, _ = extras
        contexto = f"{registro['matricula']} {registro['mes_ano']}"
        for r in campos["_sem_categoria"]:
            self.validador.ocorrencia("rubrica_sem_categoria", {"contexto": contexto, "rubrica": r})
        if tru:
            publicado = campos["totais_publicados"].get("total_liquido")
            if publicado is not None:
                self.validador.total(contexto, "liquido_tru_publicado_x_rubricas", campos["_liquido_recalculado"],
                                     publicado)
            return
        colunas = campos["colunas_publicadas"]
        soma_colunas = sum(v for k, v in colunas.items() if k != "vlroutrosindeniz")
        self.validador.total(contexto, "liquido_publicado_x_colunas", soma_colunas, campos["liquido_publicado"])
        self.validador.total(contexto, "liquido_publicado_x_rubricas", campos["_liquido_recalculado"],
                             campos["liquido_publicado"])

    def _coletar_competencia(self, competencia):
        rotulo = f"{competencia[0]:02d}/{competencia[1]}"
        tru = (competencia[1], competencia[0]) >= self.INICIO_TRU
        listas = [("relacaoservidores", False)] + ([("relacaomagistrados", True)] if tru else [])
        registros, repetidas, vazios = [], 0, 0
        for caminho, eh_tru in listas:
            declarado, itens = self._lista(caminho, competencia)
            distintos = {i["matricula"]: i for i in itens}
            if self.limite:
                distintos = dict(list(distintos.items())[: self.limite])
            self.validador.contagem(f"{rotulo} {caminho}: count x linhas lidas", declarado, len(itens))
            if len(itens) > len({i['matricula'] for i in itens}):
                # Ex.: 10/2026, matrícula 603587 listada duas vezes, linhas idênticas; o contracheque é por matrícula.
                self.validador.ocorrencia("linha_repetida_na_lista",
                                          {"mes_ano": rotulo, "consulta": caminho, "linhas": len(itens),
                                           "matriculas": len({i['matricula'] for i in itens})})
            self.log(f"{rotulo} {caminho}: {declarado} na lista, {len(distintos)} a consultar")
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                resultados = list(pool.map(lambda item: self._registro(item, competencia, eh_tru), distintos.values()))
            for registro, extras in resultados:
                self._conferir(registro, extras, eh_tru)
                if extras is None:
                    vazios += 1
                    self.validador.ocorrencia("folha_vazia", {"matricula": registro["matricula"], "mes_ano": registro["mes_ano"],
                                                              "consulta": caminho})
                else:
                    repetidas += extras[1]
                registros.append(registro)
            self.validador.contagem(f"{rotulo} {caminho}: matrículas consultadas x registros gravados",
                                    len(distintos), len(resultados))
        if repetidas:
            self.validador.ocorrencia("rubrica_repetida_entre_colunas",
                                      {"mes_ano": rotulo, "rubricas_contadas_uma_vez": repetidas})
        self.save_data(registros, f"tce_rj_{competencia[0]:02d}_{competencia[1]}.json")
        self.log(f"{rotulo}: {len(registros)} gravados ({vazios} com folha vazia)")

    # ------------------------------------------------------------------
    # Scrape principal
    # ------------------------------------------------------------------

    def scrape(self):
        publicadas = self._competencias()
        self.log(f"Competências publicadas: {len(publicadas)}, de {publicadas[0][0]:02d}/{publicadas[0][1]} "
                 f"a {publicadas[-1][0]:02d}/{publicadas[-1][1]}")
        if self.competencia:
            if self.validador.competencia("lov/referencia", self.competencia,
                                          self.competencia if self.competencia in publicadas else None):
                self._coletar_competencia(self.competencia)
            return
        feitas = {tuple(c) for c in self._load_progress().get("competencias_concluidas", [])}
        for competencia in publicadas:
            if competencia in feitas:
                continue
            self._coletar_competencia(competencia)
            feitas.add(competencia)
            self._save_progress({"competencias_concluidas": sorted(feitas, key=lambda c: (c[1], c[0])),
                                 "mais_recente": [publicadas[-1][0], publicadas[-1][1]]})
        self.validador.contagem("competências publicadas x concluídas", len(publicadas),
                                len(feitas & set(publicadas)))
        self.log(f"Concluído: {len(feitas & set(publicadas))} de {len(publicadas)} competências.")


    def reprocessar(self):
        """
        Recompõe `remuneracao` dos JSON já gravados a partir das rubricas, sem consultar o portal (para quando a
        regra de categorias muda). Registros TRU e folhas vazias ficam como estão; as conferências de totais são
        refeitas e vão para o log de validação.
        """
        from pathlib import Path
        for arq in sorted(Path(self.output_folder).glob("tce_rj_*.json")):
            registros = json.loads(arq.read_text(encoding="utf-8"))
            alterados = 0
            for registro in registros:
                if registro.get("formato_contracheque") != "RHSYS":
                    continue
                leitor = ContrachequeRHSys.de_registro(registro)
                campos = leitor.campos()
                if campos is None:
                    continue
                if campos["remuneracao"] != registro["remuneracao"]:
                    alterados += 1
                registro["remuneracao"] = campos["remuneracao"]
                self._conferir(registro, (campos, leitor.repetidas), False)
            self.save_data(registros, arq.name)
            self.log(f"{arq.name}: {alterados} de {len(registros)} registros recompostos")


if __name__ == "__main__":
    parser = ScraperRJRHSys.parser_cli("Coletor do TCE-RJ (RHSys Portal Transparência)")
    parser.add_argument("--workers", type=int, default=4, help="Consultas simultâneas (padrão: 4).")
    parser.add_argument("--limite", type=int, help="Só os N primeiros da lista de cada mês (testes).")
    parser.add_argument("--reprocessar", action="store_true",
                        help="Recompõe as categorias dos JSON já gravados, sem consultar o portal.")
    args = parser.parse_args()
    coletor = ScraperRJRHSys(args.pasta_saida, args.competencia, args.pasta_logs, args.workers, args.limite)
    if args.reprocessar:
        coletor.reprocessar()
        coletor.validador.finalizar()
    else:
        coletor.run()
