# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Workflow REST API actor."""

from typing import Optional

import httpx

from codemie.configs import logger
from codemie.core.workflow_models import CreateWorkflowExecutionRequest
from codemie.rest_api.models.scheduler_run import RunMetrics
from codemie.rest_api.security.authentication import sign_internal_request
from codemie.triggers.actor_outcomes import ActorOutcome, InvocationResult
from codemie.triggers.config import BASE_API_URL


async def invoke_workflow(
    workflow_id: str, user_id: str, job_id: str, task: Optional[str] = "Do it", url: str = BASE_API_URL
) -> InvocationResult | ActorOutcome | None:
    """Invoke workflow"""
    try:
        headers = {
            'Content-Type': 'application/json',
            **sign_internal_request(user_id),
        }
        full_url = f'{url.rstrip("/")}/v1/workflows/{workflow_id}/executions'
        data = CreateWorkflowExecutionRequest(user_input=task).dict()
        logger.info(
            'Invoking triggered actor "invoke_workflow". job_id: %s, workflow_id: %s, url: %s',
            job_id,
            workflow_id,
            full_url,
        )
        async with httpx.AsyncClient() as client:
            response = await client.post(url=full_url, headers=headers, json=data, timeout=600)
            response.raise_for_status()
        logger.info('Workflow invoked successfully. job_id: %s, workflow_id: %s', job_id, workflow_id)
        try:
            body = response.json()
        except Exception:
            logger.warning('Could not parse workflow response body as JSON. job_id: %s', job_id)
            return None
        result: InvocationResult = {}
        if body.get("execution_id"):
            result["resource_execution_id"] = body["execution_id"]
        tokens = body.get("tokens_usage") or {}
        if tokens.get("input_tokens") is not None:
            # The flags are stored with the cost: without them the snapshot would freeze the
            # "nothing settled yet" zero of a still-pending execution as a final $0.
            result["metrics"] = RunMetrics.from_usage(
                tokens.get("input_tokens"),
                tokens.get("output_tokens"),
                tokens.get("money_spent"),
                pending=bool(tokens.get("money_spent_pending")),
                unavailable=bool(tokens.get("money_spent_unavailable")),
            ).model_dump()
        return result or None
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        logger.error('Failed to invoke workflow. job_id: %s, workflow_id: %s, error: %s', job_id, workflow_id, str(e))
        status_code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
        reason = f"HTTP {status_code}" if status_code else type(e).__name__
        return {"status": "failed", "reason": f"Failed to invoke workflow: {reason}"}
