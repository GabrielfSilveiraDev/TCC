"""
Testes da conferência das renomeações na base final (opção b): reaproveita os rótulos de 11/11/2026 que ainda
existem, sorteia só os episódios novos e pondera a matriz de confusão pelos estratos.

Cenário sintético, sem ler os arquivos reais. Em 11/11 a população tinha 2 concentrados, 1 grafia, 21 individuais
e 10 em branco; foram rotulados os concentrados, a grafia, 4 individuais, 2 em branco e um concentrado de 2025-11.
Na base atual:
    - o concentrado de 2025-11 passou a começar em 2025-10 (mesmo par, competência próxima);
    - um individual rotulado sumiu;
    - um individual não rotulado de 11/11 (I05) passou a concentrado e entra no censo;
    - entram episódios novos: 1 concentrado, 1 grafia, 20 individuais e 10 em branco.
Os tamanhos de 11/11 são reduzidos (4 individuais e 2 em branco) para a fração de amostragem caber no cenário.
"""
import csv

import pytest

from detectar_renomeacoes_cargos import (AmostraAnterior, Conferencia, Episodio, Grupo, HistoricoTribunal,
                                         Validacao)

ROTULO = {"concentrado": "renomeacao", "grafia": "grafia", "individual": "individual", "em_branco": "em_branco"}


def _episodio(nome, desenho, competencia="2024-03", antigo=None, novo=None):
    antigo = antigo if antigo is not None else ("" if desenho == "em_branco" else f"Cargo {nome}")
    novo = novo if novo is not None else f"Novo {nome}"
    g = Grupo("XX", antigo, novo, 0, competencia, 5 if desenho == "concentrado" else 1, 10)
    classe = {"concentrado": "renomeacao"}.get(desenho, desenho)
    return Episodio([g], desenho == "concentrado", classe=classe,
                    contagens={"antes": "2024-02", "depois": "2024-06", "antigo_antes": 10, "novo_antes": 0,
                               "antigo_depois": 0, "novo_depois": 10})


def _gravar_csv(arquivo, linhas):
    with open(arquivo, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter=";")
        w.writeheader()
        w.writerows(linhas)


