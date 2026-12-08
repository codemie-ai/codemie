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

"""The conversation live feed's wake: one process's hub (``hub.py``), the post-commit hook that wakes it with the keys
``service/feed_wake.py`` marked, the cross-process LISTEN/NOTIFY relay (``listener.py``) and their start and stop
(``runtime.py``). Neutral on purpose: it imports neither the assistant side nor CodeMinions, so the feed, which is
always on, and the CodeMinions bridge both use it; the bridge adds its own commit work through ``hub.observe``.
"""
