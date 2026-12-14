-- ============================================================================
-- QUERY 1: Tren Penjualan & AOV (Mar-Agu 2026 vs Sep-Nov 2026) - Company vs Franchise
-- ============================================================================
\echo '=== [1] TREN OMZET & AOV: MAR-AGU VS SEP-NOV 2026 (COMPANY VS FRANCHISE) ==='
SELECT
    s.store_type,
    CASE WHEN d.full_date >= DATE '2026-09-01' THEN 'Sep-Nov 2026' ELSE 'Mar-Agu 2026' END AS periode,
    COUNT(DISTINCT s.store_key) AS jumlah_gerai,
    ROUND(SUM(m.net_revenue) / COUNT(DISTINCT d.year_month) / 1e9, 2) AS avg_omzet_miliar_per_bln,
    ROUND(SUM(m.total_transactions) / COUNT(DISTINCT d.year_month), 0) AS avg_trx_per_bln,
    ROUND(SUM(m.net_revenue) / NULLIF(SUM(m.total_transactions), 0), 0) AS avg_aov
FROM olap.mv_daily_store_sales m
JOIN dw.dim_date d  ON m.date_key = d.date_key
JOIN dw.dim_store s ON m.store_key = s.store_key
WHERE d.full_date BETWEEN DATE '2026-03-01' AND DATE '2026-11-30'
GROUP BY 1, 2
ORDER BY 1, 2;

-- ============================================================================
-- QUERY 2: Profitabilitas, Rekonsiliasi Omzet & Status Royalti (fact_store_finance)
-- ============================================================================
\echo '=== [2A] RINGKASAN PROFITABILITAS & SELISIH OMZET (COMPANY VS FRANCHISE) ==='
SELECT
    s.store_type,
    COUNT(*) AS total_store_months,
    ROUND(SUM(f.oltp_revenue) / 1e9, 2) AS total_oltp_rev_miliar,
    ROUND(SUM(f.excel_reported_revenue) / 1e9, 2) AS total_excel_rev_miliar,
    ROUND(SUM(f.revenue_variance) / 1e6, 2) AS total_variance_juta,
    ROUND(AVG(f.gross_margin_pct), 2) AS avg_gross_margin_pct,
    ROUND(AVG(f.net_margin_pct), 2) AS avg_net_margin_pct,
    ROUND(SUM(f.franchise_fee_one_time) / 1e9, 2) AS total_franchise_fee_miliar
FROM dw.fact_store_finance f
JOIN dw.dim_store s ON f.store_key = s.store_key
GROUP BY 1
ORDER BY 1;

\echo '=== [2B] STATUS PEMBAYARAN ROYALTI GERAI FRANCHISE ==='
SELECT
    f.royalty_payment_status,
    COUNT(*) AS jumlah_tagihan,
    ROUND(SUM(f.royalty_due) / 1e6, 2) AS total_due_juta,
    ROUND(SUM(f.royalty_paid) / 1e6, 2) AS total_paid_juta,
    ROUND((SUM(f.royalty_due) - SUM(f.royalty_paid)) / 1e6, 2) AS selisih_juta
FROM dw.fact_store_finance f
JOIN dw.dim_store s ON f.store_key = s.store_key
WHERE s.store_type = 'Franchise'
GROUP BY 1
ORDER BY total_due_juta DESC;

-- ============================================================================
-- QUERY 3: Perbandingan Harga Beli Bahan Baku Gerai vs Harga Pasar PIHPS
-- ============================================================================
\echo '=== [3] HARGA BELI GERAI VS HARGA PASAR PIHPS PER KOMODITAS (2026) ==='
WITH monthly_store_price AS (
    SELECT
        d.year_month,
        c.commodity_name,
        s.store_type,
        AVG(fi.purchase_price) AS avg_store_price
    FROM dw.fact_store_ingredient_price fi
    JOIN dw.dim_date d      ON fi.date_key = d.date_key
    JOIN dw.dim_commodity c ON fi.commodity_key = c.commodity_key
    JOIN dw.dim_store s     ON fi.store_key = s.store_key
    WHERE d.year = 2026
    GROUP BY 1, 2, 3
),
monthly_market_price AS (
    SELECT
        d.year_month,
        c.commodity_name,
        AVG(fm.market_price) AS avg_market_price
    FROM dw.fact_market_price fm
    JOIN dw.dim_date d      ON fm.date_key = d.date_key
    JOIN dw.dim_commodity c ON fm.commodity_key = c.commodity_key
    WHERE d.year = 2026
    GROUP BY 1, 2
)
SELECT
    sp.commodity_name,
    sp.store_type,
    ROUND(AVG(sp.avg_store_price), 0) AS avg_harga_gerai,
    ROUND(AVG(mp.avg_market_price), 0) AS avg_harga_pihps,
    ROUND(AVG((sp.avg_store_price - mp.avg_market_price) / NULLIF(mp.avg_market_price, 0) * 100), 2) AS avg_selisih_pct
