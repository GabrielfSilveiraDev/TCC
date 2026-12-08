# TCC — Remunerações dos Tribunais de Contas Estaduais (backend)

Pipeline de coleta automatizada, normalização, carga em banco analítico e API de leitura dos dados de remuneração
dos servidores dos Tribunais de Contas Estaduais (ES, MG, PR, RJ, RS, SC e SP). Trabalho de Conclusão de Curso de
Sistemas de Informação da UFSC.

## Repositórios e site

| Onde | O quê |
|---|---|
| [GabrielfSilveiraDev/TCC](https://github.com/GabrielfSilveiraDev/TCC) (este) | Coletores, normalização, carga no SQL Server, API FastAPI, exportação para DuckDB e a imagem do site |
| [GabrielfSilveiraDev/TCC-FrontEnd](https://github.com/GabrielfSilveiraDev/TCC-FrontEnd) | Painel React que consome a API |
| <https://tcc-remuneracao-tce.onrender.com> | Site público: o painel em `/` e a API em `/api` (documentação em `/api/docs`) |
| Releases deste repositório | Os arquivos de dados grandes demais para o Git (ver "O que não está no Git") |

```text
coletores (Scrapers/) → normalize_data.py → load_data.py → SQL Server → api/ (FastAPI) → painel (TCC-FrontEnd)
                                                              └─ exportar_modelo_leitura.py → DuckDB → site público
```

A versão descrita na monografia final é a tag `versao-final-tcc2`, nos dois repositórios.

## Estrutura

| Caminho | Papel |
|---|---|
| `Scrapers/` | Coletores por tribunal (`webscraper_<uf>.py`, argumentos comuns em `base_scraper.py`) e, em `Dados_<UF>/`, os dados brutos da coleta da etapa 1 (TCC 1), versionados. Os coletores do SC e do PR ainda leem essa coleta para recuperar folhas que o portal deixou de oferecer |
| `Scrapers/coleta_final/` | Coleta completa de nov/2026 (`Dados_<UF>/` e `logs/`), gravada com `--pasta-saida` sem tocar em `Scrapers/Dados_<UF>/`. **Fora do Git** (2,0 GB): vem da release `dados-brutos-2026-11` |
| `Scrapers/Dados_MG_exportacoes/` | Fonte de MG: exportações XLSX mensais do portal do TCE-MG (`tce_mg_AAAA_MM.xlsx` e, desde 08/2026, `tce_mg_AAAA_MM_autoridade.xlsx` com os membros no Contracheque Único). `consolidar_mg.py` lê as planilhas e define o tipo de folha. O antigo `Remuneracao_mg.csv` não é mais lido pelo pipeline |
| `normalize_data.py` | Converte os dados brutos para o esquema canônico (por padrão em `Dados_Normalizados/`); separa salário-base e benefícios pelo dicionário de rubricas e lista as rubricas fora dele |
| `dicionario_rubricas.py`, `referencia/dicionario_rubricas.csv` | Dicionário de equivalências das rubricas por tribunal (rótulo humano, voto do LLM ou, no Contracheque Único, `estado = TRU` e `fonte = TRU/CNJ`) |
| `levantar_rubricas.py`, `classificar_rubricas_llm.py`, `avaliar_classificacao.py`, `montar_dicionario_rubricas.py` | Levantamento das rubricas, classificação com LLM, avaliação contra o gabarito humano e geração do dicionário |
| `levantar_cargos.py`, `padronizar_cargos.py`, `referencia/cargos_padronizados.csv` | Padronização dos cargos entre tribunais (objetivo f) |
| `validar_amostra.py` | Validação amostral dos dados normalizados contra as fontes originais (objetivo h) |
| `tests/` | Testes (pytest): normalização, rubricas e API |
| `schema.sql` | Esquema estrela no SQL Server (`dim_estado`, `dim_cargo`, `fato_remuneracao`) e as visões `vw_remuneracao_completa` (por folha) e `vw_remuneracao_mensal` (soma das folhas do mês, usada pela API); `fato_remuneracao_fonte_alternativa` guarda à parte a fonte não oficial de um tribunal (hoje, o portal antigo do TCE-RJ), fora das visões e da API |
| `migracao_2026-11-13_fonte_alternativa.sql` | Cria a tabela de fontes alternativas num banco já carregado (só aditivo) |
| `load_data.py` | Carrega os dados normalizados no banco |
| `registro_descartes.py` | Registro dos descartes e avisos da normalização e da carga em `logs/*.jsonl` |
| `api/` | API FastAPI somente leitura consumida pelo painel. `DB_BACKEND=duckdb` a faz ler o arquivo exportado (`duckdb_backend.py`, que traduz o T-SQL das rotas); `site.py` serve a API em `/api` e o build do painel em `/` |
| `exportar_modelo_leitura.py` | Exporta do SQL Server para `Dados_Painel/remuneracao_painel.duckdb` só o que a API consulta, com conferência de contagens e somas |
| `Dockerfile`, `render.yaml` | Site público gratuito no Render: API + painel + dados numa imagem. Passo a passo em [`docs/hospedagem.md`](docs/hospedagem.md) |
| `settings.py` | Configuração de conexão lida do `.env` |
| `docker-compose.yml` | SQL Server 2025 com volume persistente e criação automática do schema |
| `docs/` | `hospedagem.md` (site no Render) e `levantamento_folhas_27_tces.csv` (folhas de pagamento nos 27 TCEs, objetivo d) |
| `TCE_html/`, `Dashboards.py`, `.github/workflows/scrapers.yml` | Legado da etapa 1: páginas salvas dos portais, o primeiro painel em Streamlit e o workflow manual de coleta do RJ e do RS. Não fazem parte do fluxo atual |

## O que não está no Git

| O quê | Tamanho | Onde obter |
|---|---|---|
| `Scrapers/coleta_final/` (dados brutos da coleta final, nov/2026) | 2,0 GB; 139 MB compactado | Release [`dados-brutos-2026-11`](https://github.com/GabrielfSilveiraDev/TCC/releases/tag/dados-brutos-2026-11), arquivo `coleta_final.zip`: extrair em `Scrapers/` |
| `Dados_Painel/remuneracao_painel.duckdb` (o que a API do site consulta) | 29 MB | Release [`dados-2026-12-01`](https://github.com/GabrielfSilveiraDev/TCC/releases/tag/dados-2026-12-01); o SHA-256 esperado está no `Dockerfile` (`DADOS_SHA256`) |
| `Dados_Normalizados/` | ~1 GB | Gerado pelo `normalize_data.py` a partir dos brutos, em poucos minutos. Refeito em 04/12/2026 com o código desta versão e a coleta da release, saiu idêntico, byte a byte, ao usado na carga |
| O banco SQL Server carregado | — | Gerado por `docker compose up -d` e `load_data.py` |
| `.env` | — | Copiar de `.env.example` e preencher; tem a senha do banco e a chave do Gemini, por isso nunca vai para o Git |
| `logs/` | — | Gravado pela normalização e pela carga |

Os arquivos grandes ficam em releases porque o GitHub recusa arquivos acima de 100 MiB no Git e recomenda
repositórios abaixo de 1 GB, enquanto cada arquivo de release pode ter até 2 GiB, sem limite no total. Todos os dados
vêm de portais de transparência públicos dos tribunais e não incluem CPF.

A tabela de fato tem uma linha por **servidor × competência × folha** (chave: estado, matrícula, ano, mês, folha).
Tribunais que publicam uma única folha consolidada por mês usam `folha = 'UNICA'`.

## Pré-requisitos

| Para | Precisa de |
|---|---|
| Só a API ou o site sobre o DuckDB | Python 3.12 (e Node.js 22 para compilar o painel, ou Docker para a imagem) |
| Pipeline completo | Python 3.12, Docker Desktop, Driver ODBC 17 for SQL Server (para `pyodbc`) e Google Chrome (coletores com Selenium) |

Os comandos abaixo são do PowerShell, no Windows, onde o projeto foi desenvolvido.

## Caminho curto: o site com o arquivo DuckDB

Reproduz o site público sem SQL Server e sem rodar o pipeline: a API lê o arquivo exportado e publicado na release.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r api/requirements.txt

# dados: o mesmo arquivo do site, conferido pelo SHA-256 do Dockerfile
New-Item -ItemType Directory -Force Dados_Painel
Invoke-WebRequest https://github.com/GabrielfSilveiraDev/TCC/releases/download/dados-2026-12-01/remuneracao_painel.duckdb -OutFile Dados_Painel/remuneracao_painel.duckdb
(Get-FileHash Dados_Painel/remuneracao_painel.duckdb -Algorithm SHA256).Hash   # 7F692C4A...6E25

# só a API (documentação em http://localhost:8000/docs)
$env:DB_BACKEND = "duckdb"
uvicorn api.main:app --port 8000
```

Para o painel junto, na mesma porta, como no site: compile o [TCC-FrontEnd](https://github.com/GabrielfSilveiraDev/TCC-FrontEnd)
(`npm ci` e `npm run build`) e aponte `PAINEL_DIR` para o `dist/` dele.

```powershell
$env:DB_BACKEND = "duckdb"
$env:PAINEL_DIR = "..\TCC-FrontEnd\dist"
uvicorn api.site:app --port 8000     # painel em http://localhost:8000, API em /api
```

Com Docker, a imagem do site sai do `Dockerfile`, que baixa o painel e os dados sozinho:

```powershell
docker build -t tcc-site .
docker run --rm -p 8000:8000 tcc-site
```

Detalhes da hospedagem, da atualização dos dados e das diferenças entre SQL Server e DuckDB em
[`docs/hospedagem.md`](docs/hospedagem.md).

## Caminho completo: do portal ao banco

```powershell
# 1. Ambiente Python
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 2. Configuração: copie o modelo e preencha DB_PASSWORD
copy .env.example .env

# 3. Banco de dados (na primeira vez também aplica schema.sql)
docker compose up -d

# 4. Dados brutos da coleta final (ou colete de novo: ver "Fluxo de atualização dos dados")
Invoke-WebRequest https://github.com/GabrielfSilveiraDev/TCC/releases/download/dados-brutos-2026-11/coleta_final.zip -OutFile coleta_final.zip
Expand-Archive coleta_final.zip -DestinationPath Scrapers

# 5. Normalizar e carregar
python normalize_data.py --entrada Scrapers/coleta_final --saida Dados_Normalizados
python load_data.py

# 6. API (documentação interativa em http://localhost:8000/docs)
uvicorn api.main:app --reload --port 8000

# 7. Opcional: exportar o arquivo DuckDB do site a partir do banco
python exportar_modelo_leitura.py
```

## Configuração (`.env`)

`settings.py` lê o `.env` da raiz; uma variável de ambiente definida no sistema vale mais que a do arquivo.

| Variável | Padrão | Uso |
|---|---|---|
| `DB_SERVER` | `localhost,1433` | Servidor do SQL Server (ETL e API) |
| `DB_NAME` | `remuneracao_tce` | Nome do banco |
| `DB_USER` | `sa` | Usuário; vazio usa a autenticação do Windows |
| `DB_PASSWORD` | — | Senha do SQL Server e do container (`docker-compose.yml`); obrigatória com usuário e backend `sqlserver`. A política do SQL Server pede 8 ou mais caracteres, com três destes tipos: maiúscula, minúscula, número e símbolo |
| `DB_DRIVER` | `ODBC Driver 17 for SQL Server` | Driver ODBC usado pelo `pyodbc` |
| `DB_PORT` | `1433` | Porta publicada pelo container; manter igual à de `DB_SERVER` |
| `GEMINI_API_KEY` | — | Chave do Google AI Studio, só para `classificar_rubricas_llm.py` |
| `DB_BACKEND` | `sqlserver` | `duckdb` faz a API ler o arquivo exportado em vez do SQL Server |
| `DB_ARQUIVO` | `Dados_Painel/remuneracao_painel.duckdb` | Arquivo DuckDB lido com `DB_BACKEND=duckdb` |
| `DB_MEMORIA`, `DB_THREADS` | padrões do DuckDB | Limites de memória e de threads do DuckDB (a imagem do site usa `256MB` e `1`) |
| `PAINEL_DIR` | `painel/` | Pasta com o build do painel servida por `api/site.py` |

As sete primeiras estão no `.env.example`; as demais são opcionais e só valem para o site com DuckDB.

## Fluxo de atualização dos dados

Coletar → normalizar → carregar → classificar as rubricas novas → validar. Os comandos rodam a partir da raiz do
backend, salvo os coletores, que rodam dentro de `Scrapers/`.

### 1. Coletar

Todos os coletores aceitam os mesmos argumentos (`base_scraper.BaseScraper.parser_cli`):

| Argumento | Efeito |
|---|---|
| `--pasta-saida <pasta>` | Grava os JSON e o `progress.json` nessa pasta, e não em `Dados_<UF>/` (isola uma coleta nova da anterior) |
| `--competencia MM/AAAA` | Coleta só esse mês (testes e recoletas pontuais) |
| `--pasta-logs <pasta>` | Pasta do log de validação da coleta (padrão: `logs/`) |

```bash
cd Scrapers
# coleta final de nov/2026: cada tribunal em coleta_final/Dados_<UF>
python webscraper_es.py --pasta-saida coleta_final/Dados_ES --pasta-logs coleta_final/logs
#   (o mesmo para pr, rj, rs, sc e sp)
# SC: coleta (os meses já gravados no progress.json são pulados) e, no fim, reconsulta ou preserva a folha 5
# (13º) da coleta anterior, que a lista do portal não oferece mais
python webscraper_sc.py --pasta-saida coleta_final/Dados_SC --complementar-folha5 Dados_SC
# PR: sem consultar a API, acrescenta à coleta nova os registros da anterior que a API retirou (os 21 Membros de
# 2026.08), com origem_coleta = anterior_a_2026-11; idempotente
python webscraper_pr.py --pasta-saida coleta_final/Dados_PR --pasta-logs coleta_final/logs --preservar-retirados Dados_PR
# RS: preencher a matrícula em arquivos coletados antes de o coletor gravá-la
python webscraper_rs.py --enriquecer-matriculas
# RJ: a fonte oficial é o RHSys/ADMRH (01/2018 em diante, API JSON); webscraper_rj.py lê o portal antigo (até 12/2023)
python webscraper_rj_rhsys.py --pasta-saida coleta_final/Dados_RJ_RHSys --pasta-logs coleta_final/logs
# RJ: recompor as categorias dos JSON já gravados, sem consultar o portal (quando a regra de categorias muda)
python webscraper_rj_rhsys.py --pasta-saida coleta_final/Dados_RJ_RHSys --reprocessar
# recoleta de um único mês
python webscraper_pr.py --pasta-saida coleta_final/Dados_PR --competencia 10/2026
cd ..
```

**MG** não tem coletor automático: o portal do TCE-MG exporta um mês por vez, e cada competência é baixada pelo
botão "Exportar: XLSX" e salva como `Scrapers/Dados_MG_exportacoes/tce_mg_AAAA_MM.xlsx` (desde 08/2026, também o
arquivo `_autoridade.xlsx`). O passo a passo está em `TCC Textos/Notas - download MG TCC2.md`.

### 2. Normalizar

```bash
# conferência numa pasta separada (não toca em Dados_Normalizados/)
python normalize_data.py --entrada Scrapers/coleta_final --saida Dados_Normalizados_coleta_final --pasta-logs logs
# gravação definitiva, onde o load_data.py lê
python normalize_data.py --entrada Scrapers/coleta_final --saida Dados_Normalizados
```

| Parâmetro | Padrão | Efeito |
|---|---|---|
| `--entrada` | `Scrapers` | Pasta com `Dados_<UF>/`; na coleta final, `Scrapers/coleta_final` |
| `--saida` | `Dados_Normalizados` | Pasta dos JSON normalizados; **obrigatória** quando `--entrada` não é o padrão, para `Dados_Normalizados/` só ser escrito quando pedido |
| `--pasta-mg` | `Scrapers/Dados_MG_exportacoes` | Exportações XLSX do TCE-MG (MG não fica em `coleta_final`) |
| `--pasta-logs` | `logs` | Onde gravar `normalizacao_*.jsonl` (descartes e avisos) |
| `--estados` | os 7 | Ex.: `--estados ES PR MG`; o `remuneracoes_consolidado.json` só é gravado com os 7 |
| `--fontes-alternativas` | nenhuma | Fontes guardadas à parte, fora do fato e das análises: `RJ_PORTAL_ANTIGO` (o portal antigo do TCE-RJ, `Dados_RJ`), gravada em `<saida>/fontes_alternativas/` |

Sem parâmetros, lê `Scrapers/` e grava em `Dados_Normalizados/`, como antes, com MG vindo dos XLSX. O RJ vem de
`Dados_RJ_RHSys/` (RHSys, fonte oficial desde 13/11/2026): o mês e o 13º saem em folhas separadas (`MENSAL` e
`13º SALARIO`), estagiários na folha `ESTAGIO` e pensão alimentícia e voluntários são descartados, com registro. O
portal antigo do RJ (01/2020–12/2023) fica disponível com `--fontes-alternativas RJ_PORTAL_ANTIGO`; a carga normal não
o lê. Cada execução
grava, na pasta de saída, `rubricas_fora_do_dicionario.csv`: as rubricas que o dicionário não conhece e que caíram
na regra de reserva por palavras-chave. Com os 7 estados, a execução leva cerca de 1,5 min.

Situação funcional normalizada: `Ativo`, `Inativo/Aposentado`, `Pensionista`, `Exonerado` (TCE-ES: situação atual
do vínculo, não a da competência), `Estagiario` e `Desconhecido` (parte de MG não publica a situação). No TCE-RS e no
TCE-RJ a situação é a da lista ou do vínculo de nov/2026, não a da época: quem se aposentou aparece como aposentado
também nos meses em que estava na ativa. Adidos e cedidos do RS são `Ativo`. No
TCE-PR, as naturezas Efetivos, Cargos Comissionados, Membros e Assessoria Militar viram `Ativo`; a natureza
continua no fim do identificador da folha (`ORDINARIA | Membros`).

### 3. Carregar

```bash
python load_data.py            # ou: python load_data.py --estado SC
# remoção grande e intencional (troca de fonte ou da chave da folha): declarar o número exato e o motivo
python load_data.py --estado RJ --remocao-esperada 109194 --motivo-remocao "troca do portal antigo pelo RHSys"
# fonte guardada à parte (fora do fato, das views e da API): dbo.fato_remuneracao_fonte_alternativa
python load_data.py --fonte-alternativa RJ_PORTAL_ANTIGO
```

Num banco criado antes de 13/11/2026, a tabela de fontes alternativas é criada pelo script só aditivo
`migracao_2026-11-13_fonte_alternativa.sql` (pode ser executado de novo; não apaga nada). Em banco novo, o
`schema.sql` já a cria.

### 4. Classificar as rubricas novas

Só é preciso quando `rubricas_fora_do_dicionario.csv` não está vazio.

```bash
# 4.1 planilha de rotulação com a coleta nova (preserva os rótulos; teste antes numa cópia com --saida <pasta>)
python levantar_rubricas.py --entrada Scrapers/coleta_final
# 4.2 três execuções do LLM; só as rubricas ainda sem previsão vão ao modelo
python classificar_rubricas_llm.py gemini-3.5-flash-lite --escopo universo --execucao 1 --novas Dados_Normalizados/rubricas_fora_do_dicionario.csv
#     (repetir com --execucao 2 e --execucao 3)
# 4.3 dicionário: gabarito humano > linhas TRU/CNJ (preservadas) > voto do LLM
python montar_dicionario_rubricas.py --novas Dados_Normalizados/rubricas_fora_do_dicionario.csv
# 4.4 normalizar e carregar de novo, para a divisão base × benefícios usar o dicionário novo
```

`montar_dicionario_rubricas.py` deixa fora do dicionário, e lista como pendente, a rubrica que não tem rótulo
humano nem voto do LLM. Assim ela continua caindo na regra de reserva, com aviso, em vez de virar benefício sem
aviso. `--saida` e `--saida-pipeline` gravam numa pasta de teste.

### 5. Validar

```bash
python validar_amostra.py --normalizados Dados_Normalizados --entrada Scrapers/coleta_final
python validar_amostra.py --estados SP,RS --por-tribunal 3 --saida <csv> --saida-resumo <csv>   # rodada curta
```

A validação consulta de novo cada portal, numa amostra estratificada de 59 folhas por tribunal. No SP, compara o
líquido publicado com `salario_liquido − valor_tabelas_complementares`, porque as tabelas complementares entram no
bruto normalizado, mas não no Total Líquido do portal. Em MG, a fonte são os próprios XLSX (`--pasta-mg`). No SC, a
folha 5 (13º), que a lista do portal não mostra mais, é consultada no detalhe pelo identificador `matrícula##mês##ano##5`.
No RS, a folha é pedida pelo código (`P<n>_FOLHA`), e a página de hoje passa pela mesma normalização. No RJ, a fonte é a
API do RHSys, e o contracheque de hoje é separado em mês e 13º pelas mesmas regras, porque o líquido que o RHSys
publica conta o IR do 13º duas vezes.

`load_data.py` sincroniza cada tribunal com o banco por `MERGE`. Folhas novas são inseridas, folhas com valores novos
são atualizadas e folhas que sumiram da normalização são removidas. Recarregar depois de qualquer mudança na
normalização é seguro e não duplica nada.

A tabela de fato é **temporal**: a versão anterior de toda folha alterada ou removida fica em
`dbo.fato_remuneracao_historico`, e cada execução fica registrada em `dbo.dim_carga` (contagens e commit do código).
Consulta de como os dados estavam numa data:
`SELECT ... FROM dbo.fato_remuneracao FOR SYSTEM_TIME AS OF '2026-11-09T18:00:00'` (horário UTC).

Se uma carga fosse remover mais de 5% das folhas de um tribunal, o que indica normalização incompleta, ela é recusada.
Uma remoção intencional passa com `--remocao-esperada N --motivo-remocao "..."`: a carga só segue se remover exatamente
N folhas (qualquer outro número aborta, mesmo abaixo de 5%), e o número e o motivo ficam no log
(`remocao_em_massa_autorizada`). Confira N antes, comparando as chaves do
banco com as do arquivo normalizado. `--permitir-remocao-em-massa` aceita qualquer número e fica para casos
excepcionais.

`schema.sql` executado manualmente faz `DROP DATABASE` e apaga a carga existente; o `docker compose` só o aplica
quando o banco ainda não existe.

## Testes

```powershell
python -m pytest
```

Os testes de normalização, rubricas, cargos e renomeações rodam sem banco. Os da API (`test_api_cargos_padronizados.py`)
e a paridade SQL Server × DuckDB (`test_backend_duckdb.py`) leem o banco local carregado, sem gravar nada: sem o
`.env` e o SQL Server no ar, os primeiros dão erro de configuração (`DB_PASSWORD não definida`) e os segundos são
pulados. Com o arquivo DuckDB em `Dados_Painel/`, os testes que só leem o arquivo também rodam.

## Licença

O código-fonte está sob a licença MIT (arquivo [`LICENSE`](LICENSE)), © 2026 Gabriel Fornaza da Silveira.

A MIT vale só para o código. Os arquivos de dados (`Scrapers/Dados_*/`, `TCE_html/`, `Scrapers/Dados_MG_exportacoes/`,
`Scrapers/Remuneracao_mg.csv`, `referencia/`, `docs/levantamento_folhas_27_tces.csv` e os arquivos das releases) não
estão sob a MIT nem sob outra licença: vêm dos portais públicos de transparência dos tribunais, ou foram derivados
deles.
