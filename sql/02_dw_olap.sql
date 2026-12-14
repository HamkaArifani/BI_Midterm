-- ============================================================
-- 1. DIMENSION TABLES (7)
-- ============================================================

-- 1.1 dim_date (SCD Type 0 - Conformed)
CREATE TABLE dw.dim_date (
    date_key     INT PRIMARY KEY, -- YYYYMMDD
    full_date    DATE NOT NULL UNIQUE,
    day          SMALLINT NOT NULL,
    day_of_week  SMALLINT NOT NULL, -- 1=Mon .. 7=Sun
    day_name     VARCHAR(15) NOT NULL,
    week_of_year SMALLINT NOT NULL,
    month        SMALLINT NOT NULL,
    month_name   VARCHAR(15) NOT NULL,
    year_month   CHAR(7) NOT NULL,  -- YYYY-MM
    quarter      SMALLINT NOT NULL,
    year         SMALLINT NOT NULL,
    is_weekend   BOOLEAN NOT NULL DEFAULT FALSE,
    is_holiday   BOOLEAN NOT NULL DEFAULT FALSE,
    holiday_type VARCHAR(30) NOT NULL DEFAULT 'None', -- National Holiday, Collective Leave, None
    holiday_name VARCHAR(150)
);

-- 1.2 dim_store (SCD Type 2 - Conformed)
CREATE TABLE dw.dim_store (
    store_key      SERIAL PRIMARY KEY,
    oltp_store_id  INT NOT NULL,
    store_code     VARCHAR(20) NOT NULL,
    store_name     VARCHAR(100) NOT NULL,
    store_type     VARCHAR(20) NOT NULL, -- Company / Franchise
    province       VARCHAR(50) NOT NULL,
    city           VARCHAR(100) NOT NULL,
    address        TEXT,
    latitude       NUMERIC(10, 6),
    longitude      NUMERIC(10, 6),
    open_date      DATE NOT NULL,
    monthly_rent   NUMERIC(14, 2),
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    effective_date DATE NOT NULL,
    end_date       DATE NOT NULL DEFAULT DATE '9999-12-31',
    is_current     BOOLEAN NOT NULL DEFAULT TRUE
);

-- Partial unique index agar hanya 1 baris aktif per gerai (SCD Type 2)
CREATE UNIQUE INDEX uq_dim_store_oltp_current ON dw.dim_store (oltp_store_id) WHERE is_current = TRUE;
CREATE UNIQUE INDEX uq_dim_store_code_current ON dw.dim_store (store_code)    WHERE is_current = TRUE;

