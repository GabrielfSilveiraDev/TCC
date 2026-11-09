"""
dicionario_rubricas.py — Consulta ao dicionário de equivalências das rubricas (objetivo c do TCC 2).

O dicionário (referencia/dicionario_rubricas.csv, gerado por montar_dicionario_rubricas.py) dá a classe
de cada rubrica por tribunal: rótulo humano quando existe, voto do LLM nas demais. normalize_data.py usa
a classe para separar salário-base de benefícios; os totais continuam vindo da fonte.

Rubrica fora do dicionário (nova na fonte) cai na regra por palavras-chave e é anotada, uma vez por
tribunal e rubrica, no log da normalização: é a lista que a próxima rodada do LLM deve classificar.
"""

import csv
from pathlib import Path

ARQUIVO = Path(__file__).parent / "referencia" / "dicionario_rubricas.csv"


class DicionarioRubricas:
    def __init__(self, arquivo: Path = ARQUIVO):
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            self.classes = {(l["estado"], l["rubrica"]): l["classe"] for l in csv.DictReader(f, delimiter=";")}
        self.desconhecidas = set()

    @staticmethod
    def chave(estado: str, rubrica: str) -> tuple:
        # Mesma normalização de levantar_rubricas.py: espaços repetidos não criam rubrica nova.
        return estado, " ".join(str(rubrica).split())

    def eh_salario_base(self, estado: str, rubrica: str, regra_reserva, registro=None) -> bool:
        """
        Para créditos: True se a rubrica é salário-base. Qualquer outra classe conta como benefício,
        para que a soma dos créditos (e, portanto, o bruto) não mude com o dicionário.
        """
        chave = self.chave(estado, rubrica)
        classe = self.classes.get(chave)
        if classe is None:
            if registro is not None and chave not in self.desconhecidas:
                registro.aviso(estado, "rubrica_fora_do_dicionario", {"rubrica": chave[1]})
            self.desconhecidas.add(chave)
            return regra_reserva(rubrica)
        return classe == "salario_base"
