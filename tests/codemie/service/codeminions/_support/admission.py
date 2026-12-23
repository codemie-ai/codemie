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

"""The admission gate that does nothing, for a test whose sqlite holds no quota tables and which is not about admission.
Pass it as ``CodeMinionsSessionRepository(engine, admit=no_admit)``; a test of admission uses the real gate instead."""

from datetime import datetime
from typing import Any

from sqlmodel import Session


def no_admit(db: Session, session: Any, now: datetime) -> None:
    """Admit every write: the ``Admit`` signature, no check."""
