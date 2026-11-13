"""
levantar_cargos.py — Universo de cargos dos dados normalizados e decomposição do texto (objetivo f).

Lê Dados_Normalizados/remuneracoes_<uf>.json (somente leitura) e reúne, para cada par tribunal + cargo
como publicado, a frequência e as evidências que ajudam a decidir o que o cargo é quando o nome não
basta: matrículas distintas, período, situação funcional dominante, mediana de salário base e bruto e as
mudanças de cargo mais comuns das mesmas matrículas ao longo do tempo (ex.: "Analista De Controle
Externo" -> "Auditor De Controle Externo" no TCE-MG revela uma renomeação legal, não duas carreiras).

O texto do cargo também é decomposto, sem interpretação, nas partes que as fontes misturam:
    cargo base — o nome do cargo, sem o nível e sem a função;
    nível      — classe/referência ou símbolo publicado junto ao nome (PR "N02", "DAS3", "2C"; SC "II");
    função     — função gratificada ou comissão publicada depois do cargo efetivo (ES, separada por
                 espaços) ou segundo cargo no mesmo mês (PR, separado por " / ").

Uso (inspeção):
    python levantar_cargos.py            imprime o número de cargos distintos por tribunal
"""

import json
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from normalize_data import _NATUREZAS_PR

DADOS_DIR = Path(__file__).parent / "Dados_Normalizados"
ESTADOS = ("ES", "MG", "PR", "RJ", "RS", "SC", "SP")


def sem_acento(texto):
    """Minúsculas, sem acentos e com espaços simples: a forma usada para comparar nomes."""
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.lower().split())


@dataclass
class PartesCargo:
    base: str
    nivel: str = ""
    funcao: str = ""


class DecompositorCargo:
    """Separa cargo base, nível e função. Só reorganiza o texto publicado; não decide o que o cargo é."""

    # ES: cargo efetivo e função/comissão no mesmo campo, separados por uma sequência longa de espaços.
    RE_FUNCAO_ES = re.compile(r"\s{5,}")
    # PR: classe e referência da carreira efetiva ("Auditor De Controle Externo - N02", "- I", "- 1Iv").
    # Sensível a maiúsculas, para não confundir com siglas da fonte como "- Ti" (SP) ou "- Ns" (SC).
    RE_REFERENCIA = re.compile(r"\s+-\s*([A-Z]\d{1,2}|[A-Z]|\d[A-Z][a-z]?)$")
    # PR: símbolo do cargo em comissão ("-Das3", "-2C", "-1C") e da assessoria militar ("-Fppa3").
    RE_SIMBOLO = re.compile(r"-\s*(Das\s*\d+|\d+C|Fppa\s*\d+)\s*$", re.IGNORECASE)
    # MG: cargos com símbolo no próprio nome ("Aadm-4").
    RE_SIMBOLO_MG = re.compile(r"^(Aadm)-(\d+)$", re.IGNORECASE)
    # Algarismo romano final como nível ("Assessor Técnico Iii", "Auxiliar Administrativo Operacional - Ii").
    RE_ROMANO = re.compile(r"(?:\s+-)?\s+(I{1,3}|Iv|V)$", re.IGNORECASE)
    # RJ (RHSys): classe da carreira depois do nome ("Analista - Área De Controle Externo Analista 2",
    # "Técnico Tecnico 1", "Motorista-Segurança Auxiliar 3"), símbolo do cargo em comissão ("Assessor Ccdal-4",
    # "Assistente Dai-4", "Chefe De Gabinete Cg", "Assessor-Especial Ss", "Diretor-Geral Dg",
    # "Subprocurador-Geral Sa") e código numérico ("Conselheiro Inativo 6101800").
    RE_CLASSE_RJ = re.compile(r"\s+(Analista|T[eé]cnico|Auxiliar)\s+(\d)$", re.IGNORECASE)
    RE_SIMBOLO_RJ = re.compile(r"\s+(Ccdal-\d|Dai-\d|Cg|Ss|Sa|Dg)$", re.IGNORECASE)
    RE_CODIGO_RJ = re.compile(r"\s+(\d{5,})$")

    @classmethod
    def _decompor_rj(cls, texto, funcao):
        m = cls.RE_CLASSE_RJ.search(texto)
        if m:
            nivel = f"{sem_acento(m.group(1)).upper()} {m.group(2)}"
            return PartesCargo(texto[:m.start()].strip(), nivel, funcao)
        for regex in (cls.RE_SIMBOLO_RJ, cls.RE_CODIGO_RJ):
            m = regex.search(texto)
            if m:
                return PartesCargo(texto[:m.start()].strip(), m.group(1).upper(), funcao)
        return None

    @classmethod
    def decompor(cls, cargo):
        texto, funcao = (cargo or "").strip(), ""
        partes = cls.RE_FUNCAO_ES.split(texto, maxsplit=1)
        if len(partes) == 2:
            texto, funcao = partes[0].strip(), partes[1].strip()
        if " / " in texto:
            texto, segundo = (p.strip() for p in texto.split(" / ", 1))
            funcao = f"também: {segundo}"
        texto = texto.rstrip(" -")

        partes_rj = cls._decompor_rj(texto, funcao)
        if partes_rj:
            return partes_rj
        m = cls.RE_SIMBOLO.search(texto)
        if m:
            return PartesCargo(texto[:m.start()].strip(" -"), m.group(1).replace(" ", "").upper(), funcao)
        m = cls.RE_SIMBOLO_MG.search(texto)
        if m:
            return PartesCargo(m.group(1), m.group(2), funcao)
        m = cls.RE_REFERENCIA.search(texto)
        if m and not cls.RE_ROMANO.search(texto):
            return PartesCargo(texto[:m.start()].strip(), m.group(1).upper(), funcao)
        m = cls.RE_ROMANO.search(texto)
        if m:
            return PartesCargo(texto[:m.start()].strip(" -"), m.group(1).upper(), funcao)
        return PartesCargo(texto, "", funcao)


