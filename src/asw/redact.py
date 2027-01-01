"""Centralized sensitive-data detection and redaction boundary (stdlib only).

Detects both live/synthetic credential values present in the environment and recognizable
credential patterns (API keys, tokens, private keys, auth headers, URL userinfo), without
corrupting ordinary values, short strings, commit hashes, or legitimate verification evidence.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from base64 import b64decode
from bisect import bisect_right
from dataclasses import is_dataclass, replace
from functools import lru_cache
from typing import Any, Iterator, Mapping
from urllib.parse import quote, unquote

REDACTED_SECRET = "[REDACTED_SECRET]"
MIN_SECRET_VALUE_LEN = 8

KNOWN_CREDENTIAL_ENV_VARS = frozenset({
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "PI_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AZURE_OPENAI_API_KEY",
    "COHERE_API_KEY",
    "MISTRAL_API_KEY",
    "GROQ_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "DOCKER_AUTH_CONFIG",
    "NETRC",
    "OPENAI_KEY",
    "ANTHROPIC_KEY",
    "STRIPE_KEY",
    "SLACK_WEBHOOK_URL",
})

_NON_SECRET_ENV_VARS = frozenset({
    "ASW_MISSION_ID",
    "ASW_ROLE",
    "ASW_SPAWN_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "PI_CODING_AGENT_DIR",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "CLOUD_ML_REGION",
    "PI_BASE_URL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "GPG_TTY",
    "TERM",
    "COLORTERM",
    "PATH",
    "HOME",
    "TMPDIR",
    "SHELL",
    "USER",
    "LOGNAME",
    "PWD",
    "OLDPWD",
})

# A name is sensitive when it ends in one of these, or is one of them without the leading underscore.
# No bare ``_KEY`` or ``_TOKENS``: CACHE_KEY and MAX_OUTPUT_TOKENS hold ordinary values, and a sensitive
# name also makes its value a redaction target.
_SECRET_NAME_SUFFIXES = (
    "_API_KEY",
    "APIKEY",
    "_SECRET",
    "_SECRETS",
    "_SECRET_KEY",
    "_ACCESS_KEY",
    "_PRIVATE_KEY",
    "_SIGNING_KEY",
    "_ENCRYPTION_KEY",
    "PASSWORD",
    "PASSWD",
    "PASSPHRASE",
    "_PASS",
    "_PWD",
    "_PAT",
    "_TOKEN",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_DSN",
    "_CONNECTION_STRING",
    "_DATABASE_URL",
    "SECRET_KEY_BASE",
    "MONGODB_URI",
    "MONGO_URL",
    "REDIS_URL",
)
_SECRET_BARE_NAMES = frozenset(s.lstrip("_") for s in _SECRET_NAME_SUFFIXES) - {"PWD", "PASS", "PAT"}
_LOCATION_SUFFIXES = ("_DSN", "_CONNECTION_STRING", "DATABASE_URL", "MONGODB_URI", "MONGO_URL", "REDIS_URL")
# Defaults and plain words that also occur in paths and prose. Matching them everywhere would destroy ordinary
# text and recorded paths while hiding nothing; where one is assigned to a name or sits in a URL it is still found.
_WEAK_VALUE = re.compile(r"[a-z]{1,10}|(?:postgres|password|changeme|localhost|development)[0-9]{0,3}|[0-9]{1,8}")
_TRAILING_NUMBER_RE = re.compile(r"_?[0-9]+$")

# Patterns start with a literal and are tried only when that literal occurs, so ordinary output costs a few
# substring searches. A token must not continue a longer word, but may follow a JSON escape (``\n``) or an
# ANSI colour (``[31m``), both of which end in a letter.


def _token_re(literal: str, rest: str) -> re.Pattern[str]:
    lit = re.escape(literal)
    return re.compile(
        rf"{lit}(?:(?<![A-Za-z0-9_]{lit})|(?<=\\[nrtbf]{lit})|(?<=[0-9;\[]m{lit})){rest}"
    )


_TOKENS = tuple((literal, _token_re(literal, rest)) for literal, rest in (
    ("sk-", r"[A-Za-z0-9_-]{20,}"),
    ("sk-ant-", r"[A-Za-z0-9_-]{10,}"),
    ("AIza", r"[0-9A-Za-z_-]{20,}"),
    *((f"gh{kind}_", r"[A-Za-z0-9]{20,}") for kind in "pousr"),
    ("github_pat_", r"[A-Za-z0-9_]{20,}"),
    ("glpat-", r"[A-Za-z0-9_-]{20,}"),
    ("AKIA", r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ("ASIA", r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ("xox", r"[baprs]-[A-Za-z0-9-]{10,}"),
    ("hf_", r"[A-Za-z0-9]{16,}"),
    *((f"{kind}k_{mode}_", r"[A-Za-z0-9]{16,}") for kind in "sr" for mode in ("live", "test")),
    ("npm_", r"[A-Za-z0-9]{30,}"),
    ("pypi-", r"[A-Za-z0-9_-]{40,}"),
))
PEM_BEGIN_RE = re.compile(r"-----BEGIN (?:[A-Z0-9 ]{1,40} )?PRIVATE KEY(?: BLOCK)?-----")
PEM_END_RE = re.compile(r"-----END (?:[A-Z0-9 ]{1,40} )?PRIVATE KEY(?: BLOCK)?-----")
_PEM_BREAK = re.compile(r"[ \t]*(?:\\+[nr]|[\r\n])+")  # real or escaped line breaks
_PEM_TRAILING_SPACE = re.compile(r"[ \t]*\Z")


def _osc_end(text: str, start: int) -> int | None:
    """End of an OSC sequence's body (after BEL or ST), or None if it never ends."""
    index, length = start, len(text)
    while index < length:
        char = text[index]
        if char in ("\x07", "\x9c"):
            return index + 1
        if char == "\x1b" and index + 1 < length and text[index + 1] == "\\":
            return index + 2
        index += 1
    return None


def _sequence_ranges(text: str) -> list[tuple[int, int]]:
    """Complete CSI and OSC sequences in ``text``. Each character is visited once, even when unfinished."""
    ranges: list[tuple[int, int]] = []
    index, length = 0, len(text)
    osc_has_no_end = False
    while index < length:
        char = text[index]
        if char == "\x1b" and index + 1 < length and text[index + 1] in "[]":
            start, kind, body = index, text[index + 1], index + 2
        elif char in ("\x9b", "\x9d"):
            start, kind, body = index, "[" if char == "\x9b" else "]", index + 1
        else:
            index += 1
            continue
        if kind == "[":
            end = body
            while end < length and "\x30" <= text[end] <= "\x3f":
                end += 1
            while end < length and "\x20" <= text[end] <= "\x2f":
                end += 1
            if end < length and "\x40" <= text[end] <= "\x7e":
                ranges.append((start, end + 1))
                index = end + 1
            else:
                index += 1
            continue
        if osc_has_no_end:
            index += 1
            continue
        end = _osc_end(text, body)
        if end is None:
            osc_has_no_end = True
            index += 1
        else:
            ranges.append((start, end))
            index = end
    return ranges


def _delete_ranges(text: str, ranges: list[tuple[int, int]]) -> tuple[str, Any]:
    """Remove sorted, disjoint ranges, mapping each kept character back to its original position."""
    if not ranges:
        return text, None
    parts: list[str] = []
    offsets: list[int] = []
    removed: list[int] = []
    position = size = 0
    for start, end in ranges:
        parts.append(text[position:start])
        offsets.append(start - size)
        size += end - start
        removed.append(size)
        position = end
    parts.append(text[position:])

    def original(index: int) -> int:
        slot = bisect_right(offsets, index)
        return index + (removed[slot - 1] if slot else 0)

    return "".join(parts), original


def _strip_sequences(text: str) -> str:
    if "\x1b" not in text and "\x9b" not in text and "\x9d" not in text:
        return text
    return _delete_ranges(text, _sequence_ranges(text))[0]
