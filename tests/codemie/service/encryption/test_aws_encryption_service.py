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

import base64
from unittest.mock import MagicMock, patch

import pytest

from codemie.service.encryption.aws_encryption_service import AWSKMSEncryptionService


@pytest.fixture
def aws_service():
    with (
        patch('codemie.service.encryption.aws_encryption_service.boto3') as boto3,
        patch('codemie.service.encryption.aws_encryption_service.config') as config,
    ):
        config.AWS_KMS_KEY_ID = 'key-1'
        config.AWS_KMS_REGION = ''
        boto3.client.return_value = MagicMock()
        yield AWSKMSEncryptionService()


def test_encrypt_returns_base64_ciphertext(aws_service):
    aws_service.kms_client.encrypt.return_value = {'CiphertextBlob': b'cipher'}
    assert aws_service.encrypt('secret') == base64.b64encode(b'cipher').decode()


def test_decrypt_success(aws_service):
    aws_service.kms_client.decrypt.return_value = {'Plaintext': b'secret'}
    assert aws_service.decrypt(base64.b64encode(b'cipher').decode()) == 'secret'


def test_decrypt_kms_failure_returns_input(aws_service):
    aws_service.kms_client.decrypt.side_effect = RuntimeError('denied')
    data = base64.b64encode(b'cipher').decode()
    assert aws_service.decrypt(data) == data


def test_decrypt_invalid_base64_returns_input(aws_service):
    assert aws_service.decrypt('not base64!') == 'not base64!'
