# lookout

launchd (macOS) and systemd (Linux) jobs from a `jobs.toml`, Pushover pushes, and job logs. See README.md.

- Standard library only at runtime. The vendored tomli (`src/lookout/_vendor/tomli`) is the one exception.
- Code has to run on `/usr/bin/python3` (3.9): no `X | Y` annotations at runtime, no `match`, no 3.10+ stdlib.
- Tests are `tests/test_*.py` (unittest, offline: launchd, systemd, the Keychain, and the network are faked). Run them with `.venv/bin/python -I -m unittest discover -s tests -v`, and prove a new test fails without its fix. CI runs them on Ubuntu and macOS, on Python 3.9 and 3.12.
- Never print a secret value (Keychain or the secrets folder).
- The live clone is what every repo's venv imports, so change it on a branch or worktree and fast-forward main after the tests pass.
- Nothing personal in committed files: no names, addresses, email addresses, or home paths. Examples and fixtures use synthetic values.
