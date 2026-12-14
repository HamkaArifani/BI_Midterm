-- ============================================================
-- 1. CREATE SCHEMAS (Sesuai Storage Design)
-- ============================================================
CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS audit;
CREATE SCHEMA IF NOT EXISTS dw;
CREATE SCHEMA IF NOT EXISTS olap;

-- ============================================================
-- 2. STAGING TABLES (Minimal constraints, tanpa index sekunder)
-- ============================================================
CREATE TABLE staging.ref_store_alias (
    alias_id        SERIAL PRIMARY KEY,
    oltp_store_id   INT NOT NULL,
    canonical_code  VARCHAR(20) NOT NULL,
    canonical_name  VARCHAR(100) NOT NULL,
    raw_alias       VARCHAR(150) NOT NULL UNIQUE
);

CREATE TABLE staging.raw_store_detail (
    source_file      VARCHAR(150),
    raw_store_label  VARCHAR(150),
    store_type       VARCHAR(30),
    province         VARCHAR(50),
    city             VARCHAR(100),
    address          TEXT,
    latitude         NUMERIC(10, 6),
    longitude        NUMERIC(10, 6),
    raw_open_date    VARCHAR(50),
    raw_monthly_rent VARCHAR(50),
    loaded_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE staging.raw_monthly_finance (
    source_file         VARCHAR(150),
    raw_store_label     VARCHAR(150),
    raw_period          VARCHAR(50),
    raw_recap_date      VARCHAR(50),
    raw_revenue         VARCHAR(50),
    raw_ingredient_cost VARCHAR(50),
    raw_rent_cost       VARCHAR(50),
    raw_salary_cost     VARCHAR(50),
    raw_utility_cost    VARCHAR(50),
    raw_royalty_cost    VARCHAR(50),
    loaded_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE staging.raw_franchise_contracts (
    contract_number         VARCHAR(50),
    raw_store_label         VARCHAR(150),
    raw_contract_date       VARCHAR(50),
    raw_franchise_fee       VARCHAR(50),
    raw_royalty_rate        VARCHAR(30),
    contract_duration_years INT,
    loaded_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE staging.raw_royalty_payments (
    raw_store_label    VARCHAR(150),
    raw_period         VARCHAR(50),
    raw_payment_date   VARCHAR(50),
    raw_royalty_amount VARCHAR(50),
    payment_status     VARCHAR(30),
    loaded_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE staging.raw_store_ingredient_prices (
    source_file        VARCHAR(150),
    raw_store_label    VARCHAR(150),
    raw_record_date    VARCHAR(50),
    raw_commodity_name VARCHAR(100),
    raw_purchase_price VARCHAR(50),
    loaded_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE staging.raw_pihps_prices (
    source_file        VARCHAR(150),
    row_no             VARCHAR(10),
    raw_commodity_name VARCHAR(100),
    raw_date           VARCHAR(30),
    raw_price          VARCHAR(50),
    loaded_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- ============================================================
-- 3. AUDIT & DATA QUALITY TABLES
-- ============================================================
CREATE TABLE audit.etl_batch_log (
    batch_id       SERIAL PRIMARY KEY,
    job_name       VARCHAR(100) NOT NULL,
    started_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at    TIMESTAMP,
    status         VARCHAR(20) NOT NULL DEFAULT 'RUNNING', -- RUNNING, SUCCESS, FAILED
    rows_extracted BIGINT DEFAULT 0,
    rows_loaded    BIGINT DEFAULT 0,
    rows_rejected  BIGINT DEFAULT 0,
    error_message  TEXT
);

CREATE TABLE audit.etl_quality_log (
    quality_log_id   BIGSERIAL PRIMARY KEY,
    batch_id         INT REFERENCES audit.etl_batch_log(batch_id),
    source_name      VARCHAR(100) NOT NULL,
    issue_category   VARCHAR(50) NOT NULL, -- DUPLICATE, NEGATIVE_NORMAL, MISSING_DAY, FORMAT_CLEANED, REJECTED
    issue_detail     TEXT,
    affected_rows    BIGINT NOT NULL DEFAULT 0,
    financial_impact NUMERIC(18, 2),
    recorded_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE audit.etl_reject (
    reject_id     BIGSERIAL PRIMARY KEY,
    batch_id      INT REFERENCES audit.etl_batch_log(batch_id),
    source_table  VARCHAR(100) NOT NULL,
    source_key    VARCHAR(100),
    reject_reason VARCHAR(150) NOT NULL,
    raw_payload   JSONB,
    rejected_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_audit_quality_batch ON audit.etl_quality_log (batch_id);
CREATE INDEX idx_audit_reject_batch  ON audit.etl_reject (batch_id);