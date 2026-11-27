"""Logger bootstrap: merge package defaults with service config, configure sinks.

Service config (``logging_config.json``) is merged ON TOP of the package
defaults from :mod:`kt_logger.defaults` — lists are unioned, dict overrides are
applied — so upgrading the package improves the baseline without per-service edits.

Recognised ``logger`` config keys (all optional except ``path``):
    path, level, rotation, retention      sink basics
    format                                loguru format (falls back to DEFAULT_FORMAT)
    context_defaults                      {field: default} for fields the format references
    name_strip_prefix                     strip this prefix from logger names
    trace_logger_name                     logger whose source location is blanked
    demote_to_debug                       extra logger prefixes: INFO -> DEBUG
    noise_message_patterns                extra message substrings to drop
    noise_logger_substrings               extra logger-name substrings to drop
    level_overrides                       {logger_name: LEVEL} (override/extend defaults)
    drop_below_warning                    extra loggers to floor at WARNING
    propagate_loggers                     extra loggers whose handlers are cleared

Environment variables (for the log collector in Kubernetes, Vector -> VictoriaLogs):
    LOGGER_FORMAT=json      stdout prints one JSON object per line, without colours
                            (anything else keeps the coloured ``format``)
    LOGGER_TO_FILE=false    no file sink even if ``path`` is set (files die with the
                            container); unset keeps it, true/yes/1 in any case enable it
"""

import json
import logging
import os
import sys
import traceback
import warnings
from pathlib import Path

from loguru import logger

from kt_logger import defaults
from kt_logger.filters import make_enrich_filter
from kt_logger.intercept import DropBelowWarning, InterceptHandler

JSON_LOG_FORMAT = "json"
_TRUTHY_ENV_VALUES = ("true", "yes", "1")

# Extras that only exist to render the coloured format: in JSON, ``location`` is
# replaced by separate logger/function/line fields, and ``_json`` is the output itself.
_JSON_SKIPPED_EXTRAS = frozenset({"location", "kind_fmt", "_json"})


def _env_log_format() -> str:
    return (os.getenv("LOGGER_FORMAT") or "pretty").strip().lower()


def _env_log_to_file() -> bool:
    raw = os.getenv("LOGGER_TO_FILE")
    return raw is None or raw.strip().lower() in _TRUTHY_ENV_VALUES


def _make_json_format(context_defaults: dict):
    """Loguru format function printing one JSON object per line.

    Every context field (session_id, invocation_id, agent_name...) becomes its own
    key. Fields still at their placeholder from ``context_defaults`` (e.g. "-") and
    empty ones are left out, so lines outside a session don't carry noise.
    """

    def _json_format(record) -> str:
        payload = {
            "time": record["time"].isoformat(),
            "level": record["level"].name,
            "message": record["message"],
            "logger": record["name"],
            "function": record["function"],
            "line": record["line"],
        }
        for key, value in record["extra"].items():
            if key in _JSON_SKIPPED_EXTRAS or value is None or value == "":
                continue
            if key in context_defaults and value == context_defaults[key]:
                continue
            payload[key] = value
        # A callable format gets no automatic exception text, so the traceback goes in
        # one field instead of the multi-line block loguru would append.
        exception = record["exception"]
        if exception is not None:
            payload["exception"] = "".join(
                traceback.format_exception(exception.type, exception.value, exception.traceback)
            )
        # Stored in extra and referenced by name: braces in the JSON must not reach
        # loguru's own str.format of the returned template.
        record["extra"]["_json"] = json.dumps(payload, default=str, ensure_ascii=False)
        return "{extra[_json]}\n"

    return _json_format


def _merge_seq(default: tuple, extra) -> tuple:
    """Union a default tuple with an optional config sequence (dedup, order-stable)."""
    out = list(default)
    for item in extra or []:
        if item not in out:
            out.append(item)
    return tuple(out)


