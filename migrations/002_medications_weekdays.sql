-- =============================================================================
-- Migration 002: Dias específicos da semana para prescrições semanais
-- Convenção Python date.weekday(): 0=Seg, 1=Ter, 2=Qua, 3=Qui, 4=Sex, 5=Sáb, 6=Dom
-- Script idempotente — seguro para executar no pgAdmin mais de uma vez.
-- =============================================================================

BEGIN;

ALTER TABLE medications
    ADD COLUMN IF NOT EXISTS weekdays INTEGER[] NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'medications'::regclass
          AND conname = 'chk_medications_weekdays_valid'
    ) THEN
        ALTER TABLE medications
            ADD CONSTRAINT chk_medications_weekdays_valid
            CHECK (weekdays IS NULL OR weekdays <@ ARRAY[0, 1, 2, 3, 4, 5, 6]::INTEGER[]);
    END IF;
END $$;

COMMIT;
