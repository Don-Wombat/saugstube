#!/usr/bin/env bash
# Run the test suite in a local venv (.venv-test, created on first use and refreshed when requirements change).
#   ./test.sh            all tests
#   ./test.sh -k login   only matching tests (further pytest arguments are passed on)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
stamp=.venv-test/.req
want="$(cat app/requirements.txt requirements-test.txt | sha256sum | cut -c1-16)"
if [ ! -x .venv-test/bin/python ] || [ "$(cat "$stamp" 2>/dev/null)" != "$want" ]; then
  python3 -m venv .venv-test
  .venv-test/bin/pip install -q --disable-pip-version-check -r app/requirements.txt -r requirements-test.txt
  echo "$want" > "$stamp"
fi
exec .venv-test/bin/python -m pytest -q tests "$@"
