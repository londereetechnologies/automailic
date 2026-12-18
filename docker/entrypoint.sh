#!/bin/sh
# Container entrypoint: everything automailic writes under AUTOMAILIC_HOME (the SQLite
# databases hold mail content; the key file, if used, the encryption root) is created
# owner-only. Then hand PID 1 to the real command so SIGTERM reaches uvicorn directly.
set -eu
umask 077
exec "$@"
