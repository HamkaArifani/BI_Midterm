import io
import csv
from datetime import date
from dateutil.relativedelta import relativedelta

from db import (
    get_oltp_conn,
    get_dw_conn,
    start_batch,
    finish_batch,
    log_quality,
    log_reject,
)


def load_lookup_maps(dw_conn):
    with dw_conn.cursor() as cur:
        cur.execute("SELECT oltp_store_id, store_key FROM dw.dim_store WHERE is_current = TRUE")
        store_map = dict(cur.fetchall())

        cur.execute("SELECT oltp_item_id, product_key FROM dw.dim_product WHERE is_current = TRUE")
        product_map = dict(cur.fetchall())

        cur.execute(
            """
            SELECT order_type, online_platform, transaction_type, is_member_customer, transaction_key
            FROM dw.dim_transaction
            """
        )
        trx_map = {(r[0], r[1], r[2], bool(r[3])): r[4] for r in cur.fetchall()}

        cur.execute("SELECT date_key FROM dw.dim_date")
        valid_dates = {r[0] for r in cur.fetchall()}

    return store_map, product_map, trx_map, valid_dates


def find_duplicate_transactions(oltp_conn):
    print("[1/4] Mendeteksi duplikat transaction_number di OLTP...")
    with oltp_conn.cursor() as cur:
        cur.execute(
            """
            WITH ranked AS (
                SELECT
                    transaction_id,
                    total_amount,
                    ROW_NUMBER() OVER (PARTITION BY transaction_number ORDER BY transaction_id ASC) AS rn
                FROM transactions
            )
            SELECT transaction_id, COALESCE(total_amount, 0)
            FROM ranked
            WHERE rn > 1
            """
        )
        rows = cur.fetchall()
    dup_ids = {r[0] for r in rows}
    dup_impact = sum(abs(float(r[1])) for r in rows)
    print(f"      Ditemukan {len(dup_ids):,} transaksi duplikat (dampak finansial: Rp {dup_impact:,.0f})")
    return dup_ids, dup_impact


