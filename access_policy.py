"""Startup configuration, caller authentication and camera credential boundaries."""

import ipaddress
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus, urlsplit

from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{name} 必须为布尔值")


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", value)


def _basic_pair(prefix: str) -> tuple[str, str] | None:
    user, password = os.getenv(f"{prefix}_USERNAME"), os.getenv(f"{prefix}_PASSWORD")
    if user is None and password is None:
        return None
    if not _nonempty(user) or not _nonempty(password):
        raise ValueError(f"{prefix}_USERNAME 和 {prefix}_PASSWORD 必须同时配置且非空")
    # FastAPI HTTPBasic decodes ASCII and splits at the first colon.
    if ":" in user or not user.isascii() or not password.isascii():
        raise ValueError(f"{prefix} 需使用 ASCII 字符，用户名不能包含冒号")
    return user, password


def _verify(credentials: HTTPBasicCredentials | None, pair: tuple[str, str] | None) -> bool:
    if pair is None:
        return True
    if credentials is not None:
        valid_user = secrets.compare_digest(credentials.username.encode(), pair[0].encode())
        valid_password = secrets.compare_digest(credentials.password.encode(), pair[1].encode())
        if valid_user and valid_password:
            return True
    raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Basic"})


def _host(value: str) -> str:
    """Accept one unambiguous host, never a URL, userinfo, path or port."""
    if not isinstance(value, str) or not 1 <= len(value) <= 253 or "%" in value:
        raise ValueError
    if value.startswith("[") and value.endswith("]"):
        return str(ipaddress.IPv6Address(value[1:-1]))
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    if not value.isascii() or not all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
        for part in value.split(".")
    ):
        raise ValueError
    # Reject legacy numeric IP spellings that different resolvers may interpret differently.
    if all(re.fullmatch(r"(?:[0-9]+|0[xX][0-9a-fA-F]+)", part) for part in value.split(".")):
        raise ValueError
    return value.lower()


def _endpoint(value: str) -> tuple[str, int | None]:
    if not isinstance(value, str):
        raise TypeError
    if value.count(":") == 1 or "]:" in value:
        host, _, port = value.rpartition(":")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError
        return _host(host), int(port)
    return _host(value), None


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


@dataclass(frozen=True, repr=False)
class _CameraCredential:
    user: str
    password: str
    targets: frozenset[tuple[str, int | None]]


def _load_credentials(path: str) -> dict[str, _CameraCredential]:
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if not entries or not isinstance(entries, dict):
            raise ValueError
        result = {}
        for name, entry in entries.items():
            if not _nonempty(name) or not isinstance(entry, dict) or set(entry) != {"user", "password", "targets"}:
                raise ValueError
            targets = entry["targets"]
            if not isinstance(targets, list) or not targets:
                raise ValueError
            if not _nonempty(entry["user"]) or not _nonempty(entry["password"]):
                raise ValueError
            result[name] = _CameraCredential(entry["user"], entry["password"], frozenset(map(_endpoint, targets)))
        return result
    except (OSError, TypeError, ValueError, RecursionError):
        # JSON errors, invalid hosts and paths can contain credential material.
        raise ValueError("CAMERA_CREDENTIALS_FILE 无法读取或格式错误，请检查 user、password 和 targets") from None


