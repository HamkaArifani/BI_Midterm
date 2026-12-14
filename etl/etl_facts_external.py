import os
import re
import glob
import math
import time
from datetime import date
import pandas as pd
import requests
from psycopg2.extras import execute_values

from db import (
    SOURCE_DATA_DIR,
    get_dw_conn,
    start_batch,
    finish_batch,
    log_quality,
    log_reject,
)

# ============================================================
# HELPER FUNCTIONS (ENHANCED PARSING)
# ============================================================
ID_MONTHS = {
    "januari": "01", "jan": "01",
    "februari": "02", "feb": "02",
    "maret": "03", "mar": "03",
    "april": "04", "apr": "04",
    "mei": "05", "may": "05",
    "juni": "06", "jun": "06",
    "juli": "07", "jul": "07",
    "agustus": "08", "agu": "08", "aug": "08",
    "september": "09", "sep": "09",
    "oktober": "10", "okt": "10", "oct": "10",
    "november": "11", "nov": "11",
    "desember": "12", "des": "12", "dec": "12",
}


def parse_currency(val, allow_none=False):
    """Parse format Rp, titik/koma ribuan, serta singkatan jt/juta/rb/ribu/miliar."""
    if pd.isna(val):
        return None if allow_none else 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s == "-" or s.lower() == "nan":
        return None if allow_none else 0.0

    low = s.lower()
    multiplier = 1.0
    if re.search(r"\b(miliar|milyar)\b", low) or re.search(r"\d\s*m\b", low):
        multiplier = 1_000_000_000.0
    elif re.search(r"(juta|jt)\b", low):
        multiplier = 1_000_000.0
    elif re.search(r"(ribu|rb)\b", low):
        multiplier = 1_000.0

    s_clean = re.sub(r"(?i)(rp\.?|juta|jt|ribu|rb|miliar|milyar)", "", s).strip()
    if "." in s_clean and "," in s_clean:
        if s_clean.rfind(",") > s_clean.rfind("."):
            s_clean = s_clean.replace(".", "").replace(",", ".")
        else:
            s_clean = s_clean.replace(",", "")
    elif "." in s_clean:
        parts = s_clean.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            s_clean = s_clean.replace(".", "")
    elif "," in s_clean:
        parts = s_clean.split(",")
        if all(len(p) == 3 for p in parts[1:]):
            s_clean = s_clean.replace(",", "")
        else:
            s_clean = s_clean.replace(",", ".")

    s_clean = re.sub(r"[^\d.\-]", "", s_clean)
    if not s_clean:
        return None if allow_none else 0.0
    return float(s_clean) * multiplier


def parse_date_flexible(val):
    """Parse DD/MM/YYYY, YYYY-MM-DD, '14/ 01/ 2025', hingga '26 Des 25'."""
    if pd.isna(val):
        return None
    if isinstance(val, (pd.Timestamp, date)):
        return pd.to_datetime(val).date()
    s = re.sub(r"\s*/\s*", "/", str(val).strip())
    if not s or s.lower() == "nan":
        return None

    # Format: "26 Des 25" atau "4 Feb 2025"
    tokens = re.split(r"[\s\-/]+", s)
    if len(tokens) == 3 and tokens[1].lower() in ID_MONTHS:
        day_s = tokens[0].zfill(2)
        mon_s = ID_MONTHS[tokens[1].lower()]
        yr_s = f"20{tokens[2]}" if len(tokens[2]) == 2 else tokens[2]
        return pd.to_datetime(f"{yr_s}-{mon_s}-{day_s}").date()

    # Format ISO YYYY-MM-DD
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return pd.to_datetime(s[:10]).date()

    try:
        return pd.to_datetime(s, dayfirst=True).date()
    except Exception:
        return None


