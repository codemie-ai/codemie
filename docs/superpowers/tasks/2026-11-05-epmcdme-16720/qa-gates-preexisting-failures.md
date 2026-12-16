# qa-gates: pre-existing unit failures (accepted by the user, 2026-11-05)

`make test` on HEAD fea8a9d56: 32 failed, 29577 passed, 370 skipped. The same 32 tests fail on clean
`origin/main` 4d5635444 (run from a detached main worktree, same venv): 32 failed, 23 passed.
The branch diff touches none of these modules.

| Tests | Count | Cause |
|---|---|---|
| `tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py` | 16 | EPMCDME-16609 (0c4e0ea44) added a required `scope` argument to `get_session_detail_meta`; the live tests were not updated. They run only when a local PostgreSQL is reachable. |
| `tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py` | 12 | Same cause: `get_skill_names_by_session` now requires `scope`. |
| `tests/codemie/rest_api/routers/test_marketplace_management_smoke.py` | 3 | 404 on marketplace-management routes in the local configuration. |
| `tests/codemie/service/marketplace_management/test_indexing_reliability.py` | 1 | 603 stale documents in the local Elasticsearch marketplace index. |

Gates that ran: lint, build, license-check, gitleaks, commit-msg PASS; sonar-local SKIPPED (no SONAR_TOKEN).
Decision: accept as pre-existing; do not fix in this MR. `gate-run.json` keeps its honest BLOCKED status.

Main run summary:
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_falls_back_to_the_hook_platform[absent]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_hooks_only_session_platform_is_trimmed_before_the_label_lookup
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_codemie_claude_service_name_has_its_label_override
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_falls_back_to_the_hook_platform[empty]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_hooks_only_session_with_a_blank_platform_has_no_harness
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_claude_code_service_name_has_its_label_override
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_falls_back_to_the_hook_platform[blank]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_otel_session_whose_resource_row_is_gone_falls_back_to_the_session_platform
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_hooks_only_session_takes_its_harness_from_the_hook_platform
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_and_no_platform_has_no_harness[absent]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_otel_service_name_wins_over_a_different_hook_platform
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_commands_classify_stlc[stlc-feature]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_commands_classify_stlc[stlc-factory:stlc-foundation]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_commands_classify_stlc[stlc-factory:suite-health]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_commands_example_from_ticket
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_malformed_commands_elements_dropped
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_a_session_without_started_at_keeps_its_dispatch_names
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_a_slash_command_row_alone_classifies_a_session_without_summary_or_dispatch
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_hooks_only_session_of_copilot_cli_has_its_label_override
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_session_unions_dispatch_and_session_skills
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_dispatch_long_after_the_last_dimension_hook_is_still_classified
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_list_names_equal_classifier_input
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_dispatch_far_before_the_session_start_is_outside_the_lower_bound
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_and_no_platform_has_no_harness[empty]
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_resource_without_a_usable_service_name_and_no_platform_has_no_harness[blank]
    FAILED tests/codemie/rest_api/routers/test_marketplace_management_smoke.py::test_overview_is_served_on_the_entities_path
    FAILED tests/codemie/rest_api/routers/test_marketplace_management_smoke.py::test_audit_run_takes_the_claim_with_202_and_refuses_a_second_with_409
    FAILED tests/codemie/rest_api/routers/test_marketplace_management_smoke.py::test_unauthenticated_request_is_rejected
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_earliest_resource_with_a_usable_service_name_wins_over_an_earlier_blank_one
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_harness_label.py::test_a_later_blank_platform_does_not_replace_the_valid_one
    FAILED tests/codemie/repository/cli_analytics/postgres/test_live_summary_skill_names.py::test_summary_commands_classify_stlc[stlc-factory:exploratory]Timestamp: 2026-11-05 13:27:03 | Level: INFO | UUID:
    FAILED tests/codemie/service/marketplace_management/test_indexing_reliability.py::test_published_assistants_are_all_indexed
    32 failed, 23 passed, 3 warnings in 36.40s

## Re-check 2026-11-06 after the rebase (HEAD 9fe1c22d3)

`make test` with `-n 2`: 38 failed, 30593 passed, 473 skipped. The same failing files on a clean `origin/main` (0becbb706): 37 failed, 37 passed. The 38th failure is `tests/codemie_tools/git/test_gitlab_budget_attribution.py::test_gitlab_toolkit_extracts_model_name_from_string`: it waited on an outbound HTTPS connection without a timeout and its worker was stopped by hand after 28 minutes. No failing test touches a file changed by this branch.

- 28: `TypeError: ... missing 1 required keyword-only argument: 'scope'` in `cli_analytics/postgres/test_live_*` — main tests out of step with main code.
- 5: `test_live_session_duration_fallback.py`, `test_live_session_subagent_cost.py` — from main (EPMCDME-16440), identical to main.
- 4: 404 in `test_marketplace_management_smoke.py`, `test_indexing_reliability.py` — listed above already.