@dataclass(frozen=True, repr=False)
class AccessPolicy:
    _auth: tuple[str, str] | None
    _control: tuple[str, str] | None
    _credentials: dict[str, _CameraCredential]
    _hosts: frozenset[str]
    _networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    allow_query_credentials: bool

    @classmethod
    def from_env(cls):
        auth = _basic_pair("EXPORTER_AUTH")
        control = _basic_pair("CONTROL_AUTH")
        enabled = _flag("ENABLE_CONTROL", False)
        if enabled and (not control or (auth and auth[1] == control[1])):
            raise ValueError("开启 ENABLE_CONTROL 需要独立的 CONTROL_AUTH_USERNAME 和 CONTROL_AUTH_PASSWORD")
        path = os.getenv("CAMERA_CREDENTIALS_FILE")
        credentials = _load_credentials(path) if path is not None else {}
        hosts, networks = set(), []
        if "ALLOWED_TARGETS" in os.environ:
            try:
                for item in os.environ["ALLOWED_TARGETS"].split(","):
                    item = item.strip()
                    if "%" in item:
                        raise ValueError
                    if "/" in item:
                        networks.append(ipaddress.ip_network(item))
                    else:
                        hosts.add(_host(item))
            except ValueError:
                raise ValueError("ALLOWED_TARGETS 需要用逗号分隔的主机名、IP 或 CIDR") from None
        return cls(
            auth, control if enabled else None, credentials, frozenset(hosts), tuple(networks),
            allow_query_credentials=_flag("ALLOW_QUERY_CREDENTIALS", not credentials),
        )

    @property
    def auth_enabled(self) -> bool:
        return self._auth is not None

    @property
    def control_enabled(self) -> bool:
        return self._control is not None

    def verify_auth(self, credentials: HTTPBasicCredentials | None) -> bool:
        return _verify(credentials, self._auth)

    def verify_control_auth(self, credentials: HTTPBasicCredentials | None) -> bool:
        if not self.control_enabled:
            raise HTTPException(404, "Not Found")
        return _verify(credentials, self._control)

    def validate_target(self, target: str, port: int) -> str:
        try:
            host = _host(target)
        except ValueError:
            raise HTTPException(400, "target 必须为单个主机名或 IP 地址") from None
        if type(port) is not int or not 1 <= port <= 65535:
            raise HTTPException(400, "port 必须在 1 到 65535 之间")
        if not (self._hosts or self._networks) or host in self._hosts:
            return host
        # CIDR entries apply only to literal IPs. Never authorize a DNS name
        # from a lookup that may differ from the one made by the transport.
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if any(address in network for network in self._networks):
                return host
        raise HTTPException(403, "目标不在允许范围内")

    def resolve(
        self, target: str, port: int, user: str | None = None, password: str | None = None,
        credential: str | None = None, *, from_query: bool = True,
    ) -> tuple[str, str]:
        host = self.validate_target(target, port)
        if credential is not None:
            if user is not None or password is not None:
                raise HTTPException(400, "credential 不能与 user 或 password 同时使用")
            item = self._credentials.get(credential) if _nonempty(credential) else None
            if not item or ((host, port) not in item.targets and (host, None) not in item.targets):
                raise HTTPException(403, "此目标不可使用指定凭据")
            return item.user, item.password
        if from_query and not self.allow_query_credentials:
            raise HTTPException(400, "请使用 credential，禁止在 URL 中传递账号或密码")
        user = "admin" if user is None else user
        if not _nonempty(user) or not _nonempty(password):
            raise HTTPException(400, "请提供有效的摄像机凭据")
        return user, password

    @staticmethod
    def validate_stream_uri(target: str, uri: str) -> str:
        """Return a same-host RTSP URI with canonical authority and no userinfo."""
        try:
            if not isinstance(uri, str) or re.search(r"[\x00-\x20\x7f\\]", uri):
                raise ValueError
            parsed = urlsplit(uri)
            authority = parsed.netloc.rsplit("@", 1)[-1]
            host, port = _endpoint(authority)
            if parsed.scheme not in ("rtsp", "rtsps") or host != _host(target):
                raise ValueError
            netloc = f"[{host}]" if ":" in host else host
            if port is not None:
                netloc += f":{port}"
            return parsed._replace(netloc=netloc, fragment="").geturl()
        except ValueError:
            raise HTTPException(400, "RTSP 地址无效或与摄像机主机不一致") from None


def redact(value, *sensitive: str | None) -> str:
    """Omit whole URLs including signed paths and query strings from diagnostics."""
    text = re.sub(r"(?i)\b(rtsps?|https?)://\S+", r"\1://***", str(value))
    text = re.sub(r"(?i)\b(user(?:name)?|password|passwd|credential|token)=[^&\s]+", r"\1=***", text)
    text = re.sub(r"(?i)\b(authorization:\s*)(?:basic|bearer)\s+\S+", r"\1***", text)
    variants = {v for s in sensitive if s for v in (s, quote(s, safe=""), quote_plus(s))}
    for secret in sorted(variants, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            # Uvicorn's AccessFormatter unpacks the original five positional arguments.
            client, method, path, version, status = record.args
            record.args = (client, method, redact(path.partition("?")[0]), version, status)
        else:
            record.msg = redact(record.getMessage())
            record.args = ()
        record.__dict__.pop("color_message", None)
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True
