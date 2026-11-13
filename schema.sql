-- schema.sql — TCC Remunerações TCE | SQL Server 2019+
-- Recria o banco do zero com estrutura limpa e bem documentada.
-- ATENÇÃO: faz DROP DATABASE remuneracao_tce se ele existir (apaga os dados carregados).
-- Em ambiente novo, prefira `docker compose up -d`, que só aplica este script se o banco não existir.
-- Execução manual: sqlcmd -S localhost,1433 -U sa -P "<DB_PASSWORD do .env>" -C -i schema.sql

USE master;
GO

SET QUOTED_IDENTIFIER ON;
GO

SET ANSI_NULLS ON;
GO

-- ============================================================================
-- 0. Drop do banco anterior (se existir)
-- ============================================================================
IF EXISTS (SELECT name FROM sys.databases WHERE name = 'remuneracao_tce')
BEGIN
    ALTER DATABASE remuneracao_tce SET SINGLE_USER WITH ROLLBACK IMMEDIATE;
    DROP DATABASE remuneracao_tce;
END
GO

CREATE DATABASE remuneracao_tce
    COLLATE Latin1_General_100_CI_AS_SC_UTF8;
GO

USE remuneracao_tce;
GO

-- ============================================================================
-- 1. Dimensão: Estado
-- ============================================================================
CREATE TABLE dbo.dim_estado (
    estado_id   TINYINT      NOT NULL,
    sigla       CHAR(2)      NOT NULL,
    nome        VARCHAR(50)  NOT NULL,
    CONSTRAINT PK_dim_estado       PRIMARY KEY CLUSTERED (estado_id),
    CONSTRAINT UQ_dim_estado_sigla UNIQUE (sigla)
);
GO

INSERT INTO dbo.dim_estado (estado_id, sigla, nome) VALUES
    (1, 'ES', 'Espírito Santo'),
    (2, 'SP', 'São Paulo'),
    (3, 'MG', 'Minas Gerais'),
    (4, 'RS', 'Rio Grande do Sul'),
    (5, 'PR', 'Paraná'),
    (6, 'SC', 'Santa Catarina'),
    (7, 'RJ', 'Rio de Janeiro');
GO

-- ============================================================================
-- 2. Dimensão: Cargo
-- ============================================================================
CREATE TABLE dbo.dim_cargo (
    cargo_id    INT           NOT NULL IDENTITY(1,1),
    descricao   NVARCHAR(300) NOT NULL,
    CONSTRAINT PK_dim_cargo       PRIMARY KEY CLUSTERED (cargo_id),
    CONSTRAINT UQ_dim_cargo_descr UNIQUE (descricao)
);
GO

-- ============================================================================
-- 2.1 Cargos padronizados entre tribunais (objetivo f do TCC 2)
--
-- dim_cargo guarda o texto publicado, único entre todos os tribunais; como o mesmo texto muda de
-- sentido de um tribunal para outro ("Auditor", "Procurador"), a equivalência é por tribunal + cargo.
-- Fonte: referencia/cargos_padronizados.csv (padronizar_cargos.py), sincronizada por load_data.py.
-- ref_cargo_padronizado é temporal: uma reclassificação guarda a anterior no histórico.
-- ============================================================================
CREATE TABLE dbo.dim_cargo_padronizado (
    cargo_padronizado_id TINYINT       NOT NULL IDENTITY(1,1),
    nome                 NVARCHAR(60)  NOT NULL,
    grupo                VARCHAR(20)   NOT NULL,
    CONSTRAINT PK_dim_cargo_padronizado      PRIMARY KEY CLUSTERED (cargo_padronizado_id),
    CONSTRAINT UQ_dim_cargo_padronizado_nome UNIQUE (nome)
);
GO

