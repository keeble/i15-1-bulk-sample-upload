# i15-1 bulk sample upload

Uploads i15-1 powder samples from a users' CSV to `graph.diamond.ac.uk`.

```sh
# Check the CSV only; nothing is sent
./upload_samples.py cy41669-3-from-users.csv -p 41669 -s 3 -v

# Ask the server to validate the samples without creating them
./upload_samples.py cy41669-3-from-users.csv -p 41669 -s 3 --validate

# Create the samples
./upload_samples.py cy41669-3-from-users.csv -p 41669 -s 3 --create
```

`uv` runs the script and installs `requests` the first time. You can also run `uv run upload_samples.py ...`.
When the script contacts the server, it asks for your browser's `Cookie` header. Set `GRAPH_COOKIE` instead to skip the prompt.
Rows with no density get 1.0 (`--default-density` changes this). Use `-v` to list them.
`--print-mutation` prints the GraphQL that would be sent.
