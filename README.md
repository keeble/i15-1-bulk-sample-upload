# i15-1 bulk sample upload

Uploads samples from a users' CSV or Excel sheet to `graph.diamond.ac.uk`.
The sample JSON schema decides which fields exist and what values are allowed.
The default schema is [`i15-1/powder/0.0.1`](https://github.com/DiamondLightSource/ulims-json-schemas/blob/main/schemas/samples/i15-1/powder/0.0.1.json).
Use `--schema` to pick another schema, for example `b18/pellet/1.0.0`.

```sh
./upload_samples.py FILE -p PROPOSAL -s SESSION              # check only; prints the parsed samples
./upload_samples.py FILE -p PROPOSAL -s SESSION --validate   # server validates without creating
./upload_samples.py FILE -p PROPOSAL -s SESSION --create     # creates the samples
```

`uv` runs the script and installs its dependencies the first time.
When the script contacts the server, it asks for your browser's `Cookie` header. Set `GRAPH_COOKIE` instead to skip the prompt.

## How the file is read

- **Header or not.** If the first row has headers that match the schema, columns are matched by name.
  For example, "Sample composition" matches `composition` and "Density g/cm^3 (approx.)" matches `density`.
  Otherwise the columns are assumed to be `name` followed by the schema's fields in order.
  `--header`, `--no-header` and `--columns name,composition,,density` override the guess. An empty entry skips a column.
- **Mapping columns.** `--map FIELD=COLUMN` takes a field from a given column, by header text or 1-based number.
  `--name COL` (repeatable) builds the sample name from one or more columns, joined with `--name-sep`.
  `--comment-from COL` (repeatable) appends `Header: value` to the comment.
- **Cleaning values.**
  - Numbers can carry units (`1.02 g/cm3`, `3.1 gcm-3`), "approx", or a decimal comma.
  - A range such as `3.94-4.23` becomes its midpoint, and the script reports it.
  - Unicode subscripts in compositions become plain digits (`C₈H₂O₆` → `C8H2O6`).
  - Whitespace, tabs and line breaks are tidied.
  - Allowed values from the schema are matched without regard to case or spaces (`BS 1.0` → `bs1.0`).
- **Filling gaps.** `--default FIELD=VALUE` fills empty cells. `--set FIELD=VALUE` applies one value to every row.
- **Checks.** Every row is validated against the schema, and all problems are listed together.
  Nothing is sent while any errors remain.
  The script notes compositions that aren't a plain chemical formula, but doesn't block them.
  Rows that are exact repeats are merged. A repeated name with different values is an error.
- CSV (comma, semicolon or tab), TSV and `.xlsx` files are accepted (`--sheet NAME`).
  You can keep options in a file, one per line, and pass it as `@file`.

## Examples

```sh
# Proposal 41669 session 3. The name is code - user - group, as originally uploaded
./upload_samples.py cy41669-3-from-users.csv -p 41669 -s 3 \
    --name 1 --name 2 --name 3 --default density=1

# No header; density blank on some rows
./upload_samples.py brum.csv -p PROPOSAL -s SESSION --default density=1
```

`--json out.json` writes the parsed samples for review. `--print-mutation` prints the GraphQL.