CREATE TABLE dbo.ref_cargo_padronizado (
    estado_id            TINYINT        NOT NULL,
    cargo_id             INT            NOT NULL,
    cargo_padronizado_id TINYINT        NOT NULL,
    nivel                NVARCHAR(40)   NULL,
    funcao               NVARCHAR(200)  NULL,
    fonte                VARCHAR(10)    NOT NULL,     -- regra | LLM | humano
    revisar              BIT            NOT NULL CONSTRAINT DF_ref_cargo_revisar DEFAULT 0,
    valido_de            DATETIME2(0)   GENERATED ALWAYS AS ROW START HIDDEN NOT NULL,
    valido_ate           DATETIME2(0)   GENERATED ALWAYS AS ROW END   HIDDEN NOT NULL,
    PERIOD FOR SYSTEM_TIME (valido_de, valido_ate),
    CONSTRAINT PK_ref_cargo_padronizado PRIMARY KEY CLUSTERED (estado_id, cargo_id),
    CONSTRAINT FK_ref_cargo_estado      FOREIGN KEY (estado_id) REFERENCES dbo.dim_estado (estado_id),
    CONSTRAINT FK_ref_cargo_cargo       FOREIGN KEY (cargo_id)  REFERENCES dbo.dim_cargo  (cargo_id),
    CONSTRAINT FK_ref_cargo_padronizado FOREIGN KEY (cargo_padronizado_id)
        REFERENCES dbo.dim_cargo_padronizado (cargo_padronizado_id)
)
WITH (SYSTEM_VERSIONING = ON (HISTORY_TABLE = dbo.ref_cargo_padronizado_historico));
GO

-- ============================================================================
-- 3. Cargas: uma linha por execução de load_data.py (objetivo e do TCC 2)
--
-- Cada versão de uma folha na tabela de fato aponta para a carga que a gravou; com o histórico
-- temporal, dá para saber o que cada carga inseriu, alterou ou removeu.
-- ============================================================================
CREATE TABLE dbo.dim_carga (
    carga_id     INT            NOT NULL IDENTITY(1,1),
    inicio       DATETIME2(0)   NOT NULL CONSTRAINT DF_carga_inicio DEFAULT SYSDATETIME(),
    fim          DATETIME2(0)   NULL,
    commit_git   VARCHAR(60)    NULL,      -- versão do código que normalizou e carregou
    estados      VARCHAR(40)    NULL,      -- siglas carregadas (todas, ou a de --estado)
    inseridas    INT            NOT NULL CONSTRAINT DF_carga_inseridas   DEFAULT 0,
    atualizadas  INT            NOT NULL CONSTRAINT DF_carga_atualizadas DEFAULT 0,
    removidas    INT            NOT NULL CONSTRAINT DF_carga_removidas   DEFAULT 0,
    inalteradas  INT            NOT NULL CONSTRAINT DF_carga_inalteradas DEFAULT 0,
    situacao     VARCHAR(20)    NOT NULL CONSTRAINT DF_carga_situacao    DEFAULT 'EM_ANDAMENTO',
    CONSTRAINT PK_dim_carga PRIMARY KEY CLUSTERED (carga_id),
    CONSTRAINT CHK_carga_situacao CHECK (situacao IN ('EM_ANDAMENTO', 'CONCLUIDA', 'COM_ERROS'))
);
GO

