"""A shared read-only identifier adapter for the physical-rename experiment.

Inputs are the two public schema inspections and a proposed total correspondence.
SQLite types and keys constrain the correspondence. They cannot certify the
business meaning of two text fields. Each executed report still needs a witness.
"""

from dataclasses import dataclass
import re

from engine import Query


_LEX = re.compile(
    r"(?P<skip>\s+|--[^\r\n]*|/\*[\s\S]*?\*/)"
    r"|(?P<string>'(?:''|[^'])*')"
    r'|(?P<quoted>"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\])'
    r"|(?P<word>[^\W\d][\w$]*)|(?P<other>.)", re.DOTALL,
)


def _tokens(sql):
    return [match for match in _LEX.finditer(sql) if match.lastgroup != "skip"]


def _word(tokens, index, keyword):
    return (index < len(tokens) and tokens[index].lastgroup == "word"
            and tokens[index][0].upper() == keyword)


def _identifier(token):
    word = token[0]
    if token.lastgroup == "word":
        return word
    if token.lastgroup == "quoted":
        return word[1:-1].replace(word[0] * 2, word[0]) if word[0] != "[" else word[1:-1]
    raise ValueError("expected an SQLite identifier")


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _after_group(tokens, start):
    if start >= len(tokens) or tokens[start][0] != "(":
        raise ValueError("expected a parenthesized SQL expression")
    depth = 0
    for index in range(start, len(tokens)):
        symbol = tokens[index][0]
        if symbol == "(":
            depth += 1
        elif symbol == ")":
            depth -= 1
            if not depth:
                return index + 1
    raise ValueError("unterminated SQL expression")


def _check_table_ddl(table, columns):
    """Restrict the pilot to ordinary columns, NOT NULL and ordered primary keys.

    PRAGMA table_info alone omits constraints such as collation and foreign
    keys, so decline schemas featuring additional DDL rather than ignore them.
    """
    tokens = _tokens(table["ddl"])
    if (len(tokens) < 7 or not _word(tokens, 0, "CREATE") or not _word(tokens, 1, "TABLE")
            or _identifier(tokens[2]) != table["name"] or tokens[3][0] != "("
            or _after_group(tokens, 3) != len(tokens)):
        raise ValueError("unsupported table declaration")
    index = 4
    declared = set()
    primary = []
    while index < len(tokens) - 1:
        if _word(tokens, index, "PRIMARY") and _word(tokens, index + 1, "KEY"):
            end = _after_group(tokens, index + 2)
            fields = tokens[index + 3:end - 1]
            if (primary or not fields or len(fields) % 2 != 1
                    or any(token[0] != "," for token in fields[1::2])):
                raise ValueError("unsupported primary key declaration")
            primary.extend(_identifier(token) for token in fields[::2])
            index = end
        else:
            name = _identifier(tokens[index])
            column = columns.get(name)
            if (name in declared or column is None or index + 1 >= len(tokens)
                    or not _word(tokens, index + 1, column["type"].upper())):
                raise ValueError("unrecognized column declaration")
            declared.add(name)
            index += 2
            not_null = False
            while index < len(tokens) - 1 and tokens[index][0] != ",":
                if _word(tokens, index, "PRIMARY") and _word(tokens, index + 1, "KEY") and not primary:
                    primary = [name]
                elif _word(tokens, index, "NOT") and _word(tokens, index + 1, "NULL") and not not_null:
                    not_null = True
                else:
                    raise ValueError("unsupported column constraint")
                index += 2
            if not_null != column["not_null"]:
                raise ValueError("nullability metadata disagrees with DDL")
        if index == len(tokens) - 1:
            break
        if tokens[index][0] != ",":
            raise ValueError("unsupported table constraint")
        index += 1
    actual_primary = [name for _, name in sorted((col["primary_key_position"], name)
                      for name, col in columns.items() if col["primary_key_position"])]
    if declared != set(columns) or primary != actual_primary:
        raise ValueError("column or primary key metadata disagrees with DDL")


def _schema(observation):
    result = {}
    for table in observation["schema"]:
        name = table["name"]
        columns = {column["name"]: column for column in table["columns"]}
        if name in result or not columns or len(columns) != len(table["columns"]):
            raise ValueError("schema contains an empty or duplicate declaration")
        _check_table_ddl(table, columns)
        result[name] = columns
    if not result:
        raise ValueError("empty schema")
    return result


