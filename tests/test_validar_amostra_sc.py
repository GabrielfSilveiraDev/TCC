"""
test_validar_amostra_sc.py — validar_amostra.FonteSC: a folha 5, que a lista não mostra mais, é consultada no detalhe
pelo identificador montado à mão; folha ausente vira "não localizado". HTTP simulado (sem rede).
"""

from types import SimpleNamespace

import pytest
import requests

import validar_amostra as va

ITEM = SimpleNamespace(matricula="4509145", mes=12, ano=2022, folha="FOLHA 5", situacao="Ativo", nome="X")
DETALHE = {"proventos": [{"descricao": "13º", "valor": "30.561,90"}], "descontos": [{"descricao": "IR", "valor": "10.342,61"}],
           "totalProventos": "30.561,90", "totalDescontos": "10.342,61", "salarioLiquido": "20.219,29"}


class _Resposta:
    def __init__(self, texto="", dados=None, status=200):
        self.text, self._dados, self.status_code = texto, dados, status

    def json(self):
        return self._dados


def _fonte(monkeypatch, detalhe):
    fonte = va.FonteSC()
    lista_sem_a_folha = "<table><tbody id='tabelaFolhasBody'><tr data-id-servidor='4509145##12##2022##1'></tr></tbody></table>"

    def requisitar(metodo, url, **kwargs):
        if url == va.FonteSC.URL_LISTA:
            return _Resposta(lista_sem_a_folha)
        return detalhe()

    monkeypatch.setattr(fonte, "_requisitar", requisitar)
    return fonte


def test_folha5_fora_da_lista_vem_do_detalhe(monkeypatch):
    valores = _fonte(monkeypatch, lambda: _Resposta(dados=DETALHE)).consultar(ITEM)
    assert (valores.bruto, valores.descontos, valores.liquido) == (30561.90, 10342.61, 20219.29)
    assert valores.referencia == "servidorId=4509145##12##2022##5"


def test_folha5_inexistente_e_nao_localizado(monkeypatch):
    def nao_encontrado():
        raise requests.exceptions.HTTPError(response=_Resposta(status=404))

    with pytest.raises(va.NaoLocalizado):
        _fonte(monkeypatch, nao_encontrado).consultar(ITEM)


def test_outra_folha_fora_da_lista_continua_nao_localizada(monkeypatch):
    item = SimpleNamespace(**{**vars(ITEM), "folha": "FOLHA 7"})
    with pytest.raises(va.NaoLocalizado):
        _fonte(monkeypatch, lambda: _Resposta(dados=DETALHE)).consultar(item)