FROM monthly_store_price sp
JOIN monthly_market_price mp
    ON sp.year_month = mp.year_month AND sp.commodity_name = mp.commodity_name
GROUP BY 1, 2
ORDER BY 1, 2;

-- ============================================================================
-- QUERY 4: Dampak Cuaca (Hujan) terhadap Penjualan Harian Gerai
-- ============================================================================
\echo '=== [4] DAMPAK KATEGORI HUJAN TERHADAP OMZET & TRANSAKSI HARIAN (2026) ==='
SELECT
    w.rain_category,
    COUNT(*) AS total_store_days,
    ROUND(AVG(fw.precipitation_mm), 2) AS avg_curah_hujan_mm,
    ROUND(AVG(m.total_transactions), 1) AS avg_trx_per_hari,
    ROUND(AVG(m.net_revenue) / 1e6, 2) AS avg_omzet_juta_per_hari
FROM olap.mv_daily_store_sales m
JOIN dw.fact_daily_weather fw ON m.date_key = fw.date_key AND m.store_key = fw.store_key
JOIN dw.dim_weather w         ON fw.weather_key = w.weather_key
JOIN dw.dim_date d            ON m.date_key = d.date_key
WHERE d.year = 2026
GROUP BY 1
ORDER BY avg_curah_hujan_mm ASC;

-- ============================================================================
-- QUERY 5: Deteksi Kanibalisasi Gerai (Radius <= 1,5 km)
-- ============================================================================
\echo '=== [5] DAMPAK KANIBALISASI GERAI (ADA TETANGGA <= 1.5 KM VS TIDAK) ==='
WITH store_proximity AS (
    SELECT
        origin_store_key AS store_key,
        BOOL_OR(is_within_1_5km) AS has_nearby_store,
        COUNT(*) FILTER (WHERE is_within_1_5km) AS nearby_count,
        MIN(distance_km) AS nearest_store_km
    FROM dw.fact_store_distance
    GROUP BY origin_store_key
)
SELECT
    p.has_nearby_store,
    COUNT(DISTINCT s.store_key) AS jumlah_gerai,
    ROUND(AVG(p.nearest_store_km), 2) AS avg_jarak_terdekat_km,
    ROUND(AVG(m.net_revenue) / 1e6, 2) AS avg_omzet_juta_per_hari,
    ROUND(AVG(m.total_transactions), 1) AS avg_trx_per_hari
FROM olap.mv_daily_store_sales m
JOIN dw.dim_store s      ON m.store_key = s.store_key
JOIN store_proximity p   ON s.store_key = p.store_key
JOIN dw.dim_date d       ON m.date_key = d.date_key
WHERE d.full_date BETWEEN DATE '2026-03-01' AND DATE '2026-11-30'
GROUP BY 1
ORDER BY 1 DESC;

-- ============================================================================
-- QUERY 6: Ringkasan Audit Kualitas Data & Top Gerai dengan Hari Kosong
-- ============================================================================
\echo '=== [6] TOP 5 GERAI DENGAN HARI KOSONG TERBANYAK (olap.vw_daily_completeness) ==='
SELECT
    store_code,
    store_name,
    store_type,
    city,
    COUNT(*) FILTER (WHERE is_missing_day) AS total_missing_days
FROM olap.vw_daily_completeness
GROUP BY 1, 2, 3, 4
HAVING COUNT(*) FILTER (WHERE is_missing_day) > 0
ORDER BY total_missing_days DESC
LIMIT 5;