def _bijection(mapping, source_names, target_names):
    if (not isinstance(mapping, dict) or set(mapping) != set(source_names)
            or not all(isinstance(value, str) for value in mapping.values())
            or len(mapping) != len(target_names) or set(mapping.values()) != set(target_names)):
        raise ValueError("mapping must cover each source and target name exactly once")


@dataclass(frozen=True)
class SchemaAdapter:
    # Materialize only trusted schema names. An outer-scope projection never
    # rewrites string literals, output aliases, or the query's parameter names.
    projections: tuple[tuple[str, str], ...]

    def adapt(self, query: Query) -> Query:
        sql = query.sql
        tokens = _tokens(sql)
        if not (_word(tokens, 0, "SELECT") or _word(tokens, 0, "WITH")):
            raise ValueError("only SELECT queries are supported")
        if any(token[0] == ";" for token in tokens[:-1]):
            raise ValueError("expected one SQL statement")
        for index, token in enumerate(tokens):
            if token.lastgroup in {"word", "quoted"}:
                name = _identifier(token).lower()
                if name in {"rowid", "oid", "_rowid_"}:
                    raise ValueError("implicit row identifiers are outside the mapped interface")
                if name in {"main", "temp"} and index + 1 < len(tokens) and tokens[index + 1][0] == ".":
                    raise ValueError("canonical SQL must use unqualified table names")
        if _word(tokens, 0, "SELECT"):
            prefix = ", ".join(cte for _, cte in self.projections)
            return Query("WITH " + prefix + "\n" + sql, dict(query.parameters))

        # A query may shadow a canonical table with a CTE of its own. Preserve
        # its binding. The adapter CTEs read main explicitly, even when source
        # and target share a table name (the column-only rename condition).
        first = 2 if _word(tokens, 1, "RECURSIVE") else 1
        index = first
        local_names = set()
        while index < len(tokens):
            local_names.add(_identifier(tokens[index]).lower())
            index += 1
            if index < len(tokens) and tokens[index][0] == "(":
                index = _after_group(tokens, index)
            if not _word(tokens, index, "AS"):
                raise ValueError("unsupported common table expression")
            index += 1
            if _word(tokens, index, "NOT"):
                index += 1
                if not _word(tokens, index, "MATERIALIZED"):
                    raise ValueError("unsupported common table expression hint")
            if _word(tokens, index, "MATERIALIZED"):
                index += 1
            index = _after_group(tokens, index)
            if index >= len(tokens) or tokens[index][0] != ",":
                break
            index += 1
        if not _word(tokens, index, "SELECT"):
            raise ValueError("expected a final SELECT in the canonical query")
        prefix = ", ".join(cte for name, cte in self.projections if name.lower() not in local_names)
        if prefix:
            insertion = tokens[first - 1].end()
            sql = sql[:insertion] + " " + prefix + ", " + sql[insertion:]
        return Query(sql, dict(query.parameters))


def validate_mapping(canonical_observation, current_observation, mapping) -> SchemaAdapter:
    """Check a proposed physical name map; only public schema fields are read.

    Wire format: {'tables': {old: new}, 'columns': {old: {old_col: new_col}}}.
    The map must explicitly include identity matches. Column order is not used
    to validate the correspondence; projections restore the canonical order.
    """
    if not isinstance(mapping, dict) or set(mapping) != {"tables", "columns"}:
        raise ValueError("expected table and column mappings")
    source, target = _schema(canonical_observation), _schema(current_observation)
    tables, columns = mapping["tables"], mapping["columns"]
    _bijection(tables, source, target)
    if not isinstance(columns, dict) or set(columns) != set(source):
        raise ValueError("expected one column mapping for each canonical table")
    projections = []
    for old, old_columns in source.items():
        new = tables[old]
        new_columns = target[new]
        fields = columns[old]
        _bijection(fields, old_columns, new_columns)
        expressions = []
        for old_field, old_metadata in old_columns.items():
            new_field = fields[old_field]
            new_metadata = new_columns[new_field]
            if (old_metadata["type"].upper() != new_metadata["type"].upper()
                    or old_metadata["not_null"] != new_metadata["not_null"]
                    or old_metadata["primary_key_position"] != new_metadata["primary_key_position"]):
                raise ValueError("mapped columns disagree in type, nullability, or primary key position")
            expressions.append(f"{_quoted(new)}.{_quoted(new_field)} AS {_quoted(old_field)}")
        selection = ", ".join(expressions)
        projections.append((old, f"{_quoted(old)} AS (SELECT {selection} FROM main.{_quoted(new)})"))
    return SchemaAdapter(tuple(projections))
