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

"""Diagnostic log of how the context variables of an agent prompt template resolved. Never logs values.

The prompt build renders the task and one bare placeholder per variable in a single `process_values_with_overlay`
call, so the context is resolved once; `log_context_resolution` reads the placeholders' rendered text from its result.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from jinja2 import Template, TemplateSyntaxError

from codemie.configs import logger
from codemie.workflows.contracts.jinja_analysis import TemplateAnalysisCapReached, extract_context_names

# Keys of the sources of the render. Neither is an identifier, so no template variable can have either name.
TASK_KEY = "<task>"
_PLACEHOLDER_KEY = "<variable:{name}>"


@dataclass(frozen=True)
class TemplateNames:
    """The context variables a task template references, and why it could not be analysed, if it could not."""

    names: tuple[str, ...] = ()
    parse_failed: bool = False
    flags: str = ""


@lru_cache(maxsize=128)
def analyze_template(task: str) -> TemplateNames:
    """The context variables `task` references. An invalid or too large template yields none and says why.

    Cached: a fan-out analyses the same task once, not per item.
    """
    try:
        Template(task)
        return TemplateNames(names=extract_context_names(task))
    except TemplateAnalysisCapReached:
        return TemplateNames(flags=" analysis_capped=True")
    except TemplateSyntaxError:
        return TemplateNames(parse_failed=True)
    except Exception:  # noqa: BLE001 - diagnostics must never break prompt building
        return TemplateNames(flags=" analysis_error=True")


def placeholder_sources(names: Iterable[str]) -> dict[str, str]:
    """One bare placeholder per variable, keyed so that it can be read back from the render's result."""
    return {_PLACEHOLDER_KEY.format(name=name): "{{ " + name + " }}" for name in names}


def log_context_resolution(
    analysis: TemplateNames,
    rendered: Mapping[str, Any],
    node_name: str,
    iteration: object = None,
    total: object = None,
) -> None:
    """Log which template variables resolved, rendered empty or unresolved, or are absent from the context.

    `rendered` is the result of the render that carried the `placeholder_sources` of the names found in the context
    and the item: a name with no placeholder in it is absent.
    """
    absent = [name for name in analysis.names if _PLACEHOLDER_KEY.format(name=name) not in rendered]
    present = [name for name in analysis.names if name not in absent]
    resolved = [name for name in present if _rendered_text(name, rendered)]
    unresolved = [name for name in present if name not in resolved]
    iteration_info = "".join(
        f" {label}={value}" for label, value in (("iteration", iteration), ("total", total)) if value is not None
    )
    message = (
        f"agent_context_resolution node={node_name}{iteration_info} "
        f"resolved={resolved} present_unresolved={unresolved} absent_from_context={absent} "
        f"parse_failed={analysis.parse_failed}{analysis.flags}"
    )
    if analysis.parse_failed or absent or unresolved or analysis.flags:
        logger.warning(message)
    else:
        logger.info(message)


def _rendered_text(name: str, rendered: Mapping[str, Any]) -> bool:
    """True when the variable's placeholder rendered non-empty text that is not the raw placeholder."""
    text = rendered.get(_PLACEHOLDER_KEY.format(name=name))
    return isinstance(text, str) and bool(text.strip()) and text != "{{ " + name + " }}"
