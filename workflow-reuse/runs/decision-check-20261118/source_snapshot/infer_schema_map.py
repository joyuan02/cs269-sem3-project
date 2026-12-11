"""Recognize a complete table-only or order-preserving column rename.

The catalogue pair must come from a layout that preserves column order when it
renames fields. Identical column metadata and aligned documentation alone cannot
establish that two live databases give their fields the same business meaning.
"""

from __future__ import annotations

import re


_WORD = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)")


def _layout(schema: list) -> dict:
    """Return ordered column signatures, rejecting unsupported catalogues."""
    if not isinstance(schema, list) or not schema:
        raise ValueError("expected a nonempty schema")
    result = {}
    for table in schema:
        table_name, columns = table["name"], table["columns"]
        if not isinstance(table_name, str) or not _WORD.fullmatch(table_name) or table_name in result:
            raise ValueError("unsupported or duplicate table name")
        if not isinstance(columns, list) or not columns:
            raise ValueError("expected columns in schema order")
        names, signature = set(), []
        for col in columns:
            name, dtype = col["name"], col["type"]
            not_null, pk = col["not_null"], col["primary_key_position"]
            if not isinstance(name, str) or not _WORD.fullmatch(name) or name in names:
                raise ValueError("unsupported or duplicate column name")
            if not isinstance(dtype, str) or type(not_null) is not bool or type(pk) is not int or pk < 0:
                raise ValueError("invalid public column metadata")
            names.add(name)
            signature.append((name, dtype, not_null, pk))
        result[table_name] = tuple(signature)
    return result


def _table_pairs(source: dict, target: dict) -> dict | None:
    if source.keys() == target.keys():
        return {name: name for name in source}
    if len(source) != len(target) or source.keys() & target.keys():
        return None
    # In the table-only arm, every column identifier and its position persists.
    targets = {signature: table for table, signature in target.items()}
    if len(targets) != len(target) or len(set(source.values())) != len(source):
        return None
    if set(source.values()) != set(targets):
        return None
    return {table: targets[signature] for table, signature in source.items()}


def _documents_align(source: str, target: str, pairs: list[tuple[str, str]]) -> bool:
    if not isinstance(source, str) or not source.strip() or not isinstance(target, str):
        return False
    # Docs use unqualified names. Decline when the same word could denote two
    # different renames, even when the database namespaces would disambiguate it.
    names = dict(pairs)
    if any(names[old] != new for old, new in pairs) or len(set(names.values())) != len(names):
        return False
    source_tokens, target_tokens = _WORD.split(source), _WORD.split(target)
    if len(source_tokens) != len(target_tokens):
        return False
    attested = set()
    for old, new in zip(source_tokens, target_tokens):
        if old == new:
            continue  # An identifier may also be an ordinary word in a sentence.
        if names.get(old) != new:
            return False
        attested.add(old)
    return attested == {old for old, new in names.items() if old != new}


def infer_mapping(source_observation: dict, target_observation: dict) -> dict | None:
    """Use public table metadata and documentation only. Return None on ambiguity."""
    try:
        source = _layout(source_observation["schema"])
        target = _layout(target_observation["schema"])
        source_doc, target_doc = source_observation["documentation"], target_observation["documentation"]
    except (KeyError, TypeError, ValueError):
        return None
    tables = _table_pairs(source, target)
    if tables is None:
        return None
    columns = {}
    pairs = list(tables.items())
    for old_table, new_table in tables.items():
        old_cols, new_cols = source[old_table], target[new_table]
        if len(old_cols) != len(new_cols):
            return None
        mapping = {}
        target_names = {column[0] for column in new_cols}
        for old, new in zip(old_cols, new_cols):
            if old[1:] != new[1:] or (old[0] in target_names and old[0] != new[0]):
                return None
            mapping[old[0]] = new[0]
        columns[old_table] = mapping
        pairs.extend(mapping.items())
    if not _documents_align(source_doc, target_doc, pairs):
        return None
    return {"tables": tables, "columns": columns}
