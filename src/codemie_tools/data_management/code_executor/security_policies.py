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

"""
Security policy for code execution in shared sandbox environments.

This module provides YAML-based security policy loading for multi-tenant
code execution environments.
"""

import logging
import re
from pathlib import Path
from typing import Optional, Dict, Any

import yaml
from llm_sandbox.language_handlers.python_handler import PythonHandler
from llm_sandbox.security import SecurityPolicy, SecurityPattern, RestrictedModule, SecurityIssueSeverity

from codemie_tools.data_management.code_executor.ast_security_checker import check_code_with_ast
from codemie_tools.data_management.code_executor.code_masker import (
    MAX_VALIDATED_CODE_CHARS,
    compact_whitespace,
    mask_code,
)
from codemie_tools.data_management.code_executor.security_violation import (
    MAX_FRAGMENT_CHARS,
    LocatedViolation,
    canonicalize,
    clip_fragment,
    line_starts,
    offset_to_line_col,
)

logger = logging.getLogger(__name__)


class _RawTextPattern(SecurityPattern):
    """A custom-YAML pattern, matched on the canonical code with string and comment content intact."""


class _SecurityPolicyLoader:
    """Internal YAML-based security policy loader."""

    SEVERITY_MAP = {
        "NONE": SecurityIssueSeverity.SAFE,  # primary name
        "SAFE": SecurityIssueSeverity.SAFE,  # deprecated alias
        "LOW": SecurityIssueSeverity.LOW,
        "MEDIUM": SecurityIssueSeverity.MEDIUM,
        "HIGH": SecurityIssueSeverity.HIGH,
    }

    @classmethod
    def load_from_yaml(cls, yaml_path: Path) -> SecurityPolicy:
        """Load security policy from YAML file."""
        if not yaml_path.exists():
            raise FileNotFoundError(f"Security policy YAML file not found: {yaml_path}")

        try:
            with open(yaml_path, 'r') as f:
                config = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ValueError(f"Failed to parse YAML file: {e}") from e

        return cls._build_policy_from_config(config)

    @classmethod
    def _build_policy_from_config(cls, config: Dict[str, Any]) -> SecurityPolicy:
        """Build SecurityPolicy from parsed YAML configuration."""
        # Validate version
        version = config.get("version")
        if version and version != "1.0":
            logger.warning(f"Unsupported policy version: {version}, expected 1.0")

        # Severity threshold should NOT be in YAML - it's set separately via config
        # Use SAFE as placeholder since it will be overridden anyway
        if "severity_threshold" in config:
            logger.warning(
                "severity_threshold in YAML is ignored. "
                "Use CODE_EXECUTOR_SECURITY_THRESHOLD environment variable instead."
            )

        # Create base policy with SAFE (will be overridden by caller)
        policy = SecurityPolicy(severity_threshold=SecurityIssueSeverity.SAFE, restricted_modules=[])

        # Load restricted modules
        for module_config in config.get("restricted_modules", []):
            policy.restricted_modules.append(cls._parse_restricted_module(module_config))

        # Load security patterns
        for pattern_config in config.get("patterns", []):
            policy.add_pattern(cls._parse_security_pattern(pattern_config))

        logger.debug(
            f"Loaded policy from YAML: modules={len(policy.restricted_modules)}, patterns={len(policy.patterns or [])}"
        )

        return policy

    @classmethod
    def _parse_restricted_module(cls, module_config: Dict[str, Any]) -> RestrictedModule:
        """Parse restricted module from configuration."""
        if not isinstance(module_config, dict):
            raise ValueError(f"Invalid module config format: {module_config}")

        name = module_config.get("name")
        if not name:
            raise ValueError("Module configuration missing 'name' field")

        return RestrictedModule(
            name=name,
            description=module_config.get("description", ""),
            severity=cls._parse_severity(module_config.get("severity", "NONE")),
        )

    @classmethod
    def _parse_security_pattern(cls, pattern_config: Dict[str, Any]) -> SecurityPattern:
        """Parse security pattern from configuration."""
        if not isinstance(pattern_config, dict):
            raise ValueError(f"Invalid pattern config format: {pattern_config}")

        pattern = pattern_config.get("pattern")
        if not pattern:
            raise ValueError("Pattern configuration missing 'pattern' field")

        return SecurityPattern(
            pattern=pattern,
            description=pattern_config.get("description", ""),
            severity=cls._parse_severity(pattern_config.get("severity", "NONE")),
        )

    @classmethod
    def _parse_severity(cls, severity: Any) -> SecurityIssueSeverity:
        """Parse severity level from string, int, or enum."""
        if isinstance(severity, SecurityIssueSeverity):
            return severity

        if isinstance(severity, str):
            severity_upper = severity.upper()
            if severity_upper not in cls.SEVERITY_MAP:
                valid = [k for k in cls.SEVERITY_MAP if k != "SAFE"]  # exclude deprecated alias from error
                raise ValueError(f"Invalid severity level: {severity}. Must be one of: {', '.join(valid)}")
            return cls.SEVERITY_MAP[severity_upper]

        if isinstance(severity, int):
            try:
                return SecurityIssueSeverity(severity)
            except ValueError:
                raise ValueError(
                    f"Invalid severity level: {severity}. Must be 0 (NONE), 1 (LOW), 2 (MEDIUM), or 3 (HIGH)"
                )

        raise ValueError(f"Invalid severity type: {type(severity)}")


