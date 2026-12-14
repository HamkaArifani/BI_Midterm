import os
from decimal import Decimal
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import psycopg2
import streamlit as st
from dotenv import load_dotenv

load_dotenv()

st.set_page_config(
    page_title="SFC Data Warehouse Dashboard",
    page_icon="🍗",
    layout="wide",
)


# ============================================================
# DATABASE HELPER (CACHED + AUTO CONVERT DECIMAL -> FLOAT)
# ============================================================
@st.cache_data(ttl=600)
def run_query(sql: str, params=None) -> pd.DataFrame:
    conn = psycopg2.connect(
        host=os.getenv("DW_HOST", "localhost"),
        port=int(os.getenv("DW_PORT", 5433)),
        dbname=os.getenv("DW_DB", "sfc_dw"),
        user=os.getenv("DW_USER", "dw_admin"),
        password=os.getenv("DW_PASS", ""),
    )
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [desc[0] for desc in cur.description]
            rows = [
                [float(v) if isinstance(v, Decimal) else v for v in r]
                for r in cur.fetchall()
            ]
        return pd.DataFrame(rows, columns=cols)
    finally:
        conn.close()


# ============================================================
# SIDEBAR FILTERS
# ============================================================
st.sidebar.title("🍗 Sanjaya Fried Chicken")
st.sidebar.caption("Business Intelligence Dashboard (`sfc_dw`)")

stores_meta = run_query(
    "SELECT DISTINCT store_type, city, province FROM dw.dim_store WHERE is_current = TRUE ORDER BY city"
)

selected_types = st.sidebar.multiselect(
    "Tipe Gerai",
    options=sorted(stores_meta["store_type"].unique()),
    default=sorted(stores_meta["store_type"].unique()),
)

selected_cities = st.sidebar.multiselect(
    "Kota / Kabupaten",
    options=sorted(stores_meta["city"].unique()),
    default=sorted(stores_meta["city"].unique()),
)

date_bounds = run_query(
    """
    SELECT
        MIN(d.full_date) AS min_date,
        MAX(d.full_date) AS max_date
    FROM olap.mv_daily_store_sales m
    JOIN dw.dim_date d ON m.date_key = d.date_key
    """
)
min_dt = pd.to_datetime(date_bounds.loc[0, "min_date"]).date()
max_dt = pd.to_datetime(date_bounds.loc[0, "max_date"]).date()

preset = st.sidebar.radio(
    "Preset Rentang Waktu",
    options=[
        "6 Bulan Terakhir (Jun–Nov 2026)",
        "Periode Evaluasi (Mar–Nov 2026)",
        "3 Bulan Terakhir (Sep–Nov 2026)",
        "Sejak Awal Buka",
        "Kustom",
    ],
    index=0,  # Default: 6 Bulan Terakhir
)

if preset == "6 Bulan Terakhir (Jun–Nov 2026)":
    start_dt = (pd.Timestamp(max_dt).replace(day=1) - pd.DateOffset(months=5)).date()
    end_dt = max_dt
elif preset == "Periode Evaluasi (Mar–Nov 2026)":
    start_dt = pd.to_datetime("2026-03-01").date()
    end_dt = max_dt
elif preset == "3 Bulan Terakhir (Sep–Nov 2026)":
    start_dt = (pd.Timestamp(max_dt).replace(day=1) - pd.DateOffset(months=2)).date()
    end_dt = max_dt
elif preset == "Sejak Awal Buka":
    start_dt, end_dt = min_dt, max_dt
else:
    date_range = st.sidebar.date_input(
        "Pilih Tanggal Kustom",
        value=(min_dt, max_dt),
        min_value=min_dt,
        max_value=max_dt,
    )
    if len(date_range) != 2:
        st.warning("Pilih tanggal mulai dan tanggal akhir pada sidebar.")
        st.stop()
    start_dt, end_dt = date_range

start_dt, end_dt = date_range
if not selected_types or not selected_cities:
    st.warning("Pilih minimal 1 Tipe Gerai dan 1 Kota pada sidebar.")
    st.stop()

