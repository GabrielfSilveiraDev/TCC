"""
test_rotulos_pr.py — ScraperPR: rótulos de folha com "+" ("2023.11 + Suplementar I") chegam inteiros à API.

A API do TCE-PR devolve os rótulos já codificados (`/mes-ano` → '2023.11%20%2B%20Suplementar%20I') e o servidor
decodifica o parâmetro `mesAno` duas vezes. A página do portal reenvia o valor codificado mais uma vez e funciona;
o coletor antigo decodificava o rótulo, o `requests` codificava uma vez só, e o "+" chegava como espaço (HTTP 204).

O servidor simulado abaixo reproduz essa dupla decodificação sobre a URL que o próprio `requests` monta. Não acessa
a rede.
"""

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Scrapers"))
from webscraper_pr import ScraperPR  # noqa: E402


class _Resposta:
    def __init__(self, status, corpo=None):
        self.status_code = status
        self._corpo = corpo
        self.content = json.dumps(corpo).encode() if corpo is not None else b""
        self.text = self.content.decode()

    def json(self):
        return self._corpo

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)


class _ServidorPR:
    """Imita a API: lista os rótulos codificados e decodifica `mesAno` duas vezes antes de procurar a folha."""

    def __init__(self, folhas):
        self.folhas = folhas            # rótulo legível → lista de matrículas (natureza Efetivo)
        self.recebidos = []

    def _mes_ano(self, url):
        uma_vez = parse_qs(urlsplit(url).query)["mesAno"][0]   # 1ª decodificação (form: "+" vira espaço)
        rotulo = unquote_plus(uma_vez)                          # 2ª decodificação, feita pelo servidor
        self.recebidos.append(rotulo)
        return rotulo

    def get(self, url, params=None, timeout=None):
        url = requests.Request("GET", url, params=params).prepare().url   # a codificação real do requests
        base = url.split("?")[0]
        if base.endswith("/mes-ano"):
            return _Resposta(200, {"data": [{"descricao": r, "valor": requests.utils.quote(r, safe="")}
                                            for r in self.folhas]})
        if "/legendas/" in base:
            return _Resposta(200, {})
        matriculas = self.folhas.get(self._mes_ano(url))
        if matriculas is None:
            return _Resposta(204)
        if base.endswith("/naturezas"):
            return _Resposta(200, {"data": [{"valor": "Efetivo", "descricao": "Efetivo"}]})
        if parse_qs(urlsplit(url).query)["natureza"][0] != "Efetivo":
            return _Resposta(204)
        itens = [{"matricula": m, "nome": f"Servidor {m}", "cargo": "Analista", "lotacao": "DG",
                  "detalhesGrid": [{"titulo": "Total Bruto [1]", "valor": "R$ 1.000,00"}]} for m in matriculas]
        return _Resposta(200, {"status": "SUCCESS", "data": itens, "dataCount": len(itens)})


def _coletor(tmp_path, servidor, **opcoes):
    coletor = ScraperPR(pasta_saida=str(tmp_path / "dados"), pasta_logs=tmp_path / "logs", pausa_segundos=0, **opcoes)
    coletor.session = servidor
    return coletor


def test_rotulo_com_mais_chega_inteiro_e_fica_legivel_no_json(tmp_path):
    servidor = _ServidorPR({"2023.11 + Suplementar I": ["10", "11"], "2025.10": ["20"],
                            "2026.10 Suplementar I": ["30"], "2020.04  1ª parcela 13º": ["40"]})
    _coletor(tmp_path, servidor).scrape()

    dados = tmp_path / "dados"
    suplementar = json.loads((dados / "tce_pr_11_2023.json").read_text(encoding="utf-8"))
    assert [(r["periodo_folha"], r["matricula"]) for r in suplementar] == [
        ("2023.11 + Suplementar I", "10"), ("2023.11 + Suplementar I", "11")]
    # Os rótulos sem "+" (espaços, "ª", "º") continuam funcionando como antes.
    assert len(json.loads((dados / "tce_pr_10_2025.json").read_text(encoding="utf-8"))) == 1
    assert len(json.loads((dados / "tce_pr_10_2026.json").read_text(encoding="utf-8"))) == 1
    assert len(json.loads((dados / "tce_pr_04_2020.json").read_text(encoding="utf-8"))) == 1
    progresso = json.loads((dados / "progress.json").read_text(encoding="utf-8"))
    assert "2023.11 + Suplementar I" in progresso["processed_periods"]
    assert "2023.11   Suplementar I" not in servidor.recebidos


def test_recoleta_restrita_a_periodos_ignora_o_progresso_e_os_demais(tmp_path):
    servidor = _ServidorPR({"2023.11 + Suplementar I": ["10"], "2025.10": ["20"]})
    dados = tmp_path / "dados"
    dados.mkdir()
    (dados / "progress.json").write_text(json.dumps({"processed_periods": ["2023.11 + Suplementar I", "2025.10"]}),
                                         encoding="utf-8")

    _coletor(tmp_path, servidor, periodos=["2023.11 + Suplementar I"]).scrape()

    assert json.loads((dados / "tce_pr_11_2023.json").read_text(encoding="utf-8"))[0]["matricula"] == "10"
    assert not (dados / "tce_pr_10_2025.json").exists()


def test_validacao_amostral_localiza_folha_com_mais(tmp_path):
    """FontePR (validar_amostra.py) consulta a API do mesmo jeito que o coletor."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from validar_amostra import FontePR

    servidor = _ServidorPR({"2023.11 + Suplementar I": ["10"]})
    fonte = FontePR()
    fonte.pausa_segundos = 0
    fonte.session = type("Sessao", (), {"request": lambda self, metodo, url, timeout=None, **kw: servidor.get(url, **kw)})()
    assert [i["matricula"] for i in fonte._itens("2023.11 + Suplementar I", "Efetivo")] == ["10"]
