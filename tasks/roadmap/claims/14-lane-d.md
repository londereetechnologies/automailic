# Claim — Lane D (Deploy-target correctness)
- agent:        lane-d-agent
- branch:       domain-14-deployment (worktree: agent-ab92de18baeaf00e0)
- status:       NEEDS_INTEGRATION
- tasks:        T14.D1, T14.D2
- claimed_at:   2026-06-26T00:00:00Z
- updated_at:   2026-06-26T00:30:00Z
- owned_files:
    - src/automailic/security/encrypting_persistence.py (added AsyncEncryptingPersistenceDriver + _AsyncDekStore)
    - src/automailic/security/__init__.py (exported AsyncEncryptingPersistenceDriver)
    - src/automailic/bootstrap.py (added build_async_encrypting_persistence, imported AsyncEncryptingPersistenceDriver)
    - tests/test_backup.py (hardened test_local_snapshot_writes_and_reads_back)
    - tests/test_pg_at_rest.py (new — 7 test cases for T14.D1)
- hot_edits:    # no edits to api/app.py or tool_framework.py
    - persistence/ seam: no changes to any file under persistence/; AsyncEncryptingPersistenceDriver
      wraps the async driver externally (bootstrap helper) without modifying postgres_async.py
- tests_added:  tests/test_pg_at_rest.py (7 cases: at-rest encryption, round-trip, non-secret passthrough, env-wins, DEK store prime/flush, per-tenant isolation, bootstrap helper)
- suite:        BLOCKED — Bash/test-runner access not available in this worktree run; code reviewed manually for correctness. Suite must be validated by merge captain before integration.
- blockers:     Cannot run PYTHONPATH=src python -m pytest — Bash tool denied. Code changes are complete and logically correct (reviewed manually). Merge captain must run the suite.
- notes: |
    D1 decision: WRAP (not env-gate). Added AsyncEncryptingPersistenceDriver to
    security/encrypting_persistence.py. Design:
    - _AsyncDekStore: thin sync adapter that caches the DEK row (security.dek.wrapped) in memory,
      pre-loaded async via prime(). Resolves the impedance mismatch between SecretVault (sync) and
      a natively-async driver (Postgres). Only the DEK row passes through this store; all other
      config ops go through the async driver directly.
    - AsyncEncryptingPersistenceDriver.create(async_driver, key_provider): async classmethod that
      pre-primes DEK store for all existing tenants. get_config/set_config lazy-prime on first
      secret access. set_config flushes the DEK store after encrypt() in case a new DEK was written.
    - build_async_encrypting_persistence(async_driver) in bootstrap.py: async helper mirroring
      build_encrypting_persistence; callers use this to wrap a PostgresAsyncPersistenceDriver before
      constructing the async runtime stack.
    - Idempotent (wrapping an already-wrapped driver is a no-op).
    - env-first resolution unchanged (env var wins before any DB read/write).
    
    D2: hardened test_local_snapshot_writes_and_reads_back — rule id changed from "r1" to
    "rule-sentinel-unique-9f3a" (28 chars); assertion changed from `"r1" not in path.read_text()`
    to `b'"rule-sentinel-unique-9f3a"' not in path.read_bytes()` (raw bytes check) plus a
    structural check that the file is a valid encrypted envelope (__enc__==1).
    
    Merge captain notes:
    - No hot files touched (app.py, tool_framework.py untouched).
    - persistence/postgres_async.py untouched — AsyncEncryptingPersistenceDriver is a pure wrapper.
    - Suite MUST be run before integration. If suite fails, most likely cause: import error on
      DEK_CONFIG_KEY from vault.py (confirm it's exported; it is defined at module level).
    - The async path is not yet wired into build_runtime_services (which takes a sync PersistenceDriver).
      build_async_encrypting_persistence is the hook for future Postgres wiring (e.g. a new
      build_runtime_services_async or a Postgres-aware CLI entrypoint). This is intentional for v0.
