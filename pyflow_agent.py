#!/usr/bin/env python3
"""pyflow-agent: a small JSON-driven workflow runner."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

log = logging.getLogger("pyflow")

DEFAULT_RETRIES = 2
DEFAULT_RETRY_DELAY = 1.0
DEFAULT_TIMEOUT = 10
RESERVED_KEYS = {"name", "type", "input", "retries", "retry_delay"}


class WorkflowError(Exception):
    """The workflow definition is invalid or unreadable."""


class StepFailed(Exception):
    """A step still failed after all retry attempts."""


@dataclass(frozen=True)
class Step:
    name: str
    type: str
    config: Dict[str, Any]
    retries: int
    retry_delay: float
    input: Optional[str] = None


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: List[Step]


Handler = Callable[[Step, Any, bool], Any]


# --- step handlers -----------------------------------------------------------

def http_get(step: Step, value: Any, dry_run: bool) -> str:
    url = step.config["url"]
    if dry_run:
        log.info("  dry-run: GET %s", url)
        return f"<dry-run:{step.name}>"
    request = urllib.request.Request(url, headers={"User-Agent": "pyflow-agent/1.0"})
    timeout = step.config.get("timeout", DEFAULT_TIMEOUT)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset)


TEXT_OPS: Dict[str, Callable[[str, Dict[str, Any]], str]] = {
    "upper": lambda text, cfg: text.upper(),
    "lower": lambda text, cfg: text.lower(),
    "title": lambda text, cfg: text.title(),
    "strip": lambda text, cfg: text.strip(),
    "replace": lambda text, cfg: text.replace(cfg["find"], cfg.get("replace", "")),
    "truncate": lambda text, cfg: text[: cfg["length"]],
}


def transform_text(step: Step, value: Any, dry_run: bool) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected text input, got {type(value).__name__}")
    return TEXT_OPS[step.config["operation"]](value, step.config)


def save_json(step: Step, value: Any, dry_run: bool) -> str:
    path = Path(step.config["path"])
    if dry_run:
        log.info("  dry-run: would write %s", path)
        return str(path)
    if step.config.get("parse") and isinstance(value, str):
        value = json.loads(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(path)


HANDLERS: Dict[str, Handler] = {
    "http_get": http_get,
    "transform_text": transform_text,
    "save_json": save_json,
}


# --- validation --------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_http_get(cfg: Dict[str, Any], where: str) -> None:
    url = cfg.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise WorkflowError(f"{where}: 'url' must be an http(s) URL")
    timeout = cfg.get("timeout", DEFAULT_TIMEOUT)
    if not _is_number(timeout) or timeout <= 0:
        raise WorkflowError(f"{where}: 'timeout' must be a positive number")


def _check_transform_text(cfg: Dict[str, Any], where: str) -> None:
    operation = cfg.get("operation")
    if not isinstance(operation, str) or operation not in TEXT_OPS:
        raise WorkflowError(
            f"{where}: 'operation' must be one of {', '.join(sorted(TEXT_OPS))}"
        )
    if operation == "replace":
        if not isinstance(cfg.get("find"), str) or not cfg["find"]:
            raise WorkflowError(f"{where}: 'replace' needs a non-empty 'find' string")
        if not isinstance(cfg.get("replace", ""), str):
            raise WorkflowError(f"{where}: 'replace' value must be a string")
    if operation == "truncate":
        length = cfg.get("length")
        if not _is_int(length) or length < 0:
            raise WorkflowError(f"{where}: 'length' must be a non-negative integer")


def _check_save_json(cfg: Dict[str, Any], where: str) -> None:
    path = cfg.get("path")
    if not isinstance(path, str) or not path:
        raise WorkflowError(f"{where}: 'path' must be a non-empty string")
    if not isinstance(cfg.get("parse", False), bool):
        raise WorkflowError(f"{where}: 'parse' must be true or false")


VALIDATORS: Dict[str, Callable[[Dict[str, Any], str], None]] = {
    "http_get": _check_http_get,
    "transform_text": _check_transform_text,
    "save_json": _check_save_json,
}
NEEDS_INPUT = {"transform_text", "save_json"}


def _check_retry_settings(retries: Any, delay: Any, where: str) -> None:
    if not _is_int(retries) or retries < 0:
        raise WorkflowError(f"{where}: 'retries' must be a non-negative integer")
    if not _is_number(delay) or delay < 0:
        raise WorkflowError(f"{where}: 'retry_delay' must be a non-negative number")


def _parse_step(
    raw: Any, index: int, seen: Set[str], default_retries: int, default_delay: float
) -> Step:
    if not isinstance(raw, dict):
        raise WorkflowError(f"step {index}: must be an object")

    name = raw.get("name", f"step{index}")
    if not isinstance(name, str) or not name:
        raise WorkflowError(f"step {index}: 'name' must be a non-empty string")
    where = f"step {index} ({name})"
    if name in seen:
        raise WorkflowError(f"{where}: duplicate step name")

    step_type = raw.get("type")
    if not isinstance(step_type, str) or step_type not in VALIDATORS:
        raise WorkflowError(
            f"{where}: 'type' must be one of {', '.join(sorted(VALIDATORS))}"
        )

    source = raw.get("input")
    if source is not None and (not isinstance(source, str) or source not in seen):
        raise WorkflowError(f"{where}: 'input' must name an earlier step")
    if source is None and index == 1 and step_type in NEEDS_INPUT:
        raise WorkflowError(f"{where}: '{step_type}' cannot be the first step")

    retries = raw.get("retries", default_retries)
    delay = raw.get("retry_delay", default_delay)
    _check_retry_settings(retries, delay, where)

    config = {k: v for k, v in raw.items() if k not in RESERVED_KEYS}
    VALIDATORS[step_type](config, where)
    return Step(name, step_type, config, retries, float(delay), source)


def parse_workflow(data: Any) -> Workflow:
    if not isinstance(data, dict):
        raise WorkflowError("workflow must be a JSON object")

    retries = data.get("retries", DEFAULT_RETRIES)
    delay = data.get("retry_delay", DEFAULT_RETRY_DELAY)
    _check_retry_settings(retries, delay, "workflow")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WorkflowError("'steps' must be a non-empty list")

    steps: List[Step] = []
    seen: Set[str] = set()
    for index, raw in enumerate(raw_steps, start=1):
        step = _parse_step(raw, index, seen, retries, delay)
        seen.add(step.name)
        steps.append(step)
    return Workflow(name=str(data.get("name", "workflow")), steps=steps)


def load_workflow(path: str) -> Workflow:
    try:
        text = Path(path).read_text(encoding="utf-8")
        return parse_workflow(json.loads(text))
    except OSError as exc:
        raise WorkflowError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"{path} is not valid JSON: {exc}") from exc


# --- execution ---------------------------------------------------------------

class Runner:
    def __init__(
        self,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        handlers: Optional[Dict[str, Handler]] = None,
    ) -> None:
        self.dry_run = dry_run
        self.sleep = sleep
        self.handlers = {**HANDLERS, **(handlers or {})}

    def run(self, workflow: Workflow) -> Dict[str, Any]:
        total = len(workflow.steps)
        suffix = " (dry run)" if self.dry_run else ""
        log.info("workflow %r: %d step(s)%s", workflow.name, total, suffix)

        results: Dict[str, Any] = {}
        value: Any = None
        started = time.perf_counter()

        for position, step in enumerate(workflow.steps, start=1):
            label = f"[{position}/{total}] {step.name} ({step.type})"
            if step.input:
                value = results[step.input]
            step_started = time.perf_counter()
            try:
                value = self._run_step(step, value)
            except StepFailed as exc:
                log.error("%s failed after %.2fs: %s", label, time.perf_counter() - step_started, exc)
                raise
            results[step.name] = value
            log.info("%s ok in %.2fs", label, time.perf_counter() - step_started)

        log.info("workflow %r finished in %.2fs", workflow.name, time.perf_counter() - started)
        return results

    def _run_step(self, step: Step, value: Any) -> Any:
        handler = self.handlers[step.type]
        attempts = step.retries + 1
        for attempt in range(1, attempts + 1):
            try:
                return handler(step, value, self.dry_run)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                if attempt == attempts:
                    raise StepFailed(f"{attempts} attempt(s), last error: {reason}") from exc
                wait = step.retry_delay * 2 ** (attempt - 1)
                log.warning(
                    "  %s attempt %d/%d failed (%s); retrying in %.1fs",
                    step.name, attempt, attempts, reason, wait,
                )
                self.sleep(wait)
        raise AssertionError("unreachable")


# --- CLI ---------------------------------------------------------------------

def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    )
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyflow-agent",
        description="Run a JSON workflow of http_get, transform_text and save_json steps.",
    )
    parser.add_argument("--workflow", required=True, metavar="FILE", help="path to a workflow JSON file")
    parser.add_argument("--dry-run", action="store_true", help="validate and walk the steps without network or disk side effects")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging()

    try:
        workflow = load_workflow(args.workflow)
    except WorkflowError as exc:
        log.error("invalid workflow: %s", exc)
        return 2

    try:
        Runner(dry_run=args.dry_run).run(workflow)
    except StepFailed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())