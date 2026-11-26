#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests", "jsonschema", "openpyxl"]
# ///
"""Bulk-upload samples from a CSV or Excel sheet to the Diamond GraphQL API.

The sample JSON schema decides which fields exist, their types, allowed
values and limits. Columns are matched to schema fields by header name, or
by position when the file has no header row. Values are cleaned (units,
"approx", ranges, Unicode subscripts, stray whitespace) and every row is
validated against the schema before anything is sent.

With no mode flag the file is checked and a table of samples is printed;
nothing is sent. --validate asks the server to validate without creating.
--create creates the samples.

Arguments can be kept in a file and passed as @file, one per line.
"""

import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from getpass import getpass
from pathlib import Path

GRAPHQL_URL = "https://graph.diamond.ac.uk/graphql"
SCHEMA_BASE_URL = "https://raw.githubusercontent.com/DiamondLightSource/ulims-json-schemas/refs/heads/main/schemas/samples/"
DEFAULT_SCHEMA = "i15-1/powder/0.0.1"
NAME = "name"

# Normalised headers recognised as the sample name, besides "name" itself.
NAME_HEADERS = ("name", "sample_name", "sample", "sample_id", "sample_code", "identifier", "id", "code")
NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
NUMBER_RE = re.compile(
    rf"^(?:approx(?:imately)?\.?|ca\.?|circa|~|≈)?\s*({NUMBER})"
    rf"(?:\s*(?:-|–|—|to)\s*({NUMBER}))?\s*(.*)$",
    re.IGNORECASE,
)
FORMULA_RE = re.compile(r"(?:[A-Z][a-z]?|\(|\)|\[|\]|\d+(?:\.\d+)?|\.\d+)+")
TRUE_WORDS = {"y", "yes", "true", "t", "1"}
FALSE_WORDS = {"n", "no", "false", "f", "0"}


class RowError(ValueError):
    pass


# ── schema ────────────────────────────────────────────────────────────


@dataclass
class Schema:
    url: str
    properties: dict
    required: set
    raw: dict

    @property
    def fields(self):
        return list(self.properties)

    def field(self, text, option):
        """Return the schema field (or 'name') that TEXT names, ignoring case and spacing."""
        wanted = norm_header(text)
        if wanted == NAME:
            return NAME
        for f in self.fields:
            if norm_header(f) == wanted or norm_header(self.properties[f].get("title", "")) == wanted:
                return f
        raise ValueError(f"{option}: unknown field {text!r}; schema fields are {', '.join(self.fields)}")


def schema_url(ref):
    if re.match(r"https?://", ref):
        return ref
    ref = ref.removesuffix(".json")
    return f"{SCHEMA_BASE_URL}{ref}.json"


def load_schema(ref):
    path = Path(ref)
    if path.is_file():
        raw = json.loads(path.read_text())
        url = raw.get("$id") or ref
        print(f"note: using local schema {path}; the server is told {url!r}", file=sys.stderr)
    else:
        import requests

        url = schema_url(ref)
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        raw = response.json()
    if raw.get("type") != "object" or "properties" not in raw:
        raise ValueError(f"schema {url} does not describe an object with properties")
    return Schema(url=url, properties=raw["properties"], required=set(raw.get("required", [])), raw=raw)


# ── reading the file ──────────────────────────────────────────────────