-- ============================================================================
-- 4. Fato: Remuneração mensal
--
-- Modelo conceitual das 3 colunas base:
--   salario_base  = remuneração fixa e permanente do cargo
--                   (vencimento, subsídio, cargo efetivo, vantagens fixas)
--   beneficios    = verbas adicionais variáveis ou eventuais
--                   (gratificações, auxílios alimentação/saúde/transporte,
--                    férias/1/3 férias, 13° salário, abono permanência,
--                    funções gratificadas, indenizações, parcelas indenizatórias)
--   descontos     = deduções — sempre armazenadas como valor POSITIVO
--                   (INSS/Previdência, Imposto de Renda, redutor constitucional,
--                    faltas, outros descontos obrigatórios/voluntários)
--
-- Colunas calculadas (PERSISTED para performance):
--   rendimento_bruto = salario_base + beneficios          (total bruto da folha)
--   salario_liquido  = rendimento_bruto - descontos       (valor efetivamente recebido)
--
-- Grão: uma linha por servidor × competência × folha. Tribunais que publicam folhas separadas
-- no mesmo mês (PR: ordinária, suplementares, parcelas do 13º; SC: folhas 1/5/7/90; MG: tipo 1/2)
-- geram uma linha por folha; os que consolidam o mês usam folha = 'UNICA'.
--   folha        = identificador normalizado da folha dentro do tribunal (compõe a chave)
--   tipo_folha   = categoria analítica comum aos tribunais
--   folha_origem = rótulo original publicado pela fonte
--
-- Tabela temporal versionada pelo sistema (objetivo e do TCC 2): toda alteração ou remoção feita por
-- uma recarga guarda a versão anterior em dbo.fato_remuneracao_historico, com o intervalo
-- [valido_de, valido_ate) em que ela valeu. As colunas de período são ocultas (HIDDEN) e não
-- aparecem em SELECT *. Consulta de uma data passada:
--   SELECT ... FROM dbo.fato_remuneracao FOR SYSTEM_TIME AS OF '2026-11-09T18:00:00' ...
-- ============================================================================
CREATE TABLE dbo.fato_remuneracao (
    -- Identificadores
    id              BIGINT          NOT NULL IDENTITY(1,1),
    estado_id       TINYINT         NOT NULL,
    cargo_id        INT             NULL,
    matricula       VARCHAR(30)     NOT NULL,
    nome            NVARCHAR(200)   NULL,
    lotacao         NVARCHAR(200)   NULL,
    situacao        VARCHAR(50)     NULL,

    -- Período de referência
    mes             TINYINT         NOT NULL,
    ano             SMALLINT        NOT NULL,

    -- Folha de pagamento
    folha           VARCHAR(80)     NOT NULL CONSTRAINT DF_fato_folha      DEFAULT 'UNICA',
    tipo_folha      VARCHAR(30)     NOT NULL CONSTRAINT DF_fato_tipo_folha DEFAULT 'UNICA',
    folha_origem    NVARCHAR(200)   NULL,

    -- Valores monetários (R$, 2 casas decimais)
    salario_base    DECIMAL(14,2)   NOT NULL CONSTRAINT DF_fato_salario_base DEFAULT 0,
    beneficios      DECIMAL(14,2)   NOT NULL CONSTRAINT DF_fato_beneficios   DEFAULT 0,
    descontos       DECIMAL(14,2)   NOT NULL CONSTRAINT DF_fato_descontos    DEFAULT 0,

    -- Colunas calculadas persistidas
    rendimento_bruto AS CAST(salario_base + beneficios             AS DECIMAL(14,2)) PERSISTED,
    salario_liquido  AS CAST(salario_base + beneficios - descontos AS DECIMAL(14,2)) PERSISTED,

    -- Auditoria
    data_carga      DATETIME2(0)    NOT NULL CONSTRAINT DF_fato_data_carga   DEFAULT SYSDATETIME(),
    carga_id        INT             NULL,

    -- Período de validade da versão (preenchido pelo SQL Server)
    valido_de       DATETIME2(0)    GENERATED ALWAYS AS ROW START HIDDEN NOT NULL,
    valido_ate      DATETIME2(0)    GENERATED ALWAYS AS ROW END   HIDDEN NOT NULL,
    PERIOD FOR SYSTEM_TIME (valido_de, valido_ate),

    -- Constraints de integridade
    CONSTRAINT PK_fato_remuneracao PRIMARY KEY CLUSTERED (id),
    CONSTRAINT FK_fato_estado      FOREIGN KEY (estado_id) REFERENCES dbo.dim_estado (estado_id),
    CONSTRAINT FK_fato_cargo       FOREIGN KEY (cargo_id)  REFERENCES dbo.dim_cargo  (cargo_id),
    CONSTRAINT FK_fato_carga       FOREIGN KEY (carga_id)  REFERENCES dbo.dim_carga  (carga_id),
    CONSTRAINT CHK_fato_mes        CHECK (mes  BETWEEN 1 AND 12),
    CONSTRAINT CHK_fato_ano        CHECK (ano  BETWEEN 2000 AND 2100),
    CONSTRAINT CHK_fato_descontos  CHECK (descontos >= 0),
    CONSTRAINT CHK_fato_tipo_folha CHECK (tipo_folha IN (
        'UNICA', 'NORMAL', 'NORMAL_COM_SUPLEMENTAR', 'SUPLEMENTAR', 'DECIMO_TERCEIRO',
        'COMPLEMENTAR', 'ESTAGIARIOS', 'PENSIONISTAS', 'OUTRA'))
)
WITH (SYSTEM_VERSIONING = ON (HISTORY_TABLE = dbo.fato_remuneracao_historico));
GO