st.title("🍗 Sanjaya Fried Chicken — Analytical Dashboard")
st.caption(
    f"Sumber: PostgreSQL 16 Data Warehouse (`sfc_dw`) | Periode filter: **{start_dt}** s.d. **{end_dt}**"
)

tab1, tab2, tab3, tab4, tab5 = st.tabs([
    "📈 Ringkasan & Penjualan",
    "💰 Keuangan & Royalti",
    "🛒 Bahan Baku vs PIHPS",
    "🌧️ Cuaca & Kanibalisasi",
    "🛡️ Audit & Kualitas Data",
])

# ============================================================
# TAB 1: RINGKASAN EKSEKUTIF & TREN PENJUALAN
# ============================================================
with tab1:
    df_sales = run_query(
        """
        SELECT
            d.year_month,
            s.store_type,
            s.city,
            SUM(m.net_revenue) AS net_revenue,
            SUM(m.total_transactions) AS total_transactions,
            SUM(m.total_items_sold) AS total_items_sold
        FROM olap.mv_daily_store_sales m
        JOIN dw.dim_date d  ON m.date_key = d.date_key
        JOIN dw.dim_store s ON m.store_key = s.store_key
        WHERE d.full_date BETWEEN %s AND %s
          AND s.store_type = ANY(%s)
          AND s.city = ANY(%s)
        GROUP BY 1, 2, 3
        ORDER BY 1
        """,
        (start_dt, end_dt, selected_types, selected_cities),
    )

    total_rev = float(df_sales["net_revenue"].sum()) if not df_sales.empty else 0.0
    total_trx = int(df_sales["total_transactions"].sum()) if not df_sales.empty else 0
    total_items = int(df_sales["total_items_sold"].sum()) if not df_sales.empty else 0
    aov = total_rev / total_trx if total_trx > 0 else 0.0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Omzet Bersih", f"Rp {total_rev / 1e9:,.2f} M")
    c2.metric("Total Transaksi", f"{total_trx:,}")
    c3.metric("Rata-rata AOV", f"Rp {aov:,.0f}")
    c4.metric("Total Item Terjual", f"{total_items:,}")

    if not df_sales.empty:
        monthly = (
            df_sales.groupby(["year_month", "store_type"], as_index=False)
            .agg(net_revenue=("net_revenue", "sum"), total_transactions=("total_transactions", "sum"))
        )
        monthly["omzet_miliar"] = monthly["net_revenue"] / 1e9
        monthly["aov"] = monthly["net_revenue"] / monthly["total_transactions"]

        # 1. Tren Omzet Company vs Franchise
        fig_trend = px.line(
            monthly,
            x="year_month",
            y="omzet_miliar",
            color="store_type",
            markers=True,
            title="Tren Omzet Bulanan (Rp Miliar) — Company vs Franchise",
            labels={"year_month": "Bulan", "omzet_miliar": "Omzet (Rp Miliar)", "store_type": "Tipe Gerai"},
        )
        st.plotly_chart(fig_trend, use_container_width=True)
        st.caption(
            "📌 **Penjelasan Grafik:** Membandingkan pergerakan total omzet bulanan gerai milik perusahaan (*Company*) "
            "dan gerai mitra (*Franchise*). Penurunan tajam sejak September 2026 terlihat terjadi di kedua segmen, "
            "dengan penurunan yang lebih dalam pada segmen *Franchise*."
        )

        st.divider()

        # 2. Pertumbuhan Omzet per Kota per Bulan
        city_monthly = (
            df_sales.groupby(["city", "year_month"], as_index=False)["net_revenue"]
            .sum()
            .sort_values(["city", "year_month"])
        )
        city_monthly["omzet_miliar"] = city_monthly["net_revenue"] / 1e9
        city_monthly["mom_growth_pct"] = (
            city_monthly.groupby("city")["net_revenue"].pct_change() * 100
        ).round(2)

        mode_kota = st.radio(
            "Mode Tampilan Grafik Kota:",
            options=["Tren Omzet Bulanan per Kota (Rp Miliar)", "Pertumbuhan Bulanan / MoM per Kota (%)"],
            horizontal=True,
        )

        if mode_kota == "Tren Omzet Bulanan per Kota (Rp Miliar)":
            fig_city = px.line(
                city_monthly,
                x="year_month",
                y="omzet_miliar",
                color="city",
                markers=True,
                title="Tren Omzet Bulanan per Kota (Rp Miliar)",
                labels={"year_month": "Bulan", "omzet_miliar": "Omzet (Rp Miliar)", "city": "Kota"},
            )
            st.plotly_chart(fig_city, use_container_width=True)
        else:
            fig_city = px.line(
                city_monthly.dropna(subset=["mom_growth_pct"]),
                x="year_month",
                y="mom_growth_pct",
                color="city",
                markers=True,
                title="Pertumbuhan Omzet Bulanan (Month-over-Month / MoM %) per Kota",
                labels={"year_month": "Bulan", "mom_growth_pct": "Pertumbuhan MoM (%)", "city": "Kota"},
            )
            fig_city.add_hline(y=0, line_dash="dash", line_color="gray")
            st.plotly_chart(fig_city, use_container_width=True)

        st.caption(
            "📌 **Penjelasan Grafik:** Menunjukkan perkembangan omzet masing-masing kota dari bulan ke bulan. "
            "Mode **MoM (%)** mengukur persentase kenaikan atau penurunan omzet dibanding bulan sebelumnya "
            "(garis di bawah 0% menandakan kontraksi/penurunan). Lonjakan tinggi di awal tahun umumnya dipengaruhi pembukaan gerai baru di kota tersebut."
        )

        st.divider()

        # 3. Stabilitas AOV Bulanan
        fig_aov = px.line(
            monthly,
            x="year_month",
            y="aov",
            color="store_type",
            markers=True,
            title="Stabilitas Average Order Value (AOV) Bulanan",
            labels={"year_month": "Bulan", "aov": "AOV (Rp)", "store_type": "Tipe Gerai"},
        )
        st.plotly_chart(fig_aov, use_container_width=True)
        st.info(
            "💡 **Apa itu AOV (Average Order Value)?** AOV adalah rata-rata nilai belanja pelanggan dalam satu kali transaksi "
            "(`Total Omzet ÷ Total Transaksi`). Grafik yang cenderung datar/stabil di kisaran **Rp30.700** ini membuktikan bahwa "
            "penurunan omzet pada Sep–Nov 2026 **bukan** disebabkan oleh pelanggan yang mengurangi porsi belanja per struk, "
            "melainkan karena **menurunnya jumlah transaksi/kunjungan pelanggan**."
        )

