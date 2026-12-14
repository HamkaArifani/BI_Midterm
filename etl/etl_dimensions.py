import os
import re
import glob
from datetime import date, timedelta
import pandas as pd
import requests
from psycopg2.extras import execute_values

from db import (
    SOURCE_DATA_DIR,
    get_oltp_conn,
    get_dw_conn,
    start_batch,
    finish_batch,
    log_quality,
    log_reject,
)

# ============================================================
# HELPER FUNCTIONS (CLEANING & PARSING)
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


def parse_currency(val):
    """Bersihkan format Rp, titik ribuan, koma desimal, spasi."""
    if pd.isna(val):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    s = re.sub(r"(?i)rp\.?", "", s).strip()
    if not s or s == "-":
        return 0.0
    # Jika format Indonesia: 6.500.000 atau 6.500.000,00
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "." in s:
        parts = s.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            s = s.replace(".", "")
    elif "," in s:
        parts = s.split(",")
        if all(len(p) == 3 for p in parts[1:]):
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    s = re.sub(r"[^\d.\-]", "", s)
    return float(s) if s else 0.0


def parse_percentage(val):
    if pd.isna(val):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) * 100.0 if 0 < float(val) < 1 else float(val)
    s = str(val).replace("%", "").replace(",", ".").strip()
    num = float(re.sub(r"[^\d.\-]", "", s)) if s else 0.0
    return num * 100.0 if 0 < num < 1 else num


def parse_date_flexible(val):
    if pd.isna(val):
        return None
    if isinstance(val, (pd.Timestamp, date)):
        return pd.to_datetime(val).date()
    s = str(val).strip()
    if not s:
        return None
    # Ganti nama bulan Indonesia -> angka
    tokens = re.split(r"[\s\-/]+", s)
    if len(tokens) == 3 and tokens[1].lower() in ID_MONTHS:
        d_str = f"{tokens[2]}-{ID_MONTHS[tokens[1].lower()]}-{tokens[0].zfill(2)}"
        return pd.to_datetime(d_str).date()
    try:
        return pd.to_datetime(s, dayfirst=True).date()
    except Exception:
        return pd.to_datetime(s).date()


def find_col(df, keywords):
    for col in df.columns:
        low = str(col).lower()
        if all(k in low for k in keywords):
            return col
    return None