def translate_security_threshold(security_threshold: SecurityIssueSeverity) -> SecurityIssueSeverity:
    """Translate CodeMie's user-facing security_threshold (LOW=permissive .. HIGH=strict) into
    the internal enforcement cutoff the existing severity >= cutoff comparisons already consume.
    The upstream llm_sandbox.SecurityPolicy.severity_threshold field, and every comparison that
    reads it, keep the opposite ("block when severity >= threshold") convention; this is the
    single point where the two meanings are reconciled, so no comparison operator is rewritten.
    """
    return {
        SecurityIssueSeverity.SAFE: SecurityIssueSeverity.SAFE,
        SecurityIssueSeverity.LOW: SecurityIssueSeverity.HIGH,
        SecurityIssueSeverity.MEDIUM: SecurityIssueSeverity.MEDIUM,
        SecurityIssueSeverity.HIGH: SecurityIssueSeverity.LOW,
    }[security_threshold]


def get_codemie_security_policy(
    severity_threshold: Optional[SecurityIssueSeverity] = None, yaml_config_path: Optional[Path] = None
) -> SecurityPolicy:
    """
    Get the CodeMie security policy from YAML configuration.

    Simple logic:
    - If severity_threshold is None → Return empty policy (no restrictions)
    - If severity_threshold is set AND yaml_config_path is None → Load default_security_policies.yaml
    - If severity_threshold is set AND yaml_config_path provided → Load from yaml_config_path (error if not found)

    The YAML file defines:
    - System operations (os, subprocess, sys manipulation)
    - File system operations (shutil, pathlib, glob, tempfile)
    - Network operations (socket, urllib, httpx)
    - HTTP operations with configurable severity levels
    - Process/thread manipulation (threading, multiprocessing)
    - Code evaluation/compilation (eval, exec, compile)
    - Inspection/introspection modules (inspect, importlib)
    - Dangerous code patterns (regex-based detection)

    Args:
        severity_threshold: How strict enforcement should be. A higher threshold blocks more.
                          If None, no restrictions are applied (empty policy).
                          NONE: enforcement disabled, blocks nothing.
                          LOW: permissive, blocks HIGH severity entries only.
                          MEDIUM: moderate, blocks MEDIUM and HIGH severity entries.
                          HIGH: strict, blocks LOW, MEDIUM and HIGH severity entries.
                          This value is translated to the upstream library's severity
                          cutoff before being stored on the returned SecurityPolicy.
        yaml_config_path: Optional path to YAML configuration file.
                         If not provided, loads default_security_policies.yaml.
                         If provided, must exist or FileNotFoundError is raised.

    Returns:
        SecurityPolicy: Configured security policy loaded from YAML

    Raises:
        FileNotFoundError: If yaml_config_path provided but file doesn't exist
        ValueError: If YAML file format is invalid

    Examples:
        # No restrictions (severity_threshold is None)
        policy = get_codemie_security_policy(severity_threshold=None)

        # Use default policy with LOW severity
        policy = get_codemie_security_policy(severity_threshold=SecurityIssueSeverity.LOW)

        # Use custom policy file
        policy = get_codemie_security_policy(
            severity_threshold=SecurityIssueSeverity.MEDIUM,
            yaml_config_path=Path("my_policy.yaml")
        )
    """
    # If severity_threshold is None, return empty policy (no restrictions)
    if severity_threshold is None:
        logger.debug("Security policy: UNRESTRICTED (no threshold specified)")
        return None

    # Load from YAML
    if not yaml_config_path:
        # Load default policy
        default_policy_path = Path(__file__).parent / "default_security_policies.yaml"
        if not default_policy_path.exists():
            raise FileNotFoundError(f"Default security policy not found: {default_policy_path}")
        logger.debug(f"Loading default security policy: {default_policy_path.name}")
        policy = _SecurityPolicyLoader.load_from_yaml(default_policy_path)
    else:
        # Load from provided path (must exist)
        if not yaml_config_path.exists():
            raise FileNotFoundError(f"Security policy file not found: {yaml_config_path}")
        logger.debug(f"Loading custom security policy: {yaml_config_path}")
        logger.warning(
            "Custom security policy %s: its patterns are matched on the raw code, including the "
            "content of strings and comments, unlike the default policy whose patterns run on masked "
            "code. Data inside a string that contains a pattern's text is therefore rejected.",
            yaml_config_path.name,
        )
        policy = _SecurityPolicyLoader.load_from_yaml(yaml_config_path)
        policy.patterns = [_RawTextPattern(**pattern.model_dump()) for pattern in policy.patterns or []]

    # Set severity threshold from config (YAML doesn't contain threshold).
    # `severity_threshold` here is CodeMie's user-facing strictness value (LOW=permissive ..
    # HIGH=strict); translate it into the internal enforcement cutoff before storing it, since
    # `policy.severity_threshold` (and every comparison downstream that reads it) keeps the
    # upstream "block when severity >= threshold" convention.
    policy.severity_threshold = translate_security_threshold(severity_threshold)
    logger.debug(
        f"Applied severity threshold: {severity_threshold.name} (internal cutoff: {policy.severity_threshold.name})"
    )

    return policy