# ============================================================
# TAB 2: KEUANGAN, REKONSILIASI & ROYALTI
# ============================================================
with tab2:
    df_fin = run_query(
        """
        SELECT
            d.year_month,
            s.store_code,
            s.store_name,
            s.store_type,
            s.city,
            f.oltp_revenue,
            f.excel_reported_revenue,
            f.revenue_variance,
            f.ingredient_cost,
            f.rent_cost,
            f.salary_cost,
            f.utility_cost,
            f.royalty_due,
            f.royalty_paid,
            f.royalty_payment_status,
            f.franchise_fee_one_time,
            f.gross_margin_pct,
            f.net_margin_pct
        FROM dw.fact_store_finance f
        JOIN dw.dim_date d  ON f.date_key = d.date_key
        JOIN dw.dim_store s ON f.store_key = s.store_key
        WHERE s.store_type = ANY(%s)
          AND s.city = ANY(%s)
        """,
        (selected_types, selected_cities),
    )

    if not df_fin.empty:
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Selisih Omzet (Excel - OLTP)", f"Rp {df_fin['revenue_variance'].sum() / 1e9:,.2f} M")
        k2.metric("Rata-rata Gross Margin", f"{df_fin['gross_margin_pct'].mean():.2f}%")
        k3.metric("Rata-rata Net Margin", f"{df_fin['net_margin_pct'].mean():.2f}%")
        roy_gap = float((df_fin["royalty_due"] - df_fin["royalty_paid"]).sum())
        k4.metric("Selisih Kurang Bayar Royalti", f"Rp {roy_gap / 1e6:,.2f} Jt")

        col_a, col_b = st.columns(2)
        with col_a:
            fin_month = (
                df_fin.groupby("year_month", as_index=False)
                .agg(oltp_revenue=("oltp_revenue", "sum"), excel_reported_revenue=("excel_reported_revenue", "sum"))
            )
            fin_melt = fin_month.melt(
                id_vars="year_month",
                value_vars=["oltp_revenue", "excel_reported_revenue"],
                var_name="Sumber",
                value_name="Omzet",
            )
            fin_melt["Omzet_Miliar"] = fin_melt["Omzet"] / 1e9
            fig_rec = px.bar(
                fin_melt,
                x="year_month",
                y="Omzet_Miliar",
                color="Sumber",
                barmode="group",
                title="Rekonsiliasi Omzet Bulanan: OLTP Bersih vs Excel",
                labels={"year_month": "Bulan", "Omzet_Miliar": "Omzet (Rp Miliar)"},
            )
            st.plotly_chart(fig_rec, use_container_width=True)
            st.caption(
                "📌 **Penjelasan Grafik:** Membandingkan omzet hasil pencatatan kasir bersih (`oltp_revenue`) dengan "
                "omzet yang dilaporkan manual di Excel (`excel_reported_revenue`). Selisih negatif menunjukkan adanya "
                "omzet yang lebih rendah pada laporan manual dibandingkan transaksi aktual POS."
            )

        with col_b:
            margin_cmp = (
                df_fin.groupby("store_type", as_index=False)
                .agg(Gross_Margin=("gross_margin_pct", "mean"), Net_Margin=("net_margin_pct", "mean"))
                .melt(id_vars="store_type", var_name="Metrik", value_name="Persen")
            )
            fig_mgn = px.bar(
                margin_cmp,
                x="store_type",
                y="Persen",
                color="Metrik",
                barmode="group",
                text_auto=".2f",
                title="Perbandingan Gross Margin vs Net Margin (%)",
            )
            st.plotly_chart(fig_mgn, use_container_width=True)
            st.caption(
                "📌 **Penjelasan Grafik:** *Gross Margin* mengukur sisa pendapatan setelah dikurangi biaya bahan baku, "
                "sedangkan *Net Margin* adalah laba bersih setelah dikurangi sewa, gaji, utilitas, dan royalti. "
                "Net Margin *Franchise* lebih rendah terutama karena kewajiban pembayaran royalti 5%."
            )

        st.subheader("Top 10 Gerai Franchise dengan Selisih Kurang Bayar Royalti Terbesar")
        df_roy = df_fin[df_fin["store_type"] == "Franchise"].copy()
        if not df_roy.empty:
            df_roy["royalty_gap"] = df_roy["royalty_due"] - df_roy["royalty_paid"]
            top_roy = (
                df_roy.groupby(["store_code", "store_name", "city"], as_index=False)
                .agg(
                    royalty_due=("royalty_due", "sum"),
                    royalty_paid=("royalty_paid", "sum"),
                    royalty_gap=("royalty_gap", "sum"),
                )
                .sort_values("royalty_gap", ascending=False)
                .head(10)
            )
            st.dataframe(top_roy, use_container_width=True, hide_index=True)
            st.caption(
                "📌 **Penjelasan Tabel:** Menampilkan 10 gerai mitra dengan selisih terbesar antara kewajiban royalti (`royalty_due`) "
                "dan nominal yang dibayarkan (`royalty_paid`). Meskipun di Excel berstatus *Lunas*, rekonsiliasi DW menemukan adanya "
                "kekurangan bayar yang perlu diaudit oleh tim keuangan."
            )

