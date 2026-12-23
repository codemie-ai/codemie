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

import contextvars
import json
import logging
import uvicorn.logging

from logging.config import dictConfig
from typing import Any, Dict, TypedDict

from codemie.configs.config import config
from codemie.configs.script_call_log_guard import guarded_record_factory, install_script_call_log_guard
from pydantic import BaseModel


class LoggingContextSnapshot(TypedDict):
    uuid: str
    user_id: str
    conversation_id: str
    username: str
    model_access: Any


class LogFormatter(uvicorn.logging.DefaultFormatter):
    def format(self, record):
        if record.exc_info:
            record.msg = repr(super().formatException(record.exc_info))
            if config.is_local:
                record.msg = record.msg.replace("\\n", "\n")
            record.exc_info = None
            record.exc_text = None
            record.levelname = "ERROR"

        result = super().format(record)
        return result


class LogConfig(BaseModel):
    """Logging configuration to be set for the server"""

    LOGGER_NAME: str = "codemie"
    LOCAL_LOG_FORMAT: str = (
        'Timestamp: %(asctime)s | Level: %(levelname)s | UUID: %(uuid)s \n'
        'User ID: %(user_id)s | Conversation ID: %(conversation_id)s\n'
        'Trace ID: %(trace_id)s | Span ID: %(span_id)s\n'
        'Message: %(message)s\n'
    )

    LOG_FORMAT: str = (
        '{"timestamp": "%(asctime)s", "level": "%(levelname)s", '
        '"uuid": "%(uuid)s", "user_id": "%(user_id)s", '
        '"conversation_id": "%(conversation_id)s", '
        '"trace_id": "%(trace_id)s", "span_id": "%(span_id)s", '
        '"message": "%(message)s"}'
    )

    version: int = 1
    disable_existing_loggers: bool = False
    formatters: Dict[str, Any] = {}
    handlers: Dict[str, Any] = {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
        },
    }
    loggers: Dict[str, Any] = {
        LOGGER_NAME: {"handlers": ["default"], "level": config.LOG_LEVEL.upper(), "propagate": False},
        LOGGER_NAME + "_tools": {"handlers": ["default"], "level": config.LOG_LEVEL.upper(), "propagate": False},
        LOGGER_NAME + "_enterprise": {"handlers": ["default"], "level": config.LOG_LEVEL.upper(), "propagate": False},
    }

    def set_formatters(self):
        """Set the format according to the environment"""
        fmt = self.LOCAL_LOG_FORMAT if config.is_local else self.LOG_FORMAT

        self.formatters = {
            "default": {
                "()": LogFormatter,
                "fmt": fmt,
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        }


logging_uuid = contextvars.ContextVar("uuid")
logging_user_id = contextvars.ContextVar("user_id")
current_username = contextvars.ContextVar("username", default="unknown")
logging_conversation_id = contextvars.ContextVar("conversation_id")
# Guarded: a record created while a script tool call runs is redacted (see script_call_log_guard).
old_factory = guarded_record_factory(logging.getLogRecordFactory())


def json_serial(obj):
    """JSON serializer for objects not serializable by default json code"""
    if isinstance(obj, Exception):
        # Create a dictionary to represent the exception
        exception_data = {'type': obj.__class__.__name__, 'message': str(obj)}
        # For JSONDecodeError, include additional details
        if isinstance(obj, json.JSONDecodeError):
            exception_data['lineno'] = obj.lineno
            exception_data['colno'] = obj.colno
            exception_data['pos'] = obj.pos
            exception_data['doc'] = obj.doc
        return exception_data
    return str(obj)


# Sentinel used inside set_logging_info: keep whatever is already in the ContextVar.
_LOGGING_CONVERSATION_ID_OMIT = object()


def record_factory(*args, **kwargs):
    """
    Set a UUID for each log record
    """
    record = old_factory(*args, **kwargs)
    record.uuid = logging_uuid.get('-')
    record.user_id = logging_user_id.get('-')
    record.conversation_id = logging_conversation_id.get('-')

    # make message json safe
    record.msg = process_record_msg(record.msg)

    # Inject the current OTel trace/span IDs so every log line can be correlated
    # with a trace in Jaeger/Tempo. Import inside the factory to avoid a circular
    # import (logger.py is loaded before otel_config.py is fully initialised).
    # Gracefully falls back to '-' when OTEL is disabled or no span is active.
    try:
        from opentelemetry import trace as otel_trace

        ctx = otel_trace.get_current_span().get_span_context()
        if ctx.is_valid:
            record.trace_id = format(ctx.trace_id, '032x')
            record.span_id = format(ctx.span_id, '016x')
        else:
            record.trace_id = '-'
            record.span_id = '-'
    except Exception:
        record.trace_id = '-'
        record.span_id = '-'

    return record


def process_record_msg(msg):
    if config.is_local:
        return msg

    return json.dumps(msg, default=json_serial)[1:-1]


def set_logging_info(
    uuid: str = '-',
    user_id: str = '-',
    conversation_id: str | None = None,
    username: str = "-",
):
    """
    Set correlation fields for the current log record.

    When ``conversation_id`` is omitted or ``None`` (default), an already-bound
    conversation_id is preserved instead of being wiped back to ``-``. This is
    common when callers only refresh uuid/user_id. Pass ``'-'`` to clear it.
    """
    # Prevent sending nullable attributes
    uuid = uuid if uuid is not None else '-'
    user_id = user_id if user_id is not None else '-'
    username = username if username is not None else '-'
    if conversation_id is None:
        conversation_id = _LOGGING_CONVERSATION_ID_OMIT
    if conversation_id is _LOGGING_CONVERSATION_ID_OMIT:
        conversation_id = logging_conversation_id.get('-')
    logging_uuid.set(uuid)
    logging_user_id.set(user_id)
    current_username.set(username)
    logging_conversation_id.set(conversation_id)

    logging.setLogRecordFactory(record_factory)


def copy_logging_context() -> LoggingContextSnapshot:
    """
    Capture current logging ContextVar values for propagation into forked tasks/threads.

    Returns a LoggingContextSnapshot that can be passed to
    restore_logging_context() inside the forked execution unit.

    Usage:
        # At hedge initiation point (parent context):
        ctx_snapshot = copy_logging_context()

        # Inside the hedged task (before any logger call):
        restore_logging_context(ctx_snapshot)
    """
    from codemie.service.llm.model_access_context import current_scope

    return {
        "uuid": logging_uuid.get("-"),
        "user_id": logging_user_id.get("-"),
        "conversation_id": logging_conversation_id.get("-"),
        "username": current_username.get("unknown"),
        "model_access": current_scope(),
    }


def restore_logging_context(snapshot: LoggingContextSnapshot) -> None:
    """
    Restore logging ContextVar values captured by copy_logging_context().
    Must be called at the start of a forked task/thread, before any logging.
    Also re-enters the model-access scope, so the fork shares the request's cohort and override entries.
    """
    from codemie.service.llm.model_access_context import enter_scope

    enter_scope(snapshot.get("model_access"))
    set_logging_info(
        uuid=snapshot["uuid"],
        user_id=snapshot["user_id"],
        conversation_id=snapshot["conversation_id"],
        username=snapshot["username"],
    )


logging.setLogRecordFactory(record_factory)

# Setup logger
log_config = LogConfig(LOG_LEVEL=config.LOG_LEVEL)
log_config.set_formatters()
dictConfig(log_config.model_dump())
logger = logging.getLogger(log_config.LOGGER_NAME)

install_script_call_log_guard()
