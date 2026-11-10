"""
dicionario_rubricas.py — Consulta ao dicionário de equivalências das rubricas (objetivo c do TCC 2).

O dicionário (referencia/dicionario_rubricas.csv, gerado por montar_dicionario_rubricas.py) dá a classe
de cada rubrica por tribunal: rótulo humano quando existe, voto do LLM nas demais. normalize_data.py usa
a classe para separar salário-base de benefícios; os totais continuam vindo da fonte.

As rubricas do Contracheque Único (TRU-xxxx, Res. CNJ nº 681/2026) são nacionais: ficam no dicionário uma
única vez, com estado = "TRU", e valem para todo tribunal que publica nesse formato (MG e RS, desde 08/2026).

Rubrica fora do dicionário (nova na fonte) cai na regra de reserva e é anotada, uma vez por tribunal e
rubrica, no log da normalização. Além do aviso, o dicionário acumula ocorrências, valores e competências de
cada rubrica nova e grava a lista no formato da planilha de rotulação (gravar_novas): é a entrada da
próxima rodada do LLM (classificar_rubricas_llm.py --escopo universo).
"""

import csv
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ARQUIVO = Path(__file__).parent / "referencia" / "dicionario_rubricas.csv"
ESTADO_TRU = "TRU"


@dataclass
class RubricaNova:
    """Rubrica que a normalização encontrou e o dicionário não conhece, com o que é preciso para rotulá-la."""
    estado: str
    tipo: str
    rubrica: str
    classe_reserva: str = ""
    legenda: str = ""
    ocorrencias: int = 0
    soma: float = 0.0
    maximo: float = 0.0
    competencias: set = field(default_factory=set)

    def registrar(self, valor: float, competencia: str) -> None:
        self.ocorrencias += 1
        self.soma += abs(valor)
        self.maximo = max(self.maximo, abs(valor))
        if competencia:
            self.competencias.add(competencia)