def get_restricted_module_names(
    severity_threshold: Optional[SecurityIssueSeverity] = None, yaml_config_path: Optional[Path] = None
) -> list[str]:
    """
    Get the names of the modules that the given strictness threshold blocks.

    This function is useful for dynamically generating lists of blocked modules
    for tool descriptions and documentation based on the configured security level.

    Args:
        severity_threshold: How strict enforcement should be. A higher threshold
                          blocks — and therefore returns — more modules.
                          If None, returns empty list (no restrictions).
                          NONE: returns nothing (enforcement disabled)
                          LOW: returns only HIGH severity modules
                          MEDIUM: returns modules with MEDIUM and HIGH severity
                          HIGH: returns modules with LOW, MEDIUM, and HIGH severity
        yaml_config_path: Optional path to YAML configuration file.
                         If not provided, loads default_security_policies.yaml.

    Returns:
        List of module names that are restricted at the given threshold,
        sorted alphabetically for consistent output.

    Example:
        >>> # LOW is permissive: only the HIGH severity modules are blocked.
        >>> get_restricted_module_names(SecurityIssueSeverity.LOW)
        ['compile', 'eval', 'exec', 'httpx', 'multiprocessing', 'os', ...]

        >>> # HIGH is strict: LOW, MEDIUM and HIGH severity modules are all blocked.
        >>> get_restricted_module_names(SecurityIssueSeverity.HIGH)
        ['compile', 'eval', 'exec', 'glob', 'httpx', 'importlib', 'inspect', ...]

        >>> get_restricted_module_names(None)
        []
    """
    # If no threshold, return empty list
    if severity_threshold is None:
        return []

    # Get the full security policy from YAML
    policy = get_codemie_security_policy(severity_threshold=severity_threshold, yaml_config_path=yaml_config_path)

    # Extract module names from restricted modules that meet the severity threshold.
    # `severity_threshold` here is CodeMie's user-facing strictness value; translate it into the
    # internal enforcement cutoff before comparing, matching `get_codemie_security_policy`.
    internal_cutoff = translate_security_threshold(severity_threshold)
    restricted_names = [module.name for module in policy.restricted_modules if module.severity >= internal_cutoff]

    # Return sorted list for consistent output
    return sorted(restricted_names)


def _too_large_violation() -> LocatedViolation:
    return LocatedViolation(
        pattern="<code-too-large>",
        description="Code too large to validate",
        severity=SecurityIssueSeverity.HIGH,
        fragment="",
        line=1,
        column=1,
    )


def _expand_patterns(policy: SecurityPolicy) -> list[SecurityPattern]:
    """Default and custom patterns plus one import regex per restricted module (policy is not mutated)."""
    patterns: list[SecurityPattern] = list(policy.patterns or [])
    if policy.restricted_modules:
        handler = PythonHandler(logger=logger)
        for module in policy.restricted_modules:
            patterns.append(
                SecurityPattern(
                    pattern=handler.get_import_patterns(module.name),
                    description=module.description,
                    severity=module.severity,
                )
            )
    return patterns


