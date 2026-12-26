"""What an MCP server IS to governance: its address, its package or its command.

The ``mcp`` scope matches a server by the name a person gave it, so a rename steps
around it. The ``mcp_servers`` scope matches the identity minted here instead, which
is read from the entry that starts the server and never from its name:

* a remote server is its address, ``https://mcp.example.com/mcp`` (no query, no
  fragment, no userinfo);
* a server a package runner starts is its package, ``npm:@playwright/mcp@1.2.3``,
  ``pypi:mcp-server-fetch`` or ``oci:ghcr.io/acme/tickets@2``;
* any other local server is its command line, ``command:/opt/acme/bin/server --stdio``.

A runner call is read as a package only when it is plain (:func:`_npm_package` and its
siblings). One that adds a second package, names a git or file source, or points the
runner at another registry is a ``command:`` identity, so an allow list that names a
package never admits it by accident.

:func:`match_mcp_server` is the ``mcp_server`` match strategy
(``matching._MATCHERS``). Pure string work: no file, no network, no platform import.
"""

from __future__ import annotations

import fnmatch
import ntpath
import re
import shlex
from typing import Any, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

COMMAND_PREFIX = "command:"
_PACKAGE_KINDS = ("npm", "pypi", "oci")

_NPM_SPEC = re.compile(
    r"(?P<name>(?:@[A-Za-z0-9~-][\w.~-]*/)?[A-Za-z0-9~-][\w.~-]*)(?:@(?P<version>[\w.+~^*-]+))?",
    re.ASCII,
)
_PYPI_SPEC = re.compile(
    r"(?P<name>[A-Za-z0-9][\w.-]*)(?:\[[\w.,-]*\])?(?:(?:==|@)(?P<version>[\w.+!*-]+))?", re.ASCII
)
_OCI_SPEC = re.compile(
    r"(?P<name>[A-Za-z0-9][\w.:/-]*?)(?::(?P<tag>[\w.-]+))?(?:@(?P<digest>sha256:[0-9a-fA-F]+))?",
    re.ASCII,
)

#: Runner options that do not change WHICH package runs. Any other option before the
#: package makes the call a ``command:`` identity.
_NPM_FLAGS = frozenset({"-y", "--yes", "-q", "--quiet", "--prefer-offline", "--prefer-online"})
_PYPI_FLAGS = frozenset({"-q", "--quiet", "--refresh", "--isolated", "--no-cache", "--native-tls"})
_PYPI_VALUE_FLAGS = frozenset({"-p", "--python"})
_OCI_FLAGS = frozenset(
    {"-i", "--interactive", "-t", "--tty", "-it", "-ti", "--rm", "--init", "--read-only"}
)
_OCI_VALUE_FLAGS = frozenset(
    {
        *("-e", "--env", "--env-file", "--name", "-v", "--volume", "--mount", "-p", "--publish"),
        *("--network", "--net", "-w", "--workdir", "-u", "--user", "--platform", "--pull"),
        *("--add-host", "-l", "--label", "-m", "--memory", "--cpus"),
    }
)

#: Environment names (case-folded prefixes) that can point a runner at another source.
_SOURCE_ENV = {
    "npm": ("npm_config_",),
    "pypi": ("uv_", "pip_", "pipx_"),
    "oci": ("docker_", "container_"),
}


def program_name(command: str) -> str:
    """The file name of *command* without its directory or a Windows launcher suffix."""
    base = ntpath.basename(command)
    stem, ext = ntpath.splitext(base)
    return stem if ext.casefold() in (".exe", ".cmd", ".bat") else base


