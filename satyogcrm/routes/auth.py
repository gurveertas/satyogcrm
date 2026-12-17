from flask import abort
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from flask import url_for
from werkzeug.security import check_password_hash
from werkzeug.security import generate_password_hash
from pymongo.errors import DuplicateKeyError
import click
import os
import secrets

from satyogcrm.core.application import app, on_vercel
from satyogcrm.core.common import form_token, verify_form_token
from satyogcrm.db.database import mongo_database


staff_usernames = ("user1", "user2", "user3")


@app.cli.command("seed-staff")
def seed_staff():
    """Create initial staff accounts and print their generated passwords once."""
    if not app.config["MONGODB_URI"]:
        raise click.ClickException("Set MONGODB_URI before seeding MongoDB staff accounts.")
    staff = mongo_database().staff_accounts
    created = False
    for username in staff_usernames:
        if staff.find_one({"_id": username}, {"_id": 1}):
            continue
        password = secrets.token_urlsafe(24)
        try:
            staff.insert_one({"_id": username, "password_hash": generate_password_hash(password)})
        except DuplicateKeyError:
            continue
        created = True
        click.echo(f"{username}\t{password}")
    if not created:
        click.echo("All initial staff accounts already exist.")


def get_staff_password_hash(username):
    account = mongo_database().staff_accounts.find_one({"_id": username}, {"password_hash": 1})
    return account["password_hash"] if account else None


@app.before_request
def require_staff_login():
    if request.endpoint in (None, "login") or session.get("staff_username"):
        return None
    if request.method in ("GET", "HEAD"):
        return redirect(url_for("login"))
    abort(401, "Sign in to SATYOG CRM before submitting this request.")


@app.after_request
def prevent_staff_page_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    if on_vercel and (
        not os.environ.get("SATYOG_SESSION_SECRET")
        or not app.config["MONGODB_URI"]
    ):
        abort(503, "Staff sign-in is awaiting deployment configuration.")
    if session.get("staff_username"):
        return redirect(url_for("home"))
    username = ""
    error = ""
    if request.method == "POST":
        verify_form_token()
        username = request.form.get("username", "").strip().lower()[:64]
        password = request.form.get("password", "")
        password_hash = get_staff_password_hash(username)
        if password_hash and 0 < len(password) <= 256 and check_password_hash(password_hash, password):
            session.clear()
            session["staff_username"] = username
            return redirect(url_for("home"), code=303)
        error = "Incorrect username or password."
    return render_template("auth/login.html", token=form_token(), username=username, error=error), 401 if error else 200


@app.post("/logout")
def logout():
    verify_form_token()
    session.clear()
    return redirect(url_for("login"), code=303)


def check_owner_password(password):
    expected = os.environ.get("SATYOG_OWNER_PASSWORD", "TAS")
    return secrets.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))