def main():
    oltp_conn = get_oltp_conn()
    dw_conn = get_dw_conn()
    batch_id = start_batch(dw_conn, "etl_facts_sales")

    total_extracted = 0
    total_loaded = 0
    total_rejected = 0
    neg_normal_trx = set()
    neg_normal_impact = 0.0

    try:
        store_map, product_map, trx_map, valid_dates = load_lookup_maps(dw_conn)
        dup_ids, dup_impact = find_duplicate_transactions(oltp_conn)

        if dup_ids:
            log_quality(
                dw_conn,
                batch_id,
                "oltp.transactions",
                "DUPLICATE",
                "Removed duplicate transaction_number records (kept earliest transaction_id)",
                len(dup_ids),
                round(dup_impact, 2),
            )

        print("[2/4] Membersihkan dw.fact_sales untuk full load...")
        with dw_conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE dw.fact_sales RESTART IDENTITY")
        dw_conn.commit()

        print("[3/4] Memuat fact_sales per bulan (Jan 2025 - Nov 2026)...")
        curr = date(2025, 1, 1)
        end_limit = date(2026, 12, 1)

        while curr < end_limit:
            nxt = curr + relativedelta(months=1)
            month_label = curr.strftime("%Y-%m")

            with oltp_conn.cursor(name=f"cur_{curr.strftime('%Y%m')}") as ocur:
                ocur.itersize = 50000
                ocur.execute(
                    """
                    SELECT
                        t.transaction_id,
                        t.transaction_number,
                        t.store_id,
                        t.customer_id,
                        t.transaction_time,
                        COALESCE(NULLIF(TRIM(t.order_type), ''), 'unknown') AS order_type,
                        COALESCE(NULLIF(TRIM(t.online_platform), ''), 'none') AS online_platform,
                        COALESCE(NULLIF(TRIM(t.transaction_type), ''), 'normal') AS transaction_type,
                        t.total_amount,
                        ti.transaction_item_id,
                        ti.item_id,
                        ti.quantity,
                        ti.unit_price,
                        ti.subtotal
                    FROM transactions t
                    LEFT JOIN transaction_items ti ON t.transaction_id = ti.transaction_id
                    WHERE t.transaction_time >= %s AND t.transaction_time < %s
                    ORDER BY t.transaction_id, ti.transaction_item_id
                    """,
                    (curr, nxt),
                )

                buf = io.StringIO()
                writer = csv.writer(buf)
                month_loaded = 0
                prev_trx_id = None

                for row in ocur:
                    total_extracted += 1
                    (
                        trx_id, trx_num, store_id, cust_id, trx_time,
                        order_type, platform, trx_type, total_amt,
                        item_row_id, item_id, qty, uprice, subtotal
                    ) = row

                    # Skip duplikat
                    if trx_id in dup_ids:
                        continue

                    # Reject header tanpa item detail
                    if item_row_id is None:
                        total_rejected += 1
                        log_reject(
                            dw_conn, batch_id, "oltp.transactions", trx_num,
                            "Transaction header without detail items",
                            {"transaction_id": trx_id, "store_id": store_id, "total_amount": float(total_amt or 0)},
                        )
                        continue

                    date_key = int(trx_time.strftime("%Y%m%d"))
                    store_key = store_map.get(store_id)
                    product_key = product_map.get(item_id)
                    trx_key = trx_map.get((order_type, platform, trx_type, cust_id is not None))

                    if date_key not in valid_dates or not store_key or not product_key or not trx_key:
                        total_rejected += 1
                        log_reject(
                            dw_conn, batch_id, "oltp.transaction_items", f"{trx_num}:{item_row_id}",
                            "Missing dimension key mapping",
                            {"date_key": date_key, "store_id": store_id, "item_id": item_id, "trx_type": trx_type},
                        )
                        continue

                    qty_val = int(qty)
                    uprice_val = float(uprice)
                    sub_val = float(subtotal)

                    # Aturan Kualitas #1: Normal bertipe negatif -> perbaiki jadi positif
                    if trx_type.lower() == "normal" and (float(total_amt or 0) < 0 or sub_val < 0 or qty_val < 0):
                        if trx_id not in neg_normal_trx:
                            neg_normal_trx.add(trx_id)
                            neg_normal_impact += abs(float(total_amt or 0))
                        qty_val = abs(qty_val)
                        uprice_val = abs(uprice_val)
                        sub_val = abs(sub_val)

                    txn_count = 1 if trx_id != prev_trx_id else 0
                    prev_trx_id = trx_id

                    writer.writerow([
                        date_key, store_key, product_key, trx_key,
                        trx_num, txn_count, qty_val, f"{uprice_val:.2f}", f"{sub_val:.2f}",
                    ])
                    month_loaded += 1

            if month_loaded > 0:
                buf.seek(0)
                with dw_conn.cursor() as dcur:
                    dcur.copy_expert(
                        """
                        COPY dw.fact_sales (
                            date_key, store_key, product_key, transaction_key,
                            transaction_number, txn_count, quantity, unit_price, subtotal
                        ) FROM STDIN WITH (FORMAT csv)
                        """,
                        buf,
                    )
                dw_conn.commit()
                total_loaded += month_loaded
                print(f"      {month_label}: {month_loaded:,} baris item dimuat")

            curr = nxt

        # Catat log kualitas untuk minus normal & reject
        if neg_normal_trx:
            log_quality(
                dw_conn,
                batch_id,
                "oltp.transactions",
                "NEGATIVE_NORMAL",
                "Corrected negative amounts on normal transactions (valid refunds preserved)",
                len(neg_normal_trx),
                round(neg_normal_impact, 2),
            )
        if total_rejected:
            log_quality(
                dw_conn,
                batch_id,
                "oltp.transactions",
                "REJECTED",
                "Rejected orphan headers or rows with invalid dimension keys (see audit.etl_reject)",
                total_rejected,
            )

        print("[4/4] Refresh olap.mv_daily_store_sales & deteksi hari kosong...")
        with dw_conn.cursor() as dcur:
            dcur.execute("REFRESH MATERIALIZED VIEW olap.mv_daily_store_sales")
            dcur.execute("SELECT COUNT(*) FROM olap.vw_daily_completeness WHERE is_missing_day = TRUE")
            missing_days = dcur.fetchone()[0]
        dw_conn.commit()

        if missing_days:
            log_quality(
                dw_conn,
                batch_id,
                "olap.vw_daily_completeness",
                "MISSING_DAY",
                "Detected active store-days with zero recorded transactions (not recovered)",
                missing_days,
            )

        finish_batch(
            dw_conn, batch_id, "SUCCESS",
            extracted=total_extracted, loaded=total_loaded, rejected=total_rejected,
        )
        print(
            f"\n=== ETL FACT_SALES SELESAI (batch_id={batch_id}) ===\n"
            f"Loaded items : {total_loaded:,}\n"
            f"Duplicates   : {len(dup_ids):,}\n"
            f"Neg. Normal  : {len(neg_normal_trx):,}\n"
            f"Rejected     : {total_rejected:,}\n"
            f"Missing Days : {missing_days:,}"
        )

    except Exception as e:
        dw_conn.rollback()
        finish_batch(dw_conn, batch_id, "FAILED", error_msg=str(e))
        raise
    finally:
        oltp_conn.close()
        dw_conn.close()


if __name__ == "__main__":
    main()