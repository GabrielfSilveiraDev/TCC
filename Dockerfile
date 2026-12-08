# syntax=docker/dockerfile:1
#
# O site público do TCC numa imagem: a API (FastAPI) servindo também o painel React (api/site.py), com os dados
# num arquivo DuckDB só de leitura dentro da imagem. É o que o Render constrói (render.yaml); passo a passo em
# docs/hospedagem.md. Nada aqui toca no SQL Server: o uso local (docker-compose.yml, load_data.py) não muda.
#
#   docker build -t tcc-site .
#   docker run --rm -p 8000:8000 tcc-site                    → http://localhost:8000
#
# O painel e os dados não moram neste repositório. O painel vem do repositório TCC-FrontEnd (PAINEL_REF), e os
# dados, do arquivo que exportar_modelo_leitura.py gera e que fica publicado como release (DADOS_URL), conferido
# pelo SHA-256. Para construir com as cópias locais, sem baixar nada (os dois estágios são trocados pelas pastas):
#   docker build --build-context painel="../TCC FrontEnd" --build-context dados=Dados_Painel -t tcc-site .

# Commit do TCC-FrontEnd (aceita também branch ou tag). Fixo, e não "main": com o texto do RUN igual, o cache de build
# do Render reaproveita a camada do painel e não busca o main de novo. Publicar um painel novo = trocar este commit.
ARG PAINEL_REPO=https://github.com/GabrielfSilveiraDev/TCC-FrontEnd.git
ARG PAINEL_REF=979c565885e30385b01aadee974139da6e3fa277
# Atualizar os dados = publicar um arquivo novo e trocar estas duas linhas (docs/hospedagem.md).
ARG DADOS_URL=https://github.com/GabrielfSilveiraDev/TCC/releases/download/dados-2026-12-01/remuneracao_painel.duckdb
ARG DADOS_SHA256=7f692c4aae019dfe6a41be545a6565a1eb88cecd6758af56a086088b53ee6e25

# ---- Código do painel ----
FROM alpine:3.22 AS painel-git
ARG PAINEL_REPO
ARG PAINEL_REF
RUN apk add --no-cache git
WORKDIR /painel
# fetch + checkout aceita branch, tag ou commit (clone --branch não aceita commit).
RUN git init -q \
 && git fetch -q --depth 1 "$PAINEL_REPO" "$PAINEL_REF" \
 && git checkout -q FETCH_HEAD \
 && rm -rf .git

# O repositório na raiz, como a pasta local que --build-context painel=… põe no lugar deste estágio.
FROM scratch AS painel
COPY --from=painel-git /painel/ /

# ---- Dados ----
FROM alpine:3.22 AS dados-download
ARG DADOS_URL
ARG DADOS_SHA256
RUN wget -q -O /remuneracao_painel.duckdb "$DADOS_URL" \
 && echo "$DADOS_SHA256  /remuneracao_painel.duckdb" | sha256sum -c -

FROM scratch AS dados
COPY --from=dados-download /remuneracao_painel.duckdb /

# ---- Build do painel ----
FROM node:22-alpine AS painel-build
WORKDIR /src
# Só os manifestos primeiro: o npm ci vira uma camada própria, refeita apenas quando uma dependência muda.
COPY --from=painel package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
# Arquivo por arquivo, e não a pasta inteira: a cópia local tem node_modules do Windows e um .env que o Vite leria.
COPY --from=painel index.html vite.config.ts tsconfig.json tsconfig.app.json tsconfig.node.json \
     tailwind.config.js postcss.config.js components.json ./
COPY --from=painel src ./src
# A API fica na mesma origem, em /api (api/site.py).
ENV VITE_API_URL=/api
RUN npm run build

# ---- Site: API + painel + dados ----
FROM python:3.12-slim AS site
# libodbc2: o api/main.py importa o pyodbc (backend SQL Server), e o pyodbc precisa dela para importar. Aqui o
# backend é o DuckDB; nenhum driver de SQL Server é instalado.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libodbc2 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt

COPY settings.py ./
COPY api/ api/
COPY --from=painel-build /src/dist painel/
COPY --from=dados /remuneracao_painel.duckdb dados/

# Plano gratuito do Render: 512 MB e 0,1 CPU para o serviço inteiro. 256 MB para o DuckDB deixam o resto para o
# Python; um thread porque não há mais de um núcleo para dividir.
ENV DB_BACKEND=duckdb \
    DB_ARQUIVO=/app/dados/remuneracao_painel.duckdb \
    DB_MEMORIA=256MB \
    DB_THREADS=1 \
    PAINEL_DIR=/app/painel \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN useradd --no-create-home --uid 10001 site
USER site
EXPOSE 8000
# O Render informa a porta em PORT; fora dele, 8000.
CMD ["sh", "-c", "exec uvicorn api.site:app --host 0.0.0.0 --port ${PORT:-8000}"]