def make_logger(config_path: Path | str, level: str | None = None):
    """Load ``config_path``, merge with package defaults, configure logging.

    ``level`` (e.g. from an env var) overrides the config file's level.
    Returns the configured loguru ``logger``.
    """
    with open(config_path) as f:
        cfg = (json.load(f).get("logger") or {})

    effective_level = (level if level is not None else cfg.get("level") or "INFO").upper()
    fmt = cfg.get("format") or defaults.DEFAULT_FORMAT

    demote = _merge_seq(defaults.DEFAULT_DEMOTE, cfg.get("demote_to_debug"))
    noise_msgs = _merge_seq(defaults.DEFAULT_NOISE_MSG_PATTERNS, cfg.get("noise_message_patterns"))
    noise_loggers = _merge_seq(defaults.DEFAULT_NOISE_LOGGER_SUBSTRINGS, cfg.get("noise_logger_substrings"))
    drop_below_warning = _merge_seq(defaults.DEFAULT_DROP_BELOW_WARNING, cfg.get("drop_below_warning"))
    propagate_loggers = _merge_seq(defaults.DEFAULT_PROPAGATE_LOGGERS, cfg.get("propagate_loggers"))
    level_overrides = {**defaults.DEFAULT_LEVEL_OVERRIDES, **(cfg.get("level_overrides") or {})}

    enrich = make_enrich_filter(
        noise_msg_patterns=noise_msgs,
        noise_logger_substrings=noise_loggers,
        name_strip_prefix=cfg.get("name_strip_prefix"),
        trace_logger_name=cfg.get("trace_logger_name"),
    )

    # Seed default values for every extra the format references, so a line that
    # isn't enriched still renders. ``location``/``kind``/``kind_fmt`` are core;
    # service field defaults (e.g. session_id/agent_name) come from config.
    context_defaults = cfg.get("context_defaults") or {}
    logger.configure(extra={
        "location": "", "kind": "", "kind_fmt": "",
        **context_defaults,
    })
    logger.remove()

    is_json = _env_log_format() == JSON_LOG_FORMAT
    logger.add(
        sys.stdout,
        enqueue=True,
        backtrace=True,
        diagnose=False,  # no variable dumps on stdout — keeps tracebacks clean
        level=effective_level,
        format=_make_json_format(context_defaults) if is_json else fmt,
        filter=enrich,
        # force ANSI in the coloured format: stdout isn't a TTY under Docker/Portainer,
        # so loguru's autodetect would otherwise strip colour markup. Never in JSON.
        colorize=not is_json,
    )
    if cfg.get("path") and _env_log_to_file():
        logger.add(
            str(cfg["path"]),
            rotation=cfg.get("rotation"),
            retention=cfg.get("retention"),
            enqueue=True,
            backtrace=True,
            diagnose=True,  # full variable dumps in file for deep debugging
            level=effective_level,
            format=fmt,
            filter=enrich,
        )

    # Single InterceptHandler on root; all loggers propagate to it by default.
    root = logging.getLogger()
    root.handlers = [InterceptHandler(demote_to_debug=demote, noise_patterns=noise_msgs)]
    root.setLevel(0)

    # Clear own handlers so these propagate to root (not double-emit).
    for name in propagate_loggers:
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True

    # Route warnings.warn() through logging so they appear formatted.
    logging.captureWarnings(True)
    for pattern in defaults.DEFAULT_SUPPRESSED_WARNINGS:
        warnings.filterwarnings("ignore", message=pattern, category=UserWarning)

    # Per-logger level floors.
    for name, lvl in level_overrides.items():
        logging.getLogger(name).setLevel(lvl)

    # Loggers that re-set their own level after our config: attach a WARNING-floor
    # filter on the logger itself so it runs in Logger.handle before ANY handler.
    for name in drop_below_warning:
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
        lg.setLevel(logging.WARNING)
        lg.addFilter(DropBelowWarning())

    return logger.bind(request_id=None, method=None)


class CustomizeLogger:
    """Backward-compatible facade around :func:`make_logger`."""

    @classmethod
    def make_logger(cls, config_path: Path | str, level: str | None = None):
        return make_logger(config_path, level=level)