def read_rows(path, delimiter=None, sheet=None):
    """Return the file as a list of rows of strings."""
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        import openpyxl

        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = book[sheet] if sheet else book.worksheets[0]
        rows = [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
        book.close()
        return rows

    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = path.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    if delimiter is None:
        if path.suffix.lower() == ".tsv":
            delimiter = "\t"
        else:
            first = text.splitlines()[0] if text else ""
            delimiter = max(",;\t", key=first.count)
    return list(csv.reader(text.splitlines(keepends=True), delimiter=delimiter))


def norm_header(text):
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def clean_text(text):
    return re.sub(r"\s+", " ", text).strip()


# ── column mapping ────────────────────────────────────────────────────


@dataclass
class Layout:
    has_header: bool
    headers: list
    columns: dict  # field -> column index
    name_columns: list
    comment_columns: list = field(default_factory=list)

    def describe(self):
        def label(i):
            return f"{i + 1}:{self.headers[i]!r}" if self.has_header else f"column {i + 1}"

        lines = [f"  name <- {' + '.join(label(i) for i in self.name_columns)}"]
        lines += [f"  {f} <- {label(i)}" for f, i in self.columns.items()]
        lines += [f"  comment += {label(i)}" for i in self.comment_columns]
        return "\n".join(lines)


def resolve_column(ref, headers, has_header):
    ref = ref.strip()
    if ref.isdigit():
        index = int(ref) - 1
        if not 0 <= index < len(headers):
            raise ValueError(f"column {ref} is out of range (the file has {len(headers)} columns)")
        return index
    if not has_header:
        raise ValueError(f"column {ref!r}: the file has no header row, so refer to columns by number")
    wanted = norm_header(ref)
    normed = [norm_header(h) for h in headers]
    if wanted in normed:
        return normed.index(wanted)
    partial = [i for i, h in enumerate(normed) if wanted and wanted in h]
    if len(partial) == 1:
        return partial[0]
    if partial:
        raise ValueError(f"column {ref!r} matches several headers: {', '.join(headers[i] for i in partial)}")
    raise ValueError(f"no column matches {ref!r}; headers are: {', '.join(headers)}")


def auto_match(headers, schema):
    """Guess field -> column index from header text."""
    normed = [norm_header(h) for h in headers]
    matches = {}
    taken = set()

    def claim(field_name, predicate):
        if field_name in matches:
            return
        for i, h in enumerate(normed):
            if i not in taken and h and predicate(h):
                matches[field_name] = i
                taken.add(i)
                return

    keys = {f: {norm_header(f), norm_header(schema.properties[f].get("title", f))} for f in schema.fields}
    for f in schema.fields:  # exact name or title
        claim(f, lambda h, k=keys[f]: h in k)
    for h_name in NAME_HEADERS:  # sample name
        claim(NAME, lambda h, n=h_name: h == n or h.startswith(n + "_"))
    for f in schema.fields:  # header starts with or contains the field name or title
        claim(f, lambda h, k=keys[f]: any(h.startswith(x) for x in k))
    for f in schema.fields:
        claim(f, lambda h, k=keys[f]: any(re.search(rf"(^|_){re.escape(x)}s?(_|$)", h) for x in k))
    return matches


def build_layout(rows, schema, args):
    width = max(len(r) for r in rows)
    first = [c.strip() for c in rows[0]] + [""] * (width - len(rows[0]))

    auto = auto_match(first, schema)
    if args.header is None:
        has_header = len(auto) >= 2
    else:
        has_header = args.header
    headers = first if has_header else [f"column {i + 1}" for i in range(width)]

    if args.columns:
        order = [schema.field(c, "--columns") if c.strip() else "" for c in args.columns.split(",")]
        columns = {f: i for i, f in enumerate(order) if f}
    elif has_header:
        columns = auto
    else:
        columns = {f: i for i, f in enumerate([NAME, *schema.fields]) if i < width}

    for mapping in args.map:
        field_name, _, ref = mapping.partition("=")
        field_name = schema.field(field_name, "--map")
        columns[field_name] = resolve_column(ref, headers, has_header)

    if args.name:
        name_columns = [resolve_column(r, headers, has_header) for r in args.name]
    elif NAME in columns:
        name_columns = [columns[NAME]]
    else:
        raise ValueError("cannot tell which column holds the sample name; use --name COLUMN")
    columns.pop(NAME, None)

    comment_columns = [resolve_column(r, headers, has_header) for r in args.comment_from]
    return Layout(has_header, headers, columns, name_columns, comment_columns)


# ── value parsing ─────────────────────────────────────────────────────


def parse_number(text, integer=False):
    """Return (value, note). Accepts units, 'approx' and ranges (midpoint)."""
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    text = re.sub(r"^(\s*\d+),(\d+)", r"\1.\2", text)  # decimal comma, e.g. 1,5
    match = NUMBER_RE.match(text.strip())
    if not match:
        raise RowError(f"cannot read a number from {text!r}")
    low, high, rest = match.groups()
    if rest and not re.match(r"^[a-zA-Z/°%µ(\[]", rest):
        raise RowError(f"cannot read a number from {text!r}")
    note = None
    value = float(low)
    if high is not None:
        value = (float(low) + float(high)) / 2
        note = f"range {text!r} -> midpoint {value:g}"
    if integer:
        if value != int(value):
            raise RowError(f"{text!r} is not a whole number")
        value = int(value)
    return value, note


def parse_value(raw, field_name, spec):
    """Turn a cell into a typed value for one schema field. Returns (value, note)."""
    kind = spec.get("type", "string")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    if kind in ("number", "integer"):
        return parse_number(raw, integer=kind == "integer")
    if kind == "boolean":
        word = raw.strip().lower()
        if word in TRUE_WORDS:
            return True, None
        if word in FALSE_WORDS:
            return False, None
        raise RowError(f"{raw!r} is not yes/no")
    if kind != "string":
        raise RowError(f"schema type {kind!r} is not supported from a spreadsheet cell")

    text = clean_text(raw)
    note = None
    if "composition" in field_name or "formula" in field_name:
        text = clean_text(unicodedata.normalize("NFKC", raw).replace("−", "-"))
    if "enum" in spec:
        squash = {re.sub(r"\s+", "", str(v)).lower(): v for v in spec["enum"]}
        key = re.sub(r"\s+", "", text).lower()
        if key not in squash:
            raise RowError(f"{text!r} is not one of {', '.join(map(str, spec['enum']))}")
        text = squash[key]
    return text, note


# ── building samples ──────────────────────────────────────────────────


@dataclass
class Sample:
    name: str
    data: dict
    row: int

    def as_input(self):
        return {"name": self.name, "data": self.data}


@dataclass
class Report:
    samples: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    defaulted: dict = field(default_factory=dict)  # field -> [row labels]
    duplicates: int = 0


def parse_assignments(items, schema, option):
    result = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"{option} {item!r}: expected FIELD=VALUE")
        key = schema.field(key, option)
        if key == NAME:
            raise ValueError(f"{option}: the sample name cannot be set this way")
        result[key] = value
    return result


