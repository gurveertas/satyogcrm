"""Persist studio records in MongoDB and run existing queries in memory."""

import json
import sqlite3
from collections import defaultdict
from functools import lru_cache

from flask import abort
from pymongo import DeleteOne, MongoClient, ReplaceOne
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from . import schema
from satyogcrm.core.application import app


REVISION_ID = "studio-revision"


class ConcurrentUpdate(Exception):
    """The studio data changed after the current request read it."""


@lru_cache(maxsize=4)
def mongo_client(uri):
    return MongoClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True)


def mongo_database():
    uri = app.config["MONGODB_URI"]
    if not uri:
        abort(503, "Set MONGODB_URI to connect the studio database.")
    return mongo_client(uri)[app.config["MONGODB_DATABASE"]]


def table_names(db):
    return [row[0] for row in db.execute("""
        SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid
    """)]


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def insert_rows(db, table, rows):
    if not rows:
        return
    columns = tuple(rows[0])
    fields = ", ".join(map(identifier, columns))
    placeholders = ", ".join("?" for _ in columns)
    db.executemany(f"INSERT INTO {identifier(table)} ({fields}) VALUES ({placeholders})",
                   (tuple(row[column] for column in columns) for row in rows))


def studio_documents(db):
    documents = {}
    for table in table_names(db):
        quoted = identifier(table)
        key_fields = sorted((column[5], column[1]) for column in db.execute(f"PRAGMA table_info({quoted})")
                            if column[5])
        if not key_fields:
            raise ValueError(f"Studio table {table} has no primary key.")
        for row in db.execute(f"SELECT * FROM {quoted}"):
            data = dict(row)
            key = json.dumps([table, *(data[field] for _, field in key_fields)], separators=(",", ":"))
            documents[key] = {"_id": key, "table": table, "data": data}
    return documents


def snapshot(collection):
    with collection.database.client.start_session(snapshot=True) as session:
        documents = {doc["_id"]: doc for doc in collection.find({}, session=session)}
    marker = documents.pop(REVISION_ID, None)
    return marker["version"] if marker else None, documents


def persist(collection, revision, previous, current):
    changes = [ReplaceOne({"_id": key}, doc, upsert=True) for key, doc in current.items()
               if doc != previous.get(key)]
    changes.extend(DeleteOne({"_id": key}) for key in previous.keys() - current.keys())
    if not changes and revision is not None:
        return

    def write(session):
        if revision is None:
            collection.insert_one({"_id": REVISION_ID, "version": 1}, session=session)
        else:
            result = collection.update_one({"_id": REVISION_ID, "version": revision},
                                           {"$inc": {"version": 1}}, session=session)
            if not result.matched_count:
                raise ConcurrentUpdate
        if changes:
            collection.bulk_write(changes, ordered=True, session=session)

    try:
        with collection.database.client.start_session() as session:
            session.with_transaction(write, read_concern=ReadConcern("snapshot"),
                                     write_concern=WriteConcern("majority"))
    except DuplicateKeyError as exc:
        raise ConcurrentUpdate from exc


class StudioQueryConnection(sqlite3.Connection):
    """Publish a committed query projection only if its MongoDB revision is current."""

    def __exit__(self, exc_type, exc, traceback):
        super().__exit__(exc_type, exc, traceback)
        if exc_type is None and self.total_changes != self.loaded_changes:
            current = studio_documents(self)
            if current != self.original:
                persist(self.collection, self.revision, self.original, current)
        return False


def new_projection(factory=sqlite3.Connection):
    db = sqlite3.connect(":memory:", factory=factory)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        schema.initialize(db)
        return db
    except BaseException:
        db.close()
        raise


def connect_db():
    collection = mongo_database().studio_records
    revision, documents = snapshot(collection)
    db = new_projection(StudioQueryConnection)
    try:
        grouped = defaultdict(list)
        for doc in documents.values():
            grouped[doc["table"]].append(doc["data"])
        for table in table_names(db):
            insert_rows(db, table, grouped.pop(table, []))
        if grouped:
            raise ValueError("The MongoDB database contains studio tables this version cannot load.")
        db.commit()
        db.collection = collection
        db.revision = revision
        db.original = documents
        db.loaded_changes = db.total_changes
        return db
    except BaseException:
        db.close()
        raise


@app.errorhandler(ConcurrentUpdate)
def concurrent_update(_error):
    return "Studio records changed while you were editing. Reload the page and try again.", 409


@app.errorhandler(PyMongoError)
def mongo_unavailable(error):
    app.logger.error("MongoDB operation failed: %s", type(error).__name__)
    return "The studio database is temporarily unavailable.", 503
