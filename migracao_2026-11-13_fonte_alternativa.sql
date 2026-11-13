-- migracao_2026-11-13_fonte_alternativa.sql — cria dbo.fato_remuneracao_fonte_alternativa num banco já carregado.
--
-- Só aditivo: não apaga nem altera nada que já existe, e pode ser executado de novo (não faz nada se a tabela já
-- existir). A mesma definição está em schema.sql (seção 4.1), que vale para bancos criados do zero.
-- Decisão do autor em 13/11/2026 (opção A): o fato e as análises usam só a fonte oficial; a fonte alternativa
-- (hoje, o portal antigo do TCE-RJ) fica nesta tabela, fora das views e da API.
--
-- Execução: sqlcmd -S localhost,1433 -U sa -P "<DB_PASSWORD do .env>" -C -i migracao_2026-11-13_fonte_alternativa.sql
-- Depois: python load_data.py --fonte-alternativa RJ_PORTAL_ANTIGO

USE remuneracao_tce;
GO

SET QUOTED_IDENTIFIER ON;
GO

SET ANSI_NULLS ON;
GO

IF OBJECT_ID(N'dbo.fato_remuneracao_fonte_alternativa', N'U') IS NULL
BEGIN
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

    CREATE UNIQUE NONCLUSTERED INDEX UQ_fato_fonte_alternativa_natural
        ON dbo.fato_remuneracao_fonte_alternativa (fonte, estado_id, matricula, ano, mes, folha);

    PRINT 'dbo.fato_remuneracao_fonte_alternativa criada';
END
ELSE
    PRINT 'dbo.fato_remuneracao_fonte_alternativa já existe: nada a fazer';
GO
