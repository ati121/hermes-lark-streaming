"""On registration: backs up ``config.yaml`` (timestamped), injects a clean"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .. import __version__
from ..config import Config
from ..runtime_globals import shared_object

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext

_logger = logging.getLogger("hermes_lark_streaming")

def _get_hermes_config_path() -> Path:
    """动态获取 Hermes 配置文件路径."""
    from ..config.reader import _get_hermes_config_path as _get_path
    return _get_path()

_PLUGIN_NAME = "hermes-lark-streaming"
_CONFIG_LOCK = shared_object('plugin.config.write_lock', threading.RLock)

# Default config injected into config.yaml on first load.
_DEFAULT_STREAMING_CONFIG: dict[str, Any] = {
    "panel_expanded": False,
    "streaming_panel_expanded": False,
    "print_strategy": "delay",
    "print_step": 4,
    "flush_interval_ms": 500,
    "card_ttl_sec": 600,
    "max_tool_steps": 20,
    "max_reasoning_rounds": 20,
    "footer": {
        "fields": Config._default_footer_fields(),
        "show_label": False,
    },
}

# Hold strong refs to pre-warm tasks (prevent GC per Python docs)
_prewarm_tasks: set = set()

def _backup_config(path: Path, original: bytes) -> None:
    """Keep the exact pre-edit bytes for each actual change, including cleanup."""
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backup = path.with_name(f'config.yaml.{stamp}.{_PLUGIN_NAME}')
    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(original)
        stream.flush()
        os.fsync(stream.fileno())

def _prepare_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Recursively pre-process config dict for YAML dump."""
    result: dict[str, Any] = {}
    for k, v in cfg.items():
        if isinstance(v, dict):
            result[k] = _prepare_config(v)
        else:
            result[k] = v
    return result

def _load_raw_config(config_path: Path) -> tuple[bytes, dict]:
    original = config_path.read_bytes()
    raw = yaml.safe_load(original.decode('utf-8-sig'))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TypeError('config.yaml must contain a mapping')
    return original, raw

def _write_raw_config(config_path: Path, raw: dict, original: bytes) -> None:
    path = config_path.resolve(strict=True)
    attrs = path.stat()
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.hls-config-')
    temp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            yaml.dump(raw, stream, Dumper=yaml.SafeDumper, default_flow_style=False,
                      allow_unicode=True, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        if yaml.safe_load(temp.read_text(encoding='utf-8')) != raw:
            raise ValueError('config.yaml round-trip validation failed')
        if hasattr(os, 'chown'):
            os.chown(temp, attrs.st_uid, attrs.st_gid)
        temp.chmod(attrs.st_mode & 0o777)
        _backup_config(path, original)
        if path.read_bytes() != original:
            raise RuntimeError('config.yaml changed during update; refusing to overwrite')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)

def _ensure_streaming_config() -> None:
    """Ensure ``config.yaml`` has a clean top-level ``hermes_lark_streaming`` section."""
    with _CONFIG_LOCK:
        _update_config(cleanup=False)


def _cleanup_config() -> None:
    with _CONFIG_LOCK:
        _update_config(cleanup=True)


def _update_config(*, cleanup: bool) -> None:
    config_path = _get_hermes_config_path()
    if not config_path.exists():
        _logger.warning("config.yaml not found at %s, skipping config injection", config_path)
        return

    try:
        original, raw = _load_raw_config(config_path)
        changed = False

        if cleanup and "hermes_lark_streaming" in raw:
            del raw['hermes_lark_streaming']
            changed = True
        elif not cleanup and "hermes_lark_streaming" not in raw:
            raw["hermes_lark_streaming"] = dict(_DEFAULT_STREAMING_CONFIG)
            changed = True

        # NOTE: We intentionally do NOT migrate `show_label` to `footer.show_label` —
        # user may have placed `show_label` at top level for other purposes.

        plugins = raw.get("plugins")
        if isinstance(plugins, dict):
            enabled = plugins.get("enabled")
            if isinstance(enabled, list) and cleanup and _PLUGIN_NAME in enabled:
                enabled.remove(_PLUGIN_NAME)
                changed = True
            elif isinstance(enabled, list) and not cleanup and _PLUGIN_NAME not in enabled:
                enabled.append(_PLUGIN_NAME)
                changed = True

        if changed:
            _write_raw_config(config_path, _prepare_config(raw), original)
            _logger.info('Updated plugin configuration (cleanup=%s)', cleanup)
    except Exception:
        _logger.exception('Could not update config.yaml; original preserved (cleanup=%s)', cleanup)