def _ler_csv(arquivo):
    with open(arquivo, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


@pytest.fixture
def cenario(tmp_path, monkeypatch):
    monkeypatch.setattr(Conferencia, "AMOSTRA_INDIVIDUAL", 4)
    monkeypatch.setattr(Conferencia, "AMOSTRA_EM_BRANCO", 2)
    antigos = ([_episodio(f"C{i}", "concentrado") for i in (1, 2)] + [_episodio("G1", "grafia")]
               + [_episodio(f"I{i:02d}", "individual") for i in range(1, 21)]
               + [_episodio(f"B{i:02d}", "em_branco") for i in range(1, 11)])
    movido_11_11 = _episodio("M", "concentrado", "2025-11")
    sumido = _episodio("S", "individual", "2022-01")
    populacao = antigos + [movido_11_11, sumido]
    _gravar_csv(tmp_path / "episodios_11_11.csv", [
        {"tribunal": e.tribunal, "competencia_inicial": e.inicio, "cargo_antigo": e.antigo, "cargo_novo": e.novo,
         "concentrado": "sim" if e.concentrado else "", "classe": e.classe} for e in populacao])
    censo = [e for e in populacao if e.concentrado or e.classe == "grafia"]
    rotulados = censo + antigos[3:7] + antigos[23:25] + [sumido]             # I01-I04, B01-B02
    desenho = lambda e: Conferencia.estrato_desenho(e.concentrado, e.classe, e.antigo, e.novo)
    _gravar_csv(tmp_path / "conferencia_11_11.csv", [
        {"chave": e.chave, "estrato": desenho(e), "tribunal": e.tribunal, "competencia": e.inicio,
         "cargo_antigo": e.antigo, "cargo_novo": e.novo, "matriculas": e.matriculas, "em_risco": e.em_risco,
         "competencias": f"{e.inicio} ({e.matriculas})", "rotulo_referencia": ROTULO[desenho(e)],
         "justificativa": "11/11", "conferido": "ok"} for e in rotulados])
    anterior = AmostraAnterior(tmp_path / "conferencia_11_11.csv", tmp_path / "episodios_11_11.csv")

    atuais = [e for e in antigos if e.antigo != "Cargo I05"]
    atuais.append(_episodio("I05", "concentrado"))                       # mesma chave, agora concentrado
    atuais.append(_episodio("M", "concentrado", "2025-10"))             # mesmo par, um mês antes
    atuais += [_episodio("C3", "concentrado", "2026-01"), _episodio("G2", "grafia", "2026-01")]
    atuais += [_episodio(f"I{i:02d}", "individual", "2026-02") for i in range(21, 41)]
    atuais += [_episodio(f"B{i:02d}", "em_branco", "2026-02") for i in range(11, 21)]
    return {"anterior": anterior, "atuais": atuais, "rotulados": {e.chave for e in rotulados}, "pasta": tmp_path}


def _gerar(cenario, nome="conferencia.csv", episodios=None):
    conf = Conferencia(cenario["pasta"] / nome, cenario["anterior"])
    resumo = conf.gravar(episodios or cenario["atuais"])
    return conf, resumo, {l["chave"]: l for l in _ler_csv(cenario["pasta"] / nome)}


def test_rotulos_de_11_11_preservados(cenario):
    _, resumo, linhas = _gerar(cenario)
    atuais = {e.chave for e in cenario["atuais"]}
    preservados = cenario["rotulados"] & atuais
    assert len(preservados) == 9                                         # 11 rotulados - movido - sumido
    for chave in preservados:
        l = linhas[chave]
        assert l["estrato"] == Conferencia.ROTULADO
        assert l["rotulo_referencia"] and l["conferido"] == "ok" and l["justificativa"] == "11/11"
    assert resumo["por_estrato"][Conferencia.ROTULADO] == 9


def test_so_episodios_novos_sao_sorteados(cenario):
    _, _, linhas = _gerar(cenario)
    sorteados = [l for l in linhas.values()
                 if l["estrato"] == Conferencia.NOVO and l["estrato_desenho"] in ("individual", "em_branco")]
    assert all(l["existia_11_11"] == "" for l in sorteados)
    # fração de 11/11: 4 de 21 individuais e 2 de 10 em branco, aplicada aos 20 e aos 10 novos (arredonda para cima)
    assert sum(l["estrato_desenho"] == "individual" for l in sorteados) == 4
    assert sum(l["estrato_desenho"] == "em_branco" for l in sorteados) == 2
    # nenhum individual ou em branco de 11/11 que não foi rotulado volta à amostra
    antigos_nao_rotulados = {e.chave for e in cenario["atuais"]
                             if cenario["anterior"].existia(e.chave) and e.chave not in cenario["rotulados"]
                             and not e.concentrado}
    assert not antigos_nao_rotulados & set(linhas)


def test_estratos_gravados_e_censo_completo(cenario):
    _, resumo, linhas = _gerar(cenario)
    assert {l["estrato"] for l in linhas.values()} == {Conferencia.ROTULADO, Conferencia.NOVO}
    censo_novo = {"XX|Cargo I05|Novo I05|2024-03", "XX|Cargo M|Novo M|2025-10",
                  "XX|Cargo C3|Novo C3|2026-01", "XX|Cargo G2|Novo G2|2026-01"}
    for chave in censo_novo:
        assert linhas[chave]["estrato"] == Conferencia.NOVO and linhas[chave]["rotulo_referencia"] == ""
    assert linhas["XX|Cargo I05|Novo I05|2024-03"]["existia_11_11"] == "sim"
    assert all(l["evidencia"].startswith("antes (2024-02)") for l in linhas.values())
    assert resumo["a_rotular"] == len(censo_novo) + 4 + 2


def test_sumidos_relatados_com_motivo(cenario):
    _, resumo, _ = _gerar(cenario)
    motivos = {s["chave"]: s["motivo"] for s in resumo["sumidos"]}
    assert set(motivos) == {"XX|Cargo M|Novo M|2025-11", "XX|Cargo S|Novo S|2022-01"}
    assert "competência próxima (2025-10)" in motivos["XX|Cargo M|Novo M|2025-11"]
    assert "não aparece mais" in motivos["XX|Cargo S|Novo S|2022-01"]


def test_sumido_por_dois_cargos_no_mesmo_mes(cenario):
    # Na base final, a matrícula tem os dois cargos em 2022-01 (duas folhas): a troca A -> B some.
    regs = [{"matricula": "1", "ano": 2021, "mes": 12, "cargo": "Cargo S"},
            {"matricula": "1", "ano": 2022, "mes": 1, "cargo": "Cargo S"},
            {"matricula": "1", "ano": 2022, "mes": 1, "cargo": "Novo S"},
            {"matricula": "1", "ano": 2022, "mes": 2, "cargo": "Novo S"}]
    historico = HistoricoTribunal("XX", regs)
    assert not historico.pares and historico.sobrepostos("Cargo S", "Novo S", "2022-01") == 1
    sumidos = cenario["anterior"].sumidos(cenario["atuais"], {"XX": historico})
    motivo = next(s["motivo"] for s in sumidos if s["chave"] == "XX|Cargo S|Novo S|2022-01")
    assert "1 matrícula(s) têm os dois cargos em 2022-01" in motivo


def test_mesma_semente_reproduz_a_planilha(cenario, monkeypatch):
    _gerar(cenario, "a.csv")
    _gerar(cenario, "b.csv", list(reversed(cenario["atuais"])))         # a ordem de entrada não importa
    a, b = (cenario["pasta"] / n for n in ("a.csv", "b.csv"))
    assert a.read_bytes() == b.read_bytes()
    monkeypatch.setattr(Conferencia, "SEMENTE", 7)
    _gerar(cenario, "c.csv")
    sorteados = lambda arq: {l["chave"] for l in _ler_csv(arq) if l["estrato"] == Conferencia.NOVO}
    assert sorteados(a) != sorteados(cenario["pasta"] / "c.csv")       # a semente é que fixa o sorteio


def test_regerar_preserva_rotulos_novos_dados_na_planilha(cenario):
    conf, _, linhas = _gerar(cenario)
    for l in linhas.values():
        if not l["rotulo_referencia"]:
            l.update(rotulo_referencia="individual", justificativa="base final", conferido="ok")
    _gravar_csv(conf.arquivo, list(linhas.values()))
    _, resumo, regravadas = _gerar(cenario)
    assert resumo["a_rotular"] == 0
    assert {l["justificativa"] for l in regravadas.values() if l["estrato"] == Conferencia.NOVO} == {"base final"}


def test_matriz_ponderada_pelos_estratos(cenario):
    conf, _, linhas = _gerar(cenario)
    detector = {e.chave: e.classe for e in cenario["atuais"]}
    for chave, l in linhas.items():
        l.update(rotulo_referencia=detector[chave], conferido="ok")
    _gravar_csv(conf.arquivo, list(linhas.values()))
    conf = Conferencia(conf.arquivo, cenario["anterior"])
    pesos, celulas = conf.pesos(cenario["atuais"])
    # individuais de 11/11 que continuam: 19 na população, 4 rotulados; novos: 20 e 4
    assert celulas["populacao"][("individual", Conferencia.ROTULADO)] == 19
    assert celulas["amostra"][("individual", Conferencia.ROTULADO)] == 4
    assert pesos["XX|Cargo I04|Novo I04|2024-03"] == pytest.approx(19 / 4)
    assert pesos["XX|Cargo C3|Novo C3|2026-01"] == 1                    # censo
    v = Validacao(None, conf, ["XX"]).contra_conferencia(cenario["atuais"])
    assert v["ponderada"]["populacao_coberta"] == pytest.approx(len(cenario["atuais"]))
    assert not v["ponderada"]["descobertas"]
    assert Validacao.resumo(v["ponderada"]["matriz"])["acuracia"] == pytest.approx(1)
    assert set(v["por_estrato"]) == {Conferencia.ROTULADO, Conferencia.NOVO}