class DicionarioRubricas:
    # Mesmas colunas de "Rubricas para rotulacao TCC2.csv" (levantar_rubricas.PlanilhaRotulacao), para que a
    # lista de rubricas novas possa ser acrescentada à planilha lida por classificar_rubricas_llm.py.
    COLUNAS_NOVAS = ["estado", "tipo", "rubrica", "categoria", "natureza_da_verba", "observacao", "ocorrencias",
                     "valor_medio", "valor_maximo", "legenda_da_fonte", "primeira_competencia",
                     "ultima_competencia", "nova", "classe_regra_atual"]

    def __init__(self, arquivo: Path = ARQUIVO):
        with open(arquivo, encoding="utf-8-sig", newline="") as f:
            linhas = list(csv.DictReader(f, delimiter=";"))
        self.classes = {self.chave(l["estado"], l["rubrica"]): l["classe"] for l in linhas}
        self.tru_por_rotulo = self._rotulos_tru(linhas)
        self.novas: dict[tuple, RubricaNova] = {}

    @staticmethod
    def rotulo_normalizado(texto: str) -> str:
        """Sem acentos, caixa e pontuação: "Subsídio / Provento" e "SUBSIDIO PROVENTO" ficam iguais."""
        texto = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode().lower()
        return "".join(c for c in texto if c.isalnum())

    @classmethod
    def _rotulos_tru(cls, linhas) -> dict:
        """
        Rótulo oficial de cada crédito TRU (primeiro trecho da legenda) → classe. Desde 07/2026 o TCE-ES publica
        os contracheques dos membros com os nomes da TRU, mas sem o código; esses nomes, ainda fora do
        dicionário do ES, recebem a classe do código TRU de mesmo nome em vez da regra por palavras-chave
        (que, por exemplo, não reconhece "Subsídio" acentuado). Rótulo com classes diferentes é ignorado.
        """
        classes = defaultdict(set)
        for l in linhas:
            if l["estado"] == ESTADO_TRU and l["tipo"] == "credito" and l.get("legenda_da_fonte"):
                rotulo = l["legenda_da_fonte"].split(" | ")[0]
                if not rotulo.startswith("("):
                    classes[cls.rotulo_normalizado(rotulo)].add(l["classe"])
        return {r: c.pop() for r, c in classes.items() if len(c) == 1}

    @property
    def desconhecidas(self) -> set:
        return set(self.novas)

    @staticmethod
    def chave(estado: str, rubrica: str) -> tuple:
        # Mesma normalização de levantar_rubricas.py: espaços repetidos não criam rubrica nova.
        return estado, " ".join(str(rubrica).split())

    def classe(self, estado: str, rubrica: str) -> str | None:
        return self.classes.get(self.chave(estado, rubrica))

    def _anotar_nova(self, chave: tuple, tipo: str, classe_reserva: str, valor, competencia: str,
                     legenda: str, registro) -> None:
        nova = self.novas.get(chave)
        if nova is None:
            if registro is not None:
                registro.aviso(chave[0], "rubrica_fora_do_dicionario", {"rubrica": chave[1], "tipo": tipo})
            nova = self.novas[chave] = RubricaNova(chave[0], tipo, chave[1], classe_reserva, legenda)
        nova.registrar(float(valor or 0.0), competencia)

    def eh_salario_base(self, estado: str, rubrica: str, regra_reserva, registro=None, *,
                        valor: float | None = None, competencia: str = "", legenda: str = "") -> bool:
        """
        Para créditos: True se a rubrica é salário-base. Qualquer outra classe conta como benefício,
        para que a soma dos créditos (e, portanto, o bruto) não mude com o dicionário.

        valor = 0 (rubrica publicada zerada) não anota a rubrica como nova: não muda nenhuma soma, e as fontes
        que publicam todos os campos em todo registro (RS, PR) encheriam a lista de ocorrências vazias.
        """
        chave = self.chave(estado, rubrica)
        classe = self.classes.get(chave)
        if classe is None:
            classe_tru = self.tru_por_rotulo.get(self.rotulo_normalizado(rubrica)) if estado != ESTADO_TRU else None
            base = classe_tru == "salario_base" if classe_tru else bool(regra_reserva(rubrica))
            if valor is None or valor:
                reserva = ("salario_base" if base else "beneficios") + (" (rótulo TRU)" if classe_tru else "")
                self._anotar_nova(chave, "credito", reserva, valor, competencia, legenda, registro)
            return base
        return classe == "salario_base"

    def conferir(self, estado: str, rubrica: str, tipo: str, registro=None, *, valor: float | None = None,
                 competencia: str = "", legenda: str = "") -> None:
        """
        Descontos e totais não mudam a divisão base × benefícios (os descontos entram todos no total de
        descontos; os totais só conferem), mas uma rubrica nova desses tipos também precisa entrar no
        dicionário de equivalências; por isso é anotada.
        """
        chave = self.chave(estado, rubrica)
        if chave not in self.classes and (valor is None or valor):
            reserva = {"desconto": "descontos", "total": "total"}.get(tipo, "")
            self._anotar_nova(chave, tipo, reserva, valor, competencia, legenda, registro)

    def conferir_desconto(self, estado: str, rubrica: str, registro=None, **kwargs) -> None:
        self.conferir(estado, rubrica, "desconto", registro, **kwargs)

    @staticmethod
    def ler_csv(caminho: Path) -> list[dict]:
        with open(caminho, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f, delimiter=";"))

    def gravar_novas(self, caminho: Path) -> int:
        """Grava as rubricas novas (mais frequentes primeiro) no formato da planilha de rotulação."""
        linhas = []
        for r in sorted(self.novas.values(), key=lambda n: (-n.ocorrencias, n.estado, n.rubrica)):
            competencias = sorted(r.competencias)
            linhas.append({
                "estado": r.estado, "tipo": r.tipo, "rubrica": r.rubrica,
                "categoria": "", "natureza_da_verba": "", "observacao": "",
                "ocorrencias": r.ocorrencias,
                "valor_medio": round(r.soma / r.ocorrencias, 2) if r.ocorrencias else 0.0,
                "valor_maximo": round(r.maximo, 2), "legenda_da_fonte": r.legenda,
                "primeira_competencia": competencias[0] if competencias else "",
                "ultima_competencia": competencias[-1] if competencias else "",
                "nova": "sim", "classe_regra_atual": r.classe_reserva,
            })
        caminho.parent.mkdir(parents=True, exist_ok=True)
        with open(caminho, "w", encoding="utf-8-sig", newline="") as f:
            escritor = csv.DictWriter(f, fieldnames=self.COLUNAS_NOVAS, delimiter=";")
            escritor.writeheader()
            escritor.writerows(linhas)
        return len(linhas)


class UniversoRubricas:
    """
    Rubricas a classificar: as da planilha de rotulação ("Rubricas para rotulacao TCC2.csv") mais as listas de
    rubricas novas gravadas pela normalização (rubricas_fora_do_dicionario.csv, mesmas colunas). Usado por
    classificar_rubricas_llm.py (o que mandar ao LLM) e por montar_dicionario_rubricas.py (o que pôr no
    dicionário), para os dois verem o mesmo conjunto.

    Chave estado + rubrica (DicionarioRubricas.chave). Se a rubrica está nas duas fontes, vale a linha da planilha,
    que pode ter rótulo humano; entre listas de novas, vale a primeira.
    """

    def __init__(self, planilha: Path, novas=()):
        self.planilha = Path(planilha)
        self.novas = [Path(n) for n in novas]

    def linhas(self) -> list[dict]:
        vistas, saida = set(), []
        for origem in (self.planilha, *self.novas):
            for linha in DicionarioRubricas.ler_csv(origem):
                chave = DicionarioRubricas.chave(linha["estado"], linha["rubrica"])
                if chave in vistas:
                    continue
                vistas.add(chave)
                saida.append({**linha, "rubrica": chave[1]})
        return saida