@dataclass
class Cargo:
    estado: str
    original: str
    ocorrencias: int = 0
    matriculas: set = field(default_factory=set)
    competencias: set = field(default_factory=set)
    situacoes: Counter = field(default_factory=Counter)
    bases: list = field(default_factory=list)
    brutos: list = field(default_factory=list)
    transicoes: Counter = field(default_factory=Counter)   # cargo base de origem/destino -> nº de matrículas

    def registrar(self, registro):
        self.ocorrencias += 1
        self.matriculas.add(registro.get("matricula"))
        self.competencias.add(f"{registro['ano']}-{registro['mes']:02d}")
        self.situacoes[self.situacao_na_fonte(registro)] += 1
        self.bases.append(registro.get("salario_base") or 0)
        self.brutos.append(registro.get("salario_bruto") or 0)

    @staticmethod
    def situacao_na_fonte(registro):
        """
        No TCE-PR a evidência é a natureza funcional da folha (Membros, Efetivo...), não a situação: desde
        nov/2026 a normalização grava essas naturezas como "Ativo" e a natureza fica no fim do identificador
        da folha ("ORDINARIA | Membros"). Aposentados continuam "Inativo/Aposentado"; nos demais tribunais, a
        situação normalizada. Assim a evidência é a mesma de antes da mudança.
        """
        if (registro.get("estado") == "PR" and registro.get("situacao") == "Ativo"
                and " | " in (registro.get("folha") or "")):
            codigo = registro["folha"].rsplit(" | ", 1)[1]
            return _NATUREZAS_PR.get(codigo, codigo)   # mesmo rótulo de antes: "Efetivos", "Membros"...
        return registro.get("situacao") or ""

    @property
    def partes(self):
        return DecompositorCargo.decompor(self.original)

    def evidencias(self):
        """Resumo para decidir casos ambíguos. Chamar só depois do levantamento completo (é memorizado)."""
        if getattr(self, "_evidencias", None) is None:
            self._evidencias = self._resumir()
        return self._evidencias

    def _resumir(self):
        competencias = sorted(self.competencias)
        return {
            "matriculas": len(self.matriculas),
            "periodo": f"{competencias[0]} a {competencias[-1]}" if competencias else "",
            "situacao": self.situacoes.most_common(1)[0][0] if self.situacoes else "",
            "mediana_salario_base": round(statistics.median(self.bases), 2) if self.bases else 0,
            "mediana_salario_bruto": round(statistics.median(self.brutos), 2) if self.brutos else 0,
            "mudancas_de_cargo": "; ".join(f"{c} ({n})" for c, n in self.transicoes.most_common(3)),
        }