# ============================================================
# TAB 3: HARGA BAHAN BAKU GERAI VS PASAR PIHPS
# ============================================================
with tab3:
    df_ing = run_query(
        """
        WITH monthly_store AS (
            SELECT d.year_month, c.commodity_name, s.store_type, AVG(fi.purchase_price) AS avg_store_price
            FROM dw.fact_store_ingredient_price fi
            JOIN dw.dim_date d      ON fi.date_key = d.date_key
            JOIN dw.dim_commodity c ON fi.commodity_key = c.commodity_key
            JOIN dw.dim_store s     ON fi.store_key = s.store_key
            WHERE s.store_type = ANY(%s) AND s.city = ANY(%s)
            GROUP BY 1, 2, 3
        ),
        monthly_mkt AS (
            SELECT d.year_month, c.commodity_name, AVG(fm.market_price) AS avg_market_price
            FROM dw.fact_market_price fm
            JOIN dw.dim_date d      ON fm.date_key = d.date_key
            JOIN dw.dim_commodity c ON fm.commodity_key = c.commodity_key
            GROUP BY 1, 2
        )
        SELECT
            ms.year_month,
            ms.commodity_name,
            ms.store_type,
            ROUND(ms.avg_store_price, 0) AS avg_store_price,
            ROUND(mm.avg_market_price, 0) AS avg_market_price,
            ROUND((ms.avg_store_price - mm.avg_market_price) / NULLIF(mm.avg_market_price, 0) * 100, 2) AS spread_pct
        FROM monthly_store ms
        JOIN monthly_mkt mm
          ON ms.year_month = mm.year_month AND ms.commodity_name = mm.commodity_name
        ORDER BY 1, 2
        """,
        (selected_types, selected_cities),
    )

    if not df_ing.empty:
        comm_choice = st.selectbox("Pilih Komoditas", sorted(df_ing["commodity_name"].unique()))
        sub = df_ing[df_ing["commodity_name"] == comm_choice]

        fig_p = go.Figure()
        for stype in sorted(sub["store_type"].unique()):
            d_sub = sub[sub["store_type"] == stype]
            fig_p.add_trace(
                go.Scatter(x=d_sub["year_month"], y=d_sub["avg_store_price"], mode="lines+markers", name=f"Gerai {stype}")
            )

        mkt_line = sub.groupby("year_month", as_index=False)["avg_market_price"].mean()
        fig_p.add_trace(
            go.Scatter(
                x=mkt_line["year_month"],
                y=mkt_line["avg_market_price"],
                mode="lines+markers",
                name="Harga Pasar PIHPS",
                line=dict(dash="dash", width=3),
            )
        )
        fig_p.update_layout(
            title=f"Tren Harga Beli Gerai vs Pasar PIHPS — {comm_choice}",
            xaxis_title="Bulan",
            yaxis_title="Harga (Rp)",
        )
        st.plotly_chart(fig_p, use_container_width=True)
        st.caption(
            "📌 **Penjelasan Grafik:** Membandingkan rata-rata harga beli bahan baku oleh gerai *Company* dan *Franchise* "
            "terhadap patokan harga pasar tradisional dari Bank Indonesia (PIHPS)."
        )

        st.subheader("Ringkasan Selisih Harga Beli Gerai vs PIHPS per Komoditas")
        summary_spread = (
            df_ing.groupby(["commodity_name", "store_type"], as_index=False)
            .agg(
                Avg_Harga_Gerai=("avg_store_price", "mean"),
                Avg_Harga_PIHPS=("avg_market_price", "mean"),
                Avg_Selisih_Pct=("spread_pct", "mean"),
            )
        )
        st.dataframe(summary_spread.round(2), use_container_width=True, hide_index=True)
        st.info(
            "💡 **Interpretasi Bisnis:** Selisih positif yang konsisten (+2,7% hingga +7,8%) **bukan kesalahan penulisan data**, "
            "melainkan mencerminkan biaya *supplier* di atas harga pasar tradisional. Perhatikan bahwa gerai **Franchise** selalu "
            "membeli ~1,6%–1,8% lebih mahal dibanding gerai **Company** di semua komoditas—ini menandakan peluang penghematan biaya "
            "bahan baku (HPP) melalui sistem pengadaan terpusat (*centralized procurement*)."
        )

