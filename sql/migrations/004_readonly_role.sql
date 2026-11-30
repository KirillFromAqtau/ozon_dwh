-- =====================================================================
--  Права для роли «только чтение» (дашборды DataLens).
--  Саму роль datalens_reader создают вручную в Neon Console → Roles:
--  пароль не должен попадать в git. Если роли нет (локальный Docker, CI),
--  миграция ничего не делает.
--  Читать можно витрины (mart) и core: функция mart.fx() внутри витрин
--  выполняется с правами читателя и обращается к core.fx_rates.
-- =====================================================================
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'datalens_reader') THEN
        GRANT USAGE  ON SCHEMA mart, core TO datalens_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA mart, core TO datalens_reader;
        -- витрины и таблицы, созданные в будущем, тоже будут доступны на чтение
        ALTER DEFAULT PRIVILEGES IN SCHEMA mart, core GRANT SELECT ON TABLES TO datalens_reader;
        -- на всякий случай явно запрещаем запись (по умолчанию её и так нет)
        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA mart, core FROM datalens_reader;
    END IF;
END $$;
