-- ════════════════════════════════════════════════════════════════════════════
-- CREDENCIALES ADICIONALES DE LA API v1 (una por integración: PagoOK, …)
-- Tabla NUEVA y aditiva. NO toca la credencial principal (emisor.api_key /
-- emisor.api_secret) ni el flujo de emisión.
--
-- Correr COMPLETO en PGAdmin ANTES del deploy. Reejecutable (IF NOT EXISTS).
-- Este archivo NO lleva claves: el INSERT de cada credencial (API Key + hash
-- del secret) se genera aparte, fuera del repositorio.
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE TABLE IF NOT EXISTS emisor_api_credencial (
  id              VARCHAR(36)  PRIMARY KEY DEFAULT gen_random_uuid()::text,
  emisor_id       VARCHAR(36)  NOT NULL REFERENCES emisor(id),
  etiqueta        VARCHAR(60)  NOT NULL,              -- 'PagoOK'
  api_key         VARCHAR(64)  NOT NULL UNIQUE,       -- lo que el cliente envía en X-API-Key
  api_secret_hash VARCHAR(64)  NOT NULL,              -- sha256 hex del secret (nunca el secret)
  activa          BOOLEAN      NOT NULL DEFAULT TRUE,
  creado_en       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
  ultimo_uso_en   TIMESTAMPTZ,                        -- lo anota la API (cada ~10 min de uso)
  revocada_en     TIMESTAMPTZ,
  notas           TEXT
);

CREATE INDEX IF NOT EXISTS idx_emisor_api_credencial_emisor
  ON emisor_api_credencial (emisor_id);

COMMIT;

-- ─────────────────────────────────────────────────────────────────────────────
-- VERIFICACIÓN (solo lectura)
-- ─────────────────────────────────────────────────────────────────────────────
SELECT column_name, data_type, is_nullable
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'emisor_api_credencial'
 ORDER BY ordinal_position;

SELECT e.ruc, c.etiqueta, c.activa, left(c.api_key, 4) AS prefijo,
       length(c.api_key) AS largo_key, length(c.api_secret_hash) AS largo_hash,
       c.creado_en, c.ultimo_uso_en, c.revocada_en
  FROM emisor_api_credencial c JOIN emisor e ON e.id = c.emisor_id
 ORDER BY c.creado_en;

-- ─────────────────────────────────────────────────────────────────────────────
-- REVOCAR una credencial (no borra; deja de autenticar al instante). Ejemplo:
-- ─────────────────────────────────────────────────────────────────────────────
-- BEGIN;
-- SET LOCAL lock_timeout = '3s';
-- UPDATE emisor_api_credencial
--    SET activa = FALSE, revocada_en = NOW()
--  WHERE etiqueta = 'PagoOK'
--    AND emisor_id = (SELECT id FROM emisor WHERE ruc = '20615446565');
-- COMMIT;
