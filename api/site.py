"""
site.py — O site público: o painel React e a API na mesma origem, num processo só.

    /api/...  a API de api/main.py, montada sem mudança (o painel chama /api por padrão; ver VITE_API_URL)
    /...      o build do painel (PAINEL_DIR); caminho sem arquivo, como /servidores/123, devolve o index.html
              e o React Router assume

Iniciar (é o que a imagem faz; ver Dockerfile):
    uvicorn api.site:app --port 8000

Por que juntos: no plano gratuito do Render cada serviço dorme e acorda por conta própria, e um painel noutro
endereço precisaria de CORS para falar com a API. É o mesmo arranjo do projeto Reprise.
"""

from pathlib import PurePosixPath

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import Scope

from api.main import app as api
from settings import PainelSettings


class PainelEstatico(StaticFiles):
    """Arquivos do build do Vite, com o index.html como resposta para as rotas do React Router."""

    # O Vite põe o hash do conteúdo no nome dos arquivos de assets/: podem ficar em cache para sempre. O index.html
    # não: é ele que aponta para os assets do build novo depois de um deploy.
    CACHE_ASSETS = "public, max-age=31536000, immutable"
    CACHE_INDEX = "no-cache"

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            resposta = await super().get_response(path, scope)
        except HTTPException as erro:
            # Só caminhos sem extensão são rotas do painel. Um .js que falta continua 404, e não um HTML no lugar.
            if erro.status_code != 404 or PurePosixPath(path).suffix:
                raise
            resposta = await super().get_response("index.html", scope)
        if path.startswith("assets/") and resposta.status_code == 200:
            resposta.headers["Cache-Control"] = self.CACHE_ASSETS
        else:
            resposta.headers.setdefault("Cache-Control", self.CACHE_INDEX)
        return resposta


app = FastAPI(title="Remunerações dos TCEs — site", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/api", api)
app.mount("/", PainelEstatico(directory=PainelSettings().dir, html=True), name="painel")