_SK_MIXED_CASE_OR_DIGIT = re.compile(r"[0-9A-Z]")
_PEM_BODY = r"(?:(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset):[A-Za-z0-9,:. ()/-]*|[A-Za-z0-9+/=]+)?"
_PEM_ONE_LINE = re.compile(r"(?:[ \t]+[A-Za-z0-9+/=]+)*[ \t]*" + PEM_END_RE.pattern)
_PEM_LONG_RUN = re.compile(r"[^\r\n\\\"']{0,300}?[A-Za-z0-9+/=]{40,}")
# A header names itself; on its own, "bearer" needs a value with a digit and "basic" one that decodes.
# An explicit Basic/Bearer Authorization header establishes credential context at any value length;
# Token and ApiKey headers keep the minimum length.
# Curl short options that take no argument; any other letter before u/U consumes the rest as its argument.
_CURL_SHORT_FLAG_OPTIONS = frozenset("aBfgGiIjJklLMnNOpqRsSvVZ012346#:")
_CURL_SHORT_FLAG_CLASS = "".join(re.escape(option) for option in sorted(_CURL_SHORT_FLAG_OPTIONS))
_HWS_Q = r"(?:\\?[ \t]|\\*[\"'])*"
_HWS_ONE = r"(?:\\?[ \t]|\\t)+"
# A header value is not empty, does not start with a quote or , ; ) ] } . :, and ends at whitespace, a quote, a
# JSON escape, or before trailing , ; ) ] }. Header boundaries are capped in a separate pass, so a value never
# absorbs a following header. A leading + is a credential only when no quote directly precedes it and it still
# has the old 12-character run: ``"Authorization: Bearer "+token`` is code concatenation, not a value.
_HEADER_VALUE = (r"(?P<value>(?:(?<![\"'])\+(?=[^\s\"']{11})|(?!\\[\"\\nrtbfu])[^\s\"',;)\]}+.:])"
                 r"(?:(?:(?!\\[\"\\nrtbfu])[^\s\"'])*(?<![,;)\]}]))?)")
# Only the header name and scheme ignore case; the curl option letters before ``H`` do not.
_AUTH_HEADER_PREFIX = (
    rf"(?:(?<![A-Za-z0-9_])(?:-[{_CURL_SHORT_FLAG_CLASS}]*H)?|(?i:(?<=\\[nrtbf])))"
    + r"(?i:(?:Proxy-)?Authorization" + _HWS_Q + r"\\?[:=](?P<pre>" + _HWS_Q + "))"
)
_HEADER_START_RE = re.compile(_AUTH_HEADER_PREFIX)
_ESCAPED_SPACE = re.compile(r"\\[ \t]")
_JOINED_HEADER_VALUE = re.compile(r"[A-Za-z0-9._~+/=-]{12}")
_BARE_AUTH_HEADER = re.compile(_AUTH_HEADER_PREFIX + r"(?i:Bearer|Basic)[ \t]*")
# A quoted value outside ``curl -H`` / ``--header`` must either have a matching closing quote or be truncated
# to end of line / input (or enclosing JSON string when escaped), and must not reuse a quote that opened the
# header literal itself; shell-concatenated ``curl -H`` / ``--header`` values are parsed in ``_curl_spans_in``.
_AUTH_BASIC_BEARER_TAIL_RE = re.compile(
    r"(?i:Bearer|Basic)(?P<gap>" + _HWS_ONE + r")(?P<vq>\\*[\"'])?" + _HEADER_VALUE
    + r"(?P<vq_end>(?(vq)(?P=vq)?))"
)
_AUTH_OTHER_TAIL_RE = re.compile(
    r"(?i:Token|ApiKey)(?P<gap>" + _HWS_ONE + r")(?P<value>[A-Za-z0-9._~+/=-]{12,})"
)


def _opening_quote(text: str, start: int) -> str:
    if start >= 2 and text[start - 2:start] in ('\\"', "\\'"):
        return text[start - 2:start]
    if start >= 1 and text[start - 1] in ('"', "'"):
        return text[start - 1]
    return ""


def _advance_dq(text: str, pos: int, target: int, in_dq: bool, escaped: bool) -> tuple[int, bool, bool]:
    while pos < target:
        ch = text[pos]
        if ch == "\n":
            in_dq = False
            escaped = False
        elif escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            in_dq = not in_dq
        pos += 1
    return pos, in_dq, escaped


def _header_secret_spans(
    text: str, lowered: str, headers: bool = True
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    spans: list[tuple[int, int]] = []
    header_ranges: list[tuple[int, int]] = []
    if "authorization" not in lowered:
        return spans, header_ranges
    prefixes = list(_HEADER_START_RE.finditer(text))
    check_other = "token" in lowered or "apikey" in lowered
    q_pos, in_dq, escaped = 0, False, False
    for idx, prefix in enumerate(prefixes):
        start, body_start = prefix.start(), prefix.end()
        limit = prefixes[idx + 1].start() if idx + 1 < len(prefixes) else len(text)
        pre_escaped = "\\" in prefix["pre"] and _ESCAPED_SPACE.search(prefix["pre"]) is not None
        m = _AUTH_BASIC_BEARER_TAIL_RE.match(text, body_start, limit)
        if m is not None and not (pre_escaped and "\\" not in m["gap"]):
            vq = m["vq"]
            closed_literal = False
            if vq is not None:
                if vq == _opening_quote(text, start):
                    closed_literal = True
                elif vq == '"':
                    q_pos, in_dq, escaped = _advance_dq(text, q_pos, m.start("vq"), in_dq, escaped)
                    closed_literal = in_dq
                if not closed_literal and not m["vq_end"]:
                    trimmed = text[m.end():limit].lstrip(" \t")
                    truncated = (not trimmed or trimmed[0] in "\r\n"
                                 or (vq.startswith("\\") and trimmed.startswith(('"', "\\n", "\\r"))))
                    if not truncated:
                        closed_literal = True
            if not closed_literal:
                header_ranges.append((start, m.end()))
                # In joined arguments a short value may be the next argument, so only a 12-character run counts.
                if not _is_stand_in(m["value"]) and (headers or _JOINED_HEADER_VALUE.match(m["value"])):
                    spans.append(m.span("value"))
        if check_other:
            m = _AUTH_OTHER_TAIL_RE.match(text, body_start, limit)
            if m is not None and not (pre_escaped and "\\" not in m["gap"]):
                header_ranges.append((start, m.end()))
                if not _is_stand_in(m["value"]):
                    spans.append(m.span("value"))
    return spans, header_ranges
_AUTH_STANDALONE_RE = re.compile(
    r"(?i)(?:(?<![a-z0-9_])|(?<=\\[nrtbf]))(Bearer|Basic)\s{1,8}(?=[a-z._~+/-]*[0-9=])([a-z0-9._~+/=-]{12,})"
)
# Not a port in a list, as in ``http://localhost:3000,admin@example.com``.
_URL_USERINFO_RE = re.compile(r"://(?![^:\s/@]*:[0-9]+,)([^:\s/@\"'<>\\]*:[^@\s/\"'<>]+"
                              r"|(?=[^@\s/]*[0-9])[A-Za-z0-9_.~-]{16,})@")
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]+)\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_JWT_START = _token_re("eyJ", r"[A-Za-z0-9_-]{8}")
# A JSON escape ends a value, except an escaped backslash, which belongs to it, and never starts one.
_VALUE_RUN = r"(?!\\+[nrtbfu])(?:[^\"'\s,;}\]\\]|\\\\(?!\\{0,32}[\"'])|\\(?=[^nrtbfu\"'\\\s])){%s}"
_VALUE = _VALUE_RUN % "6,"
_ASSIGNMENT = r"(?:\\*[\"'])?[ \t]{0,8}[:=][ \t]{0,8}(?:\\*[\"'])?"
_NAMED_ASSIGNMENTS = tuple(
    (name.lower(), re.compile(
        rf"(?i){name}(?:(?<![a-z0-9_]{name})|(?<=\\[nrtbf]{name}))({_ASSIGNMENT})({_VALUE})"))
    for name in sorted([*(KNOWN_CREDENTIAL_ENV_VARS - {"GOOGLE_APPLICATION_CREDENTIALS", "NETRC"}),
                        "X-API-KEY", "_AUTHTOKEN"])
)
_NAMED_HINTS = tuple({name[max(name.rfind("_"), name.rfind("-")):] for name, _ in _NAMED_ASSIGNMENTS})
# Any other sensitive name, written the way environment variables are: DB_PASSWORD=...
_ENV_ASSIGNMENTS = tuple(
    (word, re.compile(rf"{word}[0-9_]{{0,4}}({_ASSIGNMENT})({_VALUE})"))
    for word in ("KEY", "SECRET", "SECRETS", "PASSWORD", "PASSWD", "PASSPHRASE", "PASS", "PWD", "PAT", "TOKEN",
                 "CREDENTIAL", "CREDENTIALS", "SECRET_KEY_BASE")
)
_ENV_NAME_END = re.compile(r"[A-Z][A-Z0-9_]*\Z")
# A key as written in JSON text: plain characters or a ``\uXXXX`` escape, which a parser decodes. Whether a name is
# a credential is decided on the decoded key, never on the text.
_KEY_CHARS = r"(?:[A-Za-z0-9_.-]|\\u[0-9a-fA-F]{4})"
_ESCAPED_KEY_CHARS = r"(?:[A-Za-z0-9_.-]|\\\\u[0-9a-fA-F]{4})"  # the same one level down, inside a JSON string
# One ``key<sep>value`` rule for text that is not JSON: YAML, INI, env files, ``key = "value"``, a JSON line with
# its layout cut away. A quoted value is replaced inside its quotes, so a document stays valid.
_LINE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.\-])(?P<key>{_KEY_CHARS}{{2,64}})[\"']?[ \t]{{0,8}}(?P<sep>[:=])(?!=)[ \t]{{0,8}}"
    rf"(?:\"(?P<dq>(?:[^\"\\\r\n]|\\.)+)\"|'(?P<sq>(?:[^'\\\r\n]|\\.)+)'|(?P<bare>{_VALUE_RUN % '1,'}))")