-- 1.3 dim_product (SCD Type 2)
CREATE TABLE dw.dim_product (
    product_key      SERIAL PRIMARY KEY,
    oltp_item_id     INT NOT NULL,
    product_name     VARCHAR(100) NOT NULL,
    product_category VARCHAR(50) NOT NULL,
    standard_price   NUMERIC(12, 2) NOT NULL,
    is_available     BOOLEAN NOT NULL DEFAULT TRUE,
    effective_date   DATE NOT NULL,
    end_date         DATE NOT NULL DEFAULT DATE '9999-12-31',
    is_current       BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE UNIQUE INDEX uq_dim_product_oltp_current ON dw.dim_product (oltp_item_id) WHERE is_current = TRUE;

-- 1.4 dim_transaction (SCD Type 0 - Junk Dimension)
CREATE TABLE dw.dim_transaction (
    transaction_key    SERIAL PRIMARY KEY,
    order_type         VARCHAR(20) NOT NULL,
    online_platform    VARCHAR(30) NOT NULL,
    transaction_type   VARCHAR(20) NOT NULL,
    is_member_customer BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT uq_dim_transaction UNIQUE (order_type, online_platform, transaction_type, is_member_customer)
);

-- 1.5 dim_commodity (SCD Type 1 - Conformed)
CREATE TABLE dw.dim_commodity (
    commodity_key      SERIAL PRIMARY KEY,
    commodity_name     VARCHAR(100) NOT NULL UNIQUE,
    unit               VARCHAR(20) NOT NULL,
    commodity_category VARCHAR(50) NOT NULL
);

-- 1.6 dim_contract (SCD Type 1)
CREATE TABLE dw.dim_contract (
    contract_key            SERIAL PRIMARY KEY,
    contract_number         VARCHAR(50) NOT NULL UNIQUE,
    contract_date           DATE,
    franchise_fee           NUMERIC(14, 2) DEFAULT 0,
    royalty_rate_pct        NUMERIC(5, 2) DEFAULT 0,
    contract_duration_years SMALLINT DEFAULT 0
);

-- Default row untuk gerai Perusahaan (menghindari NULL FK)
INSERT INTO dw.dim_contract (contract_key, contract_number, contract_date, franchise_fee, royalty_rate_pct, contract_duration_years)
VALUES (0, 'NON-FRANCHISE', NULL, 0, 0, 0)
ON CONFLICT (contract_number) DO NOTHING;

-- 1.7 dim_weather (SCD Type 0)
CREATE TABLE dw.dim_weather (
    weather_key         SERIAL PRIMARY KEY,
    weather_code        SMALLINT NOT NULL UNIQUE,
    weather_description VARCHAR(100) NOT NULL,
    rain_category       VARCHAR(30) NOT NULL
);

-- ============================================================
-- 2. FACT TABLES (6)
-- ============================================================

-- 2.1 fact_sales (Declarative Range Partitioning by date_key per Quarter)
CREATE TABLE dw.fact_sales (
    sales_key          BIGSERIAL,
    date_key           INT NOT NULL REFERENCES dw.dim_date(date_key),
    store_key          INT NOT NULL REFERENCES dw.dim_store(store_key),
    product_key        INT NOT NULL REFERENCES dw.dim_product(product_key),
    transaction_key    INT NOT NULL REFERENCES dw.dim_transaction(transaction_key),
    transaction_number VARCHAR(50) NOT NULL,
    txn_count          SMALLINT NOT NULL DEFAULT 0, -- 1 pada item pertama tiap struk, 0 lainnya
    quantity           INT NOT NULL,
    unit_price         NUMERIC(12, 2) NOT NULL,
    subtotal           NUMERIC(14, 2) NOT NULL,
    PRIMARY KEY (sales_key, date_key)
) PARTITION BY RANGE (date_key);

-- Partisi Kuartalan 2025 - 2026 + Default
CREATE TABLE dw.fact_sales_2025_q1 PARTITION OF dw.fact_sales FOR VALUES FROM (20250101) TO (20250401);
CREATE TABLE dw.fact_sales_2025_q2 PARTITION OF dw.fact_sales FOR VALUES FROM (20250401) TO (20250701);
CREATE TABLE dw.fact_sales_2025_q3 PARTITION OF dw.fact_sales FOR VALUES FROM (20250701) TO (20251001);
CREATE TABLE dw.fact_sales_2025_q4 PARTITION OF dw.fact_sales FOR VALUES FROM (20251001) TO (20260101);
CREATE TABLE dw.fact_sales_2026_q1 PARTITION OF dw.fact_sales FOR VALUES FROM (20260101) TO (20260401);
CREATE TABLE dw.fact_sales_2026_q2 PARTITION OF dw.fact_sales FOR VALUES FROM (20260401) TO (20260701);
CREATE TABLE dw.fact_sales_2026_q3 PARTITION OF dw.fact_sales FOR VALUES FROM (20260701) TO (20261001);
CREATE TABLE dw.fact_sales_2026_q4 PARTITION OF dw.fact_sales FOR VALUES FROM (20261001) TO (20270101);
CREATE TABLE dw.fact_sales_default PARTITION OF dw.fact_sales DEFAULT;

CREATE INDEX idx_fact_sales_date_store ON dw.fact_sales (date_key, store_key);
CREATE INDEX idx_fact_sales_product    ON dw.fact_sales (product_key);
CREATE INDEX idx_fact_sales_trx_num    ON dw.fact_sales (transaction_number);

-- 2.2 fact_store_finance (Grain: per store per month)
CREATE TABLE dw.fact_store_finance (
    finance_key            BIGSERIAL PRIMARY KEY,
    date_key               INT NOT NULL REFERENCES dw.dim_date(date_key),
    store_key              INT NOT NULL REFERENCES dw.dim_store(store_key),
    contract_key           INT NOT NULL REFERENCES dw.dim_contract(contract_key),
    oltp_revenue           NUMERIC(16, 2) NOT NULL DEFAULT 0,
    excel_reported_revenue NUMERIC(16, 2) NOT NULL DEFAULT 0,
    revenue_variance       NUMERIC(16, 2) NOT NULL DEFAULT 0,
    ingredient_cost        NUMERIC(16, 2) NOT NULL DEFAULT 0,
    rent_cost              NUMERIC(16, 2) NOT NULL DEFAULT 0,
    salary_cost            NUMERIC(16, 2) NOT NULL DEFAULT 0,
    utility_cost           NUMERIC(16, 2) NOT NULL DEFAULT 0,
    royalty_due            NUMERIC(16, 2) NOT NULL DEFAULT 0,
    royalty_paid           NUMERIC(16, 2) NOT NULL DEFAULT 0,
    royalty_payment_status VARCHAR(30) NOT NULL DEFAULT 'N/A',
    franchise_fee_one_time NUMERIC(16, 2) NOT NULL DEFAULT 0,
    gross_profit           NUMERIC(16, 2) NOT NULL DEFAULT 0,
    net_profit             NUMERIC(16, 2) NOT NULL DEFAULT 0,
    gross_margin_pct       NUMERIC(6, 2),
    net_margin_pct         NUMERIC(6, 2),
    CONSTRAINT uq_fact_store_finance UNIQUE (date_key, store_key)
);

-- 2.3 fact_store_ingredient_price (Grain: per store, commodity, week)
CREATE TABLE dw.fact_store_ingredient_price (
    ingredient_price_key BIGSERIAL PRIMARY KEY,
    date_key             INT NOT NULL REFERENCES dw.dim_date(date_key),
    store_key            INT NOT NULL REFERENCES dw.dim_store(store_key),
    commodity_key        INT NOT NULL REFERENCES dw.dim_commodity(commodity_key),
    purchase_price       NUMERIC(12, 2) NOT NULL,
    CONSTRAINT uq_fact_store_ing_price UNIQUE (date_key, store_key, commodity_key)
);

-- 2.4 fact_market_price (Grain: per commodity per market day - PIHPS)
CREATE TABLE dw.fact_market_price (
    market_price_key BIGSERIAL PRIMARY KEY,
    date_key         INT NOT NULL REFERENCES dw.dim_date(date_key),
    commodity_key    INT NOT NULL REFERENCES dw.dim_commodity(commodity_key),
    market_price     NUMERIC(12, 2) NOT NULL,
    CONSTRAINT uq_fact_market_price UNIQUE (date_key, commodity_key)
);

-- 2.5 fact_daily_weather (Grain: per store per day)
CREATE TABLE dw.fact_daily_weather (
    daily_weather_key BIGSERIAL PRIMARY KEY,
    date_key          INT NOT NULL REFERENCES dw.dim_date(date_key),
    store_key         INT NOT NULL REFERENCES dw.dim_store(store_key),
    weather_key       INT NOT NULL REFERENCES dw.dim_weather(weather_key),
    precipitation_mm  NUMERIC(6, 2) NOT NULL DEFAULT 0,
    mean_temp_c       NUMERIC(5, 2),
    CONSTRAINT uq_fact_daily_weather UNIQUE (date_key, store_key)
);

-- 2.6 fact_store_distance (Static Snapshot: per store pair)
CREATE TABLE dw.fact_store_distance (
    distance_key     BIGSERIAL PRIMARY KEY,
    origin_store_key INT NOT NULL REFERENCES dw.dim_store(store_key),
    target_store_key INT NOT NULL REFERENCES dw.dim_store(store_key),
    distance_km      NUMERIC(8, 3) NOT NULL,
    is_within_1_5km  BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT uq_fact_store_distance UNIQUE (origin_store_key, target_store_key),
    CONSTRAINT chk_diff_stores CHECK (origin_store_key <> target_store_key)
);

-- ============================================================
-- 3. OLAP / ANALYTICAL LAYER (schema: olap)
-- ============================================================

-- 3.1 Missing-Day Completeness View (Business Problem #6a: Detect, not recover)
CREATE OR REPLACE VIEW olap.vw_daily_completeness AS
WITH expected_days AS (
    SELECT
        d.date_key,
        d.full_date,
        s.store_key,
        s.store_code,
        s.store_name,
        s.store_type,
        s.city
    FROM dw.dim_date d
    CROSS JOIN dw.dim_store s
    WHERE s.is_current = TRUE
      AND d.full_date >= s.open_date
      AND d.full_date <= DATE '2026-11-30'
),
actual_days AS (
    SELECT
        date_key,
        store_key,
        SUM(txn_count) AS transaction_count,
        SUM(subtotal)  AS total_revenue
    FROM dw.fact_sales
    GROUP BY date_key, store_key
)
SELECT
    e.date_key,
    e.full_date,
    e.store_key,
    e.store_code,
    e.store_name,
    e.store_type,
    e.city,
    COALESCE(a.transaction_count, 0) AS transaction_count,
    COALESCE(a.total_revenue, 0)     AS total_revenue,
    (a.store_key IS NULL)            AS is_missing_day
FROM expected_days e
LEFT JOIN actual_days a
    ON e.date_key = a.date_key AND e.store_key = a.store_key;

-- 3.2 Pre-aggregated Daily Store Sales (Fast OLAP Layer)
CREATE MATERIALIZED VIEW olap.mv_daily_store_sales AS
SELECT
    f.date_key,
    f.store_key,
    SUM(f.txn_count) AS total_transactions,
    SUM(f.quantity)  AS total_items_sold,
    SUM(f.subtotal)  AS net_revenue,
    ROUND(
        SUM(f.subtotal) / NULLIF(SUM(f.txn_count), 0),
        2
    ) AS avg_transaction_value
FROM dw.fact_sales f
GROUP BY f.date_key, f.store_key;

CREATE UNIQUE INDEX idx_mv_daily_store_sales ON olap.mv_daily_store_sales (date_key, store_key);