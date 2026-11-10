"""
classificar_rubricas_llm.py — Classifica as rubricas rotuladas com um LLM (objetivo b do TCC 2).

O modelo recebe, para cada rubrica, só o que a fonte publica (tribunal, tipo, descrição e legenda
oficial) e as definições das nove categorias do guia de rotulação. Os rótulos humanos nunca entram no
prompt: a planilha é lida apenas para saber quais rubricas classificar.

As rubricas vão em lotes, com resposta em JSON validada por esquema. Cada lote é gravado assim que
termina, com tempo e tokens, e uma execução interrompida (limite da camada gratuita, por exemplo)
continua de onde parou.

Escopos:
    gabarito  — só as rubricas rotuladas (com valor), para a avaliação contra o gabarito humano
    universo  — todas as rubricas levantadas, para o dicionário de equivalências (objetivo c)
Cada execução repetida gera um arquivo próprio, para medir a variação entre execuções.

Rubricas novas da coleta final: --novas <rubricas_fora_do_dicionario.csv> acrescenta ao escopo universo as
rubricas que a normalização não achou no dicionário (dicionario_rubricas.UniversoRubricas), sem precisar
editar a planilha. Só as que ainda não têm previsão no arquivo da execução vão ao LLM.

Uso:
    python classificar_rubricas_llm.py gemini-3.8-flash [outros modelos] [--escopo universo] [--execucao 2]
        [--novas <pasta de saída da normalização>/rubricas_fora_do_dicionario.csv]
Gera, em ../TCC Textos:
    Classificacao LLM <modelo> <escopo> exec<n> TCC2.json
"""

import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Literal

from google import genai
from google.genai import types
from pydantic import BaseModel

from dicionario_rubricas import UniversoRubricas
from levantar_rubricas import PlanilhaRotulacao
from settings import get_gemini_settings

TEXTOS_DIR = Path(__file__).parent.parent / "TCC Textos"
PLANILHA = TEXTOS_DIR / "Rubricas para rotulacao TCC2.csv"
TAMANHO_LOTE = 25

Categoria = Literal[tuple(c[0] for c in PlanilhaRotulacao.CATEGORIAS)]


class Classificacao(BaseModel):
    id: int
    categoria: Categoria
    # A API do Gemini não aceita string vazia em enum; "nenhuma" vira "" ao gravar, como na planilha.
    natureza: Literal["fixa", "eventual", "nenhuma"]


class Prompt:
    """Instruções do modelo, montadas a partir das mesmas definições que o anotador humano usou."""

    # Exemplos com nome literal de rubrica da base, como "SUBSÍDIO AUDITOR (ES)", saem do prompt: são
    # itens do próprio gabarito e dariam a resposta ao modelo. Ficam os exemplos genéricos.
    RE_EXEMPLO_DA_BASE = re.compile(r"\((?:[A-Z]{2})(?: e [A-Z]{2})?\)$")

    @classmethod
    def exemplos_genericos(cls, exemplos):
        return ", ".join(e for e in exemplos.split(", ") if not cls.RE_EXEMPLO_DA_BASE.search(e.strip()))

    @classmethod
    def sistema(cls):
        categorias = []
        for nome, definicao, exemplos in PlanilhaRotulacao.CATEGORIAS:
            genericos = cls.exemplos_genericos(exemplos)
            categorias.append(f"- {nome}: {definicao}." + (f" Exemplos: {genericos}." if genericos else ""))
        return "\n".join([
            "Você classifica rubricas de contracheques de servidores e membros de Tribunais de Contas "
            "brasileiros. A divisão segue a Tabela Remuneratória Unificada do CNJ (Provimento nº 241/2026).",
            "",
            "Categorias:",
            *categorias,
            "",
            "Regras:",
            "- Cada rubrica recebe exatamente uma categoria.",
            "- tipo informa o papel do campo na fonte: 'credito', 'desconto' ou 'total' (totais e líquido).",
            "- natureza vale só para créditos que são verba: 'fixa' se, sem mudança na situação da pessoa, a "
            "verba volta no mês seguinte; 'eventual' se depende de um fato datado (férias, dezembro, "
            "substituição, decisão judicial). Para descontos e para a categoria informativa, use 'nenhuma'.",
            "- Rubricas do TCE-PR trazem a natureza funcional no nome (ex.: '— Efetivos') e a legenda oficial; "
            "o conteúdo do mesmo campo muda conforme a natureza.",
            "- Se a rubrica agrega verbas diferentes, escolha a categoria do componente predominante.",
            "- Responda com um item por rubrica, usando o mesmo id recebido.",
        ])

    @staticmethod
    def lote(linhas):
        itens = [{"id": i, "tribunal": l["estado"], "tipo": l["tipo"], "rubrica": l["rubrica"],
                  "legenda_da_fonte": l["legenda_da_fonte"]} for i, l in linhas]
        return "Classifique as rubricas:\n" + json.dumps(itens, ensure_ascii=False, indent=1)