def _is_gateway_run_process() -> bool:
    """True when this process is a long-lived ``hermes ... gateway run``.

    Matches ``gateway`` immediately followed by ``run`` anywhere in argv, so
    ``hermes gateway run --replace`` and
    ``python -m hermes_cli.main --profile X gateway run`` both qualify, while
    ``hermes gateway status`` does not.
    """
    argv = sys.argv[1:]
    return any(a == "gateway" and b == "run" for a, b in zip(argv, argv[1:]))


def register(ctx: "PluginContext") -> None:
    """Register hermes-lark-streaming as a Hermes plugin (applies runtime patches)."""
    # Short-lived CLI processes (``hermes profile list``, ``hermes gateway status``
    # — spawned per request by web UIs) never deliver cards, yet importing the
    # patches pulls in lark_oapi and adds ~7s to every such command.
    if not _is_gateway_run_process():
        _logger.debug("hermes-lark-streaming v%s: not a gateway run process, skipping", __version__)
        return

    # Register hooks before the slow patching below: the Hermes loader gives
    # register() 10s, and on slow hosts importing the patches (lark_oapi) takes
    # longer.  Patches still land after the timeout, but hook registrations
    # made after it are ignored.
    try:
        from ..aowen import handle_pre_gateway_dispatch
        ctx.register_hook("pre_gateway_dispatch", handle_pre_gateway_dispatch)
        _logger.info("hermes-lark-streaming v%s: /aowen commands registered (help, status, monitor)", __version__)
    except Exception:
        _logger.debug("hermes-lark-streaming v%s: /aowen hook registration skipped", __version__, exc_info=True)

    _ensure_streaming_config()

    try:
        from ..config import Config
        _diag_cfg = Config()
        _logger.info(
            "hermes-lark-streaming v%s: config diagnostic — "
            "enabled=%s linear=%s gateway_cards=%s "
            "panel_expanded=%s streaming_panel_expanded=%s print_strategy=%s "
            "print_step=%s flush_interval=%sms card_ttl=%ss "
            "footer_fields=%s show_label=%s",
            __version__,
            _diag_cfg.enabled,
            _diag_cfg.linear,
            _diag_cfg.gateway_cards,
            _diag_cfg.panel_expanded,
            _diag_cfg.streaming_panel_expanded,
            _diag_cfg.print_strategy,
            _diag_cfg.print_step,
            _diag_cfg.flush_interval_ms,
            _diag_cfg.card_duration_sec,
            _diag_cfg.footer_fields,
            _diag_cfg.footer_show_label,
        )
    except Exception:
        _logger.debug("config diagnostic log failed", exc_info=True)

    _logger.info("hermes-lark-streaming v%s: applying runtime patches...", __version__)
    try:
        from ..patching import apply_patches

        apply_patches()
        _logger.info("hermes-lark-streaming v%s: patches applied (check logs for per-module status)", __version__)
    except Exception:
        _logger.exception("hermes-lark-streaming v%s: failed to apply patches", __version__)

    # Pre-warm FeishuClient at registration to skip ~50-100ms latency on first card.
    try:
        from ..controller import get_controller
        import asyncio

        ctrl = get_controller()
        if ctrl.enabled:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                _logger.debug("hermes-lark-streaming v%s: no running event loop, skipping pre-warm", __version__)
                loop = None
            if loop is not None and loop.is_running():
                _prewarm_task = loop.create_task(ctrl._ensure_init())
                # Hold strong ref to prevent GC (Python docs: save reference to task)
                _prewarm_tasks.add(_prewarm_task)
                _prewarm_task.add_done_callback(_prewarm_tasks.discard)
                _logger.info("hermes-lark-streaming v%s: FeishuClient pre-warm scheduled", __version__)
            else:
                _logger.debug("hermes-lark-streaming v%s: event loop not running, skipping pre-warm", __version__)
    except Exception:
        _logger.debug("hermes-lark-streaming v%s: FeishuClient pre-warm skipped", __version__, exc_info=True)

def unregister(ctx: "PluginContext") -> None:
    """Unregister — clean up injected config and clear sessions."""
    _cleanup_config()
    try:
        from ..controller import get_controller
        ctrl = get_controller()
        ctrl._sess_clear()
    except Exception:
        pass
    _logger.info("hermes-lark-streaming: unregistered")
