from dotenv import load_dotenv
load_dotenv()

from flask import Flask, request, jsonify, g
import os
import logging
import sqlite3
import json
import requests
import uuid
from datetime import datetime

# -------------------------
# CONFIG
# -------------------------
API_MODE = os.getenv("API_MODE", "sandbox")  # sandbox | live
SANDBOX_API_TOKEN = os.getenv("SANDBOX_API_TOKEN")
LIVE_API_TOKEN = os.getenv("LIVE_API_TOKEN")

if API_MODE == "live":
    API_TOKEN = LIVE_API_TOKEN
    PAWAPAY_URL = "https://api.pawapay.io/payouts"
else:
    API_TOKEN = SANDBOX_API_TOKEN
    PAWAPAY_URL = "https://api.sandbox.pawapay.io/payouts"

DATABASE = os.path.join(os.path.dirname(__file__), "transactions.db")

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# -------------------------
# DATABASE
# -------------------------
def init_db():
    db = sqlite3.connect(DATABASE)
    cur = db.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS payouts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        payoutId TEXT UNIQUE,
        status TEXT,
        amount REAL,
        currency TEXT,
        phoneNumber TEXT,
        provider TEXT,
        providerTransactionId TEXT,
        failureCode TEXT,
        failureMessage TEXT,
        metadata TEXT,
        received_at TEXT
    )
    """)
    db.commit()
    db.close()


with app.app_context():
    init_db()


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


# -------------------------
# ROUTES
# -------------------------
@app.route("/")
def home():
    return "PawaPay Payout Server ✅"


@app.route("/initiate-payout", methods=["POST"])
def initiate_payout():
    """App → Server → PawaPay"""
    try:
        data = request.json
        phone = data.get("phone")
        amount = data.get("amount")
        provider = data.get("provider", "MTN_MOMO_ZMB")
        currency = data.get("currency", "ZMW")

        if not phone or not amount:
            return jsonify({"error": "Missing phone or amount"}), 400

        payout_id = str(uuid.uuid4())

        payload = {
            "payoutId": payout_id,
            "recipient": {
                "type": "MMO",
                "accountDetails": {
                    "phoneNumber": phone,
                    "provider": provider
                }
            },
            "customerMessage": "Loan disbursement",
            "amount": str(amount),
            "currency": currency,
            "metadata": [
                {"fieldName": "orderId", "fieldValue": "ORD-" + payout_id},
                {"fieldName": "customerId", "fieldValue": phone, "isPII": True}
            ]
        }

        headers = {
            "Authorization": f"Bearer {API_TOKEN}",
            "Content-Type": "application/json"
        }

        resp = requests.post(PAWAPAY_URL, json=payload, headers=headers)
        result = resp.json()

        # Save to DB
        db = get_db()
        cur = db.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO payouts
            (payoutId, status, amount, currency, phoneNumber, provider,
             providerTransactionId, failureCode, failureMessage, metadata, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            payout_id,
            result.get("status", "PENDING"),
            float(amount),
            currency,
            phone,
            provider,
            None,
            None,
            None,
            json.dumps(payload.get("metadata")),
            datetime.utcnow().isoformat()
        ))
        db.commit()

        return jsonify({"payoutId": payout_id, **result}), 200

    except Exception as e:
        logger.exception("Error initiating payout")
        return jsonify({"error": "Internal server error"}), 500


@app.route('/callback/payout', methods=['POST'])
def payout_callback():
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No JSON data"}), 400

        payout_id = data.get("payoutId")
        status = data.get("status")
        amount = data.get("amount")
        currency = data.get("currency")
        recipient = data.get("recipient", {}).get("accountDetails", {})
        phone_number = recipient.get("phoneNumber")
        provider = recipient.get("provider")
        provider_txn = data.get("providerTransactionId")
        failure_reason = data.get("failureReason", {})
        failure_code = failure_reason.get("failureCode")
        failure_message = failure_reason.get("failureMessage")
        metadata = data.get("metadata")

        # 🔥 LOG FULL CALLBACK
        logger.info("=== PAYOUT CALLBACK RECEIVED ===")
        logger.info(f"PayoutId: {payout_id}")
        logger.info(f"Status: {status}")
        logger.info(f"Amount: {amount} {currency}")
        logger.info(f"Phone: {phone_number}, Provider: {provider}")
        logger.info(f"ProviderTxn: {provider_txn}")
        logger.info(f"Failure: {failure_code} - {failure_message}")
        logger.info(f"Metadata: {metadata}")
        logger.info("=========================")

        # Persist callback to DB
        db = get_db()
        cur = db.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO payouts 
            (payoutId, status, amount, currency, phoneNumber, provider, providerTransactionId, failureCode, failureMessage, metadata, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            payout_id,
            status,
            float(amount) if amount else None,
            currency,
            phone_number,
            provider,
            provider_txn,
            failure_code,
            failure_message,
            json.dumps(metadata) if metadata else None,
            datetime.utcnow().isoformat()
        ))
        db.commit()

        return jsonify({"received": True}), 200

    except Exception:
        logger.exception("Error handling payout callback")
        return jsonify({"error": "Internal server error"}), 500


@app.route('/payouts/<payout_id>', methods=['GET'])
def get_payout(payout_id):
    """Query payout transaction status"""
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM payouts WHERE payoutId = ?", (payout_id,))
    row = cur.fetchone()

    if not row:
        return jsonify({"error": "Payout not found"}), 404

    result = {k: row[k] for k in row.keys()}

    if result.get("metadata"):
        try:
            result["metadata"] = json.loads(result["metadata"])
        except Exception:
            pass

    return jsonify(result), 200


# -------------------------
# MAIN
# -------------------------
if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 5001))  # run on different port if testing locally
    app.run(host="0.0.0.0", port=port)