class ClassificadorGemini:
    """Uma chamada por lote, com temperatura 0 e resposta validada pelo esquema Classificacao."""

    def __init__(self, modelo):
        self.modelo = modelo
        # Novas tentativas ficam a cargo do SDK (429 e 5xx); o tempo medido inclui as esperas, que
        # fazem parte do custo real de usar a camada gratuita.
        self.cliente = genai.Client(
            api_key=get_gemini_settings().api_key.get_secret_value(),
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=6, max_delay=120)),
        )
        self.config = types.GenerateContentConfig(
            system_instruction=Prompt.sistema(), temperature=0,
            response_mime_type="application/json", response_schema=list[Classificacao],
        )

    def classificar(self, linhas):
        inicio = time.perf_counter()
        resposta = self.cliente.models.generate_content(model=self.modelo, contents=Prompt.lote(linhas),
                                                        config=self.config)
        segundos = time.perf_counter() - inicio
        uso = resposta.usage_metadata
        return resposta.parsed or [], {
            "segundos": round(segundos, 1),
            "tokens_entrada": uso.prompt_token_count, "tokens_saida": uso.candidates_token_count,
            "tokens_raciocinio": uso.thoughts_token_count or 0, "tokens_total": uso.total_token_count,
        }


class ExecucaoClassificacao:
    """Percorre as rubricas do escopo em lotes e grava o resultado de cada lote no arquivo da execução."""

    ESCOPOS = {
        # Só define QUAIS rubricas classificar; os rótulos não são passados adiante.
        "gabarito": lambda l: l["categoria"] and float(l["valor_maximo"] or 0) > 0,
        "universo": lambda l: True,
    }

    @staticmethod
    def nome_arquivo(modelo, escopo, execucao):
        return TEXTOS_DIR / f"Classificacao LLM {modelo} {escopo} exec{execucao} TCC2.json"

    def __init__(self, modelo, escopo="gabarito", execucao=1, novas=()):
        self.modelo = modelo
        self.arquivo = self.nome_arquivo(modelo, escopo, execucao)
        # As novas não têm rótulo: no escopo gabarito, o filtro as descarta.
        self.linhas = [l for l in UniversoRubricas(PLANILHA, novas).linhas() if self.ESCOPOS[escopo](l)]
        self.resultado = (json.loads(self.arquivo.read_text(encoding="utf-8")) if self.arquivo.exists()
                          else {"modelo": modelo, "escopo": escopo, "execucao": execucao,
                                "prompt_sistema": Prompt.sistema(), "lotes": [], "previsoes": []})

    def pendentes(self):
        feitas = {(p["estado"], p["rubrica"]) for p in self.resultado["previsoes"]}
        return [l for l in self.linhas if (l["estado"], l["rubrica"]) not in feitas]

    def gravar(self):
        self.arquivo.write_text(json.dumps(self.resultado, ensure_ascii=False, indent=1), encoding="utf-8")

    def executar(self):
        classificador = ClassificadorGemini(self.modelo)
        pendentes = self.pendentes()
        for inicio in range(0, len(pendentes), TAMANHO_LOTE):
            lote = list(enumerate(pendentes[inicio:inicio + TAMANHO_LOTE], 1))
            classificacoes, medidas = classificador.classificar(lote)
            por_id = {c.id: c for c in classificacoes}
            faltantes = [i for i, _ in lote if i not in por_id]
            for i, linha in lote:
                if i in por_id:
                    self.resultado["previsoes"].append({
                        "estado": linha["estado"], "rubrica": linha["rubrica"],
                        "categoria": por_id[i].categoria,
                        "natureza": "" if por_id[i].natureza == "nenhuma" else por_id[i].natureza})
            self.resultado["lotes"].append({"quando": datetime.now().isoformat(timespec="seconds"),
                                            "rubricas": len(lote), "sem_resposta": len(faltantes), **medidas})
            self.gravar()
            print(f"{self.modelo}: lote de {len(lote)} em {medidas['segundos']} s, "
                  f"{medidas['tokens_total']} tokens, {len(faltantes)} sem resposta")
        print(f"{self.modelo}: {len(self.resultado['previsoes'])}/{len(self.linhas)} rubricas classificadas "
              f"-> {self.arquivo.name}")


def main():
    parser = argparse.ArgumentParser(description="Classifica rubricas com o Gemini.")
    parser.add_argument("modelos", nargs="+")
    parser.add_argument("--escopo", choices=ExecucaoClassificacao.ESCOPOS, default="gabarito")
    parser.add_argument("--execucao", type=int, default=1)
    parser.add_argument("--novas", type=Path, nargs="+", default=[],
                        help="rubricas_fora_do_dicionario.csv gravado(s) por normalize_data.py")
    args = parser.parse_args()
    for modelo in args.modelos:
        ExecucaoClassificacao(modelo, args.escopo, args.execucao, args.novas).executar()


if __name__ == "__main__":
    main()