def _after_options(
    args: Sequence[str], flags: frozenset, value_flags: frozenset = frozenset()
) -> str:
    """The first positional of *args*, or ``""`` when an option not listed precedes it."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif not arg.startswith("-"):
            return arg
        elif arg in value_flags:
            skip = True
        elif arg not in flags and arg.split("=", 1)[0] not in value_flags:
            return ""
    return ""


def _npm_package(spec: str) -> str:
    found = _NPM_SPEC.fullmatch(spec)
    return _package("npm", found["name"], found["version"]) if found else ""


def _pypi_package(spec: str) -> str:
    found = _PYPI_SPEC.fullmatch(spec)
    return _package("pypi", found["name"], found["version"]) if found else ""


def _oci_package(spec: str) -> str:
    found = _OCI_SPEC.fullmatch(spec)
    return _package("oci", found["name"], found["digest"] or found["tag"]) if found else ""


def _package(kind: str, name: str, version: Optional[str]) -> str:
    return f"{kind}:{_package_name(kind, name)}" + (f"@{version}" if version else "")


def _package_name(kind: str, name: str) -> str:
    """*name* in the one spelling its registry treats as equal; ``*`` and ``?`` survive."""
    name = name.casefold()
    if kind == "pypi":
        return re.sub(r"[-_.]+", "-", name)
    if kind == "oci":
        first, slash, _rest = name.partition("/")
        if "*" in first or "?" in first:
            return name
        if not slash:
            return f"docker.io/library/{name}"
        if "." not in first and ":" not in first and first != "localhost":
            return f"docker.io/{name}"
    return name


def _runner_package(command: str, args: Sequence[str]) -> str:
    """The package a plain runner call starts, or ``""``."""
    runner = program_name(command).casefold()
    if runner in ("npx", "bunx"):
        return _npm_package(_after_options(args, _NPM_FLAGS))
    if runner == "uvx":
        return _pypi_package(_after_options(args, _PYPI_FLAGS, _PYPI_VALUE_FLAGS))
    if runner == "pipx" and args[:1] == ["run"]:
        return _pypi_package(_after_options(args[1:], frozenset()))
    if runner in ("docker", "podman") and args[:1] == ["run"]:
        return _oci_package(_after_options(args[1:], _OCI_FLAGS, _OCI_VALUE_FLAGS))
    return ""


def _url_identity(url: str) -> str:
    """*url* as ``scheme://host[:port]/path``, or the raw text when it has no plain host.

    A host that still holds a placeholder (``https://${HOST}/mcp``) names no server
    yet, so it keeps a spelling no address pattern matches.
    """
    unreadable = f"url:{url.strip()}"
    try:
        parts = urlsplit(url.strip())
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        return unreadable
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host or re.search(r"[\s${}%*?\\]", host):
        return unreadable
    host = f"[{host}]" if ":" in host else host
    if port is not None and (scheme, port) not in (("http", 80), ("https", 443)):
        host = f"{host}:{port}"
    return f"{scheme}://{host}{parts.path if parts.path != '/' else ''}"


def mcp_server_identity(entry: Mapping[str, Any]) -> str:
    """The identity of the server *entry* starts, or ``""`` when it starts nothing.

    An entry with a ``url`` is remote whatever else it holds, as every client reads it.
    """
    url = entry.get("url")
    if isinstance(url, str) and url.strip():
        return _url_identity(url)
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return ""
    raw = entry.get("args")
    args = [str(a) for a in raw] if isinstance(raw, (list, tuple)) else []
    package = _runner_package(command.strip(), args)
    if package:
        env = entry.get("env")
        names = [str(n).casefold() for n in env] if isinstance(env, Mapping) else []
        if not any(n.startswith(_SOURCE_ENV[package.split(":", 1)[0]]) for n in names):
            return package
    return COMMAND_PREFIX + shlex.join([command.strip().replace("\\", "/"), *args])


def _split_package(text: str) -> Tuple[str, str, str]:
    """``(kind, name, version)`` of a package identity or pattern; ``("", "", "")`` if not one."""
    kind, colon, rest = text.partition(":")
    kind = kind.strip().casefold()
    if not colon or kind not in _PACKAGE_KINDS:
        return "", "", ""
    at = rest.find("@", 1)
    name, version = (rest, "") if at < 0 else (rest[:at], rest[at + 1 :])
    if kind == "oci" and at < 0:
        # ``image:tag`` as docker writes it. A colon before the last ``/`` is a port.
        head, colon, tag = name.rpartition(":")
        if colon and "/" not in tag:
            name, version = head, tag
    return kind, _package_name(kind, name.strip()), version.strip()


def _match_command_line(item: str, pattern: str) -> bool:
    try:
        words = shlex.split(item)
        wanted: List[str] = shlex.split(pattern.replace("\\", "/"))
    except ValueError:
        return False
    if not words or not wanted:
        return False
    program = words[0] if "/" in wanted[0] else program_name(words[0])
    if not fnmatch.fnmatchcase(program, wanted[0]):
        return False
    return len(wanted) == 1 or fnmatch.fnmatchcase(" ".join(words[1:]), " ".join(wanted[1:]))


def _match_url(item: str, pattern: str) -> bool:
    """Scheme and host first, then the path, so a ``*`` in one never reaches the other."""
    it = re.fullmatch(r"(https?)://([^/]+)(/.*)?", item)
    pat = re.fullmatch(r"(https?)://([^/]+)(/.*)?", pattern, re.IGNORECASE)
    if it is None or pat is None or it[1] != pat[1].lower():
        return False
    # ``[`` is an IPv6 bracket here, never a character class.
    host = pat[2].casefold().replace("[", "[[]")
    if not fnmatch.fnmatchcase(it[2].casefold(), host):
        return False
    path = pat[3] or ""
    return path in ("", "/") or fnmatch.fnmatchcase(it[3] or "/", path)


def match_mcp_server(item: str, pattern: str) -> bool:
    """Whether the server identity *item* is one *pattern* names.

    * ``*`` names every server.
    * ``https://mcp.example.com`` names every path on that address, and
      ``https://*.example.com/mcp`` one path on every subdomain. A ``*`` in the host
      stops at the first ``/``.
    * ``npm:@acme/*``, ``pypi:mcp-server-fetch`` and ``oci:ghcr.io/acme/*`` name every
      version; ``npm:@acme/tickets@1.*`` only those. An entry that pins no version
      matches a versioned pattern only when the pattern is ``@*``.
    * ``command:server`` names a program in any folder, ``command:/opt/acme/bin/*`` a
      program by path; text after the program is matched against the arguments.
    """
    item, pattern = item.strip(), pattern.strip()
    if pattern == "*":
        return True
    if item.startswith(COMMAND_PREFIX):
        head, body = pattern[: len(COMMAND_PREFIX)], pattern[len(COMMAND_PREFIX) :]
        return head.casefold() == COMMAND_PREFIX and _match_command_line(
            item[len(COMMAND_PREFIX) :], body
        )
    kind, name, version = _split_package(item)
    if kind:
        p_kind, p_name, p_version = _split_package(pattern)
        return (
            kind == p_kind
            and fnmatch.fnmatchcase(name, p_name)
            and (not p_version or fnmatch.fnmatchcase(version, p_version))
        )
    return _match_url(item, pattern)
