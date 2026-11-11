"""
test_preservacao_pr.py — webscraper_pr.PreservacaoRetiradosPR: registros que a API retirou voltam da coleta anterior.

Tudo em tmp_path; não acessa a rede (a preservação não consulta a API).
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Scrapers"))
from webscraper_pr import PreservacaoRetiradosPR, ScraperPR  # noqa: E402


def _registro(matricula, natureza):
    return {"periodo_folha": "2026.08", "natureza": natureza, "matricula": matricula, "financeiro": {}}


def test_preserva_so_os_retirados_com_a_marca_e_e_idempotente(tmp_path):
    anterior, nova = tmp_path / "anterior", tmp_path / "nova"
    anterior.mkdir()
    nova.mkdir()
    (anterior / "tce_pr_08_2026.json").write_text(json.dumps(
        [_registro("1", "Efetivo"), _registro("2", "Membros")]), encoding="utf-8")
    (anterior / "tce_pr_07_2026.json").write_text(json.dumps([_registro("3", "Membros")]), encoding="utf-8")
    (nova / "tce_pr_08_2026.json").write_text(json.dumps([_registro("1", "Efetivo")]), encoding="utf-8")

    coletor = ScraperPR(pasta_saida=str(nova), pasta_logs=tmp_path / "logs")
    preservados = PreservacaoRetiradosPR(coletor, anterior).executar()

    gravados = json.loads((nova / "tce_pr_08_2026.json").read_text(encoding="utf-8"))
    assert [(r["matricula"], r.get("origem_coleta")) for r in gravados] == [("1", None), ("2", "anterior_a_2026-11")]
    assert sum(preservados.values()) == 1
    assert not (nova / "tce_pr_07_2026.json").exists()       # competência ausente da coleta nova: fora da regra

    coletor = ScraperPR(pasta_saida=str(nova), pasta_logs=tmp_path / "logs")
    assert sum(PreservacaoRetiradosPR(coletor, anterior).executar().values()) == 0
    assert len(json.loads((nova / "tce_pr_08_2026.json").read_text(encoding="utf-8"))) == 2
