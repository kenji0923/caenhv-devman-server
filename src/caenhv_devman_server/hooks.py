from __future__ import annotations

import os
from threading import Event, RLock, Thread
from typing import Any

_ACTIVE_DEVICE: Any | None = None


def _parse_extra_args(extra_args: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    i = 0
    while i < len(extra_args):
        token = extra_args[i]
        if token.startswith("--"):
            key = token[2:]
            if "=" in key:
                k, v = key.split("=", 1)
                if k:
                    result[k] = v
            elif i + 1 < len(extra_args) and not extra_args[i + 1].startswith("--"):
                result[key] = extra_args[i + 1]
                i += 1
            else:
                result[key] = "true"
        i += 1
    return result


def _pick(source: dict[str, str], *keys: str, default: str | None = None) -> str | None:
    for key in keys:
        value = source.get(key)
        if value is not None and str(value).strip() != "":
            return str(value)
    return default


def _pick_env(*keys: str, default: str | None = None) -> str | None:
    for key in keys:
        candidates = [
            key,
            key.upper(),
            f"DEVMAN_{key.upper()}",
            f"DEVMAN_HOOK_ARG_{key.upper()}",
        ]
        normalized = key.upper().replace("-", "_")
        candidates.extend(
            [
                normalized,
                f"DEVMAN_{normalized}",
                f"DEVMAN_HOOK_ARG_{normalized}",
            ]
        )
        for env_key in candidates:
            value = os.getenv(env_key)
            if value is not None and str(value).strip() != "":
                return str(value)
    return default


def _pick_with_env(source: dict[str, str], *keys: str, default: str | None = None) -> str | None:
    value = _pick(source, *keys)
    if value is not None and str(value).strip() != "":
        return value
    return _pick_env(*keys, default=default)


def _resolve_enum(module: Any, type_name: str, raw_value: str):
    enum_type = getattr(module, type_name)
    try:
        return enum_type[raw_value]
    except Exception:
        return enum_type(int(raw_value))


def _is_recoverable_connection_error(exc: Exception) -> bool:
    text = str(exc).strip().lower()
    if not text:
        return False
    return (
        ("cfe server down" in text)
        or ("server down" in text)
        or ("connection failed" in text)
        or ("notconnected" in text)
        or text.endswith("(down)")
        or text.endswith("(notconnected)")
        or (" down " in text)
    )


class _AutoReconnectDevice:
    def __init__(
        self,
        backend: Any,
        system_type: Any,
        link_type: Any,
        address: str,
        username: str,
        password: str,
        keepalive_sec: float,
    ) -> None:
        self._backend = backend
        self._system_type = system_type
        self._link_type = link_type
        self._address = address
        self._username = username
        self._password = password
        self._lock = RLock()
        self._dev = self._open_device()

        self._keepalive_sec = float(max(0.0, keepalive_sec))
        self._keepalive_stop = Event()
        self._keepalive_thread: Thread | None = None
        self._keepalive_method_name = self._pick_keepalive_method()
        if self._keepalive_sec > 0.0 and self._keepalive_method_name:
            self._keepalive_thread = Thread(target=self._keepalive_loop, daemon=True)
            self._keepalive_thread.start()

    def _open_device(self):
        return self._backend.Device.open(
            self._system_type,
            self._link_type,
            self._address,
            self._username,
            self._password,
        )

    def _pick_keepalive_method(self) -> str | None:
        for name in ("get_crate_map", "get_sys_prop_list", "get_exec_comm_list"):
            if callable(getattr(self._dev, name, None)):
                return name
        return None

    def _run_keepalive_once(self) -> None:
        method_name = self._keepalive_method_name
        if not method_name or self._dev is None:
            return
        method = getattr(self._dev, method_name, None)
        if not callable(method):
            return
        try:
            method()
            return
        except Exception as exc:
            if not _is_recoverable_connection_error(exc):
                return
            if self._reconnect_in_place():
                retry = getattr(self._dev, method_name, None)
                if callable(retry):
                    try:
                        retry()
                        return
                    except Exception:
                        pass
            try:
                self._reopen_device()
            except Exception:
                return

    def _keepalive_loop(self) -> None:
        while not self._keepalive_stop.wait(self._keepalive_sec):
            with self._lock:
                self._run_keepalive_once()

    def _reopen_device(self) -> None:
        # Open first, swap only on success so we never lose a potentially
        # still-usable existing handle when re-open fails.
        new_dev = self._open_device()
        old = self._dev
        self._dev = new_dev
        self._keepalive_method_name = self._pick_keepalive_method()
        try:
            if old is not None and hasattr(old, "close"):
                old.close()
        except Exception:
            pass

    def _reconnect_in_place(self) -> bool:
        dev = self._dev
        if dev is None:
            return False
        connect_fn = getattr(dev, "connect", None)
        if not callable(connect_fn):
            return False
        try:
            connect_fn()
            return True
        except Exception:
            return False

    def close(self) -> None:
        self._keepalive_stop.set()
        if self._keepalive_thread is not None:
            self._keepalive_thread.join(timeout=2.0)
        with self._lock:
            if self._dev is None:
                return
            try:
                if hasattr(self._dev, "close"):
                    self._dev.close()
            finally:
                self._dev = None

    def __getattr__(self, name: str):
        target = getattr(self._dev, name)
        if not callable(target):
            return target

        def _wrapped(*args, **kwargs):
            with self._lock:
                method = getattr(self._dev, name)
                try:
                    return method(*args, **kwargs)
                except Exception as exc:
                    if not _is_recoverable_connection_error(exc):
                        raise
                    if self._reconnect_in_place():
                        retry_method = getattr(self._dev, name)
                        return retry_method(*args, **kwargs)
                    try:
                        self._reopen_device()
                    except Exception:
                        # Preserve the original connection error context rather
                        # than masking it with a secondary re-open/auth error.
                        raise exc
                    retry_method = getattr(self._dev, name)
                    return retry_method(*args, **kwargs)

        return _wrapped


def init(backend, hook_args, extra_args, **_kwargs):
    global _ACTIVE_DEVICE
    if _ACTIVE_DEVICE is not None:
        return _ACTIVE_DEVICE

    parsed_extra = _parse_extra_args(list(extra_args or []))
    opts = {**parsed_extra, **dict(hook_args or {})}

    address = _pick_with_env(
        opts,
        "address",
        "device_host",
        "arg",
        "device_ip",
        "crate_ip",
        default=os.getenv("DEVMAN_DEVICE_HOST"),
    )
    if not address:
        raise ValueError("missing device address; pass --hook-arg address=<ip>")

    system_name = _pick_with_env(opts, "system_type", default="SY4527")
    link_name = _pick_with_env(opts, "link_type", default="TCPIP")
    username = _pick_with_env(opts, "username", default="") or ""
    password = _pick_with_env(opts, "password", default="") or ""
    keepalive_raw = (
        _pick_with_env(opts, "keepalive_sec", "keep_alive_interval", default=os.getenv("DEVMAN_KEEP_ALIVE_INTERVAL"))
        or "10"
    )
    try:
        keepalive_sec = float(keepalive_raw)
    except Exception:
        keepalive_sec = 10.0

    system_type = _resolve_enum(backend, "SystemType", system_name or "SY4527")
    link_type = _resolve_enum(backend, "LinkType", link_name or "TCPIP")

    _ACTIVE_DEVICE = _AutoReconnectDevice(
        backend=backend,
        system_type=system_type,
        link_type=link_type,
        address=address,
        username=username,
        password=password,
        keepalive_sec=keepalive_sec,
    )
    return _ACTIVE_DEVICE


def deinit(**_kwargs) -> None:
    global _ACTIVE_DEVICE
    dev = _ACTIVE_DEVICE
    _ACTIVE_DEVICE = None
    if dev is None:
        return
    if hasattr(dev, "close"):
        dev.close()
