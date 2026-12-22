-- =============================================================================
-- Migration 003: Gênero/tratamento do médico (Dr. / Dra.) na tabela users
-- Valores aceitos: 'M' (Masculino -> Dr.), 'F' (Feminino -> Dra.) ou NULL
-- Script idempotente — seguro para executar no pgAdmin mais de uma vez.
-- =============================================================================

BEGIN;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS gender VARCHAR(10) NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'users'::regclass
          AND conname = 'chk_users_gender_valid'
    ) THEN
        ALTER TABLE users
            ADD CONSTRAINT chk_users_gender_valid
            CHECK (gender IS NULL OR gender IN ('M', 'F'));
    END IF;
END $$;

COMMIT;
