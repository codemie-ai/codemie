# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Resolves activity-event retention cutoffs, per domain and per event_type override.

`config.py`'s validator (Task 2) is the only place domain/event-type keys are checked;
these two functions only read already-validated values, falling back to the global
scalar `ACTIVITY_EVENTS_RETENTION_DAYS` when a domain or event_type has no override.
"""

from __future__ import annotations

from codemie.configs import config


def resolve_domain_cutoff_days(domain: str) -> int:
    return config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN.get(domain, config.ACTIVITY_EVENTS_RETENTION_DAYS)


def resolve_event_type_cutoff_days(event_type: str) -> int:
    return config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.get(event_type, config.ACTIVITY_EVENTS_RETENTION_DAYS)
