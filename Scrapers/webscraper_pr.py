from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta
from datetime import datetime
from urllib.parse import unquote
import re
import time

import requests


class ColetaIncompletaError(RuntimeError):
    """A quantidade de registros obtida difere da informada pela própria API."""


class ScraperPR(RequestsScraper):
    """
    Coletor do TCE-PR baseado na API JSON pública consumida pelo portal de transparência.

    Segue as decisões adotadas no coletor do TCE-RJ:
      - identifica o servidor pela matrícula, e não pelo nome;
      - só marca um período como processado quando todas as naturezas foram coletadas
        por completo (contagem conferida contra o dataCount da API);
      - preserva cada folha publicada (ordinária, suplementares, parcelas do 13º) como
        período distinto, sem colapsá-las na competência.

    Validações estruturais (objetivo g do TCC 2), gravadas em logs/coleta_pr_*.jsonl:
      - contagem: registros obtidos x dataCount informado pela API em cada folha × natureza;
      - campos obrigatórios: só a matrícula (nome, cargo e lotação ausentes viram aviso);
      - lacunas da fonte: folha listada em /mes-ano sem nenhuma natureza (os rótulos "+ Suplementar")
        ou recusada com HTTP 400 (as "competências 13" de 2020/2021) vira aviso, não falha de coleta;
      - valor monetário em formato desconhecido fica como None no registro (com o texto original
        guardado) e gera aviso — antes derrubava a folha inteira.

    Desde nov/2026 a API devolve o rótulo da folha já codificado para URL ('2026.10%20Suplementar%20I');
    o coletor decodifica antes de usar, para não codificar duas vezes e manter o rótulo legível no JSON.
    """

    URL_PORTAL   = "https://www.tce.pr.gov.br/transparencia-do-tce-pr/pessoal/remuneracao.htm"
    URL_API      = "https://www.tce.pr.gov.br/proxy/remuneracoes/api/remuneracoes"
    URL_LEGENDAS = "https://www.tce.pr.gov.br/api/remuneracoes/legendas"

    _RE_COMPETENCIA = re.compile(r"^(\d{4})\.(\d{2})")
    _RE_VALOR       = re.compile(r"^(-)?\s*R\$\s*([\d.]+,\d{2})$")
    _RE_DATA        = re.compile(r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$")
    _RE_TRACO       = re.compile(r"^(R\$)?\s*-$")          # formato contábil de planilha para zero
    _RE_RUBRICA     = re.compile(r"\[\d+\]$")              # rubricas monetárias trazem o índice [n]

    NATUREZAS_CONHECIDAS = {"Membros": "Membros", "Efetivo": "Efetivo", "CargoComissao": "Cargo Comissao",
                            "AssessoriaMilitar": "Assessoria Militar", "Aposentados": "Aposentados"}

    # A API serializa alguns valores monetários como data (número de série do Excel,
    # época 30/12/1899). A data 31/12/1899 00:00:00 representa valor zero; as demais
    # equivalem ao número de dias desde a época. Regra verificada contra o Total Bruto.
    # Em 2026.10 surgiu "00/01/1900" (sem hora): série entre 0 e 1 com a fração perdida — a soma das
    # parcelas fica R$ 1,02 a 1,75 abaixo do Total Bruto. Não é zero: fica None, com o texto original.
    _EPOCA_EXCEL = datetime(1899, 12, 30)
    _DATA_ZERO   = "31/12/1899 00:00:00"

    def __init__(self, pasta_saida=None, competencia=None, pasta_logs=None,
                 ano_limite=2020, tamanho_pagina=500, pausa_segundos=0.5):
        super().__init__("TCE-PR", pasta_saida or "Dados_PR")
        self.competencia = competencia
        self.ano_limite = ano_limite
        self.tamanho_pagina = tamanho_pagina
        self.pausa_segundos = pausa_segundos
        self.validador = ValidadorColeta("PR", pasta_logs)
        # valor → descrição; começa com as cinco vistas desde 2020 (levantamento de nov/2026) e cresce
        # com qualquer natureza nova que a API listar durante a coleta.
        self.naturezas_conhecidas = dict(self.NATUREZAS_CONHECIDAS)
        self.session.headers.update({"Referer": self.URL_PORTAL, "Accept": "application/json"})

    # ------------------------------------------------------------------
    # Acesso à API
    # ------------------------------------------------------------------

    def _get(self, url, **params):
        resposta = self.session.get(url, params=params, timeout=90)
        resposta.raise_for_status()
        time.sleep(self.pausa_segundos)
        if resposta.status_code == 204 or not resposta.content:
            return {"data": [], "dataCount": 0}
        corpo = resposta.json()
        if isinstance(corpo, dict) and corpo.get("status", "SUCCESS") != "SUCCESS":
            raise RuntimeError(f"API retornou {corpo.get('status')}: {corpo.get('message')}")
        return corpo

    def _competencia(self, periodo):
        """'2025.12 Suplementar I' → ('2025', '12')."""
        m = self._RE_COMPETENCIA.match(periodo)
        if not m:
            raise ValueError(f"Período com formato inesperado: {periodo!r}")
        return m.group(1), m.group(2)

    def _valor(self, texto):
        """
        Converte 'R$ 1.234,56' ou '-R$ 1.234,56' em float. Aceita também o valor serializado como
        data e o traço contábil de zero. Retorna (valor, formato): formato é 'moeda', 'data' ou 'traco';
        qualquer outro texto gera erro.
        """
        texto = str(texto).strip()
        m = self._RE_VALOR.match(texto)
        if m:
            numero = float(m.group(2).replace(".", "").replace(",", "."))
            return (-numero if m.group(1) else numero), "moeda"
        if self._RE_TRACO.match(texto):
            return 0.0, "traco"
        if self._RE_DATA.match(texto):
            if texto == self._DATA_ZERO:
                return 0.0, "data"
            dias = (datetime.strptime(texto, "%d/%m/%Y %H:%M:%S") - self._EPOCA_EXCEL).total_seconds() / 86400
            return round(dias, 2), "data"
        raise ValueError(f"Valor monetário com formato inesperado: {texto!r}")

    def _financeiro(self, grid):
        """
        Converte o grid em rubricas monetárias e atributos descritivos (como LOTAÇÃO e CARGO, que a API
        passou a incluir no grid). Um campo só é atributo se o título não tiver índice [n] E o valor não
        for monetário — há rubricas publicadas sem índice (ex.: 'Funções e Encargos Especiais').
        Guarda o texto original dos valores convertidos de data ou traço e lista os campos sem valor.
        Rubrica indexada com valor ilegível fica None e o texto vai para convertidos['nao_interpretado'].
        """
        financeiro, atributos, convertidos, ausentes = {}, {}, {}, []
        for campo in grid:
            titulo, valor = campo["titulo"].strip(), campo.get("valor")
            if valor is None:
                financeiro[titulo] = None
                ausentes.append(titulo)
                continue
            try:
                financeiro[titulo], formato = self._valor(valor)
            except ValueError:
                if self._RE_RUBRICA.search(titulo):
                    financeiro[titulo] = None
                    convertidos.setdefault("nao_interpretado", {})[titulo] = valor
                    continue
                atributos[titulo] = valor.strip()
                continue
            if formato != "moeda":
                convertidos.setdefault(formato, {})[titulo] = valor
        return financeiro, atributos, convertidos, ausentes

    # ------------------------------------------------------------------
    # Coleta
    # ------------------------------------------------------------------

    def _salvar_legendas(self, naturezas):
        """Guarda as notas explicativas das rubricas [1]..[12] de cada natureza."""
        legendas = {}
        for natureza in naturezas:
            try:
                legendas[natureza] = self._get(f"{self.URL_LEGENDAS}/{natureza}")
            except Exception as erro:
                self.log(f"  Legendas indisponíveis para {natureza}: {erro}")
        self.save_data(legendas, "legendas.json")

    def _coletar_natureza(self, periodo, natureza):
        itens, pagina, total = [], 1, None
        while True:
            corpo = self._get(self.URL_API, limit=self.tamanho_pagina, page=pagina, ordered="true",
                              mesAno=periodo, natureza=natureza["valor"])
            lote = corpo.get("data") or []
            total = corpo.get("dataCount", len(lote)) if total is None else total
            itens.extend(lote)
            if not lote or len(itens) >= total:
                break
            pagina += 1

        contexto = f"{periodo} / {natureza['descricao']}"
        if not self.validador.contagem(contexto, total, len(itens)):
            # Folha incompleta não é gravada pela metade: o período fica pendente e é retomado.
            raise ColetaIncompletaError(f"{contexto}: {len(itens)} registros obtidos, API informa {total}")

        registros = []
        for item in itens:
            financeiro, atributos, convertidos, ausentes = self._financeiro(item.get("detalhesGrid") or [])
            registro = {
                "periodo_folha":      periodo,
                "natureza":           natureza["valor"],
                "natureza_descricao": natureza["descricao"],
                "matricula":          item.get("matricula"),
                "nome":               item.get("nome"),
                "cargo":              item.get("cargo") or atributos.get("CARGO"),
                "cargo_comissionado": item.get("cargoComissionado"),
                "lotacao":            item.get("lotacao") or atributos.get("LOTAÇÃO"),
                "financeiro":         financeiro,
            }
            ctx_reg = f"{contexto} mat {registro['matricula']}"
            # Obrigatórios: matrícula (identifica) e valores publicados; o resto é aviso.
            if not self.validador.campos(ctx_reg, registro, ("matricula",)):
                continue
            if not financeiro:
                self.validador.ocorrencia("registro_sem_valores", {"contexto": ctx_reg}, descarte=True)
                continue
            faltantes = [c for c in ("nome", "cargo", "lotacao") if not registro.get(c)]
            if faltantes:
                self.validador.ocorrencia("campo_descritivo_ausente", {"contexto": ctx_reg, "campos": faltantes})
            if "data" in convertidos:
                registro["valores_originais_em_data"] = convertidos["data"]
            if "traco" in convertidos:
                registro["valores_originais_em_traco"] = convertidos["traco"]
            if "nao_interpretado" in convertidos:
                registro["valores_nao_interpretados"] = convertidos["nao_interpretado"]
                self.validador.ocorrencia("valor_monetario_nao_interpretado",
                                          {"contexto": ctx_reg, "valores": convertidos["nao_interpretado"]})
            if ausentes:
                registro["valores_ausentes"] = ausentes
            registros.append(registro)
        return registros

    def _naturezas(self, periodo):
        """
        Naturezas da folha. O endpoint /naturezas (que também alimenta o seletor do portal) omite naturezas
        que têm dados: em 2025.10 não lista Membros, mas a consulta direta devolve os 21 membros, e as folhas
        "Suplementar I" de 2024.09 e 2025.08–12 aparecem vazias embora tenham membros. Por isso cada natureza
        conhecida e não listada é consultada diretamente (limit=1); havendo registros, entra e gera aviso.
        """
        listadas = self._get(f"{self.URL_API}/naturezas", mesAno=periodo).get("data") or []
        for natureza in listadas:
            self.naturezas_conhecidas.setdefault(natureza["valor"], natureza["descricao"])
        valores = {n["valor"] for n in listadas}
        for valor, descricao in self.naturezas_conhecidas.items():
            if valor in valores:
                continue
            total = self._get(self.URL_API, limit=1, page=1, ordered="true", mesAno=periodo,
                              natureza=valor).get("dataCount") or 0
            if total:
                self.validador.ocorrencia("natureza_publicada_mas_nao_listada",
                                          {"periodo": periodo, "natureza": valor, "registros": total})
                self.log(f"  {periodo}: natureza {valor} não listada pela API, mas com {total} registro(s).")
                listadas.append({"valor": valor, "descricao": descricao})
        return listadas

    def _coletar_periodo(self, periodo):
        naturezas = self._naturezas(periodo)
        if not naturezas:
            self.validador.ocorrencia("folha_sem_naturezas_publicadas", {"periodo": periodo})
            self.log(f"  {periodo}: a API lista a folha mas nenhuma natureza tem registros (lacuna da fonte).")
        registros = []
        for natureza in naturezas:
            lote = self._coletar_natureza(periodo, natureza)
            self.log(f"  {periodo} / {natureza['descricao']}: {len(lote)} registros")
            registros.extend(lote)
        return registros, naturezas

    def _periodos_da_api(self):
        """Rótulos das folhas publicadas, decodificados ('2026.10%20Suplementar%20I' → '2026.10 Suplementar I')."""
        return [unquote(p["valor"]) for p in self._get(f"{self.URL_API}/mes-ano").get("data") or []]

    def _no_escopo(self, periodo):
        ano, mes = (int(x) for x in self._competencia(periodo))
        if self.competencia:
            return (mes, ano) == tuple(self.competencia)
        return ano >= self.ano_limite

    def scrape(self):
        progresso = self._load_progress()
        processados = set(progresso.get("processed_periods", []))

        periodos = self._periodos_da_api()
        pendentes = sorted(p for p in periodos if self._no_escopo(p) and p not in processados)
        self.log(f"Períodos na API: {len(periodos)}. Pendentes no escopo: {len(pendentes)}")

        falhas, lacunas, naturezas_vistas = [], [], set()
        for periodo in pendentes:
            try:
                registros, naturezas = self._coletar_periodo(periodo)
            except requests.exceptions.HTTPError as erro:
                if erro.response is not None and erro.response.status_code == 400:
                    # Folha listada pela própria API mas recusada ("Informe um mês válido"): lacuna da fonte,
                    # não falha transitória. Marcada como processada para não repetir indefinidamente.
                    self.validador.ocorrencia("folha_recusada_pela_api",
                                              {"periodo": periodo, "status": 400, "resposta": erro.response.text[:200]})
                    self.log(f"[LACUNA] {periodo}: HTTP 400 da API. Registrado como lacuna da fonte.")
                    lacunas.append(periodo)
                    processados.add(periodo)
                    self._save_progress({"processed_periods": sorted(processados)})
                    continue
                self.log(f"[FALHA] {periodo}: {erro}. Período não marcado como processado.")
                falhas.append(periodo)
                continue
            except Exception as erro:
                # Padrão do TCE-RJ: período com falha não é marcado e será retomado na próxima execução.
                self.log(f"[FALHA] {periodo}: {type(erro).__name__}: {erro}. Período não marcado como processado.")
                self.validador.ocorrencia("folha_com_falha_de_coleta", {"periodo": periodo, "erro": str(erro)},
                                          descarte=True)
                falhas.append(periodo)
                continue

            naturezas_vistas.update(n["valor"] for n in naturezas)
            ano, mes = self._competencia(periodo)
            self.save_data_merge(registros, f"tce_pr_{mes}_{ano}.json", ["matricula", "periodo_folha", "natureza"])
            processados.add(periodo)
            self._save_progress({"processed_periods": sorted(processados)})

        if naturezas_vistas:
            self._salvar_legendas(sorted(naturezas_vistas))

        self.log(f"Concluído: {len(pendentes) - len(falhas) - len(lacunas)} período(s) coletado(s), "
                 f"{len(lacunas)} lacuna(s) da fonte, {len(falhas)} com falha.")
        if falhas:
            raise ColetaIncompletaError(f"Períodos com falha (serão retomados): {falhas}")


if __name__ == "__main__":
    args = ScraperPR.parser_cli("Coletor do TCE-PR").parse_args()
    ScraperPR(args.pasta_saida, args.competencia, args.pasta_logs).run()
