from base_scraper import RequestsScraper
from validacao_coleta import ValidadorColeta
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote
import json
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
      - lacunas da fonte: folha listada em /mes-ano sem nenhuma natureza, ou recusada com HTTP 400 (as
        "competências 13" de 2020/2021), vira aviso, não falha de coleta;
      - valor monetário em formato desconhecido fica como None no registro (com o texto original
        guardado) e gera aviso — antes derrubava a folha inteira.

    Rótulo da folha: desde nov/2026 a API devolve o rótulo já codificado para URL ('2023.11%20%2B%20Suplementar%20I'),
    e o servidor decodifica o parâmetro `mesAno` duas vezes. A página do portal reenvia o valor codificado mais uma vez.
    O coletor guarda o rótulo legível ('2023.11 + Suplementar I') no JSON, no log e no progresso, e só na requisição o
    codifica de novo (`_mes_ano`), para o servidor receber o mesmo que a página manda. Até 24/11/2026 o coletor mandava
    o rótulo legível, o `requests` o codificava uma vez só, e na segunda decodificação o "+" virava espaço: os 17
    rótulos "+ Suplementar" de 2020–2023 voltavam vazios (HTTP 204) e foram tomados por lacuna da fonte.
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
                 ano_limite=2020, tamanho_pagina=500, pausa_segundos=0.5, periodos=None):
        super().__init__("TCE-PR", pasta_saida or "Dados_PR")
        self.competencia = competencia
        # Recoleta pontual: só estes rótulos legíveis, ainda que já constem do progresso (a gravação é por chave).
        self.periodos = set(periodos) if periodos else None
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

    @staticmethod
    def _mes_ano(periodo):
        """
        Valor do parâmetro `mesAno`: o rótulo legível codificado uma vez aqui; o `requests` codifica de novo, e o
        servidor, que decodifica duas vezes, recebe o rótulo inteiro ('+' incluído), como na página do portal.
        """
        return quote(periodo, safe="")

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
        """
        Guarda as notas explicativas das rubricas [1]..[12] de cada natureza. Acrescenta às já gravadas, para uma
        recoleta parcial (--periodos) não apagar as legendas de naturezas que ela não viu.
        """
        caminho = Path(self.output_folder) / "legendas.json"
        legendas = json.loads(caminho.read_text(encoding="utf-8")) if caminho.exists() else {}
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
                              mesAno=self._mes_ano(periodo), natureza=natureza["valor"])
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
        listadas = self._get(f"{self.URL_API}/naturezas", mesAno=self._mes_ano(periodo)).get("data") or []
        for natureza in listadas:
            self.naturezas_conhecidas.setdefault(natureza["valor"], natureza["descricao"])
        valores = {n["valor"] for n in listadas}
        for valor, descricao in self.naturezas_conhecidas.items():
            if valor in valores:
                continue
            total = self._get(self.URL_API, limit=1, page=1, ordered="true", mesAno=self._mes_ano(periodo),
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
        """Rótulos legíveis das folhas publicadas ('2023.11%20%2B%20Suplementar%20I' → '2023.11 + Suplementar I')."""
        return [unquote(p["valor"]) for p in self._get(f"{self.URL_API}/mes-ano").get("data") or []]

    def _no_escopo(self, periodo):
        if self.periodos is not None:
            return periodo in self.periodos
        ano, mes = (int(x) for x in self._competencia(periodo))
        if self.competencia:
            return (mes, ano) == tuple(self.competencia)
        return ano >= self.ano_limite

    def scrape(self):
        progresso = self._load_progress()
        processados = set(progresso.get("processed_periods", []))

        periodos = self._periodos_da_api()
        pendentes = sorted(p for p in periodos
                           if self._no_escopo(p) and (self.periodos is not None or p not in processados))
        if self.periodos is not None and self.periodos - set(periodos):
            self.log(f"Rótulos pedidos que a API não lista: {sorted(self.periodos - set(periodos))}")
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


class PreservacaoRetiradosPR:
    """
    Preserva, na coleta nova, os registros da coleta anterior que a API deixou de devolver.

    Caso que motivou (nov/2026): os 21 Membros da folha 2026.08 estavam na coleta de set/2026, mas a API os
    retirou (a consulta direta à natureza devolve HTTP 204). Decisão do autor: preservá-los com marcação de
    origem, como a folha 5 do SC (`origem_coleta = "anterior_a_2026-11"`); o normalize_data leva a marca para
    `folha_origem`, e a chave da folha não muda.

    Regra: para cada arquivo mensal presente nas duas coletas, todo registro antigo cuja chave
    (matrícula, folha, natureza) não existe no arquivo novo é acrescentado a ele com a marca. Não consulta a
    API (não coleta competências novas) e é idempotente: a chave já presente não é gravada de novo.
    """

    ORIGEM_PRESERVADA = "anterior_a_2026-11"
    CHAVE = ("matricula", "periodo_folha", "natureza")

    def __init__(self, coletor: ScraperPR, pasta_anterior):
        self.coletor = coletor
        self.anterior = Path(pasta_anterior)
        self.nova = Path(coletor.output_folder)

    def _chave(self, registro):
        return tuple(registro.get(k) for k in self.CHAVE)

    def executar(self) -> Counter:
        preservados = Counter()
        for caminho_antigo in sorted(self.anterior.glob("tce_pr_*_*.json")):
            caminho_novo = self.nova / caminho_antigo.name
            if not caminho_novo.exists():
                continue  # competência que a coleta nova não tem: fora do escopo desta regra
            novos = json.loads(caminho_novo.read_text(encoding="utf-8"))
            presentes = {self._chave(r) for r in novos}
            retirados = [{**r, "origem_coleta": self.ORIGEM_PRESERVADA}
                         for r in json.loads(caminho_antigo.read_text(encoding="utf-8"))
                         if self._chave(r) not in presentes]
            for r in retirados:
                preservados[(r.get("periodo_folha"), r.get("natureza"))] += 1
                self.coletor.validador.ocorrencia("registro_preservado_da_coleta_anterior", {
                    "matricula": r.get("matricula"), "periodo": r.get("periodo_folha"),
                    "natureza": r.get("natureza"), "arquivo_anterior": str(caminho_antigo)})
            self.coletor.save_data_merge(retirados, caminho_novo.name, list(self.CHAVE))
        for (periodo, natureza), qtd in sorted(preservados.items()):
            self.coletor.log(f"  preservados da coleta anterior: {periodo} / {natureza}: {qtd}")
        self.coletor.log(f"Preservação concluída: {sum(preservados.values())} registro(s).")
        self.coletor.validador.finalizar()
        return preservados


if __name__ == "__main__":
    parser = ScraperPR.parser_cli("Coletor do TCE-PR")
    parser.add_argument("--preservar-retirados", metavar="PASTA_ANTERIOR",
                        help="Não coleta: acrescenta a --pasta-saida os registros da coleta anterior que a API "
                             "deixou de devolver, com origem_coleta = anterior_a_2026-11.")
    parser.add_argument("--periodos", nargs="+", metavar="ROTULO",
                        help="Recoleta só estes rótulos de folha, legíveis como no JSON ('2023.11 + Suplementar I'), "
                             "mesmo que já estejam no progress.json; os registros existentes são mantidos.")
    args = parser.parse_args()
    coletor = ScraperPR(args.pasta_saida, args.competencia, args.pasta_logs, periodos=args.periodos)
    if args.preservar_retirados:
        PreservacaoRetiradosPR(coletor, args.preservar_retirados).executar()
    else:
        coletor.run()
