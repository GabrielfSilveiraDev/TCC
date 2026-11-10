"""
validacao_coleta.py — Validações estruturais explícitas executadas durante a coleta (objetivo g do TCC 2).

Até aqui só o coletor do TCE-PR conferia a contagem de registros. Esta classe reúne as conferências que
os demais coletores fazem enquanto leem cada portal e grava as falhas no mesmo RegistroDescartes usado
na normalização e na carga (logs/coleta_<uf>_<timestamp>.jsonl), para que todas as etapas deixem o mesmo
tipo de rastro auditável.

Conferências disponíveis:
  - layout:      os cabeçalhos/campos esperados ainda existem na página (mudança de layout do portal);
  - contagem:    quantidade informada pelo portal x quantidade efetivamente coletada;
  - campos:      campos obrigatórios presentes e não vazios em cada registro;
  - competência: o mês/ano devolvido pelo portal é o mês/ano pedido;
  - total:       totais publicados conferem com a soma das parcelas (tolerância de R$ 1,00).

Gravidade: um registro que deixa de ser salvo vira "descarte"; um registro salvo com inconsistência, ou
uma contagem que não fecha, vira "aviso".
"""

import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from registro_descartes import LOG_DIR, RegistroDescartes  # noqa: E402


class LayoutAlteradoError(RuntimeError):
    """A página do portal não tem mais a estrutura que o coletor sabe ler."""


class ValidadorColeta:
    """Conferências estruturais de um coletor; cada falha vira uma ocorrência em logs/coleta_<uf>_*.jsonl."""

    TOLERANCIA = 1.00

    def __init__(self, uf: str, pasta_logs: Path | None = None):
        self.uf = uf
        self.registro = RegistroDescartes(f"coleta_{uf.lower()}", Path(pasta_logs) if pasta_logs else LOG_DIR)
        self.conferencias = 0   # quantas conferências foram feitas (para relatar taxa de falha, não só falhas)

    # ------------------------------------------------------------------
    # Conferências
    # ------------------------------------------------------------------

    @staticmethod
    def _rotulo(texto: str) -> str:
        """Rótulo comparável: sem espaços múltiplos e com o sinal de grau (°) tratado como ordinal (º)."""
        # A troca vem antes do NFKC, que transforma º em "o" mas não mexe em °.
        return " ".join(unicodedata.normalize("NFKC", str(texto).replace("°", "º")).split()).casefold()

    def layout(self, contexto: str, esperado, encontrado, ordem: bool = False) -> None:
        """
        Interrompe a coleta se algum cabeçalho/campo esperado sumiu da página. Com ordem=True exige também a
        mesma sequência — necessário quando o coletor lê as colunas pela posição.
        """
        self.conferencias += 1
        encontrado = list(encontrado)
        presentes = {self._rotulo(c) for c in encontrado}
        faltantes = [c for c in esperado if self._rotulo(c) not in presentes]
        if not faltantes and ordem and [self._rotulo(c) for c in encontrado] != [self._rotulo(c) for c in esperado]:
            faltantes = ["(ordem das colunas alterada)"]
        if faltantes:
            self.registro.registrar(self.uf, "layout_alterado",
                                    {"contexto": contexto, "faltantes": faltantes, "encontrado": list(encontrado)})
            raise LayoutAlteradoError(f"{contexto}: estrutura do portal mudou; ausentes {faltantes}")

    def contagem(self, contexto: str, informada: int | None, obtida: int) -> bool:
        """Compara a quantidade que o portal declara com a coletada. Sem número declarado, apenas registra."""
        self.conferencias += 1
        if informada is None:
            self.registro.aviso(self.uf, "contagem_nao_informada_pelo_portal", {"contexto": contexto, "obtida": obtida})
            return True
        if informada != obtida:
            self.registro.aviso(self.uf, "contagem_divergente",
                                {"contexto": contexto, "informada": informada, "obtida": obtida})
            return False
        return True

    def campos(self, contexto: str, registro: dict, obrigatorios) -> bool:
        """
        Verdadeiro se todos os campos obrigatórios existem e não estão vazios; senão registra descarte.
        Lista vazia conta como presente: servidor sem nenhum desconto é um caso legítimo (106 no SC em 09/2026).
        """
        self.conferencias += 1
        ausentes = [c for c in obrigatorios if registro.get(c) is None or registro.get(c) == ""]
        if ausentes:
            self.registro.registrar(self.uf, "campo_obrigatorio_ausente", {"contexto": contexto, "campos": ausentes})
            return False
        return True

    def competencia(self, contexto: str, esperada: tuple[int, int], encontrada: tuple[int, int] | None) -> bool:
        """Confere (mês, ano) devolvido pela fonte contra o pedido; divergência é descarte."""
        self.conferencias += 1
        if encontrada is None or tuple(encontrada) != tuple(esperada):
            self.registro.registrar(self.uf, "competencia_incoerente",
                                    {"contexto": contexto, "esperada": list(esperada),
                                     "encontrada": list(encontrada) if encontrada else None})
            return False
        return True

    def total(self, contexto: str, nome: str, calculado: float, publicado: float) -> bool:
        """Confere um total publicado contra o valor recomposto a partir das parcelas."""
        self.conferencias += 1
        if abs(calculado - publicado) > self.TOLERANCIA:
            self.registro.aviso(self.uf, f"{nome}_diverge",
                                {"contexto": contexto, "calculado": round(calculado, 2), "publicado": round(publicado, 2)})
            return False
        return True

    def ocorrencia(self, motivo: str, detalhe: dict, descarte: bool = False) -> None:
        """Registra uma ocorrência específica do portal que não se encaixa nas conferências acima."""
        if descarte:
            self.registro.registrar(self.uf, motivo, detalhe)
        else:
            self.registro.aviso(self.uf, motivo, detalhe)

    # ------------------------------------------------------------------
    # Encerramento
    # ------------------------------------------------------------------

    def finalizar(self) -> Path | None:
        print(f"[{self.registro.etapa}] Conferências estruturais realizadas: {self.conferencias:,}")
        self.registro.imprimir_resumo()
        caminho = self.registro.salvar()
        if caminho:
            print(f"[{self.registro.etapa}] Log de validação: {caminho}")
        return caminho
