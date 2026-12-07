"""Credentials and profiles. Plan: SDK reference ("auth"), Architecture ("Paths").

A profile is a context of ``~/.config/nca/contexts.json``, the file the ``nca context``
commands use, so the CLI and the SDK share one list of clusters.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .errors import NotFoundError, ValidationError

__all__ = ["Credentials", "Secret"]


@dataclass
class Secret:
    """A reference to a cluster secret by name. It never holds the value."""

    name: str

    def to_dict(self) -> Dict[str, Any]:
        return {"secret": self.name}

    @classmethod
    def from_dict(cls, data: Any) -> "Secret":
        if isinstance(data, Secret):
            return data
        if isinstance(data, str):
            return cls(data)
        if isinstance(data, dict):
            return cls(str(data.get("secret", data.get("name", ""))))
        raise ValidationError(f"bad secret reference {data!r}")


def contexts_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "nca" / "contexts.json"


def read_contexts() -> Dict[str, Any]:
    path = contexts_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"current": None, "contexts": {}}
    except (OSError, ValueError) as e:
        raise ValidationError(f"cannot read {path}: {e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("contexts", {}), dict):
        raise ValidationError(f"{path} is not a contexts file")
    data.setdefault("contexts", {})
    data.setdefault("current", None)
    return data


def write_contexts(data: Dict[str, Any]) -> None:
    path = contexts_path()
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and path.parent.stat().st_mode & 0o022:
            path.parent.chmod(0o700)
        if sys.platform == "win32":
            from ._windows_profile import create_profile_file

            fd, tmp = create_profile_file(path.parent)
        else:
            fd, tmp = tempfile.mkstemp(prefix=".contexts-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        tmp = None
    except (OSError, ValueError, TypeError) as error:
        raise ValidationError(f"cannot save {path}: {error}") from None
    finally:
        if tmp is not None:
            with suppress(OSError):
                Path(tmp).unlink(missing_ok=True)


def lookup_context(profile: Optional[str]) -> Dict[str, Any]:
    path = contexts_path()
    try:
        data = read_contexts()
    except ValidationError as error:
        raise ValidationError(f"profile {profile!r} in {path} is unreadable: {error.message}") from None
    name = profile or data.get("current")
    contexts = data["contexts"]
    if not isinstance(name, str) or name not in contexts:
        raise NotFoundError(f"profile {name!r} not found in {path}")
    ctx = contexts[name]
    if not isinstance(ctx, dict) or not isinstance(ctx.get("token"), str) or not ctx["token"]:
        raise ValidationError(f"profile {name!r} in {path} has no valid token")
    if not context_endpoints(ctx):
        raise ValidationError(f"profile {name!r} in {path} has no valid endpoint")
    if ctx.get("ca_pem") is not None and not isinstance(ctx["ca_pem"], str):
        raise ValidationError(f"profile {name!r} in {path} has no valid CA")
    return ctx


def context_endpoints(ctx: Dict[str, Any]) -> List[str]:
    eps = ctx.get("endpoints")
    if isinstance(eps, list) and eps:
        return list(eps) if all(isinstance(e, str) and e.strip() for e in eps) else []
    ep = ctx.get("endpoint")
    return [ep] if isinstance(ep, str) and ep.strip() else []


@dataclass
class Credentials:
    """How to authenticate.

    For the admin API: a bearer ``token`` and the cluster CA (``ca``, PEM text or a path to a
    PEM file; ``None`` trusts the system roots). For a private registry:
    ``Credentials(username=..., password=Secret(...))``, where the password is a secret
    reference (a password or a token) and never a value.
    """

    token: Optional[str] = field(default=None, repr=False)
    ca: Optional[str] = field(default=None, repr=False)
    username: Optional[str] = None
    password: Optional[Union[Secret, str]] = field(default=None, repr=False)

    @classmethod
    def from_token(cls, token: str, ca: Optional[str] = None) -> "Credentials":
        if not isinstance(token, str) or not token:
            raise ValidationError("token must be a non-empty string")
        return cls(token=token, ca=ca)

    @classmethod
    def load(cls, profile: Optional[str] = None) -> "Credentials":
        """The token and CA of a profile (``None``: the current context)."""
        ctx = lookup_context(profile)
        return cls(token=ctx["token"], ca=ctx.get("ca_pem"))

    def ca_pem(self) -> Optional[str]:
        """The CA as PEM text (reads the file when ``ca`` is a path)."""
        if self.ca is None:
            return None
        if isinstance(self.ca, (bytes, bytearray)):
            return bytes(self.ca).decode("ascii", "replace")
        if "-----BEGIN" in self.ca:
            return self.ca
        try:
            with open(self.ca, "r", encoding="utf-8") as f:
                return f.read()
        except (OSError, UnicodeError) as e:
            raise ValidationError(f"cannot read CA file {self.ca!r}: {e}") from None

    # Registry form ------------------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        if not self.username or not isinstance(self.password, Secret):
            raise ValidationError("registry credentials need username and password=Secret(...)")
        return {"username": self.username, "password": self.password.to_dict()}

    @classmethod
    def from_dict(cls, data: Any) -> "Credentials":
        if isinstance(data, Credentials):
            return data
        if not isinstance(data, dict):
            raise ValidationError(f"bad credentials {data!r}")
        pw = data.get("password")
        return cls(
            username=data.get("username"),
            password=Secret.from_dict(pw) if pw is not None else None,
        )
