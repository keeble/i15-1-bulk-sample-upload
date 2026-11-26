#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests"]
# ///
"""Bulk-upload i15-1 powder samples from a CSV to the Diamond GraphQL API.

With no mode flag the CSV is checked and summarised, and nothing is sent.
--validate asks the server to validate the samples without creating them.
--create creates them.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path

GRAPHQL_URL = "https://graph.diamond.ac.uk/graphql"
DATA_SCHEMA_URL = "https://raw.githubusercontent.com/DiamondLightSource/ulims-json-schemas/refs/heads/main/schemas/samples/i15-1/powder/0.0.1.json"
VALID_CAPILLARIES = {
    "bs1.0", "bs1.5", "bs2.0",
    "fq0.4", "fq1.0", "fq1.5", "fq2.0", "fq2.5", "fq3.17",
    "pi1.0", "pi1.5", "pi2.0",
}
REQUIRED_COLUMNS = {"sample_code", "user_name", "group", "composition", "density", "packing_fraction", "capillary"}
HEADER_ALIASES = {
    "sample_code_identifier": "sample_code",
    "user_s_name": "user_name",
    "sample_composition": "composition",
    "capillary_material": "capillary",
    "any_additional_comments": "comment",
}


@dataclass(frozen=True)
class Sample:
    name: str
    composition: str
    density: float
    packing_fraction: float
    capillary: str
    comment: str | None = None

    def as_input(self):
        data = {
            "composition": self.composition,
            "density": self.density,
            "packing_fraction": self.packing_fraction,
            "capillary": self.capillary,
        }
        if self.comment is not None:
            data["comment"] = self.comment
        return {"name": self.name, "data": data}


@dataclass
class LoadResult:
    samples: list[Sample]
    defaulted_density_rows: list[str]
    duplicate_rows: int


def normalize_header(header):
    key = re.sub(r"[^a-z0-9]+", "_", header.strip().lower()).strip("_")
    if key.startswith("density_g_cm"):
        return "density"
    return HEADER_ALIASES.get(key, key)


def parse_density(value, row_number):
    density_text = value.strip()
    if density_text.lower().startswith("approx"):
        density_text = density_text[len("approx"):].strip(" .")
    try:
        density = float(density_text)
    except ValueError as error:
        raise ValueError(f"CSV row {row_number}: cannot read density from {value!r}") from error
    if not math.isfinite(density) or not 0 <= density <= 1000:
        raise ValueError(f"CSV row {row_number}: density must be between 0 and 1000")
    return density


def load_samples_from_csv(csv_path, default_density):
    with Path(csv_path).open(newline="", encoding="utf-8-sig") as csv_file:
        reader = csv.DictReader(csv_file)
        if reader.fieldnames is None:
            raise ValueError("The CSV must have a header row")

        columns = {normalize_header(header): header for header in reader.fieldnames if header}
        missing = REQUIRED_COLUMNS - columns.keys()
        if missing:
            raise ValueError(f"CSV is missing required columns: {', '.join(sorted(missing))}")

        samples_by_name = {}
        defaulted_density_rows = []
        duplicate_rows = 0
        for row_number, row in enumerate(reader, start=2):
            if not row or all(value is None or not value.strip() for value in row.values()):
                continue

            values = {
                key: (row.get(columns[key]) or "").strip()
                for key in REQUIRED_COLUMNS | {"comment"}
                if key in columns
            }
            for key in REQUIRED_COLUMNS - {"density"}:
                if not values.get(key):
                    raise ValueError(f"CSV row {row_number}: {key} is required")

            sample_name = " - ".join((values["sample_code"], values["user_name"], values["group"]))
            if values["density"]:
                density = parse_density(values["density"], row_number)
            else:
                density = default_density
                defaulted_density_rows.append(f"row {row_number}: {sample_name}")

            try:
                packing_fraction = float(values["packing_fraction"])
            except ValueError as error:
                raise ValueError(f"CSV row {row_number}: packing_fraction must be a number") from error
            if not math.isfinite(packing_fraction) or not 0 <= packing_fraction <= 1:
                raise ValueError(f"CSV row {row_number}: packing_fraction must be between 0 and 1")

            capillary = values["capillary"]
            if capillary not in VALID_CAPILLARIES:
                raise ValueError(
                    f"CSV row {row_number}: invalid capillary {capillary!r}; "
                    f"choose one of {', '.join(sorted(VALID_CAPILLARIES))}"
                )

            sample = Sample(
                name=sample_name,
                composition=values["composition"],
                density=density,
                packing_fraction=packing_fraction,
                capillary=capillary,
                comment=values.get("comment") or None,
            )
            existing = samples_by_name.get(sample_name)
            if existing is not None and existing != sample:
                raise ValueError(f"CSV row {row_number}: repeated sample name {sample_name!r} has different metadata")
            if existing is not None:
                duplicate_rows += 1
            samples_by_name[sample_name] = sample

    if not samples_by_name:
        raise ValueError("The CSV contains no sample rows")
    return LoadResult(list(samples_by_name.values()), defaulted_density_rows, duplicate_rows)


def graphql_literal(value):
    if isinstance(value, dict):
        fields = ", ".join(f"{key}: {graphql_literal(item)}" for key, item in value.items())
        return "{ " + fields + " }"
    if isinstance(value, list):
        return "[" + ", ".join(graphql_literal(item) for item in value) + "]"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return json.dumps(value, allow_nan=False)
    if value is None:
        return "null"
    raise TypeError(f"Unsupported GraphQL value: {type(value).__name__}")


def build_mutation(samples, proposal, session, validate_only):
    sample_inputs = graphql_literal([sample.as_input() for sample in samples])
    return "\n".join([
        "mutation M {",
        f"  instrumentSession(proposalNumber: {proposal}, instrumentSessionNumber: {session}) {{",
        "    createOrValidateSamples(",
        "      input: {",
        f"        dataSchemaUrl: {json.dumps(DATA_SCHEMA_URL)}",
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
        timeout=30,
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
        print("Server reported failure; nothing was created." if not validate_only else "Validation failed.", file=sys.stderr)
        return 1
    if validate_only:
        print(f"Validation passed for {len(samples)} samples.")
    else:
        created = result.get("samples") or []
        print(f"Created {len(created)} samples.")
        for sample, created_sample in zip(samples, created):
            print(f"  {created_sample['id']}  {sample.name}")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path, help="samples CSV from the users")
    parser.add_argument("-p", "--proposal", type=int, required=True, help="proposal number, e.g. 41669")
    parser.add_argument("-s", "--session", type=int, required=True, help="instrument session number, e.g. 3")
    parser.add_argument("--default-density", type=float, default=1.0,
                        help="density used where the CSV leaves it blank (default: %(default)s)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate", action="store_true", help="send to the server with validateOnly=true")
    mode.add_argument("--create", action="store_true", help="send to the server and create the samples")
    parser.add_argument("--print-mutation", action="store_true", help="print the GraphQL mutation")
    parser.add_argument("-v", "--verbose", action="store_true", help="list rows that got the default density")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        loaded = load_samples_from_csv(args.csv, args.default_density)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    samples = loaded.samples
    print(
        f"Read {len(samples)} unique samples from {args.csv}; "
        f"collapsed {loaded.duplicate_rows} repeated rows; "
        f"used density {args.default_density} for {len(loaded.defaulted_density_rows)} rows."
    )
    if args.verbose and loaded.defaulted_density_rows:
        print("Rows given the default density:\n  " + "\n  ".join(loaded.defaulted_density_rows))

    validate_only = not args.create
    mutation = build_mutation(samples, args.proposal, args.session, validate_only)
    if args.print_mutation:
        print(mutation)

    if not (args.validate or args.create):
        print("Dry run: nothing sent. Use --validate or --create to contact the server.")
        return 0

    cookie = os.environ.get("GRAPH_COOKIE") or getpass("Paste the Cookie header: ")
    action = "Creating" if args.create else "Validating"
    print(f"{action} {len(samples)} samples for proposal {args.proposal}, session {args.session}...")
    try:
        result = send_mutation(mutation, cookie)
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return report_result(result, samples, validate_only)


if __name__ == "__main__":
    sys.exit(main())