-- ============================================================================
-- 4.1 Fontes alternativas: folhas guardadas à parte, fora do fato e das análises
--
-- Quando um tribunal tem duas fontes para o mesmo período, só a oficial entra em fato_remuneracao (e nas
-- views e na API). A outra fica aqui, com as mesmas colunas e a fonte na chave, para comparações. Caso
-- atual (decisão do autor em 13/11/2026): 'RJ_PORTAL_ANTIGO', o portal da transparência antigo do TCE-RJ
-- (01/2020–12/2023), substituído pelo RHSys/ADMRH. Nenhuma view nem rota da API lê esta tabela.
-- Carga: load_data.py --fonte-alternativa <fonte>, a partir de
-- Dados_Normalizados/fontes_alternativas/remuneracoes_<fonte>.json (normalize_data.py --fontes-alternativas).
-- Não é temporal: é um arquivo de referência, recarregado por MERGE como o fato.
-- ============================================================================
CREATE TABLE dbo.fato_remuneracao_fonte_alternativa (
    id              BIGINT          NOT NULL IDENTITY(1,1),
    fonte           VARCHAR(40)     NOT NULL,
    estado_id       TINYINT         NOT NULL,
    cargo_id        INT             NULL,
    matricula       VARCHAR(30)     NOT NULL,
    nome            NVARCHAR(200)   NULL,
    lotacao         NVARCHAR(200)   NULL,
    situacao        VARCHAR(50)     NULL,
    mes             TINYINT         NOT NULL,
    ano             SMALLINT        NOT NULL,
    folha           VARCHAR(80)     NOT NULL,
    tipo_folha      VARCHAR(30)     NOT NULL,
    folha_origem    NVARCHAR(200)   NULL,
    salario_base    DECIMAL(14,2)   NOT NULL CONSTRAINT DF_alt_salario_base DEFAULT 0,
    beneficios      DECIMAL(14,2)   NOT NULL CONSTRAINT DF_alt_beneficios   DEFAULT 0,
    descontos       DECIMAL(14,2)   NOT NULL CONSTRAINT DF_alt_descontos    DEFAULT 0,
    rendimento_bruto AS CAST(salario_base + beneficios             AS DECIMAL(14,2)) PERSISTED,
    salario_liquido  AS CAST(salario_base + beneficios - descontos AS DECIMAL(14,2)) PERSISTED,
    data_carga      DATETIME2(0)    NOT NULL CONSTRAINT DF_alt_data_carga   DEFAULT SYSDATETIME(),
    carga_id        INT             NULL,
    CONSTRAINT PK_fato_fonte_alternativa PRIMARY KEY CLUSTERED (id),
    CONSTRAINT FK_alt_estado     FOREIGN KEY (estado_id) REFERENCES dbo.dim_estado (estado_id),
    CONSTRAINT FK_alt_cargo      FOREIGN KEY (cargo_id)  REFERENCES dbo.dim_cargo  (cargo_id),
    CONSTRAINT FK_alt_carga      FOREIGN KEY (carga_id)  REFERENCES dbo.dim_carga  (carga_id),
    CONSTRAINT CHK_alt_mes       CHECK (mes  BETWEEN 1 AND 12),
    CONSTRAINT CHK_alt_ano       CHECK (ano  BETWEEN 2000 AND 2100),
    CONSTRAINT CHK_alt_descontos CHECK (descontos >= 0),
    CONSTRAINT CHK_alt_tipo_folha CHECK (tipo_folha IN (
        'UNICA', 'NORMAL', 'NORMAL_COM_SUPLEMENTAR', 'SUPLEMENTAR', 'DECIMO_TERCEIRO',
        'COMPLEMENTAR', 'ESTAGIARIOS', 'PENSIONISTAS', 'OUTRA'))
);
GO

CREATE UNIQUE NONCLUSTERED INDEX UQ_fato_fonte_alternativa_natural
    ON dbo.fato_remuneracao_fonte_alternativa (fonte, estado_id, matricula, ano, mes, folha);
GO

-- ============================================================================
-- 5. Índices para queries do dashboard
-- ============================================================================

-- Unicidade natural: uma linha por servidor × competência × folha. Também é a chave do MERGE de
-- load_data.py, que atualiza a folha existente em vez de duplicá-la.
CREATE UNIQUE NONCLUSTERED INDEX UQ_fato_natural
    ON dbo.fato_remuneracao (estado_id, matricula, ano, mes, folha);
GO

-- Listagem principal e overview histórico (filtro estado + período)
CREATE NONCLUSTERED INDEX IX_fato_estado_periodo
    ON dbo.fato_remuneracao (estado_id, ano, mes)
    INCLUDE (cargo_id, nome, matricula, rendimento_bruto, salario_liquido);
GO

-- Análise por cargo
CREATE NONCLUSTERED INDEX IX_fato_cargo_periodo
    ON dbo.fato_remuneracao (cargo_id, ano, mes)
    INCLUDE (estado_id, salario_base, beneficios, descontos);
GO