def build_samples(rows, layout, schema, args):
    from jsonschema import Draft7Validator

    validator = Draft7Validator(schema.raw)
    defaults = parse_assignments(args.default, schema, "--default")
    fixed = parse_assignments(args.set, schema, "--set")
    report = Report()
    by_name = {}
    first_data_row = 2 if layout.has_header else 1

    for row_number, row in enumerate(rows[first_data_row - 1:], start=first_data_row):
        cells = [c if c is not None else "" for c in row]
        if not any(c.strip() for c in cells):
            continue

        def cell(i):
            return cells[i] if i < len(cells) else ""

        name = args.name_sep.join(clean_text(cell(i)) for i in layout.name_columns if clean_text(cell(i)))
        label = f"row {row_number}" + (f" ({name})" if name else "")
        if not name:
            report.errors.append(f"{label}: sample name is empty")
            continue

        data, row_errors = {}, []
        for field_name, spec in schema.properties.items():
            if field_name in fixed:
                raw, source = fixed[field_name], "--set"
            else:
                raw = cell(layout.columns[field_name]) if field_name in layout.columns else ""
                source = None
                if not raw.strip() and field_name in defaults:
                    raw, source = defaults[field_name], "--default"
                    report.defaulted.setdefault(field_name, []).append(label)
            if not raw.strip():
                continue
            try:
                value, note = parse_value(raw, field_name, spec)
            except RowError as error:
                where = f" (from {source})" if source else ""
                row_errors.append(f"{label}: {field_name}{where}: {error}")
                continue
            if note:
                report.warnings.append(f"{label}: {field_name}: {note}")
            if field_name in ("composition", "formula") and not FORMULA_RE.fullmatch(value):
                report.warnings.append(f"{label}: {field_name} {value!r} is not a plain chemical formula")
            data[field_name] = value

        extras = [f"{layout.headers[i]}: {clean_text(cell(i))}" for i in layout.comment_columns if clean_text(cell(i))]
        if extras and "comment" in schema.properties:
            data["comment"] = "; ".join(filter(None, [data.get("comment"), *extras]))

        for error in validator.iter_errors(data):
            path = ".".join(map(str, error.absolute_path)) or "sample"
            message = error.message
            if error.validator == "required":
                missing = re.search(r"'(\w+)' is a required property", message)
                if missing:
                    path = missing.group(1)
                    message = f"is required but empty; fix the file or use --default {path}=VALUE"
            row_errors.append(f"{label}: {path}: {message}")

        if row_errors:
            report.errors.extend(row_errors)
            continue

        existing = by_name.get(name)
        if existing is not None:
            if existing.data != data:
                report.errors.append(
                    f"{label}: sample name {name!r} repeats row {existing.row} with different values"
                )
            else:
                report.duplicates += 1
            continue
        by_name[name] = Sample(name, data, row_number)

    report.samples = list(by_name.values())
    return report


# ── GraphQL ───────────────────────────────────────────────────────────