def map_commodity_name(raw_name):
    low = str(raw_name).lower()
    if "ayam" in low:
        return "Daging Ayam Ras"
    if "minyak" in low:
        return "Minyak Goreng"
    if "beras" in low:
        return "Beras"
    if "caba" in low or "cabe" in low:
        return "Cabai Rawit"
    return None


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def load_lookups(dw_conn):
    with dw_conn.cursor() as cur:
        cur.execute("SELECT LOWER(raw_alias), oltp_store_id FROM staging.ref_store_alias")
        alias_to_oltp = dict(cur.fetchall())

        cur.execute("SELECT oltp_store_id, store_key, store_type, city, latitude, longitude FROM dw.dim_store WHERE is_current = TRUE")
        store_rows = cur.fetchall()
        oltp_to_store = {r[0]: r[1] for r in store_rows}
        store_info = {r[1]: {"oltp_id": r[0], "type": r[2], "city": r[3], "lat": float(r[4]), "lon": float(r[5])} for r in store_rows}

        cur.execute("SELECT commodity_name, commodity_key FROM dw.dim_commodity")
        comm_map = dict(cur.fetchall())

        cur.execute("SELECT weather_code, weather_key FROM dw.dim_weather")
        weather_map = dict(cur.fetchall())

        cur.execute("SELECT date_key FROM dw.dim_date")
        valid_dates = {r[0] for r in cur.fetchall()}

    return alias_to_oltp, oltp_to_store, store_info, comm_map, weather_map, valid_dates


# ============================================================
# 0. PERBAIKI PARSING dim_contract (handle '200jt' & '26 Des 25')
# ============================================================
def refresh_dim_contract_clean(dw_conn, alias_to_oltp, oltp_to_store):
    fpath = os.path.join(SOURCE_DATA_DIR, "excel_sources", "kontrak_royalti_franchise.xlsx")
    df = pd.read_excel(fpath, sheet_name="Daftar_Kontrak")

    store_contract_map = {}  # store_key -> (contract_key, contract_date, franchise_fee)
    with dw_conn.cursor() as cur:
        for _, r in df.iterrows():
            cno = str(r["No Kontrak"]).strip()
            raw_store = str(r["Gerai Mitra"]).strip()
            cdt = parse_date_flexible(r["Tanggal Kontrak"])
            fee = round(parse_currency(r["Biaya Kemitraan"]), 2)
            raw_rate = str(r["Persentase Royalti"]).replace("%", "").replace(",", ".").strip()
            rate = float(re.sub(r"[^\d.]", "", raw_rate)) if raw_rate else 0.0
            if 0 < rate < 1:
                rate *= 100.0
            dur = int(re.search(r"\d+", str(r["Durasi Kontrak (Tahun)"])).group())

            cur.execute(
                """
                UPDATE dw.dim_contract
                SET contract_date = %s, franchise_fee = %s, royalty_rate_pct = %s, contract_duration_years = %s
                WHERE contract_number = %s
                RETURNING contract_key
                """,
                (cdt, fee, round(rate, 2), dur, cno),
            )
            res = cur.fetchone()
            if res:
                ckey = res[0]
                oltp_id = alias_to_oltp.get(raw_store.lower())
                if oltp_id and oltp_id in oltp_to_store:
                    store_contract_map[oltp_to_store[oltp_id]] = (ckey, cdt, fee)
    dw_conn.commit()
    print(f"[0/5] dw.dim_contract diperbarui (parsing '200jt' & tanggal 2-digit): {len(store_contract_map)} kontrak terpetakan")
    return store_contract_map