def _visible_span(canonical: str, start: int, end: int) -> tuple[int, int]:
    """Trim whitespace off both ends of a match span so it points at the visible text.

    Whitespace is decided on the canonical text (the masked view blanks content with a
    non-whitespace placeholder, and both texts have equal length). A span that is empty or
    entirely whitespace keeps its original start and end.
    """
    visible_start = start
    while visible_start < end and canonical[visible_start].isspace():
        visible_start += 1
    if visible_start == end:
        return start, end
    visible_end = end
    while visible_end > visible_start and canonical[visible_end - 1].isspace():
        visible_end -= 1
    return visible_start, visible_end


def check_security_policy(policy: SecurityPolicy, code: str) -> tuple[bool, list[SecurityPattern]]:
    """Run the security policy check against rendered Python code (JOBS mode).

    Two layers, both on the canonical text (``\r\n`` and lone ``\r`` become ``\n``):

    1. AST-based analysis: detects bypass techniques like ``__import__``, ``exec``/``eval``,
       ``__builtins__`` access, and rejects code that does not parse (fail closed).
    2. Regex analysis. Default and restricted-module patterns run on a masked view of the code in
       which string and comment content is blanked, so data such as a ``tojson`` literal is not
       scanned as code. Masking falls back to the unmasked text on any doubt. Each whitespace run
       of that view is cut to one character first (the import regexes are quadratic on a long
       run) and match offsets are mapped back to the canonical text. Patterns from a custom YAML
       run on the canonical text, so a rule on a literal argument keeps blocking.

    Code longer than ``MAX_VALIDATED_CODE_CHARS`` is a HIGH violation (``re`` cannot be interrupted).

    Args:
        policy: The :class:`SecurityPolicy` to evaluate.
        code: Rendered Python source code to check.

    Returns:
        A ``(is_safe, violations)`` tuple consistent with ``SandboxSession.is_safe()``. Violations
        are :class:`LocatedViolation` items carrying fragment, line and column of the first match
        of each pattern in the canonical code.
    """
    canonical = canonicalize(code)
    threshold = policy.severity_threshold or SecurityIssueSeverity.SAFE

    if len(canonical) > MAX_VALIDATED_CODE_CHARS:
        logger.warning(f"Code too large to validate: {len(canonical)} characters")
        return False, [_too_large_violation()]

    # Layer 1: AST-based check (catches bypasses)
    ast_is_safe, ast_violations = check_code_with_ast(canonical, threshold)
    if not ast_is_safe:
        logger.info(f"AST security check failed: {len(ast_violations)} violation(s)")
        return False, ast_violations

    # Layer 2: regex rules on the masked view
    patterns = _expand_patterns(policy)
    if not patterns:
        return True, []

    compact_view = compact_whitespace(mask_code(canonical).regex_view)
    starts = line_starts(canonical)

    violations: list[SecurityPattern] = []

    for pattern_obj in patterns:
        if not pattern_obj.pattern:
            continue
        is_raw = isinstance(pattern_obj, _RawTextPattern)
        subject = canonical if is_raw else compact_view.text
        try:
            match = re.search(pattern_obj.pattern, subject)
        except re.error as exc:
            logger.error(f"Invalid regex pattern '{pattern_obj.pattern}': {exc}")
            continue

        if match:
            match_start, match_end = match.span()
            if not is_raw:
                match_start, match_end = compact_view.source_offset(match_start), compact_view.source_offset(match_end)
            span_start, span_end = _visible_span(canonical, match_start, match_end)
            line, column = offset_to_line_col(starts, span_start)
            fragment_end = min(span_end, span_start + MAX_FRAGMENT_CHARS)
            violations.append(
                LocatedViolation(
                    pattern=pattern_obj.pattern,
                    description=pattern_obj.description,
                    severity=pattern_obj.severity,
                    fragment=clip_fragment(canonical[span_start:fragment_end]),
                    line=line,
                    column=column,
                )
            )
            logger.debug(f"Security pattern matched: {pattern_obj.description} at {line}:{column}")
            # Early exit on critical violation (same as _should_fail_on_violation)
            if SecurityIssueSeverity.SAFE < threshold <= pattern_obj.severity:
                return False, violations

    # Reaching this point means every matched pattern's severity stayed below the
    # (translated) threshold — the loop above already returns early the moment any
    # pattern crosses it. Collected `violations` below the cutoff are non-blocking by
    # design (e.g. LOW threshold intentionally allows MEDIUM-severity matches like
    # requests.get()); they are returned for visibility, not to flip is_safe to False.
    return True, violations
