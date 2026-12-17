"""Read legacy SQLite snapshots and publish them to MongoDB."""

import sqlite3
from contextlib import closing
from pathlib import Path

import click
from pymongo.errors import DuplicateKeyError, PyMongoError

from satyogcrm.core.application import app
from satyogcrm.db.database import (
    ConcurrentUpdate, identifier, insert_rows, mongo_database, new_projection, persist,
    snapshot, studio_documents, table_names,
)


def legacy_connection(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def read_studio_snapshot(source):
    with closing(legacy_connection(source)) as legacy, closing(new_projection()) as projection:
        legacy.execute("BEGIN")
        existing = set(table_names(legacy))
        if not {"admissions", "payments", "plan_fees"} <= existing:
            raise ValueError("This file is missing the studio admissions or payment tables.")
        for table in table_names(projection):
            if table in existing:
                rows = legacy.execute(f"SELECT * FROM {identifier(table)}")
                insert_rows(projection, table, [dict(row) for row in rows])
        projection.commit()
        return studio_documents(projection)


@app.cli.command("migrate-sqlite")
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def migrate_sqlite(source):
    """Copy a studio database or backup into an unused MongoDB destination."""
    if not app.config["MONGODB_URI"]:
        raise click.ClickException("Set MONGODB_URI before migrating studio data.")
    try:
        collection = mongo_database().studio_records
        revision, existing = snapshot(collection)
        if revision is not None or existing:
            raise click.ClickException("The MongoDB destination already contains studio data.")
        documents = read_studio_snapshot(source)
        persist(collection, None, {}, documents)
    except ConcurrentUpdate:
        raise click.ClickException("Another process initialized the destination during migration.") from None
    except (sqlite3.Error, ValueError) as exc:
        raise click.ClickException(f"Could not read the studio snapshot: {exc}") from None
    except PyMongoError as exc:
        raise click.ClickException(f"MongoDB migration failed ({type(exc).__name__}).") from None
    click.echo(f"Migrated {len(documents)} studio records to MongoDB.")


@app.cli.command("migrate-staff")
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def migrate_staff(source):
    """Copy local staff password hashes without replacing MongoDB accounts."""
    if not app.config["MONGODB_URI"]:
        raise click.ClickException("Set MONGODB_URI before migrating staff accounts.")
    try:
        with closing(legacy_connection(source)) as legacy:
            accounts = legacy.execute("SELECT username, password_hash FROM staff_accounts").fetchall()
        staff = mongo_database().staff_accounts
        added = 0
        for username, password_hash in accounts:
            try:
                staff.insert_one({"_id": username, "password_hash": password_hash})
            except DuplicateKeyError:
                continue
            added += 1
    except (sqlite3.Error, PyMongoError) as exc:
        raise click.ClickException(f"Staff migration failed ({type(exc).__name__}).") from None
    click.echo(f"Migrated {added} staff accounts to MongoDB.")