def fetch_indonesian_holidays(years=(2025, 2026)):
    """Tarik libur nasional & cuti bersama dari API Opica / fallback."""
    holidays = {}
    endpoints = [
        "https://api-harilibur.vercel.app/api?year={year}",
        "https://dayoffapi.vercel.app/api?year={year}",
    ]
    for year in years:
        fetched = False
        for tmpl in endpoints:
            try:
                resp = requests.get(tmpl.format(year=year), timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    for item in data:
                        raw_dt = item.get("holiday_date") or item.get("tanggal")
                        name = item.get("holiday_name") or item.get("keterangan") or "Holiday"
                        is_nat = item.get("is_national_holiday")
                        if is_nat is None:
                            is_nat = not item.get("is_cuti", False)
                        dt = pd.to_datetime(raw_dt).date()
                        h_type = "Collective Leave" if ("cuti bersama" in name.lower() or not is_nat) else "National Holiday"
                        holidays[dt] = (h_type, name[:150])
                    fetched = True
                    print(f"  [API] Berhasil tarik {len([d for d in holidays if d.year == year])} hari libur tahun {year}")
                    break
            except Exception:
                continue
        if not fetched:
            print(f"  [WARN] API libur tahun {year} tidak terjangkau, pakai fallback kalender.")
    return holidays


# ============================================================
# 1. STAGING: ref_store_alias
# ============================================================
def load_ref_store_alias(dw_conn):
    meta_path = os.path.join(SOURCE_DATA_DIR, "ground_truth", "stores_metadata.csv")
    meta = pd.read_csv(meta_path)

    rows = []
    seen = set()
    for _, r in meta.iterrows():
        sid = int(r["store_id"])
        code = str(r["canonical_code"]).strip()
        name = str(r["store_name"]).strip()
        for col in ["canonical_code", "store_name", "alias_1", "alias_2"]:
            val = r.get(col)
            if pd.notna(val):
                alias = str(val).strip()
                if alias and alias.lower() not in seen:
                    seen.add(alias.lower())
                    rows.append((sid, code, name, alias))

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.ref_store_alias RESTART IDENTITY")
        execute_values(
            cur,
            """
            INSERT INTO staging.ref_store_alias (oltp_store_id, canonical_code, canonical_name, raw_alias)
            VALUES %s
            """,
            rows,
        )
    dw_conn.commit()
    print(f"[OK] staging.ref_store_alias: {len(rows)} alias dimuat")
    return {r[3].lower(): (r[0], r[1], r[2]) for r in rows}


# ============================================================
# 2. DIM_DATE (SCD Type 0)
# ============================================================
def load_dim_date(dw_conn):
    holidays = fetch_indonesian_holidays((2025, 2026))
    start_dt, end_dt = date(2025, 1, 1), date(2026, 12, 31)
    rows = []
    curr = start_dt
    while curr <= end_dt:
        date_key = int(curr.strftime("%Y%m%d"))
        dow = curr.isoweekday()
        h_info = holidays.get(curr)
        is_hol = h_info is not None
        h_type = h_info[0] if is_hol else "None"
        h_name = h_info[1] if is_hol else None
        rows.append((
            date_key,
            curr,
            curr.day,
            dow,
            curr.strftime("%A"),
            int(curr.isocalendar()[1]),
            curr.month,
            curr.strftime("%B"),
            curr.strftime("%Y-%m"),
            (curr.month - 1) // 3 + 1,
            curr.year,
            dow >= 6,
            is_hol,
            h_type,
            h_name,
        ))
        curr += timedelta(days=1)

    with dw_conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dw.dim_date (
                date_key, full_date, day, day_of_week, day_name, week_of_year,
                month, month_name, year_month, quarter, year,
                is_weekend, is_holiday, holiday_type, holiday_name
            ) VALUES %s
            ON CONFLICT (date_key) DO UPDATE SET
                is_holiday = EXCLUDED.is_holiday,
                holiday_type = EXCLUDED.holiday_type,
                holiday_name = EXCLUDED.holiday_name
            """,
            rows,
        )
    dw_conn.commit()
    print(f"[OK] dw.dim_date: {len(rows)} hari (2025-2026) dimuat")
    return len(rows)


# ============================================================
# 3. DIM_STORE (SCD Type 2: OLTP stores + 18 Excel detail_gerai)
# ============================================================
def load_dim_store(oltp_conn, dw_conn, alias_map, batch_id):
    detail_dir = os.path.join(SOURCE_DATA_DIR, "excel_sources", "detail_gerai")
    files = sorted(
        f for f in glob.glob(os.path.join(detail_dir, "*.xlsx"))
        if f.endswith(".xlsx") and not os.path.basename(f).startswith("~$")
    )

    raw_rows = []
    excel_by_store_id = {}
    format_cleaned = 0

    for fpath in files:
        fname = os.path.basename(fpath)
        df = pd.read_excel(fpath)
        for _, r in df.iterrows():
            raw_label = str(r.get("Kode / Nama Gerai", "")).strip()
            raw_type = str(r.get("Tipe", "")).strip()
            prov = str(r.get("Provinsi", "")).strip()
            city = str(r.get("Kota/Kabupaten", "")).strip()
            addr = str(r.get("Alamat Lengkap", "")).strip() if pd.notna(r.get("Alamat Lengkap")) else None
            lat = float(r["Latitude"]) if pd.notna(r.get("Latitude")) else None
            lon = float(r["Longitude"]) if pd.notna(r.get("Longitude")) else None
            raw_open = str(r.get("Tanggal Buka", "")).strip()
            raw_rent = str(r.get("Harga Sewa / Bulan", "")).strip()

            raw_rows.append((fname, raw_label, raw_type, prov, city, addr, lat, lon, raw_open, raw_rent))

            if re.search(r"(?i)rp|\.", raw_rent):
                format_cleaned += 1

            mapped = alias_map.get(raw_label.lower())
            if not mapped:
                log_reject(dw_conn, batch_id, "raw_store_detail", raw_label, "Unmapped store alias", r.to_dict())
                continue

            oltp_id, code, canonical_name = mapped
            std_type = "Company" if "perusahaan" in raw_type.lower() or "company" in raw_type.lower() else "Franchise"
            excel_by_store_id[oltp_id] = {
                "store_code": code,
                "store_name": canonical_name,
                "store_type": std_type,
                "province": prov,
                "city": city,
                "address": addr,
                "latitude": lat,
                "longitude": lon,
                "open_date": parse_date_flexible(r.get("Tanggal Buka")),
                "monthly_rent": parse_currency(r.get("Harga Sewa / Bulan")),
            }

    # Simpan raw ke staging
    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.raw_store_detail")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_store_detail (
                source_file, raw_store_label, store_type, province, city,
                address, latitude, longitude, raw_open_date, raw_monthly_rent
            ) VALUES %s
            """,
            raw_rows,
        )
    dw_conn.commit()

    if format_cleaned:
        log_quality(
            dw_conn, batch_id, "excel_detail_gerai", "FORMAT_CLEANED",
            "Cleaned currency formatting (Rp / thousand separators) in monthly rent",
            format_cleaned,
        )

    # Tarik master stores dari OLTP & terapkan SCD Type 2
    with oltp_conn.cursor() as cur:
        cur.execute("SELECT store_id, store_name, city, open_date, is_active FROM stores ORDER BY store_id")
        oltp_stores = cur.fetchall()

    inserted, updated = 0, 0
    with dw_conn.cursor() as cur:
        for sid, sname, scity, sopen, sactive in oltp_stores:
            ext = excel_by_store_id.get(sid, {})
            code = ext.get("store_code", f"SFC-{sid:03d}")
            name = ext.get("store_name", sname)
            stype = ext.get("store_type", "Company")
            prov = ext.get("province", "Unknown")
            city = ext.get("city", scity)
            addr = ext.get("address")
            lat = ext.get("latitude")
            lon = ext.get("longitude")
            open_dt = sopen or ext.get("open_date")
            rent = round(ext.get("monthly_rent", 0.0), 2)

            cur.execute(
                """
                SELECT store_key, store_name, store_type, address, monthly_rent, is_active
                FROM dw.dim_store
                WHERE oltp_store_id = %s AND is_current = TRUE
                """,
                (sid,),
            )
            existing = cur.fetchone()
            if existing is None:
                cur.execute(
                    """
                    INSERT INTO dw.dim_store (
                        oltp_store_id, store_code, store_name, store_type, province, city,
                        address, latitude, longitude, open_date, monthly_rent, is_active,
                        effective_date, end_date, is_current
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'9999-12-31',TRUE)
                    """,
                    (sid, code, name, stype, prov, city, addr, lat, lon, open_dt, rent, sactive, open_dt),
                )
                inserted += 1
            else:
                ekey, ename, etype, eaddr, erent, eactive = existing
                changed = (
                    ename != name
                    or etype != stype
                    or (eaddr or "") != (addr or "")
                    or float(erent or 0) != float(rent)
                    or bool(eactive) != bool(sactive)
                )
                if changed:
                    cur.execute(
                        "UPDATE dw.dim_store SET end_date = CURRENT_DATE - 1, is_current = FALSE WHERE store_key = %s",
                        (ekey,),
                    )
                    cur.execute(
                        """
                        INSERT INTO dw.dim_store (
                            oltp_store_id, store_code, store_name, store_type, province, city,
                            address, latitude, longitude, open_date, monthly_rent, is_active,
                            effective_date, end_date, is_current
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_DATE,'9999-12-31',TRUE)
                        """,
                        (sid, code, name, stype, prov, city, addr, lat, lon, open_dt, rent, sactive),
                    )
                    updated += 1
    dw_conn.commit()
    print(f"[OK] dw.dim_store (SCD2): {inserted} inserted, {updated} new versions (from {len(files)} Excel + OLTP)")
    return inserted + updated


