"""Check whether a proposed read-only query prepares against public table columns."""

from contextlib import closing
import sqlite3

from engine import Query, validate_parameter_contract


def quoted(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def prepare_on_public_schema(observation, candidate):
    """Prepare on an empty mirror; never execute the proposed report or inspect data."""
    parameters = observation["request"]["parameters"]
    try:
        validate_parameter_contract(observation, Query(candidate, parameters))
    except ValueError:
        return False
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.enable_load_extension(False)
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 100_000)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        for table in observation["schema"]:
            # Rebuild names, not arbitrary archived DDL. A mirror only checks
            # syntactic/name resolution for the task interface's public tables.
            columns = ", ".join(quoted(c["name"]) for c in table["columns"])
            connection.execute(f'CREATE TABLE {quoted(table["name"])} ({columns})')
        connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
        try:
            connection.execute("EXPLAIN " + candidate, parameters).close()
        except sqlite3.DatabaseError:
            return False
    return True