# ============================================================
# 1. FACT_STORE_FINANCE
# ============================================================
def load_fact_store_finance(dw_conn, batch_id, alias_to_oltp, oltp_to_store, store_info, store_contract_map, valid_dates):
    fin_path = os.path.join(SOURCE_DATA_DIR, "excel_sources", "laporan_keuangan_bulanan.xlsx")
    roy_path = os.path.join(SOURCE_DATA_DIR, "excel_sources", "kontrak_royalti_franchise.xlsx")

    df_fin = pd.read_excel(fin_path, sheet_name="Laporan_Keuangan")
    df_roy = pd.read_excel(roy_path, sheet_name="Pembayaran_Royalti")

    # Staging raw_royalty_payments & build lookup (store_key, year_month) -> (paid, status)
    raw_roy_rows = []
    roy_map = {}
    for _, r in df_roy.iterrows():
        raw_store = str(r["Gerai Mitra"]).strip()
        period = str(r["Periode"]).strip()[:7]
        raw_pdt = str(r["Tanggal Pembayaran"]).strip()
        raw_amt = str(r["Nominal Royalti"]).strip()
        status = str(r["Status"]).strip() if pd.notna(r["Status"]) else "Unknown"
        raw_roy_rows.append((raw_store, period, raw_pdt, raw_amt, status))

        oltp_id = alias_to_oltp.get(raw_store.lower())
        if oltp_id and oltp_id in oltp_to_store:
            skey = oltp_to_store[oltp_id]
            paid = round(parse_currency(r["Nominal Royalti"]), 2)
            roy_map[(skey, period)] = (paid, status)

    # Ambil OLTP revenue per (store_key, year_month) dari OLAP Materialized View
    with dw_conn.cursor() as cur:
        cur.execute(
            """
            SELECT m.store_key, d.year_month, SUM(m.net_revenue)
            FROM olap.mv_daily_store_sales m
            JOIN dw.dim_date d ON m.date_key = d.date_key
            GROUP BY m.store_key, d.year_month
            """
        )
        oltp_rev_map = {(r[0], r[1]): float(r[2]) for r in cur.fetchall()}

    raw_fin_rows = []
    fact_rows = []
    cleaned_fmt = 0
    rejected = 0
    fee_applied = set()

    df_fin = df_fin.sort_values(by="Periode", key=lambda s: s.astype(str).str.strip().str[:7])

    for _, r in df_fin.iterrows():
        raw_store = str(r["Kode / Nama Gerai"]).strip()
        period = str(r["Periode"]).strip()[:7]
        raw_recap = str(r["Tanggal Rekap"]).strip()
        raw_rev = str(r["Omzet Bulanan"]).strip()
        raw_ing = str(r["Biaya Bahan Baku"]).strip()
        raw_rent = str(r["Biaya Sewa"]).strip()
        raw_sal = str(r["Biaya Gaji"]).strip()
        raw_util = str(r["Biaya Utilitas"]).strip()
        raw_roy = str(r["Royalti Franchise"]).strip()

        raw_fin_rows.append((
            "laporan_keuangan_bulanan.xlsx", raw_store, period, raw_recap,
            raw_rev, raw_ing, raw_rent, raw_sal, raw_util, raw_roy,
        ))

        if any(re.search(r"(?i)rp|\.|,", x) for x in [raw_rev, raw_ing, raw_rent, raw_sal, raw_util, raw_roy]):
            cleaned_fmt += 1

        oltp_id = alias_to_oltp.get(raw_store.lower())
        if not oltp_id or oltp_id not in oltp_to_store:
            rejected += 1
            log_reject(dw_conn, batch_id, "raw_monthly_finance", f"{raw_store}:{period}", "Unmapped store alias", r.to_dict())
            continue

        skey = oltp_to_store[oltp_id]
        try:
            date_key = int(period.replace("-", "") + "01")
        except ValueError:
            rejected += 1
            continue
        if date_key not in valid_dates:
            rejected += 1
            continue

        oltp_rev = round(oltp_rev_map.get((skey, period), 0.0), 2)
        excel_rev = round(parse_currency(r["Omzet Bulanan"]), 2)
        variance = round(excel_rev - oltp_rev, 2)
        ing_cost = round(parse_currency(r["Biaya Bahan Baku"]), 2)
        rent_cost = round(parse_currency(r["Biaya Sewa"]), 2)
        sal_cost = round(parse_currency(r["Biaya Gaji"]), 2)
        util_cost = round(parse_currency(r["Biaya Utilitas"]), 2)
        roy_due = round(parse_currency(r["Royalti Franchise"]), 2)

        c_info = store_contract_map.get(skey)
        if c_info:
            ckey, cdt, cfee = c_info
            if skey not in fee_applied:
                fee_one_time = cfee
                fee_applied.add(skey)
            else:
                fee_one_time = 0.0
        else:
            ckey = 0
            fee_one_time = 0.0

        is_franchise = store_info[skey]["type"] == "Franchise"
        if (skey, period) in roy_map:
            roy_paid, roy_status = roy_map[(skey, period)]
        elif is_franchise and roy_due > 0:
            roy_paid, roy_status = 0.0, "Belum Bayar"
        else:
            roy_paid, roy_status = 0.0, "N/A"

        base_rev = oltp_rev if oltp_rev > 0 else excel_rev
        gross_profit = round(base_rev - ing_cost, 2)
        net_profit = round(gross_profit - rent_cost - sal_cost - util_cost - roy_due, 2)
        gross_margin = round((gross_profit / base_rev) * 100.0, 2) if base_rev > 0 else None
        net_margin = round((net_profit / base_rev) * 100.0, 2) if base_rev > 0 else None

        fact_rows.append((
            date_key, skey, ckey, oltp_rev, excel_rev, variance,
            ing_cost, rent_cost, sal_cost, util_cost,
            roy_due, roy_paid, roy_status, fee_one_time,
            gross_profit, net_profit, gross_margin, net_margin,
        ))

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.raw_monthly_finance")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_monthly_finance (
                source_file, raw_store_label, raw_period, raw_recap_date,
                raw_revenue, raw_ingredient_cost, raw_rent_cost, raw_salary_cost,
                raw_utility_cost, raw_royalty_cost
            ) VALUES %s
            """,
            raw_fin_rows,
        )
        cur.execute("TRUNCATE TABLE staging.raw_royalty_payments")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_royalty_payments (
                raw_store_label, raw_period, raw_payment_date, raw_royalty_amount, payment_status
            ) VALUES %s
            """,
            raw_roy_rows,
        )
        cur.execute("TRUNCATE TABLE dw.fact_store_finance RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO dw.fact_store_finance (
                date_key, store_key, contract_key,
                oltp_revenue, excel_reported_revenue, revenue_variance,
                ingredient_cost, rent_cost, salary_cost, utility_cost,
                royalty_due, royalty_paid, royalty_payment_status, franchise_fee_one_time,
                gross_profit, net_profit, gross_margin_pct, net_margin_pct
            ) VALUES %s
            ON CONFLICT (date_key, store_key) DO UPDATE SET
                oltp_revenue = EXCLUDED.oltp_revenue,
                excel_reported_revenue = EXCLUDED.excel_reported_revenue,
                revenue_variance = EXCLUDED.revenue_variance,
                royalty_paid = EXCLUDED.royalty_paid,
                royalty_payment_status = EXCLUDED.royalty_payment_status
            """,
            fact_rows,
        )
    dw_conn.commit()

    if cleaned_fmt:
        log_quality(
            dw_conn, batch_id, "excel_laporan_keuangan", "FORMAT_CLEANED",
            "Cleaned currency/date formatting and standardized store aliases in monthly finance",
            cleaned_fmt,
        )
    print(f"[1/5] dw.fact_store_finance: {len(fact_rows):,} baris dimuat (rejected={rejected})")
    return len(fact_rows), rejected


# ============================================================
# 2. FACT_STORE_INGREDIENT_PRICE (80 Excel files)
# ============================================================
def load_fact_store_ingredient_price(dw_conn, batch_id, alias_to_oltp, oltp_to_store, comm_map, valid_dates):
    ing_dir = os.path.join(SOURCE_DATA_DIR, "excel_sources", "harga_bahan_gerai")
    files = sorted(
        f for f in glob.glob(os.path.join(ing_dir, "*.xlsx"))
        if f.endswith(".xlsx") and not os.path.basename(f).startswith("~$")
    )

    raw_rows = []
    dedup_facts = {}  # (date_key, store_key, comm_key) -> price
    rejected = 0

    for fpath in files:
        fname = os.path.basename(fpath)
        df = pd.read_excel(fpath, sheet_name="Catatan_Bahan")
        for _, r in df.iterrows():
            raw_store = str(r["Gerai"]).strip()
            raw_dt = str(r["Tanggal"]).strip()
            raw_comm = str(r["Komoditas"]).strip()
            raw_price = str(r["Harga Beli"]).strip()

            raw_rows.append((fname, raw_store, raw_dt, raw_comm, raw_price))

            oltp_id = alias_to_oltp.get(raw_store.lower())
            std_comm = map_commodity_name(raw_comm)
            dt = parse_date_flexible(r["Tanggal"])
            price = parse_currency(r["Harga Beli"], allow_none=True)

            if not oltp_id or oltp_id not in oltp_to_store or not std_comm or not dt or price is None or price <= 0:
                rejected += 1
                continue

            date_key = int(dt.strftime("%Y%m%d"))
            if date_key not in valid_dates:
                rejected += 1
                continue

            skey = oltp_to_store[oltp_id]
            ckey = comm_map[std_comm]
            dedup_facts[(date_key, skey, ckey)] = round(price, 2)

    fact_rows = [(k[0], k[1], k[2], v) for k, v in dedup_facts.items()]

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.raw_store_ingredient_prices")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_store_ingredient_prices (
                source_file, raw_store_label, raw_record_date, raw_commodity_name, raw_purchase_price
            ) VALUES %s
            """,
            raw_rows,
            page_size=2000,
        )
        cur.execute("TRUNCATE TABLE dw.fact_store_ingredient_price RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO dw.fact_store_ingredient_price (date_key, store_key, commodity_key, purchase_price)
            VALUES %s
            """,
            fact_rows,
            page_size=2000,
        )
    dw_conn.commit()
    print(f"[2/5] dw.fact_store_ingredient_price: {len(fact_rows):,} baris dimuat dari {len(files)} file (rejected={rejected})")
    return len(fact_rows), rejected


# ============================================================
# 3. FACT_MARKET_PRICE (PIHPS Bank Indonesia - Unpivot)
# ============================================================
def load_fact_market_price(dw_conn, comm_map, valid_dates):
    pihps_dir = os.path.join(SOURCE_DATA_DIR, "excel_sources", "pihps")
    files = sorted(
        f for f in glob.glob(os.path.join(pihps_dir, "*.xlsx"))
        if f.endswith(".xlsx") and not os.path.basename(f).startswith("~$")
    )

    raw_rows = []
    dedup_facts = {}  # (date_key, comm_key) -> price

    for fpath in files:
        fname = os.path.basename(fpath)
        df = pd.read_excel(fpath)
        col_no = df.columns[0]
        col_comm = df.columns[1]
        date_cols = list(df.columns[2:])

        for _, r in df.iterrows():
            no_str = str(r[col_no]).strip() if pd.notna(r[col_no]) else ""
            # Hanya ambil baris induk komoditas (nomor Romawi: I, II, III, IV, dst.)
            if not re.fullmatch(r"[IVX]+", no_str.upper()):
                continue

            raw_comm = str(r[col_comm]).strip()
            std_comm = map_commodity_name(raw_comm)
            if not std_comm:
                continue
            ckey = comm_map[std_comm]

            for dcol in date_cols:
                dt = parse_date_flexible(dcol)
                if not dt:
                    continue
                date_key = int(dt.strftime("%Y%m%d"))
                if date_key not in valid_dates or date_key > 20261130:
                    continue

                raw_val = str(r[dcol]).strip()
                price = parse_currency(r[dcol], allow_none=True)
                raw_rows.append((fname, no_str, raw_comm, str(dcol).strip(), raw_val))
                if price is not None and price > 0:
                    dedup_facts[(date_key, ckey)] = round(price, 2)

    fact_rows = [(k[0], k[1], v) for k, v in dedup_facts.items()]

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.raw_pihps_prices")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_pihps_prices (source_file, row_no, raw_commodity_name, raw_date, raw_price)
            VALUES %s
            """,
            raw_rows,
            page_size=2000,
        )
        cur.execute("TRUNCATE TABLE dw.fact_market_price RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO dw.fact_market_price (date_key, commodity_key, market_price)
            VALUES %s
            """,
            fact_rows,
            page_size=2000,
        )
    dw_conn.commit()
    print(f"[3/5] dw.fact_market_price (PIHPS): {len(fact_rows):,} baris dimuat")
    return len(fact_rows)


# ============================================================
# 4. FACT_DAILY_WEATHER (Open-Meteo Historical API per Kota)
# ============================================================
def ensure_weather_key(dw_conn, weather_map, code):
    if code in weather_map:
        return weather_map[code]
    rain_cat = "Heavy Rain" if code >= 65 else ("Moderate Rain" if code >= 55 else ("Light Rain" if code >= 51 else "Cloudy"))
    with dw_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO dw.dim_weather (weather_code, weather_description, rain_category)
            VALUES (%s, %s, %s)
            ON CONFLICT (weather_code) DO UPDATE SET weather_code = EXCLUDED.weather_code
            RETURNING weather_key
            """,
            (code, f"WMO Code {code}", rain_cat),
        )
        wkey = cur.fetchone()[0]
    dw_conn.commit()
    weather_map[code] = wkey
    return wkey


