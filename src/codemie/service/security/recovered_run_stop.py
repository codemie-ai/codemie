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

"""Stop of a recovered run that needs a user token it does not have."""

from codemie.configs import logger
from codemie.core.exceptions import UserTokenRequiredException, user_token_required_payload
from codemie.rest_api.security.user_context import is_recovered_run


def stop_if_recovered_run(reason: str, step_kind: str) -> None:
    """Stop a run that automatic recovery restarted: the step needs a user token it does not have.

    Other runs keep their own behaviour. The payload holds constants only.
    """
    if is_recovered_run():
        logger.warning(f"{reason}: stopping the recovered run")
        raise UserTokenRequiredException(user_token_required_payload(step_kind))
