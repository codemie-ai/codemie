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

import inspect
import logging
import threading
from abc import abstractmethod
from functools import cache, wraps
from collections.abc import Callable
from typing import Any, ClassVar, Tuple

from pydantic import BaseModel, Field, PrivateAttr, create_model

from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.git.repo_scope import BRANCH_TRACKING_TOOLS, BranchArg, RepoWrapperPool, shown_repo_link
from codemie_tools.git.utils import GitCredentials

logger = logging.getLogger(__name__)

REPO_LINK_DESCRIPTION = (
    "URL of the repository to work on, e.g. https://github.com/org/repo. "
    "Take it from the assistant instructions; never guess one."
)
BRANCH_DESCRIPTION = (
    "Branch to work on. Take it from the assistant instructions. Optional after you created or switched to a "
    "branch in this repository: that branch is then used."
)
BASE_BRANCH_FOR_CREATE_DESCRIPTION = (
    "Existing branch to create the new branch from. Optional: the repository's default branch when omitted."
)
PR_SOURCE_DESCRIPTION = (
    "Branch holding the changes (pull request source). Optional after you created or switched to a branch."
)
PR_TARGET_DESCRIPTION = "Branch to merge into. Optional: the repository's default branch when omitted."

# Provider fields a per-call pull request schema replaces with branch/base_branch.
_PR_BRANCH_FIELDS = ("source_branch", "base_branch")


@cache
def with_repo_args(schema: type[BaseModel] | None, branch_arg: BranchArg = BranchArg.WORK) -> type[BaseModel]:
    """Tool input schema extended with the per-call repository arguments that branch_arg calls for."""
    base = schema or BaseModel
    repo_args: dict[str, Any] = {"repo_link": (str, Field(description=REPO_LINK_DESCRIPTION))}
    if branch_arg == BranchArg.WORK:
        repo_args["branch"] = (str | None, Field(default=None, description=BRANCH_DESCRIPTION))
    elif branch_arg == BranchArg.BASE:
        repo_args["branch"] = (str | None, Field(default=None, description=BASE_BRANCH_FOR_CREATE_DESCRIPTION))
    elif branch_arg == BranchArg.PULL_REQUEST:
        # The provider's own source/target fields are replaced, so the model is rebuilt without them.
        own = {
            name: (info.annotation, info) for name, info in base.model_fields.items() if name not in _PR_BRANCH_FIELDS
        }
        return create_model(
            f"{base.__name__}WithRepo",
            **own,
            **repo_args,
            branch=(str | None, Field(default=None, description=PR_SOURCE_DESCRIPTION)),
            base_branch=(str | None, Field(default=None, description=PR_TARGET_DESCRIPTION)),
        )
    return create_model(f"{base.__name__}WithRepo", __base__=base, **repo_args)


def _repo_scoped(execute: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a tool's execute so a per-call tool binds the named repository and branches first.

    execute is wrapped (not _run) because workflow tool nodes and standalone invocation call
    execute(**tool_args) directly, so the required branches are enforced by the pool's bind.
    """
    parameters = inspect.signature(execute).parameters

    @wraps(execute)
    def scoped_execute(
        self,
        *args: Any,
        repo_link: str | None = None,
        branch: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if self.repo_pool is None:
            return execute(self, *args, **kwargs)
        with self._repo_lock:
            # A subclass execute calling super().execute() must not re-bind without the repository.
            if self._repo_binding_depth > 0:
                return execute(self, *args, **kwargs)
            branch_arg = type(self).branch_arg
            base_branch = None
            if branch_arg == BranchArg.PULL_REQUEST:
                base_branch = kwargs.pop("base_branch", None)
            # The repository stays bound until execute returns, so a concurrent call on it cannot
            # switch the branch while this one works.
            with self.repo_pool.bind(
                repo_link,
                branch,
                branch_arg=branch_arg,
                base_branch=base_branch,
                track=self.name in BRANCH_TRACKING_TOOLS,
            ) as (
                wrapper,
                creds,
            ):
                wrapper_attr = "repo_wrapper" if "repo_wrapper" in type(self).model_fields else "api_wrapper"
                setattr(self, wrapper_attr, wrapper)
                self.credentials = creds
                if branch_arg == BranchArg.PULL_REQUEST:
                    # The provider's execute uses these directly: pass the branches bind resolved.
                    pool = self.repo_pool
                    if "base_branch" in parameters:
                        kwargs["base_branch"] = getattr(wrapper, pool.base_branch_attr)
                    if "source_branch" in parameters:
                        kwargs["source_branch"] = getattr(wrapper, pool.active_branch_attr)
                self._repo_binding_depth += 1
                try:
                    return execute(self, *args, **kwargs)
                finally:
                    self._repo_binding_depth -= 1

    return scoped_execute


class RepoScopedTool(CodeMieTool):
    """Curated Git tool.

    Bound to a Code data source it keeps its wrapper and schema. Built with a repo_pool (no data
    source) it takes repo_link/branch on every call and binds the pooled wrapper before executing.
    """

    # RepoWrapperPool (selected integration): per-call repository resolution when set.
    repo_pool: RepoWrapperPool | None = Field(default=None, exclude=True)
    _repo_lock: threading.RLock = PrivateAttr(default_factory=threading.RLock)
    _repo_binding_depth: int = PrivateAttr(default=0)
    # Which per-call branch arguments this tool takes (see BranchArg).
    branch_arg: ClassVar[BranchArg] = BranchArg.WORK

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "execute" in cls.__dict__:
            cls.execute = _repo_scoped(cls.__dict__["execute"])

    def model_post_init(self, context: Any) -> None:
        super().model_post_init(context)
        if self.repo_pool is not None:
            self.args_schema = with_repo_args(self.args_schema, type(self).branch_arg)

    def _arguments_for_display(self, arguments: Any) -> Any:
        if not isinstance(arguments, dict):
            return "<tool input omitted>"
        if arguments.get("repo_link") is None:
            return arguments
        return {**arguments, "repo_link": shown_repo_link(arguments["repo_link"])}

    def scope_to(self, repo_pool: RepoWrapperPool) -> None:
        """Switch a tool built without a repository to per-call repository resolution."""
        if self.repo_pool is None:
            self.repo_pool = repo_pool
            self.args_schema = with_repo_args(self.args_schema, type(self).branch_arg)


class UpdateFileGitTool(RepoScopedTool):
    credentials: GitCredentials
    llm_model: str
    handle_tool_error: bool = True

    def execute(self, file_path: str, task_details: str, commit_message: str, *args):
        try:
            legacy_content = self.read_file(file_path)
            result_content, edits = self.update_content(legacy_content, task_details)
            self.update_file(file_path, result_content, commit_message)
        except Exception as e:
            logger.error(f"Error during updating file {file_path}: {e}")
            return f"Error: {str(e)}"
        return f"Changes have been successfully applied to the file {file_path}:\n{edits}"

    @abstractmethod
    def read_file(self, file_path):
        pass

    @abstractmethod
    def update_content(self, legacy_content: str, task_details: str) -> Tuple[str, str]:
        """
        Abstract method to update the content of a file based on the given task details.

        Parameters:
        legacy_content (str): The current content of the file where changes should be made.
        task_details (str): The task that should be implemented in the file content.

        Returns:
        Tuple[str, str]: A tuple containing:
            - The new file content that has the task implemented.
            - A list of edits that were applied during the update.
        """
        pass

    @abstractmethod
    def update_file(self, file_path, new_content, commit_message):
        pass
