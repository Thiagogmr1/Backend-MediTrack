-- =============================================================================
-- Migration 001: Consentimento LGPD, Opt-out WhatsApp e Idempotência
-- Script idempotente — seguro para executar no pgAdmin mais de uma vez.
-- =============================================================================

BEGIN;

-- 1. Tabela principal de consentimento por paciente (1:1 com users)
CREATE TABLE IF NOT EXISTS patient_consent (
    id SERIAL PRIMARY KEY,
    patient_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    term_version VARCHAR(20) NOT NULL DEFAULT '1.0',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_patient_consent_status
        CHECK (status IN ('pending', 'accepted', 'declined', 'revoked'))
);

-- Caso a tabela já exista de testes anteriores sem o status 'revoked', atualiza a constraint
DO $$
DECLARE
    constraint_name TEXT;
BEGIN
    FOR constraint_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'patient_consent'::regclass
          AND contype = 'c'
    LOOP
        EXECUTE format('ALTER TABLE patient_consent DROP CONSTRAINT IF EXISTS %I', constraint_name);
    END LOOP;

    ALTER TABLE patient_consent
        ADD CONSTRAINT chk_patient_consent_status
        CHECK (status IN ('pending', 'accepted', 'declined', 'revoked'));
END $$;

CREATE INDEX IF NOT EXISTS idx_patient_consent_status
    ON patient_consent (status);

-- 2. Histórico auditável de todas as transições de consentimento (LGPD)
CREATE TABLE IF NOT EXISTS consent_status_history (
    id SERIAL PRIMARY KEY,
    patient_consent_id INTEGER NOT NULL REFERENCES patient_consent(id) ON DELETE CASCADE,
    status VARCHAR(20) NOT NULL,
    source_message_sid VARCHAR(64),
    source_channel VARCHAR(30) NOT NULL DEFAULT 'whatsapp',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_consent_history_status
        CHECK (status IN ('pending', 'accepted', 'declined', 'revoked'))
);

-- Garante coluna source_channel e constraint atualizada caso a tabela já exista
ALTER TABLE consent_status_history
    ADD COLUMN IF NOT EXISTS source_channel VARCHAR(30) NOT NULL DEFAULT 'whatsapp';

DO $$
DECLARE
    constraint_name TEXT;
BEGIN
    FOR constraint_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'consent_status_history'::regclass
          AND contype = 'c'
    LOOP
        EXECUTE format('ALTER TABLE consent_status_history DROP CONSTRAINT IF EXISTS %I', constraint_name);
    END LOOP;

    ALTER TABLE consent_status_history
        ADD CONSTRAINT chk_consent_history_status
        CHECK (status IN ('pending', 'accepted', 'declined', 'revoked'));
END $$;

CREATE INDEX IF NOT EXISTS idx_consent_history_consent_id
    ON consent_status_history (patient_consent_id, created_at DESC);

-- 3. Tabela de idempotência para evitar reprocessamento de webhooks da Twilio
CREATE TABLE IF NOT EXISTS processed_whatsapp_messages (
    message_sid VARCHAR(64) PRIMARY KEY,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. Garante unicidade em dose_logs (remove eventuais duplicatas antigas antes)
DELETE FROM dose_logs a
USING dose_logs b
WHERE a.id > b.id
  AND a.dose_id = b.dose_id
  AND a.patient_id = b.patient_id;

CREATE UNIQUE INDEX IF NOT EXISTS uq_dose_logs_dose_patient
    ON dose_logs (dose_id, patient_id);

-- 5. Backfill seguro: garante registro 'pending' para pacientes já cadastrados
--    (respeita a LGPD: lembretes só disparam após aceite explícito).
INSERT INTO patient_consent (patient_id, status, term_version)
SELECT u.id, 'pending', '1.0'
FROM users u
WHERE u.role = 'patient'
ON CONFLICT (patient_id) DO NOTHING;

COMMIT;