class LevantamentoCargos:
    """Agrega os registros normalizados de cada tribunal por cargo publicado."""

    def __init__(self, pasta=DADOS_DIR, estados=ESTADOS):
        self.pasta = pasta
        self.estados = estados

    def ler_estado(self, estado):
        registros = json.loads((self.pasta / f"remuneracoes_{estado.lower()}.json").read_text(encoding="utf-8"))
        cargos, historico = {}, defaultdict(list)
        ordem_folha = self.ordem_das_folhas(registros)
        for r in registros:
            original = r.get("cargo") or ""
            cargos.setdefault(original, Cargo(estado, original)).registrar(r)
            historico[r.get("matricula")].append((r["ano"], r["mes"], ordem_folha[r.get("folha") or ""], original))
        self._registrar_transicoes(cargos, historico)
        return list(cargos.values()), len(registros)

    @staticmethod
    def ordem_das_folhas(registros):
        """
        Posição de cada folha dentro do mês: a principal (a mais frequente do tribunal, como "TIPO 1" em MG ou
        "FOLHA 1" em SC) vem primeiro; empate pelo nome. Sem isso, duas folhas no mesmo mês ficavam na ordem
        alfabética do cargo e geravam trocas falsas, como "Aposentado -> Auditor" em MG ("TIPO 1" e "TIPO 2").
        """
        frequencia = Counter(r.get("folha") or "" for r in registros)
        return {folha: i for i, (folha, _) in enumerate(sorted(frequencia.items(), key=lambda f: (-f[1], f[0])))}

    @staticmethod
    def _registrar_transicoes(cargos, historico):
        """
        Conta, por matrícula, a troca de cargo base entre registros consecutivos (nos dois sentidos). Cada
        registro é (ano, mês, ordem da folha, cargo); a linha é ordenada por competência e, dentro do mês,
        pela folha principal primeiro, e cargos repetidos em seguida são colapsados antes de comparar.
        """
        for registros in historico.values():
            registros.sort()
            linha = [cargo for i, (*_, cargo) in enumerate(registros) if i == 0 or cargo != registros[i - 1][-1]]
            vistos = set()
            for de, para in zip(linha, linha[1:]):
                base_de, base_para = DecompositorCargo.decompor(de).base, DecompositorCargo.decompor(para).base
                if base_de != base_para and (de, para) not in vistos:
                    vistos.add((de, para))
                    cargos[de].transicoes[f"-> {base_para or '(vazio)'}"] += 1
                    cargos[para].transicoes[f"<- {base_de or '(vazio)'}"] += 1

    def executar(self):
        cargos, registros = [], {}
        for estado in self.estados:
            do_estado, registros[estado] = self.ler_estado(estado)
            cargos.extend(do_estado)
        return cargos, registros


def main():
    cargos, registros = LevantamentoCargos().executar()
    por_estado = Counter(c.estado for c in cargos)
    bases = Counter((c.estado, sem_acento(c.partes.base)) for c in cargos)
    print(f"{len(cargos)} cargos distintos em {sum(registros.values())} registros")
    for estado in ESTADOS:
        n_bases = sum(1 for (e, _) in bases if e == estado)
        print(f"  {estado}: {por_estado[estado]:4d} como publicados | {n_bases:4d} sem nível/função")


if __name__ == "__main__":
    main()
