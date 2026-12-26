"""
Smart Ease Subscription Manager - MongoDB Persistence & Synchronization Engine
Provides indestructible cloud persistence when running on Render or any containerized host.
Mirrors SQLite data to/from MongoDB collections:
  - packages
  - users
  - subscriptions
  - transactions
"""

import os
import sqlite3
import threading
from typing import Optional, Dict, Any, List

try:
    import pymongo
    from pymongo import MongoClient, ReplaceOne
except ImportError:
    pymongo = None
    MongoClient = None
    ReplaceOne = None

_client: Optional[Any] = None

# What MongoDB already has from this server: {table: {id: row values}}. Only rows that differ are sent.
# (Sending every row each time took 4-15 seconds and held up every app and the console.)
_sent: Dict[str, Dict[str, tuple]] = {}
_sync_lock = threading.Lock()

def get_mongo_uri() -> Optional[str]:
    return os.environ.get("MONGODB_URI") or os.environ.get("MONGO_URI") or os.environ.get("DATABASE_URL")

def get_mongo_client():
    global _client
    if MongoClient is None:
        return None
    uri = get_mongo_uri()
    if not uri or not uri.startswith(("mongodb://", "mongodb+srv://")):
        return None
    if _client is None:
        try:
            _client = MongoClient(
                uri,
                serverSelectionTimeoutMS=4000,
                connectTimeoutMS=4000,
                socketTimeoutMS=4000
            )
        except Exception as e:
            print(f"[MongoDB] Connection error: {e}. Please ensure 0.0.0.0/0 is whitelisted in MongoDB Atlas Network Access.")
            return None
    return _client

def get_mongo_db():
    client = get_mongo_client()
    if client is None:
        return None
    db_name = os.environ.get("MONGODB_DB_NAME", "smart_ease_subscriptions")
    return client[db_name]

def is_mongo_connected() -> Dict[str, Any]:
    uri = get_mongo_uri()
    if not uri:
        return {"configured": False, "connected": False, "status": "No MONGODB_URI set (using local SQLite)"}
    if MongoClient is None:
        return {"configured": True, "connected": False, "status": "pymongo not installed"}
    client = get_mongo_client()
    if client is None:
        return {"configured": True, "connected": False, "status": "Failed to initialize client"}
    try:
        client.admin.command("ping")
        db = get_mongo_db()
        return {
            "configured": True,
            "connected": True,
            "status": "Connected to MongoDB",
            "database": db.name if db is not None else "unknown"
        }
    except Exception as e:
        return {"configured": True, "connected": False, "status": f"Connection failed: {e}"}

def sync_sqlite_to_mongo(conn: sqlite3.Connection):
    """Save every new or changed SQLite record in MongoDB."""
    db = get_mongo_db()
    if db is None or ReplaceOne is None:
        return
    with _sync_lock:
        _send_changes(conn, db)

def _send_changes(conn: sqlite3.Connection, db):
    try:
        tables = ["packages", "users", "subscriptions", "transactions", "user_logins"]
        total = 0
        for table in tables:
            sent = _sent.setdefault(table, {})
            changed = {}
            cursor = conn.cursor()
            cursor.execute(f"SELECT * FROM {table}")
            rows = cursor.fetchall()
            if not rows:
                continue
            
            ops = []
            for row in rows:
                doc = dict(row)
                row_id = doc.get("id")
                if not row_id or sent.get(row_id) == tuple(row):
                    continue
                changed[row_id] = tuple(row)
                doc["_id"] = row_id
                ops.append(ReplaceOne({"_id": row_id}, doc, upsert=True))
            
            if ops:
                db[table].bulk_write(ops, ordered=False)
                sent.update(changed)  # only after MongoDB accepted them, so a failed save is tried again
                total += len(changed)
        if total:
            print(f"[MongoDB] saved {total} changed records")
    except Exception as e:
        print(f"[MongoDB] sync_sqlite_to_mongo error: {e}")

def sync_mongo_to_sqlite(conn: sqlite3.Connection):
    """Restore MongoDB cloud documents into SQLite on server startup."""
    db = get_mongo_db()
    if db is None:
        return
    try:
        # Check if MongoDB has data
        packages_cnt = db["packages"].count_documents({})
        users_cnt = db["users"].count_documents({})
        if packages_cnt == 0 and users_cnt == 0:
            # MongoDB is empty, sync initial SQLite seed up to MongoDB!
            sync_sqlite_to_mongo(conn)
            return

        tables = ["packages", "users", "subscriptions", "transactions", "user_logins"]
        for table in tables:
            # Each table on its own: one bad record must never leave the others (e.g. every customer) unrestored.
            try:
                docs = list(db[table].find({}))
                if not docs:
                    continue
                # Cloud records can carry fields this table doesn't have (yet); restore the known columns only.
                # (A field added by newer code once stopped the whole restore and the console showed 0 customers.)
                known = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                restored = skipped = 0
                for doc in docs:
                    doc_copy = dict(doc)
                    pk_id = doc_copy.pop("_id", None)
                    if not pk_id and "id" in doc_copy:
                        pk_id = doc_copy["id"]
                    if not pk_id:
                        continue
                    doc_copy.setdefault("id", pk_id)
                    columns = [c for c in doc_copy if c in known]
                    placeholders = ", ".join(["?"] * len(columns))
                    sql = f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
                    try:
                        with conn:
                            conn.execute(sql, [doc_copy[c] for c in columns])
                        restored += 1
                    except Exception as row_err:
                        skipped += 1
                        print(f"[MongoDB] could not restore {table} {pk_id}: {row_err}")
                print(f"[MongoDB] restored {restored} {table}" + (f", skipped {skipped}" if skipped else ""))
            except Exception as table_err:
                print(f"[MongoDB] restore of {table} failed: {table_err}")
        print("[MongoDB] Successfully restored and synchronized data from MongoDB cloud into SQLite.")
    except Exception as e:
        print(f"[MongoDB] sync_mongo_to_sqlite error: {e}")