# ============================================================
# 4. DIM_PRODUCT (SCD Type 2: OLTP items)
# ============================================================
def load_dim_product(oltp_conn, dw_conn):
    with oltp_conn.cursor() as cur:
        cur.execute("SELECT item_id, item_name, category, price, is_available FROM items ORDER BY item_id")
        items = cur.fetchall()

    inserted, updated = 0, 0
    with dw_conn.cursor() as cur:
        for iid, iname, icat, iprice, iavail in items:
            cur.execute(
                """
                SELECT product_key, product_name, product_category, standard_price, is_available
                FROM dw.dim_product
                WHERE oltp_item_id = %s AND is_current = TRUE
                """,
                (iid,),
            )
            existing = cur.fetchone()
            if existing is None:
                cur.execute(
                    """
                    INSERT INTO dw.dim_product (
                        oltp_item_id, product_name, product_category, standard_price, is_available,
                        effective_date, end_date, is_current
                    ) VALUES (%s,%s,%s,%s,%s,'2025-01-01','9999-12-31',TRUE)
                    """,
                    (iid, iname, icat, iprice, iavail),
                )
                inserted += 1
            else:
                pkey, pname, pcat, pprice, pavail = existing
                if (pname != iname or pcat != icat or float(pprice) != float(iprice) or bool(pavail) != bool(iavail)):
                    cur.execute(
                        "UPDATE dw.dim_product SET end_date = CURRENT_DATE - 1, is_current = FALSE WHERE product_key = %s",
                        (pkey,),
                    )
                    cur.execute(
                        """
                        INSERT INTO dw.dim_product (
                            oltp_item_id, product_name, product_category, standard_price, is_available,
                            effective_date, end_date, is_current
                        ) VALUES (%s,%s,%s,%s,%s,CURRENT_DATE,'9999-12-31',TRUE)
                        """,
                        (iid, iname, icat, iprice, iavail),
                    )
                    updated += 1
    dw_conn.commit()
    print(f"[OK] dw.dim_product (SCD2): {inserted} inserted, {updated} new versions")
    return inserted + updated


