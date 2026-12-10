# Hospedagem gratuita do painel (Render + DuckDB)

O painel do TCC no ar, de graça, para abrir de qualquer lugar: o painel React, a API e os dados numa imagem só,
num serviço gratuito do Render. Não há banco na nuvem: a API do site lê um arquivo DuckDB só de leitura, exportado
do SQL Server local, e o SQL Server continua sendo o banco do pipeline.

| Peça | Onde | Custo e limites (conferidos em 01/12/2026) |
|---|---|---|
| Site (API + painel + dados) | [Render](https://render.com), plano Free | 512 MB e 0,1 CPU; dorme depois de 15 min sem acesso e leva **cerca de um minuto** para acordar; 750 h por mês no workspace ([render.com/docs/free](https://render.com/docs/free)) |
| Arquivo de dados (29 MB) | Release do repositório no GitHub | grátis; cada arquivo de release precisa ter menos de 2 GiB |
| Código do painel | Repositório `TCC-FrontEnd` | o build da imagem busca o painel direto do GitHub |

É uma conta nova só, a do Render (entra-se com o GitHub). A página do plano gratuito do Render não fala em cartão
para começar, e diz o que acontece sem forma de pagamento cadastrada: se o mês estourar as horas, o serviço é suspenso
até o mês seguinte, em vez de cobrado.

> [!NOTE]
> Os limites mudam de tempos em tempos. Confira na [página do plano gratuito](https://render.com/docs/free) antes de
> contar com eles.

## Como as peças se encaixam

```
SQL Server local ──exportar_modelo_leitura.py──▶ Dados_Painel/remuneracao_painel.duckdb ──release no GitHub──┐
                                                                                                             ▼
TCC-FrontEnd (GitHub) ──────────────────────────────────────────────────────────────────▶  docker build no Render
TCC (GitHub): api/, settings.py, Dockerfile, render.yaml ───────────────────────────────▶  (Dockerfile da raiz)
                                                                                                             │
                                          https://tcc-remuneracao-tce.onrender.com  ◀── uvicorn api.site:app ┘
                                              /        painel React
                                              /api/... API (a mesma de api/main.py)
```

- **`exportar_modelo_leitura.py`** copia do SQL Server só o que a API consulta: a visão mensal já calculada, a parte da
  tabela de fato que o detalhe usa (id, tribunal, matrícula, ano e mês) e as dimensões. Confere contagens e somas por
  tribunal antes de gravar. Sai de ~1 GB no SQL Server para 29 MB.
- **`api/duckdb_backend.py`** faz as rotas de `api/main.py` rodarem sem mudança sobre o DuckDB: traduz o T-SQL de cada
  consulta com o [sqlglot](https://github.com/tobymao/sqlglot). `DB_BACKEND=duckdb` liga esse caminho; sem a
  variável, a API continua no SQL Server como sempre.
- **`api/site.py`** monta a API em `/api` e serve o build do painel em `/`. O painel já chama `/api` por padrão
  (`VITE_API_URL`), então não precisou de mudança.
- **`Dockerfile`** junta tudo: busca o painel no GitHub (`PAINEL_REF`), baixa os dados (`DADOS_URL`) e confere o
  SHA-256 (`DADOS_SHA256`) — se o arquivo publicado não for o esperado, o build falha.

## O que você precisa fazer

### 1. Commitar e publicar o código do backend

Os arquivos novos e alterados estão na pasta, sem commit (ver o relatório). Num branch novo, por exemplo
`site-publico-render-duckdb`:

```powershell
git switch -c site-publico-render-duckdb
git add .dockerignore Dockerfile render.yaml docs/hospedagem.md exportar_modelo_leitura.py api/ settings.py requirements.txt tests/test_backend_duckdb.py .gitignore README.md
git commit -m "Site público: API + painel numa imagem, lendo um arquivo DuckDB exportado do SQL Server"
git push -u origin site-publico-render-duckdb
```

`Dados_Painel/` fica fora do Git (está no `.gitignore`): o arquivo vai como release, no passo 3.

O Render publica a partir de um branch, escolhido no passo 4. O serviço no ar usa o `site-publico-render-duckdb`: ver
"Branch publicado", abaixo.

### 2. Publicar o painel

O Dockerfile busca o `TCC-FrontEnd` no commit fixado em `ARG PAINEL_REF`. Para publicar um painel novo: push e merge
no `main` do `TCC-FrontEnd`, troque `PAINEL_REF` pelo commit novo (`git rev-parse origin/main` na pasta do painel) e faça
o push do backend.

O commit fixo é de propósito. Com `PAINEL_REF=main`, o texto da instrução `RUN git fetch …` não muda entre um build e
outro, e o cache de build do Render reaproveita a camada com o painel antigo: em 08/12/2026, o primeiro deploy depois
do merge do `remove-campo-cpf` saiu com a API nova e o painel antigo.

### 3. Publicar o arquivo de dados como release

O arquivo já está gerado em `Dados_Painel/remuneracao_painel.duckdb`, e o Dockerfile já espera o SHA-256 dele. Com o
[GitHub CLI](https://cli.github.com) autenticado:

```powershell
gh release create dados-2026-12-01 Dados_Painel/remuneracao_painel.duckdb --repo GabrielfSilveiraDev/TCC --title "Dados do painel (01/12/2026)" --notes "Modelo de leitura do painel, exportado do SQL Server por exportar_modelo_leitura.py."
```

Ou pela página do repositório: **Releases → Draft a new release**, tag `dados-2026-12-01`, arraste o arquivo,
**Publish release**. O endereço tem de ficar exatamente o do `DADOS_URL` no Dockerfile:

```
https://github.com/GabrielfSilveiraDev/TCC/releases/download/dados-2026-12-01/remuneracao_painel.duckdb
```

> [!IMPORTANT]
> A release de um repositório público é pública: qualquer pessoa baixa o arquivo inteiro. Ele tem o mesmo que o site
> mostra (nome, matrícula, cargo, lotação, situação e valores por mês; nenhum CPF), mas num arquivo só, em vez de
> página por página. Se preferir não publicar o arquivo, ver "Alternativas", no fim.

### 4. Criar o serviço no Render

1. Crie a conta em [render.com](https://render.com) entrando com o GitHub e aceite os termos.
2. Quando o Render pedir, autorize o aplicativo dele no GitHub com acesso ao repositório `TCC` (dá para limitar a
   esse repositório). O `TCC-FrontEnd` não precisa: é público e o build o baixa sem login.
3. **New → Blueprint**, escolha o repositório `TCC` e o branch do passo 1. O Render lê o
   [`render.yaml`](../render.yaml) e mostra o serviço `tcc-remuneracao-tce`. Não pede nenhuma variável.
4. **Apply**. O primeiro build leva alguns minutos (painel, dependências Python e download dos dados).
5. O endereço aparece no topo da página do serviço: `https://tcc-remuneracao-tce.onrender.com` (se o nome estiver
   tomado, o Render acrescenta um sufixo).

Daí em diante, todo push nesse branch vira um deploy sozinho.

### 5. Conferir

- Abra o endereço: a Visão Geral deve mostrar **869 mil** registros.
- Em **Por Estado**, os totais por tribunal: ES 55.018, MG 152.249, PR 64.507, RJ 191.612, RS 112.282, SC 76.667,
  SP 216.608 — os mesmos do SQL Server local em 01/12/2026.
- A documentação da API fica em `/api/docs`.
- A primeira abertura depois de 15 minutos parado leva cerca de um minuto. É o plano gratuito.

## Branch publicado

O serviço `tcc-remuneracao-tce` foi criado, em 01/12/2026, por um Blueprint ligado ao branch
`site-publico-render-duckdb`, e é dele que o Render publica. Desde 08/12/2026 o `main` e esse branch apontam para o
mesmo commit, e a regra é mantê-los assim: o `main` é a versão de referência, e o branch publicado só a acompanha.

Para publicar o que está no `main`:

```powershell
git push origin main:site-publico-render-duckdb
```

O push só é aceito como avanço rápido, sem `--force`. Se for recusado, o branch publicado tem um commit que o `main`
não tem: leve esse commit para o `main` antes.

**Por que não publicar direto do `main`.** A documentação do Render (conferida em 09/12/2026) diz que, sem o campo
`branch` no `render.yaml`, o serviço usa o branch do Blueprint, escolhido na criação, e que um sync do Blueprint
sobrescreve mudanças feitas no painel que conflitem com o `render.yaml`. Ela não descreve como trocar o branch de um
Blueprint que já existe. O caminho documentado é criar um Blueprint novo a partir do `main`, o que cria outro serviço,
e o endereço `tcc-remuneracao-tce.onrender.com`, citado na monografia, só fica com ele se o serviço antigo for apagado
antes. Manter o branch publicado igual ao `main` dá o mesmo resultado sem esse risco.

## Atualizar os dados

Depois de uma carga nova no SQL Server (`load_data.py`):

```powershell
python exportar_modelo_leitura.py
python -m pytest tests/test_backend_duckdb.py
```

O primeiro grava o arquivo e imprime o SHA-256. O segundo confere, rota por rota, que a API responde igual pelo SQL
Server e pelo arquivo. Depois:

1. publique o arquivo numa release **nova** (`dados-AAAA-MM-DD`), como no passo 3;
2. no Dockerfile, troque a tag em `DADOS_URL` e o valor de `DADOS_SHA256` pelo impresso;
3. commit e push no `main` e, depois, `git push origin main:site-publico-render-duckdb`: o Render faz o deploy com
   os dados novos.

Release nova em vez de substituir o arquivo da antiga: cada versão do site fica presa aos dados que tinha, e o SHA-256
no Dockerfile garante que o build nunca pegue um arquivo trocado sem aviso.

## Rodar o site localmente

Com a imagem, usando o painel e os dados da sua máquina (não baixa nada; a pasta do painel é a irmã `TCC FrontEnd`):

```powershell
docker build --build-context painel="../TCC FrontEnd" --build-context dados=Dados_Painel -t tcc-site .
docker run --rm -p 8000:8000 tcc-site
```

Abra `http://localhost:8000`. Para simular o plano gratuito: `--memory=512m --cpus=0.1` no `docker run`.

Só a API sobre o arquivo, sem Docker:

```powershell
$env:DB_BACKEND = "duckdb"; uvicorn api.main:app --port 8000
```

## Diferenças conhecidas entre o SQL Server e o DuckDB

Medidas pelo `tests/test_backend_duckdb.py`; nenhuma muda um número.

| O quê | Efeito |
|---|---|
| Médias | O SQL Server devolve `AVG` em decimal truncado na 6ª casa; o DuckDB, em double. Diferença abaixo de R$ 0,000001 |
| Empates | Com valores iguais na fronteira de uma página ou de um TOP, quem fica dentro pode mudar. Os valores são os mesmos |
| Ordem da lista de cargos (`/cargos`) | O SQL Server dá peso próprio a hífen e espaços repetidos; a ordem de alguns cargos parecidos muda |
| Servidores ordenados por cargo | Os 6 cargos que começam com "À" ("À Disposição…") vão para o fim. Nome e lotação ordenam como no SQL Server |

## Alternativas, e por que não foram escolhidas

| Opção | Contas | Cabe? | Por que não |
|---|---|---|---|
| **DuckDB na imagem** (escolhida) | Render | 29 MB | — |
| Postgres no [Neon](https://neon.com/pricing) | Render + Neon | 1 GB por projeto no Free, sem cartão | Segunda conta e um banco para manter; reescrever ou traduzir o T-SQL para Postgres; o banco dorme depois de 5 min e soma latência a cada consulta |
| [Azure SQL Database, oferta gratuita](https://learn.microsoft.com/azure/azure-sql/database/free-offer) | Render + Azure | 32 GB e 100 mil vCore-segundos por mês | O SQL Server de verdade, mas exige assinatura do Azure (a Azure for Students Starter não serve); ao gastar os vCore-segundos, ou fica fora do ar até o mês seguinte, ou passa a cobrar |
| Postgres do próprio Render | Render | 1 GB | Apagado 30 dias depois de criado |

Se um dia o site precisar escrever dados ou ficar com o arquivo fora do público, o caminho mais curto é o Azure SQL:
as rotas já falam T-SQL, e bastaria `DB_BACKEND=sqlserver` com as variáveis `DB_*` apontando para ele (a imagem
precisaria do driver ODBC da Microsoft, que hoje não instala).

## Problemas comuns

| Sintoma | Causa e solução |
|---|---|
| A página fica carregando por um minuto | O serviço estava dormindo. É normal no plano gratuito |
| Build falha em `sha256sum: WARNING: 1 of 1 computed checksums did NOT match` | O arquivo da release não é o que o Dockerfile espera. Confira a tag em `DADOS_URL` e o `DADOS_SHA256` |
| Build falha no `wget` com 404 | A release não existe ou o nome do arquivo difere. O endereço tem de ser o do `DADOS_URL` |
| O site mostra um painel antigo | `PAINEL_REF` aponta para um commit antigo, ou para um branch cuja camada ficou no cache: ver passo 2 |
| O site parou no fim do mês | Acabaram as 750 horas gratuitas do workspace; voltam no dia 1º |

Os logs ficam em **Logs**, no painel do serviço no Render.
