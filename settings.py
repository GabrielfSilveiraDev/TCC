"""
settings.py — Configuração centralizada, lida de variáveis de ambiente e do arquivo .env.

Nenhuma credencial fica no código: os valores vêm do .env (ignorado pelo Git).
Use .env.example como modelo. Variáveis de ambiente do sistema têm precedência
sobre o .env, o que permite apontar para outro banco sem editar arquivos.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).parent

# Cópia só de leitura do que a API consulta, gerada por exportar_modelo_leitura.py (ver docs/hospedagem.md).
ARQUIVO_DUCKDB_PADRAO = BASE_DIR / "Dados_Painel" / "remuneracao_painel.duckdb"


class DatabaseSettings(BaseSettings):
    """Parâmetros de conexão com o banco (variáveis DB_*).

    DB_BACKEND escolhe de onde a API lê:
      sqlserver (padrão) — o banco analítico do pipeline, com o resto das variáveis DB_*;
      duckdb             — o arquivo exportado por exportar_modelo_leitura.py (DB_ARQUIVO), usado no site público.
    """

    model_config = SettingsConfigDict(
        env_prefix="DB_",
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    server:   str = "localhost,1433"
    name:     str = "remuneracao_tce"
    user:     str = "sa"
    password: Optional[SecretStr] = None
    driver:   str = "ODBC Driver 17 for SQL Server"

    backend:  Literal["sqlserver", "duckdb"] = "sqlserver"
    arquivo:  Path = ARQUIVO_DUCKDB_PADRAO
    # Limites do DuckDB: no plano gratuito do Render o serviço inteiro tem 512 MB e 0,1 CPU.
    # Vazios, valem os padrões do DuckDB (80% da RAM e um thread por núcleo).
    memoria:  Optional[str] = None
    threads:  Optional[int] = None

    @model_validator(mode="after")
    def _exigir_senha_com_usuario(self) -> "DatabaseSettings":
        # Usuário vazio = autenticação integrada do Windows, que dispensa senha. O DuckDB é um arquivo: sem senha.
        if self.backend == "sqlserver" and self.user and not self.password:
            raise ValueError(
                "DB_PASSWORD não definida. Copie .env.example para .env e preencha a senha."
            )
        return self

    def connection_string(self) -> str:
        base = f"DRIVER={{{self.driver}}};SERVER={self.server};DATABASE={self.name};"
        if not self.user:
            return base + "Trusted_Connection=yes;TrustServerCertificate=yes;"
        # Chaves protegem senhas com ';' ou '}' dentro da connection string ODBC.
        senha = self.password.get_secret_value().replace("}", "}}")
        return base + f"UID={self.user};PWD={{{senha}}};TrustServerCertificate=yes;"


@lru_cache
def get_database_settings() -> DatabaseSettings:
    """Instância única por processo (o .env é lido uma vez)."""
    return DatabaseSettings()


class PainelSettings(BaseSettings):
    """Site público (api/site.py): pasta com o build do painel React (variável PAINEL_DIR)."""

    model_config = SettingsConfigDict(
        env_prefix="PAINEL_",
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    dir: Path = BASE_DIR / "painel"


class GeminiSettings(BaseSettings):
    """Chave da API do Gemini (variável GEMINI_API_KEY), usada na avaliação de rubricas com LLM."""

    model_config = SettingsConfigDict(
        env_prefix="GEMINI_",
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: SecretStr


@lru_cache
def get_gemini_settings() -> GeminiSettings:
    return GeminiSettings()
