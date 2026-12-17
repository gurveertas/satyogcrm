import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask


package = Path(__file__).resolve().parents[1]
load_dotenv(package.parent / ".env", override=False)
app = Flask(__name__, template_folder=str(package / "templates"))
on_vercel = os.environ.get("VERCEL") == "1"
app.secret_key = os.environ.get("SATYOG_SESSION_SECRET") or secrets.token_bytes(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=on_vercel or os.environ.get("SATYOG_HTTPS") == "1",
    MONGODB_URI=os.environ.get("MONGODB_URI"),
    MONGODB_DATABASE=os.environ.get("MONGODB_DATABASE", "satyogcrm"),
)
