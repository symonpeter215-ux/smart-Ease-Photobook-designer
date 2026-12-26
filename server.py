"""
Smart Ease Subscription Manager - Main Server
FastAPI + Uvicorn server running on port 8100
Serves the desktop administrative interface and client sync API.
"""

import os
import sys
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse

# Ensure current dir is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from database import init_db
from api_routes import router as api_router
from gallery_routes import router as gallery_router
from questionnaire_routes import router as questionnaire_router
from billing_routes import router as billing_router
from sign_routes import router as sign_router
from select_routes import router as select_router
from console_live import router as console_live_router
from visitor import CountryMiddleware

# Initialize database
init_db()

app = FastAPI(
    title="Smart Ease Subscription & Revenue Manager",
    description="Administrative system for Ease Photobook Studio & Ease Select",
    version="1.0.1-login-alerts"
)

# Enable CORS for local client apps
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(CountryMiddleware)  # which country a request comes from

# Mount API
app.include_router(api_router)
app.include_router(gallery_router)  # Ease Gallery client photo delivery
app.include_router(questionnaire_router)  # Ease Gallery event questionnaires (clients fill them in by link)
app.include_router(billing_router)  # Ease Billing receipt sync (keeps the Bunny key off the web app)
app.include_router(sign_router)  # Ease Sign: contracts clients sign online
app.include_router(console_live_router)  # Admin console: changes as they happen, LivePay watch
app.include_router(select_router)  # Ease Select: free-version usage per account (web app)

# Mount static frontend (Subscription & Revenue Manager Admin Console)
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/")
@app.head("/")
async def root():
    """Root URL opens the Smart Ease Subscription Manager Admin Console."""
    return RedirectResponse(url="/static/index.html")

@app.get("/admin")
@app.get("/admin/")
@app.get("/manager")
@app.get("/dashboard")
async def admin_console_redirect():
    """Direct alias for the Smart Ease Subscription Manager Admin Console."""
    return RedirectResponse(url="/static/index.html")

from mongo_db import is_mongo_connected
import threading
import time

def start_background_cloud_sync():
    """If running locally, periodically syncs local database with the live Render Cloud server.
    On Render, pings its own public health endpoint every 10 minutes so the instance stays warm."""
    if os.environ.get("RENDER"):
        def _keep_warm_worker():
            import urllib.request
            public_url = os.environ.get("RENDER_EXTERNAL_URL", "https://smart-ease-photobook-designer.onrender.com").rstrip("/")
            time.sleep(30)
            while True:
                try:
                    req = urllib.request.Request(f"{public_url}/health", headers={"User-Agent": "SmartEaseKeepWarm/1.0"})
                    with urllib.request.urlopen(req, timeout=15) as _:
                        pass
                except Exception:
                    pass
                time.sleep(600)
        threading.Thread(target=_keep_warm_worker, daemon=True).start()
        return

    def _sync_worker():
        time.sleep(2)
        while True:
            try:
                from database import get_db_connection, recalculate_all_subscription_statuses
                from app_identity import sync_render_cloud_data
                conn = get_db_connection()
                sync_render_cloud_data(conn)
                recalculate_all_subscription_statuses(conn)
                conn.close()
            except Exception:
                pass
            time.sleep(45)

    t = threading.Thread(target=_sync_worker, daemon=True)
    t.start()

start_background_cloud_sync()

@app.get("/health")
@app.head("/health")
async def health_check():
    return {
        "status": "ok",
        "app": "Smart Ease Subscription Manager",
        "version": "1.0.1-login-alerts",
        "mongodb": is_mongo_connected()
    }

def start():
    port = int(os.environ.get("PORT", 8100))
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        port = int(sys.argv[1])
    host = os.environ.get("HOST", "0.0.0.0")
    print(f"============================================================")
    print(f"  Smart Ease Subscription & Revenue Manager Server Active    ")
    print(f"  URL: http://{host}:{port}/                                ")
    print(f"============================================================")
    uvicorn.run(app, host=host, port=port, log_level="info")

if __name__ == "__main__":
    start()