def load_fact_daily_weather(dw_conn, store_info, weather_map, valid_dates):
    # Kelompokkan gerai per kota -> cukup ~9 panggilan API Open-Meteo
    cities = {}
    for skey, info in store_info.items():
        cities.setdefault(info["city"], []).append((skey, info["lat"], info["lon"]))

    fact_rows = []
    for city, members in sorted(cities.items()):
        avg_lat = sum(m[1] for m in members) / len(members)
        avg_lon = sum(m[2] for m in members) / len(members)
        url = (
            "https://archive-api.open-meteo.com/v1/archive"
            f"?latitude={avg_lat:.4f}&longitude={avg_lon:.4f}"
            "&start_date=2025-01-01&end_date=2026-11-30"
            "&daily=weather_code,precipitation_sum,temperature_2m_mean"
            "&timezone=Asia%2FJakarta"
        )
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        daily = resp.json().get("daily", {})

        times = daily.get("time", [])
        codes = daily.get("weather_code", [])
        precs = daily.get("precipitation_sum", [])
        temps = daily.get("temperature_2m_mean", [])

        for t_str, w_code, prec, temp in zip(times, codes, precs, temps):
            date_key = int(t_str.replace("-", ""))
            if date_key not in valid_dates:
                continue
            code_int = int(w_code) if w_code is not None else 0
            wkey = ensure_weather_key(dw_conn, weather_map, code_int)
            prec_val = round(float(prec), 2) if prec is not None else 0.0
            temp_val = round(float(temp), 2) if temp is not None else None

            for skey, _, _ in members:
                fact_rows.append((date_key, skey, wkey, prec_val, temp_val))

        print(f"      [Open-Meteo] {city}: {len(times)} hari x {len(members)} gerai")
        time.sleep(0.3)

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE dw.fact_daily_weather RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO dw.fact_daily_weather (date_key, store_key, weather_key, precipitation_mm, mean_temp_c)
            VALUES %s
            """,
            fact_rows,
            page_size=5000,
        )
    dw_conn.commit()
    print(f"[4/5] dw.fact_daily_weather: {len(fact_rows):,} baris dimuat")
    return len(fact_rows)


# ============================================================
# 5. FACT_STORE_DISTANCE (Static Snapshot - Haversine)
# ============================================================
def load_fact_store_distance(dw_conn, store_info):
    skeys = sorted(store_info.keys())
    rows = []
    within_count = 0
    for s1 in skeys:
        lat1, lon1 = store_info[s1]["lat"], store_info[s1]["lon"]
        for s2 in skeys:
            if s1 == s2:
                continue
            lat2, lon2 = store_info[s2]["lat"], store_info[s2]["lon"]
            dist = round(haversine_km(lat1, lon1, lat2, lon2), 3)
            within = dist <= 1.5
            if within:
                within_count += 1
            rows.append((s1, s2, dist, within))

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE dw.fact_store_distance RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO dw.fact_store_distance (origin_store_key, target_store_key, distance_km, is_within_1_5km)
            VALUES %s
            """,
            rows,
            page_size=2000,
        )
    dw_conn.commit()
    print(f"[5/5] dw.fact_store_distance: {len(rows):,} pasangan gerai dimuat ({within_count // 2} pasang unik <= 1,5 km)")
    return len(rows)