# ============================================================
# TAB 4: DAMPAK CUACA & ANALISIS KANIBALISASI
# ============================================================
with tab4:
    df_weather = run_query(
        """
        SELECT
            w.rain_category,
            COUNT(*) AS store_days,
            ROUND(AVG(fw.precipitation_mm), 2) AS avg_rain_mm,
            ROUND(AVG(m.total_transactions), 1) AS avg_trx,
            ROUND(AVG(m.net_revenue) / 1e6, 2) AS avg_rev_juta
        FROM olap.mv_daily_store_sales m
        JOIN dw.fact_daily_weather fw ON m.date_key = fw.date_key AND m.store_key = fw.store_key
        JOIN dw.dim_weather w         ON fw.weather_key = w.weather_key
        JOIN dw.dim_date d            ON m.date_key = d.date_key
        JOIN dw.dim_store s           ON m.store_key = s.store_key
        WHERE d.full_date BETWEEN %s AND %s
          AND s.store_type = ANY(%s)
          AND s.city = ANY(%s)
        GROUP BY 1
        ORDER BY avg_rain_mm ASC
        """,
        (start_dt, end_dt, selected_types, selected_cities),
    )

    df_prox = run_query(
        """
        WITH prox AS (
            SELECT
                origin_store_key AS store_key,
                BOOL_OR(is_within_1_5km) AS has_nearby,
                COUNT(*) FILTER (WHERE is_within_1_5km) AS nearby_cnt,
                ROUND(MIN(distance_km), 2) AS nearest_km
            FROM dw.fact_store_distance
            GROUP BY origin_store_key
        ),
        rev AS (
            SELECT store_key, ROUND(AVG(net_revenue) / 1e6, 2) AS avg_daily_rev_juta
            FROM olap.mv_daily_store_sales m
            JOIN dw.dim_date d ON m.date_key = d.date_key
            WHERE d.full_date BETWEEN %s AND %s
            GROUP BY store_key
        )
        SELECT
            s.store_code,
            s.store_name,
            s.store_type,
            s.city,
            p.has_nearby,
            p.nearby_cnt,
            p.nearest_km,
            COALESCE(r.avg_daily_rev_juta, 0) AS avg_daily_rev_juta
        FROM dw.dim_store s
        JOIN prox p ON s.store_key = p.store_key
        LEFT JOIN rev r ON s.store_key = r.store_key
        WHERE s.is_current = TRUE
          AND s.store_type = ANY(%s)
          AND s.city = ANY(%s)
        """,
        (start_dt, end_dt, selected_types, selected_cities),
    )

    col_w1, col_w2 = st.columns(2)
    with col_w1:
        if not df_weather.empty:
            fig_w = px.bar(
                df_weather,
                x="rain_category",
                y="avg_rev_juta",
                text_auto=".2f",
                color="avg_rain_mm",
                title="Rata-rata Omzet Harian (Rp Juta) per Kategori Hujan",
                labels={"rain_category": "Kategori Cuaca", "avg_rev_juta": "Omzet Harian (Rp Juta)"},
            )
            st.plotly_chart(fig_w, use_container_width=True)
            st.caption(
                "📌 **Penjelasan Grafik:** Membandingkan rata-rata omzet harian gerai berdasarkan intensitas hujan "
                "dari data historis Open-Meteo. Hujan sedang hingga lebat (*Moderate/Heavy Rain*) menurunkan omzet harian "
                "sekitar 5%–6% dibanding hari cerah (*Clear*)."
            )

    with col_w2:
        if not df_prox.empty:
            df_prox["Status_Radius"] = df_prox["has_nearby"].map(
                {True: "Ada Tetangga <= 1.5 km", False: "Aman (> 1.5 km)"}
            )
            prox_sum = (
                df_prox.groupby("Status_Radius", as_index=False)
                .agg(Jumlah_Gerai=("store_code", "count"), Avg_Omzet_Juta=("avg_daily_rev_juta", "mean"))
            )
            fig_c = px.bar(
                prox_sum,
                x="Status_Radius",
                y="Avg_Omzet_Juta",
                color="Status_Radius",
                text_auto=".2f",
                title="Dampak Kanibalisasi: Rata-rata Omzet Harian Gerai",
                labels={"Avg_Omzet_Juta": "Omzet Harian (Rp Juta)"},
            )
            st.plotly_chart(fig_c, use_container_width=True)
            st.caption(
                "📌 **Penjelasan Grafik:** Membandingkan rata-rata omzet harian antara gerai yang memiliki gerai SFC lain "
                "dalam radius ≤ 1,5 km dengan gerai yang lokasinya terpisah > 1,5 km. Omzet yang lebih rendah pada kelompok "
                "≤ 1,5 km mengindikasikan adanya perebutan pangsa pasar antar gerai sendiri (*kanibalisasi*)."
            )

    if not df_prox.empty:
        st.subheader("Daftar Gerai Berisiko Kanibalisasi (Memiliki Tetangga <= 1,5 km)")
        risk_tbl = (
            df_prox[df_prox["has_nearby"]]
            [["store_code", "store_name", "store_type", "city", "nearest_km", "nearby_cnt", "avg_daily_rev_juta"]]
            .sort_values(["nearest_km", "avg_daily_rev_juta"], ascending=[True, True])
            .rename(columns={
                "store_code": "Kode Gerai",
                "store_name": "Nama Gerai",
                "store_type": "Tipe",
                "city": "Kota",
                "nearest_km": "Jarak Terdekat (km)",
                "nearby_cnt": "Jumlah Tetangga <= 1.5 km",
                "avg_daily_rev_juta": "Avg Omzet/Hari (Rp Juta)",
            })
        )
        st.dataframe(risk_tbl, use_container_width=True, hide_index=True)
        st.caption(
            "📌 **Penjelasan Tabel:** Daftar gerai yang berjarak ≤ 1,5 km dari gerai SFC lain (dihitung menggunakan rumus "
            "Haversine di `dw.fact_store_distance`), diurutkan dari jarak terdekat. Tabel ini dapat digunakan manajemen "
            "untuk mengevaluasi penentuan lokasi gerai baru agar tidak saling memakan omzet."
        )

