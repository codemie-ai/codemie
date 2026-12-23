
# Change Log
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](http://keepachangelog.com/)
and this project adheres to [Semantic Versioning](http://semver.org/).


## [Unreleased] - yyyy-mm-dd
- [EPMCDME-14330](https://jiraeu.epam.com/browse/EPMCDME-14330) Activity events now have per-domain and per-event-type retention that takes priority over `ACTIVITY_EVENTS_RETENTION_DAYS`; upgrade note: setting it to 0 or a negative value no longer turns the purge off entirely, it keeps forever only the events without their own retention, so to keep everything also set `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN={}` and `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE={}`
- [EPMCDME-18122](https://jiraeu.epam.com/browse/EPMCDME-18122) Confluence search now ranks each search leg separately and finds a long page by title or label, and a short page by any of its headings, when the query has extra words; existing Confluence data sources need a full reindex for the heading case
- [EPMCDME-15425](https://jiraeu.epam.com/browse/EPMCDME-15425) Remove the sandbox-shared Code Executor mode: all runs use sandbox-jobs, a leftover `CODE_EXECUTOR_SANDBOX_MODE=sandbox-shared` resolves to jobs with a warning, the `CODE_EXECUTOR_SESSION_TIMEOUT`, `CODE_EXECUTOR_KEEP_TEMPLATE` and `CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP` variables are removed, and deployments that pinned sandbox-shared must follow the migration checklist in the code_executor README
- [EPMCDME-9553](https://jiraeu.epam.com/browse/EPMCDME-9553) Confluence data sources are now searchable by page title, header and label; existing Confluence data sources need a full reindex to benefit
- [MDTUGPT-1218](https://jiraeu.epam.com/browse/MDTUGPT-1218) Implement Conversation Logging to Elasticsearch for User-Assistant Interactions
- [MDTUGPT-1114](https://jiraeu.epam.com/browse/MDTUGPT-1114) Extend Knowledge Base Upload Feature to Handle Multiple Files
- [MDTUGPT-859](https://jiraeu.epam.com/browse/MDTUGPT-859) Implement batch processing when creating a new index
- [MDTUGPT-642](https://jiraeu.epam.com/browse/MDTUGPT-642) For chunk indexing store chunk IDs
- [MDTUGPT-664](https://jiraeu.epam.com/browse/MDTUGPT-664) Add Admin User for Header Auth
- [MDTUGPT-668](https://jiraeu.epam.com/browse/MDTUGPT-668) Add incremental reindexing
- [MDTUGPT-669](https://jiraeu.epam.com/browse/MDTUGPT-669) Add full reindexing
- [MDTUGPT-674](https://jiraeu.epam.com/browse/MDTUGPT-674) Add conversational steps for "AI engineer" mode
- [MDTUGPT-803](https://jiraeu.epam.com/browse/MDTUGPT-803) Add ability to specify user-specific prompts
- [MDTUGPT-868](https://jiraeu.epam.com/browse/MDTUGPT-868) Prepare AI engineer for demo stand
- [MDTUGPT-869](https://jiraeu.epam.com/browse/MDTUGPT-869) Dynamic Adjustment of top_k Parameter in Chat Creation and prompt updates
- [MDTUGPT-921](https://jiraeu.epam.com/browse/MDTUGPT-921) Integrate show case for EDP demo stand
- [MDTUGPT-958](https://jiraeu.epam.com/browse/MDTUGPT-958) Implement Assistant creation feature
- [MDTUGPT-968](https://jiraeu.epam.com/browse/MDTUGPT-968) Implement native streaming from agents for real-time LLM responses
- [MDTUGPT-1016](https://jiraeu.epam.com/browse/MDTUGPT-1016) Add ability to stop answer generation (like in ChatGPT)
- [MDTUGPT-865](https://jiraeu.epam.com/browse/MDTUGPT-865) Push documentation to project GIT when summary per file is chosen
- [MDTUGPT-1077](https://jiraeu.epam.com/browse/MDTUGPT-1077) Implement Dynamic LLM Model Selection for SaaS Deployment
- [MDTUGPT-1074](https://jiraeu.epam.com/browse/MDTUGPT-1074) Implement logic for creating PureChat chain when no tools, KB, or code repos are present
- [MDTUGPT-1079](https://jiraeu.epam.com/browse/MDTUGPT-1079) Refactor Tool Integration Process for AI Assistants

## [0.1.0] - 2023-09-25

### Changed
- [MDTUGPT-643](https://jiraeu.epam.com/browse/MDTUGPT-643) Add option for creating pure ChatGPT conversation
- [MDTUGPT-431](https://jiraeu.epam.com/browse/MDTUGPT-431) Improve programming languages support
- [MDTUGPT-600](https://jiraeu.epam.com/browse/MDTUGPT-600) Add ability to request indexing status
- [MDTUGPT-567](https://jiraeu.epam.com/browse/MDTUGPT-567) Improve prompt for better code formatting
