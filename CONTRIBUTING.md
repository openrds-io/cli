# Contributing

## The CLI never falls behind the API

Every change to the OpenRDS REST API comes with its client method and its command here, in the same piece of work.
`tests/test_complete.py` enforces it: it reads every route the API serves and fails when one has no client method,
when a client method has no command, or when a method is left behind for a route that is gone. What is deliberately
not a command (the console's logins, uploading and downloading a bucket's objects, the health check) is listed
there with its reason. `python tests/test_complete.py` prints every route with what covers it. The CLI and the API
keep the same version number.

## Development

The tests run the real command against a real API, started in the test process on a fake provider and a fake Incus
server. So they need the `api` repository checked out beside this one; it isn't public yet.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt        # this package, and ../api
pytest -q
```

The tests keep their data in SQLite in memory. To run them on PostgreSQL instead, set
`OPENRDS_TEST_DATABASE_URL=postgresql+psycopg://openrds@host/openrds_test`: each test then gets a schema of its own
in that database, dropped at the end.
