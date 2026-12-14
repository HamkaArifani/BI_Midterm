import os
import json
import psycopg2
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

SOURCE_DATA_DIR = os.getenv("SOURCE_DATA_DIR", "/home/hamkaarif/sfc-pos/output")


def get_oltp_conn():
    return psycopg2.connect(
        host=os.getenv("OLTP_HOST", "localhost"),
        port=int(os.getenv("OLTP_PORT", 5432)),
        dbname=os.getenv("OLTP_DB", "sfc_pos"),
        user=os.getenv("OLTP_USER", "etl_reader"),
        password=os.getenv("OLTP_PASS", ""),
    )


def get_dw_conn():
    return psycopg2.connect(
        host=os.getenv("DW_HOST", "localhost"),
        port=int(os.getenv("DW_PORT", 5433)),
        dbname=os.getenv("DW_DB", "sfc_dw"),
        user=os.getenv("DW_USER", "dw_admin"),
        password=os.getenv("DW_PASS", ""),
    )


def start_batch(conn, job_name: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO audit.etl_batch_log (job_name, status) VALUES (%s, 'RUNNING') RETURNING batch_id",
            (job_name,),
        )
        batch_id = cur.fetchone()[0]
    conn.commit()
    return batch_id


def finish_batch(conn, batch_id: int, status: str, extracted=0, loaded=0, rejected=0, error_msg=None):
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE audit.etl_batch_log
            SET finished_at = CURRENT_TIMESTAMP,
                status = %s,
                rows_extracted = %s,
                rows_loaded = %s,
                rows_rejected = %s,
                error_message = %s
            WHERE batch_id = %s
            """,
            (status, extracted, loaded, rejected, error_msg, batch_id),
        )
    conn.commit()


def log_quality(conn, batch_id: int, source_name: str, category: str, detail: str, affected_rows: int, financial_impact=None):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO audit.etl_quality_log
                (batch_id, source_name, issue_category, issue_detail, affected_rows, financial_impact)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (batch_id, source_name, category, detail, affected_rows, financial_impact),
        )
    conn.commit()


def log_reject(conn, batch_id: int, source_table: str, source_key: str, reason: str, payload: dict):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO audit.etl_reject
                (batch_id, source_table, source_key, reject_reason, raw_payload)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (batch_id, source_table, str(source_key), reason, json.dumps(payload, default=str)),
        )
