"""Bounded session policy for the stdio transport (no executable replay hooks)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

MAX_PENDING = 32
MAX_SUBSCRIPTIONS = 256
MAX_ROOTS = 64
CHANGE_NOTIFICATIONS = {
    "notifications/tools/list_changed": "tools/list",
    "notifications/resources/list_changed": "resources/list",
    "notifications/prompts/list_changed": "prompts/list",
}
FORWARDABLE = frozenset(CHANGE_NOTIFICATIONS) | {
    "notifications/resources/updated", "notifications/message", "notifications/progress",
}
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


def positive_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive number")
    return number


def strings(cfg: dict[str, Any], key: str) -> frozenset[str]:
    values = cfg.get(key, [])
    if not isinstance(values, list) or len(values) > 64 or any(
        not isinstance(value, str) or not value.strip() or len(value) > 256 for value in values
    ):
        raise ValueError(f"{key} must be a list of up to 64 non-empty strings (max 256 characters)")
    return frozenset(values)


@dataclass(frozen=True)
class IdlePolicy:
    soft: float
    hard: float | None
    stateful: bool
    keep_warm: bool
    exempt_methods: frozenset[str]
    exempt_tools: frozenset[str]

    @classmethod
    def from_config(cls, cfg: dict[str, Any], default: float) -> IdlePolicy:
        soft = positive_number(cfg.get("soft_idle_seconds", cfg.get("idle_seconds", default)),
                               "soft_idle_seconds")
        hard = positive_number(cfg["hard_idle_seconds"], "hard_idle_seconds") if (
            "hard_idle_seconds" in cfg
        ) else None
        if hard is not None and hard < soft:
            raise ValueError("hard_idle_seconds must be >= soft_idle_seconds")
        for key in ("stateful", "keep_warm", "replay_context"):
            if key in cfg and type(cfg[key]) is not bool:
                raise ValueError(f"{key} must be a boolean")
        if strings(cfg, "forward_notifications") - FORWARDABLE:
            raise ValueError("forward_notifications contains an unsupported method")
        return cls(soft, hard, cfg.get("stateful", False), cfg.get("keep_warm", False),
                   strings(cfg, "idle_exempt_methods"), strings(cfg, "idle_exempt_tools"))

    def should_reap(self, elapsed: float, warm: bool) -> bool:
        return (self.hard is not None and elapsed >= self.hard) or (
            elapsed >= self.soft and not warm
        )


@dataclass
class WarmState:
    # A generation-local latch covers proprietary handles with no standard MCP lifecycle.
    exempt: bool = False
    subscriptions: set[str] = field(default_factory=set)
    uncertain: bool = False

    def observe(self, policy: IdlePolicy, method: str, params: Any, result: Any) -> None:
        params = params if isinstance(params, dict) else {}
        if isinstance(result, dict) and result.get("isError") is True:
            return
        name = params.get("name")
        if method in policy.exempt_methods or (
            method == "tools/call" and isinstance(name, str) and name in policy.exempt_tools
        ):
            self.exempt = True
        if not policy.keep_warm or method not in ("resources/subscribe", "resources/unsubscribe"):
            return
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri or len(uri) > 4096:
            self.uncertain = True
        elif method == "resources/unsubscribe":
            self.subscriptions.discard(uri)
        elif len(self.subscriptions) < MAX_SUBSCRIPTIONS or uri in self.subscriptions:
            self.subscriptions.add(uri)
        else:
            self.uncertain = True  # Never reap at the soft limit based on an incomplete set.

    @property
    def warm(self) -> bool:
        return bool(self.exempt or self.subscriptions or self.uncertain)


@dataclass(frozen=True)
class ReplayContext:
    roots: list[dict[str, str]] | None = None
    log_level: str | None = None

    @classmethod
    def parse(cls, obj: Any) -> ReplayContext:
        if not isinstance(obj, dict) or obj.keys() - {"roots", "logLevel"}:
            raise ValueError("_standbyReplay accepts only roots and logLevel")
        roots = obj.get("roots")
        if "roots" in obj:
            if not isinstance(roots, list) or len(roots) > MAX_ROOTS:
                raise ValueError("roots must be an array of up to 64 file roots")
            checked = []
            for root in roots:
                if not isinstance(root, dict) or root.keys() - {"uri", "name"}:
                    raise ValueError("each root must contain a file URI and optional name")
                uri = root.get("uri")
                if not isinstance(uri, str) or len(uri) > 4096 or not uri.startswith("file://"):
                    raise ValueError("each root must contain a file URI")
                parsed = urlsplit(uri)
                path = unquote(parsed.path, errors="strict")
                if (parsed.netloc or not path.startswith("/") or path.startswith("//")
                        or "\\" in path or "?" in uri or "#" in uri
                        or any(ord(char) < 32 for char in path) or any(ord(char) <= 32 for char in uri)):
                    raise ValueError("roots must be absolute local file URIs without query or fragment")
                if "name" in root and (not isinstance(root["name"], str) or len(root["name"]) > 256):
                    raise ValueError("root name must be a string of at most 256 characters")
                checked.append(dict(root))
            roots = checked
        level = obj.get("logLevel")
        if "logLevel" in obj and level not in LOG_LEVELS:
            raise ValueError("invalid logLevel")
        return cls(roots, level)