-- Histórico individual por matrícula (e agregação mensal por servidor)
CREATE NONCLUSTERED INDEX IX_fato_matricula
    ON dbo.fato_remuneracao (estado_id, matricula, ano, mes)
    INCLUDE (salario_base, beneficios, descontos);
GO

-- Busca e filtro por nome
CREATE NONCLUSTERED INDEX IX_fato_nome
    ON dbo.fato_remuneracao (nome, estado_id)
    INCLUDE (ano, mes, rendimento_bruto, salario_liquido);
GO

-- Ranking e ordenação por rendimento bruto
CREATE NONCLUSTERED INDEX IX_fato_rendimento
    ON dbo.fato_remuneracao (rendimento_bruto DESC)
    INCLUDE (estado_id, cargo_id, nome, matricula, ano, mes);
GO

-- ============================================================================
-- 6. Views
-- ============================================================================

-- Uma linha por folha (grão da tabela de fato), para análises que distinguem folhas.
CREATE OR ALTER VIEW dbo.vw_remuneracao_completa AS
SELECT
    f.id,
    e.sigla                                                                       AS estado,
    f.matricula,
    f.nome,
    c.descricao                                                                   AS cargo,
    CASE WHEN f.cargo_id IS NULL THEN N'Não informado' ELSE cp.nome END          AS cargo_padronizado,
    CASE WHEN f.cargo_id IS NULL THEN 'nao_informado' ELSE cp.grupo END          AS grupo_cargo,
    f.lotacao,
    f.situacao,
    f.mes,
    f.ano,
    RIGHT('0' + CAST(f.mes AS VARCHAR(2)), 2) + '/' + CAST(f.ano AS VARCHAR(4)) AS mes_ano,
    f.folha,
    f.tipo_folha,
    f.folha_origem,
    f.salario_base,
    f.beneficios,
    f.descontos,
    f.rendimento_bruto,
    f.salario_liquido,
    f.data_carga
FROM      dbo.fato_remuneracao      f
JOIN      dbo.dim_estado            e  ON e.estado_id = f.estado_id
LEFT JOIN dbo.dim_cargo             c  ON c.cargo_id  = f.cargo_id
LEFT JOIN dbo.ref_cargo_padronizado r  ON r.estado_id = f.estado_id AND r.cargo_id = f.cargo_id
LEFT JOIN dbo.dim_cargo_padronizado cp ON cp.cargo_padronizado_id = r.cargo_padronizado_id;
GO

-- Uma linha por servidor × competência, somando todas as folhas do mês — usada pela API do painel.
-- id = menor id entre as folhas somadas (referência estável para o detalhe do servidor).
CREATE OR ALTER VIEW dbo.vw_remuneracao_mensal AS
SELECT
    MIN(f.id)                                                                     AS id,
    e.sigla                                                                       AS estado,
    f.matricula,
    MAX(f.nome)                                                                   AS nome,
    MAX(c.descricao)                                                              AS cargo,
    MAX(CASE WHEN f.cargo_id IS NULL THEN N'Não informado' ELSE cp.nome END)     AS cargo_padronizado,
    MAX(CASE WHEN f.cargo_id IS NULL THEN 'nao_informado' ELSE cp.grupo END)     AS grupo_cargo,
    MAX(f.lotacao)                                                                AS lotacao,
    MAX(f.situacao)                                                               AS situacao,
    f.mes,
    f.ano,
    RIGHT('0' + CAST(f.mes AS VARCHAR(2)), 2) + '/' + CAST(f.ano AS VARCHAR(4)) AS mes_ano,
    COUNT(*)                                                                      AS quantidade_folhas,
    SUM(f.salario_base)                                                           AS salario_base,
    SUM(f.beneficios)                                                             AS beneficios,
    SUM(f.descontos)                                                              AS descontos,
    SUM(f.rendimento_bruto)                                                       AS rendimento_bruto,
    SUM(f.salario_liquido)                                                        AS salario_liquido,
    MAX(f.data_carga)                                                             AS data_carga
FROM      dbo.fato_remuneracao      f
JOIN      dbo.dim_estado            e  ON e.estado_id = f.estado_id
LEFT JOIN dbo.dim_cargo             c  ON c.cargo_id  = f.cargo_id
LEFT JOIN dbo.ref_cargo_padronizado r  ON r.estado_id = f.estado_id AND r.cargo_id = f.cargo_id
LEFT JOIN dbo.dim_cargo_padronizado cp ON cp.cargo_padronizado_id = r.cargo_padronizado_id
GROUP BY e.sigla, f.matricula, f.ano, f.mes;
GO


