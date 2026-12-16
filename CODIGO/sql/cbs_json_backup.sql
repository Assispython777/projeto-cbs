-- Backup dos JSON da apuração da CBS (débitos e créditos) no MySQL.
--
-- O banco guarda SOMENTE o JSON original baixado da API, sem nenhuma alteração.
-- O Excel nunca vai para o banco: ele é gerado de novo, a qualquer momento,
-- a partir destes JSON (python CODIGO/converter_tabela.py).
--
-- Quem grava: CODIGO/backup_mysql.py (insere só os arquivos que ainda não existem,
-- comparando o hash SHA-256 dos bytes do arquivo).
-- Requer MySQL 5.7.8 ou superior (tipo JSON).

CREATE TABLE IF NOT EXISTS cbs_json_arquivo (
    -- Número sequencial interno.
    id                  BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

    -- De qual pasta o arquivo veio: CBS_PASTA_SAIDA (débitos) ou CBS_PASTA_SAIDA_CREDITOS (créditos).
    tipo                ENUM('debitos', 'creditos') NOT NULL,

    -- 8 primeiros caracteres (letras ou números) do campo "ni" do arquivo (raiz do CNPJ). Nulo se o arquivo não trouxer.
    ni_base             CHAR(8) NULL,

    -- Campo "tiqueteSolicitacao" do arquivo, completo.
    tiquete_solicitacao VARCHAR(100) NULL,

    -- Campo "geradoEm" do arquivo, convertido para UTC. Nulo se ausente ou inválido.
    gerado_em           DATETIME NULL,

    -- Nome do arquivo na pasta (ex.: debitos_cbs_20261129_212327.json).
    nome_arquivo        VARCHAR(255) NOT NULL,

    -- SHA-256 dos bytes do arquivo, em hexadecimal minúsculo (64 caracteres).
    hash_sha256         CHAR(64) NOT NULL,

    -- O JSON inteiro, como veio da API.
    conteudo            JSON NOT NULL,

    -- Quando a linha foi inserida no banco.
    importado_em        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

    PRIMARY KEY (id),

    -- O mesmo arquivo (mesmo conteúdo) nunca entra duas vezes no mesmo tipo,
    -- mesmo que tenha sido renomeado.
    UNIQUE KEY uq_cbs_json_tipo_hash (tipo, hash_sha256),

    -- Consulta comum: arquivos de uma empresa em ordem de geração.
    KEY ix_cbs_json_ni_gerado (ni_base, gerado_em)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci;
