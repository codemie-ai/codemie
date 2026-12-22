# Test gate: environment waiver (EPMCDME-18890)

Approved by the user in session on 2026-12-15.

`make test` on Windows ended with 16 collection errors in 11 files outside this diff. The same files, run with the same command on the merge base (e313009334) and on this branch (33e27a76a6), fail with identical per-file errors. No file errors only on this branch.

| File | Base | Branch | Cause |
|---|---|---|---|
| core/hosted_applications/test_parser_sandbox.py | error | error | No module named 'resource' |
| core/hosted_applications/test_renderer.py | error | error | No module named 'resource' |
| core/hosted_applications/test_renderer_sandbox.py | error | error | No module named 'resource' |
| core/hosted_applications/test_validator_server.py | error | error | No module named 'resource' |
| service/usage_attribution/test_framework_wiring.py | error | error | No module named 'resource' |
| service/usage_attribution/test_worker.py | error | error | No module named 'resource' |
| codemie_tools/.../code_executor/test_filesystem_policy.py | error | error | No module named 'resource' |
| migrations/test_credentialtypes_enum_migrations.py | error | error | UnicodeDecodeError (cp1252 codec) |
| service/codeminions/sandbox/substrate/test_stub_regeneration.py | error | error | No module named 'grpc_tools' |
| enterprise/mcp_auth/test_discovery_cimd_disabled.py | error | error | No module named 'codemie_enterprise' |
| datasource/platform_tests/test_base_platform_processor.py | 18 passed | 18 passed | errored in the full run only (xdist/temp dir) |

Changed test files on this branch: 33 passed.

Limits: those 10 files are untested on this machine, base and branch alike; the full suite never completed. List this table in the MR.
