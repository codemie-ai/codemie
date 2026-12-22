# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from __future__ import annotations

from collections.abc import Sequence
from typing import NoReturn

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException

CHECK_FAILED_MESSAGE = "Access check failed"
NOT_FOUND_MESSAGE = "Not found"


class AcsError(ExtendedHTTPException):
    def __init__(self) -> None:
        super().__init__(code=500, message=CHECK_FAILED_MESSAGE, details=None, help=None)


class AcsNotFoundError(ExtendedHTTPException):
    def __init__(self) -> None:
        super().__init__(code=404, message=NOT_FOUND_MESSAGE, details=None, help=None)


class NoCheckError(Exception):
    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def raise_check_failed(site: str, cause: str, exc: BaseException | None = None) -> NoReturn:
    message = f"acs_check_failed: site={site}, cause={cause}, domain=acs"
    if exc is None:
        logger.error(message)
        raise AcsError
    failure = RuntimeError(message)
    failure.__cause__ = exc
    logger.error(message, exc_info=failure)
    raise AcsError from exc


class RegistryInvalidError(ValueError):
    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("the ACS registry is invalid:\n" + "\n".join(f"- {problem}" for problem in problems))
        self.problems = tuple(problems)


class RegistryWaitTimeoutError(RuntimeError):
    def __init__(self, revision: int, database_revision: int | None) -> None:
        super().__init__(f"the database ACS registry revision {database_revision} did not reach {revision} in time")
        self.revision = revision
        self.database_revision = database_revision