# ============================================================
# TAB 5: AUDIT & KUALITAS DATA
# ============================================================
with tab5:
    st.subheader("Riwayat Eksekusi Pipeline ETL (`audit.etl_batch_log`)")
    df_batch = run_query(
        """
        SELECT batch_id, job_name, started_at, finished_at, status, rows_extracted, rows_loaded, rows_rejected
        FROM audit.etl_batch_log
        ORDER BY batch_id DESC
        """
    )
    st.dataframe(df_batch, use_container_width=True, hide_index=True)
    st.caption(
        "📌 **Penjelasan Tabel:** Mencatat setiap eksekusi pipeline ETL (waktu mulai/selesai, status, jumlah baris diekstrak, "
        "berhasil dimuat, dan ditolak) sebagai jejak audit tata kelola Data Warehouse."
    )

    st.subheader("Log Anomali Kualitas Data (`audit.etl_quality_log`)")
    df_qual = run_query(
        """
        SELECT batch_id, source_name, issue_category, issue_detail, affected_rows, financial_impact, recorded_at
        FROM audit.etl_quality_log
        ORDER BY quality_log_id DESC
        """
    )
    st.dataframe(df_qual, use_container_width=True, hide_index=True)
    st.caption(
        "📌 **Penjelasan Tabel:** Merangkum anomali data kotor yang ditemukan dan ditangani oleh proses ETL—meliputi "
        "transaksi duplikat (`DUPLICATE`), transaksi normal bernilai negatif (`NEGATIVE_NORMAL`), pembersihan format mata uang "
        "Excel (`FORMAT_CLEANED`), serta hari kosong (`MISSING_DAY`) beserta dampak finansialnya."
    )

    st.subheader("Deteksi Hari Kosong per Gerai (`olap.vw_daily_completeness`)")
    df_miss = run_query(
        """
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
        LIMIT 20
        """
    )
    st.dataframe(df_miss, use_container_width=True, hide_index=True)
    st.caption(
        "📌 **Penjelasan Tabel:** Mendeteksi gerai aktif yang memiliki hari tanpa satu pun transaksi tercatat di sistem POS "
        "(sesuai kebijakan: hari kosong dideteksi dan dilaporkan untuk evaluasi operasional, bukan diisi dengan angka buatan)."
    )