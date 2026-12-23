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


from codemie.datasource.loader.file_processor_pool import maybe_pool_submit


def square(x):
    return x * x


def nested_square(x):
    return maybe_pool_submit(square, x)


def plain_initializer(*args, **kwargs):
    return None


def acting_user():
    from codemie.service.llm.model_access_context import current_user_id

    return current_user_id()