def graphql_literal(value):
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k}: {graphql_literal(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(graphql_literal(v) for v in value) + "]"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return json.dumps(value, allow_nan=False)
    if value is None:
        return "null"
    raise TypeError(f"Unsupported GraphQL value: {type(value).__name__}")


def build_mutation(samples, proposal, session, schema_url_, validate_only):
    sample_inputs = graphql_literal([s.as_input() for s in samples])
    return "\n".join([
        "mutation M {",
        f"  instrumentSession(proposalNumber: {proposal}, instrumentSessionNumber: {session}) {{",
        "    createOrValidateSamples(",
        "      input: {",
        f"        dataSchemaUrl: {json.dumps(schema_url_)}",
        f"        validateOnly: {str(validate_only).lower()}",
        f"        samples: {sample_inputs}",
        "      }",
        "    ) {",
        "      success",
        "      samples { id }",
        "      errors {",
        "        index",
        "        errors { type location message }",
        "      }",
        "    }",
        "  }",
        "}",
    ])


def send_mutation(mutation, cookie):
    import requests

    response = requests.post(
        GRAPHQL_URL,
        headers={"Cookie": cookie},
        json={"query": mutation},
        timeout=60,
        allow_redirects=False,
    )
    if response.is_redirect:
        raise RuntimeError("Redirected; the cookie may have expired.")
    response.raise_for_status()
    result = response.json()
    if "errors" in result:
        raise RuntimeError(json.dumps(result["errors"], indent=2))
    return result["data"]["instrumentSession"]["createOrValidateSamples"]


def report_result(result, samples, validate_only):
    for entry in result.get("errors") or []:
        index = entry["index"]
        name = samples[index].name if 0 <= index < len(samples) else f"index {index}"
        for error in entry["errors"]:
            print(f"  {name}: [{error['type']}] {error['location']}: {error['message']}", file=sys.stderr)
    if not result["success"]:
        print("Validation failed." if validate_only else "Server reported failure; nothing was created.", file=sys.stderr)
        return 1
    if validate_only:
        print(f"Server validation passed for {len(samples)} samples.")
    else:
        created = result.get("samples") or []
        print(f"Created {len(created)} samples.")
        for sample, created_sample in zip(samples, created):
            print(f"  {created_sample['id']}  {sample.name}")
    return 0


# ── output ────────────────────────────────────────────────────────────


def print_table(samples, fields):
    columns = [NAME, *fields]
    rows = [[s.name, *(("" if s.data.get(f) is None else f"{s.data[f]:g}" if isinstance(s.data[f], float) else str(s.data[f])) for f in fields)] for s in samples]
    widths = [min(40, max(len(c), *(len(r[i]) for r in rows))) for i, c in enumerate(columns)]

    def fmt(cells):
        return "  ".join((c if len(c) <= w else c[: w - 1] + "…").ljust(w) for c, w in zip(cells, widths)).rstrip()

    print(fmt(columns))
    print(fmt(["-" * w for w in widths]))
    for r in rows:
        print(fmt(r))


@dataclass(frozen=True)
class Visit:
    code: str
    proposal: int
    session: int


def parse_visit(text):
    """Split a visit ID such as cy41669-3 into proposal 41669 and session 3."""
    match = re.fullmatch(r"\s*([a-zA-Z]{2})?(\d+)-(\d+)\s*", text)
    if not match:
        raise argparse.ArgumentTypeError(f"{text!r} is not a visit ID like cy41669-3")
    prefix, proposal, session = match.groups()
    return Visit(f"{(prefix or '').lower()}{proposal}-{session}", int(proposal), int(session))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, fromfile_prefix_chars="@"
    )
    parser.add_argument("visit", type=parse_visit, help="visit ID, e.g. cy41669-3 (proposal 41669, session 3)")
    parser.add_argument("file", type=Path, help="CSV, TSV or Excel (.xlsx) file of samples")
    parser.add_argument("--schema", default=DEFAULT_SCHEMA,
                        help="schema as BEAMLINE/TYPE/VERSION under ulims-json-schemas, a URL, or a local file "
                             "(default: %(default)s)")

    layout = parser.add_argument_group("reading the file")
    header = layout.add_mutually_exclusive_group()
    header.add_argument("--header", dest="header", action="store_true", default=None, help="first row is a header")
    header.add_argument("--no-header", dest="header", action="store_false", help="first row is data")
    layout.add_argument("--columns", metavar="F1,F2,...",
                        help="fields in column order, e.g. name,composition,density; leave a gap to skip a column. "
                             "Without a header the default is name followed by the schema's fields in order")
    layout.add_argument("--map", action="append", default=[], metavar="FIELD=COLUMN",
                        help="take FIELD from COLUMN (header text or 1-based number); repeatable")
    layout.add_argument("--name", action="append", metavar="COLUMN",
                        help="column(s) that make up the sample name; repeat to join several")
    layout.add_argument("--name-sep", default=" - ", help="separator when joining name columns (default: %(default)r)")
    layout.add_argument("--comment-from", action="append", default=[], metavar="COLUMN",
                        help="append 'Header: value' from COLUMN to the comment; repeatable")
    layout.add_argument("--delimiter", help="CSV delimiter (default: guessed from the first line)")
    layout.add_argument("--sheet", help="Excel sheet name (default: the first sheet)")

    values = parser.add_argument_group("values")
    values.add_argument("--default", action="append", default=[], metavar="FIELD=VALUE",
                        help="use VALUE where FIELD is empty, e.g. density=1.0; repeatable")
    values.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE",
                        help="use VALUE for FIELD on every row, ignoring the file; repeatable")

    mode = parser.add_argument_group("sending").add_mutually_exclusive_group()
    mode.add_argument("--validate", action="store_true", help="send to the server with validateOnly=true")
    mode.add_argument("--create", action="store_true", help="send to the server and create the samples")

    out = parser.add_argument_group("output")
    out.add_argument("-q", "--quiet", action="store_true", help="do not print the sample table or notes")
    out.add_argument("--print-mutation", action="store_true", help="print the GraphQL mutation")
    out.add_argument("--json", type=Path, metavar="PATH", help="write the parsed samples to PATH as JSON")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        schema = load_schema(args.schema)
        rows = read_rows(args.file, args.delimiter, args.sheet)
        if not rows:
            raise ValueError(f"{args.file} is empty")
        layout = build_layout(rows, schema, args)
        report = build_samples(rows, layout, schema, args)
    except Exception as error:  # noqa: BLE001 - report any setup failure plainly
        print(f"error: {error}", file=sys.stderr)
        return 2

    if not args.quiet:
        print(f"Visit: {args.visit.code} (proposal {args.visit.proposal}, session {args.visit.session})")
        print(f"Schema: {schema.url}")
        print(f"{'Header row found' if layout.has_header else 'No header row'}; columns used:")
        print(layout.describe())
        given = set(parse_assignments(args.set + args.default, schema, "--set/--default"))
        unmapped = [f for f in schema.fields if f not in layout.columns and f not in given]
        if unmapped:
            print(f"  (no column for: {', '.join(unmapped)})")
        print()
        if report.samples:
            print_table(report.samples, schema.fields)
            print()
        for w in report.warnings:
            print(f"note: {w}")
        for f, labels in report.defaulted.items():
            print(f"note: {f} defaulted on {len(labels)} rows: {', '.join(labels)}")

    sys.stdout.flush()
    for e in report.errors:
        print(f"error: {e}", file=sys.stderr)
    print(
        f"{len(report.samples)} samples ready, {len(report.errors)} errors, "
        f"{report.duplicates} identical repeated rows collapsed."
    )
    if report.errors:
        print("Nothing sent: fix the errors above first.", file=sys.stderr)
        return 1
    if not report.samples:
        print("error: no samples found", file=sys.stderr)
        return 1

    if args.json:
        args.json.write_text(json.dumps([s.as_input() for s in report.samples], indent=2, ensure_ascii=False) + "\n")
        print(f"Wrote {args.json}")

    validate_only = not args.create
    mutation = build_mutation(report.samples, args.visit.proposal, args.visit.session, schema.url, validate_only)
    if args.print_mutation:
        print(mutation)
    if not (args.validate or args.create):
        print("Dry run: nothing sent. Use --validate or --create to contact the server.")
        return 0

    cookie = os.environ.get("GRAPH_COOKIE") or getpass("Paste the Cookie header: ")
    print(f"{'Creating' if args.create else 'Validating'} {len(report.samples)} samples "
          f"for {args.visit.code} (proposal {args.visit.proposal}, session {args.visit.session})...")
    try:
        result = send_mutation(mutation, cookie)
    except Exception as error:  # noqa: BLE001
        print(f"error: {error}", file=sys.stderr)
        return 1
    return report_result(result, report.samples, validate_only)


if __name__ == "__main__":
    sys.exit(main())