# ============================================================
# MAIN
# ============================================================
def main():
    dw_conn = get_dw_conn()
    batch_id = start_batch(dw_conn, "etl_facts_external")
    total_loaded = 0
    total_rejected = 0

    try:
        alias_to_oltp, oltp_to_store, store_info, comm_map, weather_map, valid_dates = load_lookups(dw_conn)
        store_contract_map = refresh_dim_contract_clean(dw_conn, alias_to_oltp, oltp_to_store)

        n1, r1 = load_fact_store_finance(dw_conn, batch_id, alias_to_oltp, oltp_to_store, store_info, store_contract_map, valid_dates)
        n2, r2 = load_fact_store_ingredient_price(dw_conn, batch_id, alias_to_oltp, oltp_to_store, comm_map, valid_dates)
        n3 = load_fact_market_price(dw_conn, comm_map, valid_dates)
        n4 = load_fact_daily_weather(dw_conn, store_info, weather_map, valid_dates)
        n5 = load_fact_store_distance(dw_conn, store_info)

        total_loaded = n1 + n2 + n3 + n4 + n5
        total_rejected = r1 + r2

        finish_batch(dw_conn, batch_id, "SUCCESS", extracted=total_loaded + total_rejected, loaded=total_loaded, rejected=total_rejected)
        print(f"\n=== ETL FACTS EXTERNAL SELESAI (batch_id={batch_id}, total_loaded={total_loaded:,}, rejected={total_rejected}) ===")
    except Exception as e:
        dw_conn.rollback()
        finish_batch(dw_conn, batch_id, "FAILED", error_msg=str(e))
        raise
    finally:
        dw_conn.close()


if __name__ == "__main__":
    main()