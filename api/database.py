"""
database.py — Conexão de leitura da API (uma por thread).

DB_BACKEND (settings.py) escolhe a origem:
    sqlserver (padrão)  o banco analítico local, via pyodbc;
    duckdb              o arquivo exportado por exportar_modelo_leitura.py, usado no site público.
                        Recebe o mesmo T-SQL das rotas, traduzido em api/duckdb_backend.py.

As rotas não sabem qual dos dois está por trás: as duas conexões têm cursor() com execute(sql, *params),
description, fetchone e fetchall, como o pyodbc.
"""

import threading

from settings import get_database_settings

_local = threading.local()


def get_conn():
    if not getattr(_local, "conn", None):
        config = get_database_settings()
        if config.backend == "duckdb":
            from api.duckdb_backend import BancoDuckDB
            _local.conn = BancoDuckDB.do_arquivo(config).conectar()
        else:
            import pyodbc
            _local.conn = pyodbc.connect(config.connection_string(), autocommit=True)
    return _local.conn


def close_conn() -> None:
    if getattr(_local, "conn", None):
        _local.conn.close()
        _local.conn = None
