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

from botocore.exceptions import ClientError

MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})
NO_SUCH_BUCKET = "NoSuchBucket"
HTTP_NOT_FOUND = 404


def is_missing_object_error(error: ClientError) -> bool:
    """True when an S3 error means the object does not exist.

    A 404 status with any code other than NoSuchBucket counts as missing; AccessDenied never does.
    """
    error_data = error.response.get("Error", {})
    code = str(error_data.get("Code", ""))
    if code in MISSING_CODES:
        return True
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == HTTP_NOT_FOUND and code != NO_SUCH_BUCKET