_BARE_NON_STRING = re.compile(
    r"(?i)(?:true|false|null|none|nil|yes|no|on|off|~"
    r"|[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
)
_BARE_WORD = re.compile(r"[a-z_][a-z_.]*")
_BARE_CALL = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\(")
# Code that the end of a bare value cuts short: data[ before a quote, tokens[0 or Optional[str before ], Record<str
# before a comma, tuple[str before ", ...]" and dict[str before ", int]", Option<String>, &str.
_BARE_CODE = re.compile(
    r"&str(?![A-Za-z0-9_])|[A-Za-z_][A-Za-z0-9_.]*(?:\[(?=[\"'])|\[[A-Za-z0-9_]*(?=\](?![A-Za-z0-9!#$%^&*_+-]))"
    r"|\[[A-Za-z_][A-Za-z0-9_.]*(?=, (?:\.\.\.\]|[A-Za-z_][A-Za-z0-9_.]*(?:[\],\[]| \|)))"
    r"|<[A-Za-z0-9_]*(?:>|(?=,)))")
_ESCAPE = re.compile(r"\\.")
# Inside a JSON string, a command at the start of a line reads as ``ncurl``: only the decoded string shows ``curl``.
_ESCAPED_COMMAND = re.compile(r"\\[nrtbf](?:curl|wget)")
# A quoted key and its quoted string value, as in JSON, a Python dict or a pretty-printed document: any case,
# ``-`` for ``_``. Only the value is replaced, so the document stays valid. Cheap words first: most text has none.
_QUOTED_HINT = re.compile(r"(?i)pass|secret|token|key|cred|pwd|pat\b|dsn|connection|database_url|mongo|redis")
_QUOTED_ASSIGNMENTS = (
    *(re.compile(rf"{quote}({_KEY_CHARS}{{2,64}}){quote}[ \t]{{0,8}}:[ \t]{{0,8}}{quote}"
                 rf"((?:[^{quote}\\\r\n]|\\.){{6,}}){quote}")
      for quote in ('"', "'")),
    # The same document one level down, inside a JSON string: \"password\": \"value\"
    re.compile(rf'\\"({_ESCAPED_KEY_CHARS}{{2,64}})\\"[ \t]{{0,8}}:[ \t]{{0,8}}\\"((?:[^"\\\r\n]|\\[^"\\\r\n]){{6,}}?)\\"'),
)
# Any word a credential-bearing name can contain. Text without one needs no structured look at all.
_CREDENTIAL_HINT = re.compile(
    r"(?i)pass|secret|token|key|cred|pwd|pat\b|dsn|connection|database.url|mongo|redis|netrc|auth.config|webhook"
    r"|authorization")
# A quoted key and its quoted string value, with any whitespace (newlines too) around the colon and any value
# length: the pieces of a document that is not parsed whole, such as a few lines of a pretty-printed one.
_FRAGMENTS = (
    *(re.compile(rf"{q}({_KEY_CHARS}{{2,64}}){q}\s*:\s*{q}((?:[^{q}\\\r\n]|\\.)*){q}") for q in ('"', "'")),
    re.compile(rf'\\"({_ESCAPED_KEY_CHARS}{{2,64}})\\"\s*:\s*\\"((?:[^"\\\r\n]|\\[^"\\\r\n])*?)\\"'),
)
_DANGLING_KEY = re.compile(rf"([\"'])({_KEY_CHARS}{{2,64}})\1(\s*:)?\s*\Z")


def _decoded_key(raw: str) -> str:
    """A key as the JSON parser reads it: ``pass\\u0077ord`` is ``password``."""
    if "\\" not in raw:
        return raw
    try:
        return json.loads('"' + raw.replace("\\\\u", "\\u") + '"')
    except ValueError:
        return raw
_PENDING_VALUE = re.compile(r"\s*([\"'])((?:(?!\1)[^\\\r\n]|\\.)*)\1")
_PENDING_COLON_VALUE = re.compile(r"\s*:\s*([\"'])((?:(?!\1)[^\\\r\n]|\\.)*)\1")
_MASK = re.compile(r"[*#\u2022.]+|[xX]{4,}")
# What stands where a secret would: a reference to a variable, a type, or an obvious stand-in.
_NOT_A_VALUE = re.compile(
    r"(?i)[$<%({\[]|os\.|process\.|env[.\[(]|getenv|config[.\[]|settings\.|self\.|secrets\.|import\.meta"
    r"|(?:dummy|fake|example|placeholder|changeme|change-me|your)(?![a-z])"
    r"|(?:string|required|optional|missing|undefined|boolean|integer|number|str|none|null|unset|not-set|redacted)\b")
_PLACEHOLDER = "[REDACTED"

_DEFAULT_ENV_CACHE: tuple[int, Any, tuple[str, ...]] | None = None


def is_sensitive_env_name(name: str) -> bool:
    """True when ``name`` denotes an environment variable that holds a credential or secret."""
    if not isinstance(name, str):
        return False
    upper = name.strip().upper().replace("-", "_")
    if upper in _NON_SECRET_ENV_VARS:
        return False
    if upper in KNOWN_CREDENTIAL_ENV_VARS:
        return True
    upper = _TRAILING_NUMBER_RE.sub("", upper)  # MY_TOKEN_2
    return upper in _SECRET_BARE_NAMES or upper.endswith(_SECRET_NAME_SUFFIXES)


def is_proxy_env_name(name: str) -> bool:
    """True for HTTP_PROXY, all_proxy, npm_config_proxy and the like, in any case."""
    return isinstance(name, str) and name.upper().endswith("_PROXY")


def proxy_url_has_credentials(value: str) -> bool:
    """True when a proxy URL carries userinfo. Any ``@`` counts: a proxy URL has no other use for one, and
    a malformed URL (an unescaped ``/`` in the password) would hide the userinfo from a parser."""
    return isinstance(value, str) and "@" in value


def _userinfo_secrets(value: str) -> list[str]:
    """The password, and ``user:password``, of a URL. Split by hand: a malformed URL makes a parser raise."""
    userinfo = value.strip().split("://", 1)[-1].rpartition("@")[0]
    password = userinfo.partition(":")[2]
    return [userinfo, password, unquote(password)] if password else []


def _newline_spellings(value: str) -> set[str]:
    lf = value.replace("\r\n", "\n")
    return {value, lf, lf.replace("\n", "\r\n")}


def _multiline_pattern(lines: list[str], cr: str = "\r", lf: str = "\n") -> re.Pattern[str]:
    # The CR is optional independently at each break. The LF must follow it directly.
    separator = "(?:" + re.escape(cr) + ")?" + re.escape(lf)
    return re.compile(separator.join(map(re.escape, lines)))


@lru_cache(maxsize=128)
def _multiline_patterns(secret: str) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Patterns and their longest spellings, before and after JSON escaping."""
    lines = secret.split("\n")
    patterns = [(_multiline_pattern(lines), "\r\n".join(lines))]
    for ascii_only in (True, False):
        parts = [*lines, "\r", "\n"]
        for _ in range(2):
            parts = [json.dumps(part, ensure_ascii=ascii_only)[1:-1] for part in parts]
            *encoded_lines, cr, lf = parts
            entry = (_multiline_pattern(encoded_lines, cr, lf), (cr + lf).join(encoded_lines))
            if entry not in patterns:
                patterns.append(entry)
    return tuple(patterns)


def _spellings(value: str) -> set[str]:
    """``value`` as output may show it: itself, its longer lines, JSON-escaped once or twice, percent-encoded."""
    plain = _newline_spellings(value)
    plain.update(line.strip() for line in value.splitlines() if len(line.strip()) >= 2 * MIN_SECRET_VALUE_LEN)
    out = set(plain)
    for text in plain:
        for ascii_only in (True, False):
            once = json.dumps(text, ensure_ascii=ascii_only)[1:-1]
            out.update((once, json.dumps(once, ensure_ascii=ascii_only)[1:-1]))
        out.add(quote(text, safe=""))
    return out


def _compute_sensitive_env_values(source: Mapping[str, str]) -> tuple[str, ...]:
    values: set[str] = set()
    for name, value in source.items():
        if not isinstance(value, str):
            continue
        if is_proxy_env_name(name):
            found = _userinfo_secrets(value)
        elif "://" in value and not is_sensitive_env_name(name):  # AMQP_URL=amqp://user:password@host
            found = _userinfo_secrets(value)
        elif not is_sensitive_env_name(name) or name == "GOOGLE_APPLICATION_CREDENTIALS":  # a path, not a secret
            continue
        elif name.upper().endswith("_PWD") and value.startswith("/"):  # START_PWD and the like: a directory
            continue
        elif name.upper().endswith(_LOCATION_SUFFIXES):  # only a secret when it carries one
            carries = "@" in value or re.search(r"(?i)password|secret|key=", value)
            found = [value, *_userinfo_secrets(value)] if carries else []
        else:
            found = [value.strip()]
        for secret in found:
            if len(secret) >= MIN_SECRET_VALUE_LEN and not _WEAK_VALUE.fullmatch(secret):
                values.update(_spellings(secret))
    return tuple(sorted((v for v in values if v not in REDACTED_SECRET), key=lambda v: (-len(v), v)))


def sensitive_env_values(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Non-trivial secret values from ``env`` (longest first) for literal redaction."""
    global _DEFAULT_ENV_CACHE
    if env is None:
        env_obj = os.environ
        raw = getattr(env_obj, "_data", None)
        if isinstance(raw, dict):
            cached = _DEFAULT_ENV_CACHE
            if cached is not None and cached[0] == id(env_obj) and cached[1] == raw:
                return cached[2]
            snap = raw.copy()
            result = _compute_sensitive_env_values(env_obj)
            _DEFAULT_ENV_CACHE = (id(env_obj), snap, result)
            return result
        items = tuple(env_obj.items())
        cached = _DEFAULT_ENV_CACHE
        if cached is not None and cached[0] == id(env_obj) and cached[1] == items:
            return cached[2]
        result = _compute_sensitive_env_values(env_obj)
        _DEFAULT_ENV_CACHE = (id(env_obj), items, result)
        return result
    return _compute_sensitive_env_values(env)


@lru_cache(maxsize=64)
def _key_line(prefix: str) -> re.Pattern[str]:
    """A line of a private key, bare or after the kind of prefix its first line has: a line number, a file
    name, a quote mark, a time."""
    pattern = "".join(
        r"\d+" if part.isdigit() else r"\s*" if part.isspace() else "[:-]" if part in ":-" else re.escape(part)
        for part in re.findall(r"\d+|\s+|[:-]|[^\d\s:-]+", prefix))
    return re.compile(rf"(?:{pattern})?[ \t]*{_PEM_BODY}[ \t]*" if pattern else
                      rf"(?:[ \t>+]|-(?!----(?:END|BEGIN)))*{_PEM_BODY}[ \t]*")


def key_prefix(text: str, begin: int) -> str:
    """What stands before ``begin`` on its line, real or inside a JSON string."""
    before = text[max(0, begin - 300):begin]
    return re.split(r"\\+[nr]|[\r\n\"']", before)[-1]


def key_end(text: str, position: int, prefix: str) -> tuple[int, bool]:
    """``(end, open)``: where the private key whose text goes on at ``position`` ends, and whether that is only
    because ``text`` does. Every line is looked at once."""
    if one_line := _PEM_ONE_LINE.match(text, position):
        return one_line.end(), False
    line = _key_line(prefix)
    while position < len(text):
        lines = _PEM_BREAK.match(text, position)
        if lines is None:
            return position, _PEM_TRAILING_SPACE.match(text, position) is not None
        body = line.match(text, lines.end())
        if body.end() == len(text) and lines.end() == body.end():  # ends with the break, which is not the key's
            return position, True
        if closing := PEM_END_RE.match(text, body.end()) or PEM_END_RE.match(text, lines.end()):
            return closing.end(), False
        if body.end() < len(text) and not _PEM_BREAK.match(text, body.end()):
            if text[body.end()] in "\\\"'," and body.end() > lines.end():  # the string that holds it was cut
                return body.end(), False
            body = _PEM_LONG_RUN.match(text, lines.end())
            if body is None:
                return position, False
        position = body.end()
    return position, True


def _is_stand_in(value: str) -> bool:
    """Whether a header value is a stand-in: a variable, a type, a call or a mask."""
    return bool(_NOT_A_VALUE.match(value) or _MASK.fullmatch(value))


def _literal(separator: str, value: str) -> bool:
    """Whether an assigned value is one, and not a reference, a type or a word after a colon in prose."""
    return not _NOT_A_VALUE.match(value) and not (
        ":" in separator and separator[-1] not in "\"'" and value.rstrip(".:").isalpha() and value.islower())


def _line_spans(text: str) -> Iterator[tuple[int, int]]:
    """The value of every ``key: value`` or ``key = value`` whose key, any case and with ``-`` for ``_``, names a
    credential. A reference, a stand-in, a mask, a number, a boolean and a call or a bare word stay.

    In a JSON document a quoted value lies inside one string. Otherwise a string that ends in ``password: `` would
    pair its closing quote with the next opening one, and replacing what is between would break the document."""
    whole = None  # whether all of ``text`` is a document, found out when first needed
    end, document, seen, inside = -1, False, 0, False  # of the line that holds the last quoted value
    position = 0
    while m := _LINE_ASSIGNMENT.search(text, position):
        position = m.end()
        key = _decoded_key(m["key"])
        if _key_kind(key) != "credential":
            continue
        for group in ("dq", "sq"):
            if (value := m[group]) is not None:
                if not (value.strip() and _literal('"', value.strip()) and not _MASK.fullmatch(value.strip())
                        and not _is_identifier_value(key, value)):
                    break
                start = m.start(group)
                if start > end:
                    if whole is None:
                        whole = _parsed(text) is not None
                    seen, inside = text.rfind("\n", 0, start) + 1, False
                    end = text.find("\n", start)
                    end = len(text) if end < 0 else end
                    document = whole or _parsed(text[seen:end]) is not None
                if document:
                    inside ^= _ESCAPE.sub("", text[seen:start]).count('"') % 2 == 1
                    seen = start
                    if not inside or '"' in _ESCAPE.sub("", value):
                        position = start  # not a value: what it ran over may still hold one
                        break
                yield m.span(group)
                break
        else:
            value = m["bare"]
            if (_literal(m["sep"], value) and not _BARE_NON_STRING.fullmatch(value) and not _MASK.fullmatch(value)
                    and not _BARE_CALL.match(value) and not _is_identifier_value(key, value)
                    and not ((code := _BARE_CODE.match(text, m.start("bare"))) and code.end() == m.end("bare"))
                    and not (m["sep"] == "=" and _BARE_WORD.fullmatch(value))):
                yield m.span("bare")


def _bare_non_string(sep: str, value: str) -> bool:
    """Whether ``value`` is an unquoted non-string literal (a number, boolean or null)."""
    return not sep.rstrip().endswith(('"', "'")) and _BARE_NON_STRING.fullmatch(value) is not None


def _assigned_spans(text: str, lowered: str) -> Iterator[tuple[int, int]]:
    if any(hint in lowered for hint in _NAMED_HINTS):
        for name, pattern in _NAMED_ASSIGNMENTS:
            if name in lowered:
                yield from (m.span(2) for m in pattern.finditer(text)
                            if _literal('"' if name == "x-api-key" else m[1], m[2])
                            and not _bare_non_string(m[1], m[2]))
    escaped = "\\u" in text  # a key may spell a credential name with an escape: no hint word is needed
    if ('"' in text or "'" in text) and (escaped or _QUOTED_HINT.search(text)):
        for pattern in _QUOTED_ASSIGNMENTS:
            for m in pattern.finditer(text):
                key = _decoded_key(m[1])
                if (_key_kind(key) == "credential" and _literal('"', m[2])
                        and not _is_identifier_value(key, m[2])):
                    yield m.span(2)
    for word, pattern in _ENV_ASSIGNMENTS:
        if word in text:
            for m in pattern.finditer(text):
                name = _ENV_NAME_END.search(text[max(0, m.start() - 80):m.start() + len(word)])
                if (name and _key_kind(name[0]) == "credential" and _literal(m[1], m[2])
                        and not _bare_non_string(m[1], m[2]) and not _is_identifier_value(name[0], m[2])):
                    yield m.span(2)


def _is_credentials(value: str) -> bool:
    """Whether a word after "basic" is base64 of ``user:password``."""
    try:
        return b":" in b64decode(value, validate=True)
    except ValueError:
        return False


def _raw_secret_spans(text: str, secrets: tuple[str, ...], headers: bool = True) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for secret in secrets:
        if "\n" in secret:
            spans.extend(_multiline_secret_spans(text, secret))
            continue
        start = text.find(secret)
        while start != -1:
            spans.append((start, start + len(secret)))
            start = text.find(secret, start + len(secret))
    if "PRIVATE KEY" in text:
        begin = PEM_BEGIN_RE.search(text)
        while begin:
            end, _ = key_end(text, begin.end(), key_prefix(text, begin.start()))
            spans.append((begin.start(), end))
            begin = PEM_BEGIN_RE.search(text, end)
    if ".eyJ" in text:
        for m in _JWT_RE.finditer(text):
            if start := _JWT_START.search(text, m.start(), m.end(1)):
                spans.append((start.start(), m.end()))
    for literal, pattern in _TOKENS:
        if literal in text:
            # Consume each lowercase run once, even if it has many sk- prefixes.
            spans.extend(m.span() for m in pattern.finditer(text)
                         if literal != "sk-" or _SK_MIXED_CASE_OR_DIGIT.search(text, m.start(), m.end()))
    if "://" in text and "@" in text:
        spans += [m.span(1) for m in _URL_USERINFO_RE.finditer(text)]
    lowered = text.lower()
    header_spans, header_ranges = _header_secret_spans(text, lowered, headers)
    spans += header_spans
    if "bearer" in lowered or "basic" in lowered:
        cursor = 0
        for m in _AUTH_STANDALONE_RE.finditer(text):
            position = m.start(1)
            while cursor < len(header_ranges) and header_ranges[cursor][1] <= position:
                cursor += 1
            if cursor < len(header_ranges) and header_ranges[cursor][0] <= position:
                continue
            if (m[1] or "").lower() != "basic" or _is_credentials(m[2]):
                spans.append(m.span(2))
    if "curl" in lowered or "wget" in lowered:
        spans += _curl_credential_spans(text)
    spans += _assigned_spans(text, lowered)
    return spans


def _multiline_secret_spans(text: str, secret: str, *, escaped: bool = True) -> Iterator[tuple[int, int]]:
    for index, (pattern, _) in enumerate(_multiline_patterns(secret.replace("\r\n", "\n"))):
        if index and not escaped:
            break
        if ("\n" if index == 0 else "\\n") not in text:
            continue
        match = pattern.search(text)
        while match is not None:
            yield match.span()
            match = pattern.search(text, match.start() + 1)


def _secret_spans(text: str, secrets: tuple[str, ...], headers: bool = True) -> list[tuple[int, int]]:
    """Where ``text`` holds a secret: sorted, disjoint ``(start, end)`` pairs. ``headers=False`` is for text made
    by joining arguments: a Basic or Bearer header value then needs 12 characters, as before short values counted."""
    spans = _raw_secret_spans(text, secrets, headers)
    if "\x1b" in text or "\x9b" in text or "\x9d" in text:
        clean, original = _delete_ranges(text, _sequence_ranges(text))
        if original is not None:
            spans += [(original(start), original(end - 1) + 1)
                      for start, end in _raw_secret_spans(clean, secrets, headers)]
    return _merge_spans(text, spans)


def _merge_spans(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if (text.startswith(_PLACEHOLDER, start)
                and text.find("\n", start, end) == -1 and text.find("\\n", start, end) == -1):
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _replace_spans(text: str, spans: list[tuple[int, int]]) -> str:
    parts, position = [], 0
    for start, end in spans:
        parts += [text[position:start], REDACTED_SECRET]
        position = end
    return "".join([*parts, text[position:]])


def _redact_secrets_with_values(text: str, secrets: tuple[str, ...], headers: bool = True) -> tuple[str, bool]:
    if not isinstance(text, str) or len(text) < 6:
        return text, False
    changed = False
    while spans := _secret_spans(text, secrets, headers):  # again after a change: a token may have been glued to another
        text, changed = _replace_spans(text, spans), True
    return text, changed


def _parsed(text: str) -> Any:
    """The JSON document in ``text``; None if it is not one."""
    try:
        return json.loads(text) if text.lstrip()[:1] in ('{', '[', '"') else None
    except (ValueError, RecursionError):
        return None


def _load_redacted(text: str, secrets: tuple[str, ...]) -> tuple[Any, bool]:
    """The JSON document in ``text`` (None if it is not one), and whether a credential was replaced while reading it.

    Every key/value pair passes through ``object_pairs_hook``, so a duplicated key cannot hide a value: the parser
    would keep only the last. The decision is made on the decoded key, so ``pass\\u0077ord`` is ``password``. A
    repeated key collapses to one entry, as it does in any parser, but only after each of its values was judged."""
    hit = False

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal hit
        out: dict[str, Any] = {}
        for key, item in items:
            named = _credential_item(key, item, secrets)
            if named != item or type(named) is not type(item):
                hit = True
            if out.get(key) != REDACTED_SECRET:  # a replaced value is not overwritten by a later stand-in
                out[key] = named
        return out

    try:
        document = json.loads(text, object_pairs_hook=pairs) if text.lstrip()[:1] in ('{', '[', '"') else None
    except (ValueError, RecursionError):
        return None, False
    return document, hit


def _redact_document(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return redact_output(value, secrets)  # the rules redact_data applies to the decoded string
    if isinstance(value, list):
        out = []
        for item in value:
            out.append(_redact_document(item, secrets))
        return out
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            item = _credential_item(key, item, secrets)
            out[_redact_secrets_with_values(key, secrets)[0]] = _redact_document(item, secrets)
        return out
    if type(value) in (int, float) and any(secret in str(value) for secret in secrets):
        return REDACTED_SECRET
    return value


# A launch's spawn token is an identifier the ledger reads back only in the exact 32-lowercase-hex form asw makes.
_SPAWN_TOKEN_KEY = "spawn_token"
_SPAWN_TOKEN_VALUE = re.compile(r"[0-9a-f]{32}\Z")


def _is_spawn_token_key(key: str) -> bool:
    return _strip_sequences(key).lower().replace("-", "_") == _SPAWN_TOKEN_KEY


def _is_identifier_value(key: str, value: Any) -> bool:
    return (isinstance(value, str) and "spawn" in key.lower() and _is_spawn_token_key(key)
            and _SPAWN_TOKEN_VALUE.fullmatch(value) is not None)


@lru_cache(maxsize=4096)
def _key_kind(key: str) -> str:
    """What a key name says about its value: ``credential``, ``authorization`` or "" for neither."""
    name = _strip_sequences(key)
    lowered = name.lower()
    if is_sensitive_env_name(name) or lowered in ("x-api-key", "_authtoken"):
        return "credential"
    return "authorization" if lowered in ("authorization", "proxy-authorization") else ""


def _credential_item(key: Any, item: Any, secrets: tuple[str, ...], *, keep_identifier: bool = False) -> Any:
    """``item`` as it stands under ``key``: a literal string under a credential-bearing name (any case, ``-`` for
    ``_``) becomes the placeholder, an Authorization header keeps its scheme. Stand-ins and other types stay."""
    if not isinstance(key, str) or not isinstance(item, str):
        return item
    name = _key_kind(key)
    if not name:
        return item
    literal = item.strip()
    keep = (keep_identifier and "spawn" in key.lower() and _is_spawn_token_key(key)) if name == "credential" else False
    if (name == "credential" and not keep and not _is_identifier_value(key, item) and literal
            and _literal('"', literal) and not _MASK.fullmatch(literal)):
        return REDACTED_SECRET
    if name == "authorization":
        prefix = f"{_strip_sequences(key)}: "
        combined, _ = _redact_secrets_with_values(prefix + item, secrets)
        if combined.startswith(prefix):
            return combined[len(prefix):]
    return item


def _alternate_json_escapes(text: str, secrets: tuple[str, ...]) -> bool:
    if "\\" not in text:
        return False
    return "\\u" in text or "\\/" in text or _ESCAPED_COMMAND.search(text) is not None or any(
        any(char in secret for char in '\\"\r\n\t\b\f') for secret in secrets)


def _redact_json_text(text: str, secrets: tuple[str, ...]) -> str:
    """Redact ``text``; if it is a JSON document it stays one."""
    redacted, changed = _redact_secrets_with_values(text, secrets)
    alternate = _alternate_json_escapes(text, secrets)
    # The scanner finds a credential only where a pattern fits; a document that names one is also read as data.
    structured = _CREDENTIAL_HINT.search(text) is not None
    if not alternate and not structured and (not changed or _parsed(redacted) is not None):
        return redacted
    document, replaced = _load_redacted(text, secrets)
    if document is None:
        return _redact_fragments(redacted)
    try:
        clean = _redact_document(document, secrets)
        if clean == document and not replaced and (not changed or _parsed(redacted) is not None):
            return redacted
        serialized = json.dumps(clean, separators=(",", ":"))
    except RecursionError:
        serialized = json.dumps([REDACTED_SECRET])
    # Context like Authorization: Bearer is also recognized on the serialized document.
    candidate, changed = _redact_secrets_with_values(serialized, secrets)
    if changed and _parsed(candidate) is not None:
        serialized = candidate
    return text[:len(text) - len(text.lstrip())] + serialized + text[len(text.rstrip()):]


def redact_output(text: str, secrets: tuple[str, ...]) -> str:
    """Redact program output. A document, and every line that is one, stays valid JSON.

    Last, the one ``key: value`` / ``key = value`` rule: it is for output that is shown, not for deciding whether a
    command or a name holds a credential, where source code such as ``token = "sk-"`` must not count."""
    text = _redact_output(text, secrets)
    if (isinstance(text, str) and len(text) >= 6 and (":" in text or "=" in text)
            and ("\\u" in text or _CREDENTIAL_HINT.search(text))):
        if spans := sorted(_line_spans(text)):
            return _replace_spans(text, spans)
    return text


def _redact_output(text: str, secrets: tuple[str, ...]) -> str:
    if not isinstance(text, str) or len(text) < 6:
        return text
    redacted, changed = _redact_secrets_with_values(text, secrets)
    quoted = '"' in text or "'" in text  # a key and its value are quoted
    if not (changed or _alternate_json_escapes(text, secrets) or (quoted and _CREDENTIAL_HINT.search(text))):
        return redacted
    if not ('{' in text or '[' in text or quoted):
        return redacted
    if _parsed(text) is not None:
        return _redact_json_text(text, secrets)
    # Redact multiline literals before trying to read individual JSON lines.
    if changed and "\n" in text:
        spans = [span for secret in secrets if "\n" in secret
                 for span in _multiline_secret_spans(text, secret, escaped=False)]
        if spans:
            text = _replace_spans(text, _merge_spans(text, spans))
            redacted = _redact_secrets_with_values(text, secrets)[0]
    # Pieces of a document, such as the lines of a pretty-printed one, are handled before the text is split.
    pieces = _redact_fragments(text)
    if pieces != text:
        text = pieces
        redacted = _redact_secrets_with_values(text, secrets)[0]
    output, plain, documents = [], [], False
    for line in text.split("\n"):
        if _parsed(line) is None:
            plain.append(line)
        else:
            documents = True
            if plain:
                output.append(_redact_secrets_with_values("\n".join(plain), secrets)[0])
                plain.clear()
            output.append(_redact_json_text(line, secrets))
    if not documents:
        return redacted
    if plain:
        output.append(_redact_secrets_with_values("\n".join(plain), secrets)[0])
    return "\n".join(output)


def _redact_fragments(text: str) -> str:
    """Replace the string after each credential-named key in text that is not a JSON document as a whole."""
    if _CREDENTIAL_HINT.search(text) is None and "\\u" not in text:
        return text

    def value(match: re.Match[str]) -> str:
        redacted = _credential_item(_decoded_key(match[1]), match[2], ())
        if redacted == match[2]:
            return match[0]
        return match[0][:match.start(2) - match.start()] + redacted + match[0][match.end(2) - match.start():]

    for pattern in _FRAGMENTS:
        text = pattern.sub(value, text)
    return text


def credential_value_state(text: str, state: str | None) -> tuple[str, str | None]:
    """Follow a document whose lines arrive one at a time. ``state`` is where the lines before ``text`` stopped:
    ``"key"`` after a credential-named key, ``"colon"`` after its colon, else None. Returns ``text`` with the
    string value redacted if it starts here, and where ``text`` stops."""
    token_state = state is not None and state.startswith(_SPAWN_TOKEN_KEY + ":")
    auth_state = state is not None and state.startswith("authorization:")
    if state:
        phase = state.split(":", 1)[1] if token_state or auth_state else state
        match = _PENDING_COLON_VALUE.match(text) if phase == "key" else _PENDING_VALUE.match(text)
        if match is not None:
            if auth_state:
                redacted = _credential_item("Authorization", match[2], ())
                if redacted != match[2]:
                    text = text[:match.start(2)] + redacted + text[match.end(2):]
            else:
                key = _SPAWN_TOKEN_KEY if token_state else "password"
                if _credential_item(key, match[2], ()) == REDACTED_SECRET:
                    text = text[:match.start(2)] + REDACTED_SECRET + text[match.end(2):]
            state = None
        elif phase == "key" and re.fullmatch(r"\s*:\s*", text):
            prefix = f"{_SPAWN_TOKEN_KEY}:" if token_state else "authorization:" if auth_state else ""
            return text, (f"{prefix}colon" if prefix else "colon")
        elif not text or text.isspace():
            return text, state
        else:
            state = None
    match = _DANGLING_KEY.search(text[-160:])
    if match is not None:
        key = _decoded_key(match[2])
        kind = _key_kind(key)
        if kind:
            phase = "colon" if match[3] else "key"
            if kind == "authorization":
                return text, f"authorization:{phase}"
            return text, (f"{_SPAWN_TOKEN_KEY}:{phase}" if _is_spawn_token_key(key) else phase)
    return text, None


def redact_edges(text: str, secrets: tuple[str, ...], *, start: bool = True, end: bool = True) -> str:
    """Redact a known secret that was cut off at the start or end of ``text`` (6 characters or more of it)."""
    for secret in secrets:
        longest = min(len(secret) - 1, len(text))
        if start and (cut := next((n for n in range(longest, 5, -1) if text.startswith(secret[-n:])), 0)):
            text = REDACTED_SECRET + text[cut:]
        if end and (cut := next((n for n in range(longest, 5, -1) if text.endswith(secret[:n])), 0)):
            text = text[:-cut] + REDACTED_SECRET
    return text


def redact_screen(text: str, *, env: Mapping[str, str] | None = None) -> str:
    """Redact terminal screen text, where a secret may be wrapped across lines or cut off at either end."""
    secrets = sensitive_env_values(env)
    raw = text
    if "\x1b" in text or "\x9b" in text or "\x9d" in text:
        text = _strip_sequences(text)
    breaks: list[tuple[int, int]] = []
    index = 0
    while (index := text.find("\n", index)) != -1:
        breaks.append((index - 1, index + 1) if index and text[index - 1] == "\r" else (index, index + 1))
        index += 1
    if breaks:
        joined, original = _delete_ranges(text, breaks)
    else:
        joined = text

        def original(position: int) -> int:
            return position

    wrapped = [(original(start), original(end - 1) + 1) for start, end in _secret_spans(joined, secrets)]
    if "PRIVATE KEY" in joined:
        for begin in PEM_BEGIN_RE.finditer(joined):
            start, end = original(begin.start()), original(begin.end() - 1) + 1
            if end - start > len(begin[0]):
                end, _ = key_end(text, end, key_prefix(text, start))
                wrapped.append((start, end))
    spans: list[tuple[int, int]] = []
    for start, end in sorted([*_secret_spans(text, secrets), *wrapped]):
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
        else:
            spans.append((start, end))
    redacted, _ = _redact_secrets_with_values(_replace_spans(text, spans), secrets)
    redacted = redact_edges(redacted, secrets)
    return raw if redacted == text else redacted


_COMMAND_ASSIGNMENT = re.compile(r"-*([A-Za-z_][A-Za-z0-9_-]*)(=|:\s*)(.+)", re.DOTALL)


_CURL_USER_OPTIONS = ("--user", "--proxy-user")
_CURL_COMMAND_NAMES = frozenset({"curl", "wget"})


def _curl_short_user_index(part: str) -> int | None:
    """Index of the user option in a curl short-option cluster, or None when the cluster is not one."""
    if not part.startswith("-") or part.startswith("--") or len(part) < 2:
        return None
    for index, option in enumerate(part[1:], 1):
        if option in "uU":
            return index
        if option not in _CURL_SHORT_FLAG_OPTIONS:
            return None
    return None


def _curl_password_location(part: str, following: str) -> tuple[int, int, int] | None:
    """``(which, start, end)`` of the password in ``part`` (0) or ``following`` (1), or None if absent."""
    for option in _CURL_USER_OPTIONS:
        if part == option:
            value, which = following, 1
            break
        if part.startswith(option + "="):
            value, which = part[len(option) + 1:], 0
            break
    else:
        if part.startswith("--"):
            return None
        short = _curl_short_user_index(part)
        if short is None:
            return None
        rest = part[short + 1:]
        if rest:
            value, which = rest, 0
        else:
            value, which = following, 1
    colon = value.find(":")
    if colon < 0:
        return None
    offset = len(part) - len(value) if which == 0 else 0
    return which, offset + colon + 1, offset + len(value)


def _curl_password_is_secret(password: str) -> bool:
    password = password.rstrip(",;)]}\"'")  # a JSON comma, bracket or quote after the value is not part of it
    return bool(password) and not _NOT_A_VALUE.match(password) and not _MASK.fullmatch(password)


def _curl_password(part: str, following: str) -> str:
    """The password of a curl or wget ``user:password`` option, in any of its spellings; "" if ``part`` is none."""
    located = _curl_password_location(part, following)
    if located is None:
        return ""
    which, start, end = located
    return (part if which == 0 else following)[start:end]


def _shell_tokens(text: str) -> list[tuple[str, list[int]]]:
    """Whitespace tokens with quotes removed and the source index of each remaining character kept."""
    tokens: list[tuple[str, list[int]]] = []
    index, size = 0, len(text)
    while index < size:
        while index < size and text[index].isspace():
            index += 1
        if index >= size:
            break
        chars: list[str] = []
        positions: list[int] = []
        while index < size and not text[index].isspace():
            char = text[index]
            if char in "'\"":
                quote = char
                index += 1
                while index < size and text[index] != quote:
                    if quote == '"' and text[index] == "\\" and index + 1 < size and text[index + 1] in '"\\':
                        index += 1
                    chars.append(text[index])
                    positions.append(index)
                    index += 1
                index += 1 if index < size else 0
                end = index
                while end < size and text[end] in ",;)]}":
                    end += 1
                if end > index:  # a JSON comma or bracket after the closing quote ends the word, even before ``"ok"``
                    index = end
                    break
            elif char == "\\" and index + 1 < size:
                chars.append(text[index + 1])
                positions.append(index + 1)
                index += 2
            else:
                chars.append(char)
                positions.append(index)
                index += 1
        tokens.append(("".join(chars), positions))
    return tokens


def _joined_words(text: str, words: list[tuple[str, list[int]]]) -> str:
    """The words of ``text`` joined by a space, or by a newline where the source had one: a header that ends a
    line does not take the first word of the next line as its value."""
    out: list[str] = []
    end = 0
    for word, positions in words:
        if out:
            out.append("\n" if positions and "\n" in text[end:positions[0]] else " ")
        out.append(word)
        if positions:
            end = positions[-1] + 1
    return "".join(out)


def _curl_short_header_index(part: str) -> int | None:
    """Index of ``H`` in a curl short-option cluster, or None when the cluster is not one."""
    if not part.startswith("-") or part.startswith("--") or len(part) < 2:
        return None
    for index, option in enumerate(part[1:], 1):
        if option == "H":
            return index
        if option not in _CURL_SHORT_FLAG_OPTIONS:
            return None
    return None


def _curl_header_location(part: str, following: str, allow_short_h: bool) -> tuple[int, int, str] | None:
    """``(which, offset, header_arg)`` of a curl ``-H`` / ``--header`` argument in ``part`` (0) or ``following`` (1)."""
    if part == "--header":
        return 1, 0, following
    if part.startswith("--header="):
        offset = len("--header=")
        return 0, offset, part[offset:]
    if not allow_short_h or part.startswith("--"):
        return None
    short = _curl_short_header_index(part)
    if short is None:
        return None
    rest = part[short + 1:]
    if rest:
        return 0, short + 1, rest
    return 1, 0, following


def _curl_spans_in(text: str, absolute: list[int] | None, depth: int) -> list[tuple[int, int]]:
    tokens = _shell_tokens(text)
    spans: list[tuple[int, int]] = []
    command_name = ""
    for index, (part, positions) in enumerate(tokens):
        at = (lambda position: position) if absolute is None else (lambda position: absolute[position])
        base = os.path.basename(part)
        if base in _CURL_COMMAND_NAMES:
            command_name = base
            continue
        if part in (";", "&", "|", "&&", "||"):
            command_name = ""
            continue
        if command_name and positions:
            following, following_positions = tokens[index + 1] if index + 1 < len(tokens) else ("", [])
            located = _curl_password_location(part, following)
            if located is not None:
                which, start, end = located
                password = (part if which == 0 else following)[start:end]
                target = positions if which == 0 else following_positions
                if target and _curl_password_is_secret(password):
                    spans.append((at(target[start]), at(target[end - 1]) + 1))
            header_loc = _curl_header_location(part, following, allow_short_h=(command_name == "curl"))
            if header_loc is not None:
                which, offset, header_arg = header_loc
                target = positions if which == 0 else following_positions
                if target:
                    header_spans, _ = _header_secret_spans(header_arg, header_arg.lower(), True)
                    for start, end in header_spans:
                        spans.append((at(target[offset + start]), at(target[offset + end - 1]) + 1))
        if depth and positions and any(char.isspace() for char in part) and ("curl" in part or "wget" in part):
            nested = [at(position) for position in positions] if absolute is not None else positions
            spans += _curl_spans_in(part, nested, depth - 1)
    return spans


def _curl_credential_spans(text: str) -> list[tuple[int, int]]:
    """Password spans of curl/wget ``-u``/``--user``/``--proxy-user`` options in output text."""
    spans: list[tuple[int, int]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        spans += [(start + offset, end + offset) for start, end in _curl_spans_in(line, None, 2)]
        offset += len(line)
    return spans


def command_has_secret(command: str | list[str], *, env: Mapping[str, str] | None = None, _depth: int = 2) -> bool:
    """True when a command line holds credential material, as text or in any argument a shell would parse.

    Besides what ``contains_secret`` finds, a literal value given to a sensitive name counts (``DB_PASSWORD=x``,
    ``--password x``, ``x-api-key: x``, ``curl -u name:x``). A reference such as ``$DB_PASSWORD`` or an obvious
    stand-in such as ``dummy-key`` does not.
    """
    text = command if isinstance(command, str) else " ".join(command)
    if isinstance(command, str):
        # The words are cut as the output filters cut them, so a JSON string that holds a command ends at its quote.
        try:
            shlex.split(command)
        except ValueError:  # an unfinished quote: plain whitespace words, as before
            words = [(word, []) for word in command.split()]
        else:
            words = _shell_tokens(command)
        parts = [word for word, _ in words]
        joined = _joined_words(command, words)
    else:
        parts = list(command)
        joined = " ".join(parts)
    values = sensitive_env_values(env)
    # An Authorization header is read in one argument, never across two: a joined line would merge the end of
    # one argument ("Authorization: Bearer") with the start of the next.
    pieces = list(parts)
    if isinstance(command, str):
        # ``grep Authorization:\ Bearer app.log``: the shell passes a header name and scheme as one argument, so the
        # raw line is read like joined arguments when one of them is exactly that.
        bare = any(_BARE_AUTH_HEADER.fullmatch(part) for part in parts)
        if not bare:
            pieces.append(text)
    if (any(_redact_secrets_with_values(piece, values)[1] for piece in pieces)
            or _redact_secrets_with_values(joined, values, False)[1]
            or (isinstance(command, str) and _redact_secrets_with_values(text, values, False)[1])):
        return True
    curl = any(os.path.basename(part) in ("curl", "wget") for part in parts)
    for index, part in enumerate(parts):
        following = parts[index + 1] if index + 1 < len(parts) else ""
        assigned = _COMMAND_ASSIGNMENT.fullmatch(part)
        if assigned and is_sensitive_env_name(assigned[1].replace("-", "_")) and not _NOT_A_VALUE.match(assigned[3]):
            return True
        if (part.startswith("--") and is_sensitive_env_name(part[2:].replace("-", "_")) and following
                and not following.startswith("-") and not _NOT_A_VALUE.match(following)):
            return True
        if curl and _curl_password_is_secret(_curl_password(part, following)):
            return True
        # ``sh -c 'TOKEN=x cmd'``: an argument can be a command line of its own.
        if _depth and part != text and any(c.isspace() for c in part) and command_has_secret(part, env=env, _depth=_depth - 1):
            return True
    return False


def redact_secrets(text: str, *, env: Mapping[str, str] | None = None) -> tuple[str, bool]:
    """Replace sensitive environment values and credential patterns in ``text`` with ``[REDACTED_SECRET]``."""
    if not isinstance(text, str) or len(text) < 6:
        return text, False
    redacted = redact_output(text, sensitive_env_values(env))
    return redacted, redacted != text


def redact_text(text: str, *, env: Mapping[str, str] | None = None) -> str:
    """Convenience wrapper returning only the redacted string."""
    redacted, _ = redact_secrets(text, env=env)
    return redacted


def contains_secret(text: str, *, env: Mapping[str, str] | None = None) -> bool:
    """True when ``text`` contains a known sensitive env value or recognizable credential pattern."""
    return _redact_secrets_with_values(text, sensitive_env_values(env))[1]


def _redact_data_with_values(value: Any, secrets: tuple[str, ...], keep_identifier: bool = False) -> tuple[Any, bool]:
    if isinstance(value, str):
        redacted = redact_output(value, secrets)
        return redacted, redacted != value
    if isinstance(value, list):
        items = []
        changed = False
        for item in value:
            redacted, item_changed = _redact_data_with_values(item, secrets, keep_identifier)
            items.append(redacted)
            changed = changed or item_changed
        return items, changed
    if isinstance(value, tuple):
        items = []
        changed = False
        for item in value:
            redacted, item_changed = _redact_data_with_values(item, secrets, keep_identifier)
            items.append(redacted)
            changed = changed or item_changed
        return tuple(items), changed
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        changed = False
        for k, v in value.items():
            key, k_changed = (_redact_data_with_values(k, secrets, keep_identifier)
                              if isinstance(k, str) else (k, False))
            named = _credential_item(k, v, secrets, keep_identifier=keep_identifier)
            redacted, v_changed = _redact_data_with_values(named, secrets, keep_identifier)
            out[key] = redacted
            changed = changed or k_changed or v_changed or named != v
        return out, changed
    if is_dataclass(value) and not isinstance(value, type):
        updates: dict[str, Any] = {}
        changed = False
        for item_field in value.__dataclass_fields__:
            field_val = getattr(value, item_field)
            named = _credential_item(item_field, field_val, secrets, keep_identifier=keep_identifier)
            redacted, field_changed = _redact_data_with_values(named, secrets, keep_identifier)
            field_changed = field_changed or named != field_val
            if field_changed:
                updates[item_field] = redacted
                changed = True
        return (replace(value, **updates) if changed else value), changed
    return value, False


def redact_data(value: Any, *, env: Mapping[str, str] | None = None) -> tuple[Any, bool]:
    """Recursively redact strings in nested containers and dataclasses without mutating inputs."""
    # Ledger event payloads carry launch identifiers that must round-trip, including legacy short ids.
    keep_identifier = sys._getframe(1).f_globals.get("__name__") == "asw.store"
    return _redact_data_with_values(value, sensitive_env_values(env), keep_identifier)


def refuse_secret(label: str, *values: Any) -> None:
    """Raise if any value, such as a name that becomes a path, holds credential material. Never echoes it."""
    for value in values:
        if value is not None and contains_secret(str(value)):
            raise ValueError(f"{label} contains credential material")


def refuse_secret_command(label: str, *commands: str | list[str] | None) -> None:
    for command in commands:
        if command and command_has_secret(command):
            raise ValueError(f"{label} contains credential material; name an environment variable "
                             "listed in [env].passthrough instead")