# ============================================================
# 5. DIM_TRANSACTION (Junk Dimension: OLTP transactions)
# ============================================================
def load_dim_transaction(oltp_conn, dw_conn):
    with oltp_conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT
                COALESCE(NULLIF(TRIM(order_type), ''), 'unknown') AS order_type,
                COALESCE(NULLIF(TRIM(online_platform), ''), 'none') AS online_platform,
                COALESCE(NULLIF(TRIM(transaction_type), ''), 'normal') AS transaction_type,
                (customer_id IS NOT NULL) AS is_member_customer
            FROM transactions
            ORDER BY 1, 2, 3, 4
            """
        )
        combos = cur.fetchall()

    with dw_conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dw.dim_transaction (order_type, online_platform, transaction_type, is_member_customer)
            VALUES %s
            ON CONFLICT (order_type, online_platform, transaction_type, is_member_customer) DO NOTHING
            """,
            combos,
        )
    dw_conn.commit()
    print(f"[OK] dw.dim_transaction (Junk): {len(combos)} kombinasi dimuat")
    return len(combos)


# ============================================================
# 6. DIM_COMMODITY (SCD Type 1)
# ============================================================
def load_dim_commodity(dw_conn):
    commodities = [
        ("Daging Ayam Ras", "kg", "Protein"),
        ("Minyak Goreng", "liter", "Cooking Oil"),
        ("Beras", "kg", "Staple"),
        ("Cabai Rawit", "kg", "Spice"),
    ]
    with dw_conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dw.dim_commodity (commodity_name, unit, commodity_category)
            VALUES %s
            ON CONFLICT (commodity_name) DO UPDATE SET
                unit = EXCLUDED.unit,
                commodity_category = EXCLUDED.commodity_category
            """,
            commodities,
        )
    dw_conn.commit()
    print(f"[OK] dw.dim_commodity: {len(commodities)} komoditas dimuat")
    return len(commodities)


# ============================================================
# 7. DIM_CONTRACT (SCD Type 1: kontrak_royalti_franchise.xlsx)
# ============================================================
def load_dim_contract(dw_conn):
    fpath = os.path.join(SOURCE_DATA_DIR, "excel_sources", "kontrak_royalti_franchise.xlsx")
    xl = pd.ExcelFile(fpath)
    sheet = next((s for s in xl.sheet_names if "kontrak" in s.lower()), xl.sheet_names[0])
    df = pd.read_excel(fpath, sheet_name=sheet)

    col_no = find_col(df, ["kontrak"]) if find_col(df, ["no"]) is None else find_col(df, ["no", "kontrak"])
    if col_no is None:
        col_no = df.columns[0]
    col_store = find_col(df, ["gerai"]) or find_col(df, ["mitra"]) or df.columns[1]
    col_date = find_col(df, ["tanggal"]) or find_col(df, ["tgl"]) or df.columns[2]
    col_fee = find_col(df, ["biaya"]) or find_col(df, ["fee"]) or df.columns[3]
    col_rate = find_col(df, ["royalti"]) or find_col(df, ["persen"]) or df.columns[4]
    col_dur = find_col(df, ["durasi"]) or find_col(df, ["lama"]) or find_col(df, ["tahun"]) or df.columns[5]

    raw_rows, dw_rows = [], []
    for _, r in df.iterrows():
        cno = str(r[col_no]).strip()
        if not cno or cno.lower() == "nan":
            continue
        raw_store = str(r[col_store]).strip()
        raw_dt = str(r[col_date]).strip()
        raw_fee = str(r[col_fee]).strip()
        raw_rate = str(r[col_rate]).strip()
        dur_match = re.search(r"\d+", str(r[col_dur]))
        dur = int(dur_match.group()) if dur_match else 0

        raw_rows.append((cno, raw_store, raw_dt, raw_fee, raw_rate, dur))
        dw_rows.append((
            cno,
            parse_date_flexible(r[col_date]),
            round(parse_currency(r[col_fee]), 2),
            round(parse_percentage(r[col_rate]), 2),
            dur,
        ))

    with dw_conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE staging.raw_franchise_contracts")
        execute_values(
            cur,
            """
            INSERT INTO staging.raw_franchise_contracts (
                contract_number, raw_store_label, raw_contract_date,
                raw_franchise_fee, raw_royalty_rate, contract_duration_years
            ) VALUES %s
            """,
            raw_rows,
        )
        execute_values(
            cur,
            """
            INSERT INTO dw.dim_contract (
                contract_number, contract_date, franchise_fee, royalty_rate_pct, contract_duration_years
            ) VALUES %s
            ON CONFLICT (contract_number) DO UPDATE SET
                contract_date = EXCLUDED.contract_date,
                franchise_fee = EXCLUDED.franchise_fee,
                royalty_rate_pct = EXCLUDED.royalty_rate_pct,
                contract_duration_years = EXCLUDED.contract_duration_years
            """,
            dw_rows,
        )
    dw_conn.commit()
    print(f"[OK] dw.dim_contract (SCD1): {len(dw_rows)} kontrak mitra dimuat (+1 default NON-FRANCHISE)")
    return len(dw_rows)


# ============================================================
# 8. DIM_WEATHER (SCD Type 0: WMO Codes)
# ============================================================
def load_dim_weather(dw_conn):
    wmo_codes = [
        (0, "Clear sky", "Clear"),
        (1, "Mainly clear", "Clear"),
        (2, "Partly cloudy", "Cloudy"),
        (3, "Overcast", "Cloudy"),
        (45, "Fog", "Cloudy"),
        (48, "Depositing rime fog", "Cloudy"),
        (51, "Light drizzle", "Light Rain"),
        (53, "Moderate drizzle", "Light Rain"),
        (55, "Dense drizzle", "Moderate Rain"),
        (61, "Slight rain", "Light Rain"),
        (63, "Moderate rain", "Moderate Rain"),
        (65, "Heavy rain", "Heavy Rain"),
        (80, "Slight rain showers", "Light Rain"),
        (81, "Moderate rain showers", "Moderate Rain"),
        (82, "Violent rain showers", "Heavy Rain"),
        (95, "Thunderstorm", "Heavy Rain"),
        (96, "Thunderstorm with slight hail", "Heavy Rain"),
        (99, "Thunderstorm with heavy hail", "Heavy Rain"),
    ]
    with dw_conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dw.dim_weather (weather_code, weather_description, rain_category)
            VALUES %s
            ON CONFLICT (weather_code) DO UPDATE SET
                weather_description = EXCLUDED.weather_description,
                rain_category = EXCLUDED.rain_category
            """,
            wmo_codes,
        )
    dw_conn.commit()
    print(f"[OK] dw.dim_weather: {len(wmo_codes)} kode WMO dimuat")
    return len(wmo_codes)


# ============================================================
# MAIN
# ============================================================
def main():
    oltp_conn = get_oltp_conn()
    dw_conn = get_dw_conn()
    batch_id = start_batch(dw_conn, "etl_dimensions")
    total_loaded = 0
    try:
        alias_map = load_ref_store_alias(dw_conn)
        total_loaded += load_dim_date(dw_conn)
        total_loaded += load_dim_store(oltp_conn, dw_conn, alias_map, batch_id)
        total_loaded += load_dim_product(oltp_conn, dw_conn)
        total_loaded += load_dim_transaction(oltp_conn, dw_conn)
        total_loaded += load_dim_commodity(dw_conn)
        total_loaded += load_dim_contract(dw_conn)
        total_loaded += load_dim_weather(dw_conn)

        finish_batch(dw_conn, batch_id, "SUCCESS", extracted=total_loaded, loaded=total_loaded, rejected=0)
        print(f"\n=== ETL DIMENSI SELESAI (batch_id={batch_id}, total={total_loaded}) ===")
    except Exception as e:
        dw_conn.rollback()
        finish_batch(dw_conn, batch_id, "FAILED", error_msg=str(e))
        raise
    finally:
        oltp_conn.close()
        dw_conn.close()


if __name__ == "__main__":
    main()