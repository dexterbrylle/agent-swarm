"""Property tests for redaction, the stream filter, the claim ledger and canonical JSON.

Normal runs are derandomized and keep no example database. ``ASW_PROPERTY_EXAMPLES=20000`` searches with
random seeds instead. Secrets are built at run time, and every environment is passed in explicitly.
"""

from __future__ import annotations

import json
import os
import re
import string

from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from asw.evidence import claim_key, evaluate_claims
from asw.logfilter import StreamSanitizer, _TerminalSanitizer
from asw.redact import (
    REDACTED_SECRET,
    command_has_secret,
    contains_secret,
    redact_data,
    redact_output,
    redact_text,
    sensitive_env_values,
)
from asw.schema import EventType, LedgerEvent, to_canonical_json
from asw.store import fold_events

_EXPLORE = int(os.environ.get("ASW_PROPERTY_EXAMPLES", "0"))
PROPERTY = settings(
    max_examples=_EXPLORE or 300,
    derandomize=not _EXPLORE,
    database=None,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)

ALNUM = string.ascii_letters + string.digits
UPPER = string.ascii_uppercase + string.digits


def chars(alphabet: str, low: int, high: int) -> st.SearchStrategy[str]:
    return st.text(alphabet, min_size=low, max_size=high)


# --- secrets -----------------------------------------------------------------


@st.composite
def tokens(draw) -> str:
    """A string in one of the known credential formats."""
    kind = draw(st.sampled_from([
        ("sk-", ALNUM + "_-", 20), ("sk-ant-", ALNUM + "_-", 10), ("AIza", ALNUM + "_-", 20),
        *((f"gh{k}_", ALNUM, 20) for k in "pousr"), ("github_pat_", ALNUM + "_", 20),
        ("glpat-", ALNUM + "_-", 20), ("xoxb-", ALNUM + "-", 10), ("hf_", ALNUM, 16),
        ("sk_live_", ALNUM, 16), ("rk_test_", ALNUM, 16), ("npm_", ALNUM, 30), ("pypi-", ALNUM + "_-", 40),
        ("AKIA", UPPER, 0), ("ASIA", UPPER, 0), ("eyJ", ALNUM, 0),
    ]))
    prefix, alphabet, low = kind
    if prefix in ("AKIA", "ASIA"):
        return prefix + draw(chars(alphabet, 16, 16))
    if prefix == "eyJ":
        a, b, c = (draw(chars(alphabet, 8, 20)) for _ in range(3))
        return f"eyJ{a}.eyJ{b}.{c}"
    return prefix + "Q7" + draw(chars(alphabet, low, low + 8))  # an sk- key needs a digit or a capital


# An opaque value: no known format, so only its context (or the environment) marks it as a secret.
# 12 characters at least: a shorter value in an "Authorization: Token" or "ApiKey" header is kept by design.
opaque = chars(ALNUM, 9, 24).map("Zq9".__add__)
# An environment value may hold anything printable; this keeps clear of the documented "weak value" words.
env_secrets = st.builds(
    lambda a, b, c: a + b + c, chars(ALNUM, 4, 8).map("Zq9".__add__),
    st.text(st.characters(codec="utf-8", exclude_categories=["C", "Z"]), max_size=12), chars(ALNUM, 1, 6))


def env_of(secret: str) -> dict[str, str]:
    return {"PROP_API_KEY": secret}


# --- surrounding text --------------------------------------------------------

_FRAGMENTS = [
    " ", "\n", "\r\n", "\t", '"', "'", "`", "{", "}", "[", "]", ",", ":", "=", ";", "|", "\\", "\\n", "\\\"", "@",
    "://", ".", "-", "_", "é", "日本", "🔑", "\x1b[31m", "\x1b[0m", "\x1b]0;t\x07", "password", "token", "api_key",
    "Authorization", "Bearer", "Basic", "curl", "-u", "-H", "sk-", "eyJ", "${X}", "changeme", REDACTED_SECRET,
    "-----BEGIN ", "PRIVATE KEY-----",
]
noise = st.lists(st.sampled_from(_FRAGMENTS) | st.text(max_size=8), max_size=6).map("".join)
# A known token format must not continue a longer word; these are what may stand beside one.
separators = st.sampled_from([" ", "\n", '"', "'", "=", ":", "(", ",", "é", "日", "\\n", "\x1b[31m", "\t", "/"])
LAYOUTS = [
    "password: {}", "db_password={}", 'API_KEY = "{}"', 'password = "{}"', "  client_secret: '{}'",
    "export AUTH_TOKEN={}",
    '{{"password": "{}"}}', '{{\n  "api_key":\n    "{}"\n}}', "Authorization: Bearer {}",
    'curl -H "Authorization: Token {}" https://h', "curl -u alice:{} https://h", "wget --user=alice:{} https://h",
    "postgres://alice:{}@db.local/x",
]


@st.composite
def planted(draw) -> tuple[str, str, dict[str, str], int]:
    """``(text, secret, env, depth)``: a supported secret somewhere in generated text, which is then put
    ``depth`` times inside a string of a JSON line, as harness logs carry tool output."""
    before, after = draw(noise), draw(noise)
    how = draw(st.sampled_from(["token", "env", "layout"]))
    depth, env = draw(st.integers(0, 2)), {}
    if how == "env":
        secret = draw(env_secrets)
        text, env = before + secret + after, env_of(secret)
    elif how == "token":
        secret = draw(tokens())
        text = before + draw(separators) + secret + draw(separators) + after
    else:
        secret = draw(opaque)
        text = f"{before}\n{draw(st.sampled_from(LAYOUTS)).format(secret)}\n{after}"
    for _ in range(depth):
        text = json.dumps({"content": [text]}, ensure_ascii=False)
    return text, secret, env, depth


def stream(sanitizer, raw: bytes, cuts: list[int]) -> str:
    edges = [0, *sorted(cut % (len(raw) + 1) for cut in cuts), len(raw)]
    out = b"".join(sanitizer.feed(raw[a:b]) for a, b in zip(edges, edges[1:]))
    return (out + sanitizer.finish()).decode("utf-8", "surrogateescape")


cut_points = st.lists(st.integers(min_value=0, max_value=10_000), max_size=12)


# --- redaction ---------------------------------------------------------------


@PROPERTY
@given(planted(), cut_points)
@example((json.dumps({"content": ["\ncurl -u alice:Zq9000000000 https://h"]}), "Zq9000000000", {}, 1), [])
def test_a_planted_secret_never_appears_in_redacted_output(case, cuts):
    text, secret, env, depth = case
    for out in (redact_text(text, env=env), redact_data({"stdout": [text]}, env=env)[0]["stdout"][0],
                stream(StreamSanitizer(sensitive_env_values(env)), text.encode(), cuts)):
        assert secret not in out
        for _ in range(depth):
            out = json.loads(out)["content"][0]
            assert secret not in out


@PROPERTY
@given(planted())
def test_redacting_twice_equals_redacting_once(case):
    # Known limit, outside these inputs: "://u:password=://u:`@" also loses its key name on the second pass.
    text, _, env, _ = case
    once = redact_text(text, env=env)
    assert redact_text(once, env=env) == once


# Log content: the fragments, and the assignments, code and values that the line rule decides on.
log_text = st.lists(st.sampled_from(_FRAGMENTS + [
    "password: ", "token = ", "client_secret: '", "Zq9abcdef1234", 'data["token"]', "get_token()", "x[0]", "<str>",
    '{"content":', ': "', '"}']) | st.text(max_size=4), max_size=14).map("".join)


@PROPERTY
@given(log_text)
def test_a_string_in_a_json_line_is_redacted_like_the_decoded_string(content):
    line = json.dumps({"content": content})
    assume(not contains_secret(line, env={}))  # the scan of the line itself can only add to it
    assert json.loads(redact_output(line, ()))["content"] == redact_data(content, env={})[0]


@PROPERTY
@given(st.one_of(tokens().map(lambda s: (s, {})), env_secrets.map(lambda s: (s, env_of(s)))), noise, noise)
def test_a_command_holding_a_known_secret_is_refused(case, before, after):
    secret, env = case
    assert command_has_secret(f"{before} {secret} {after}", env=env)


@st.composite
def self_contained_lines(draw) -> tuple[str, list[str], dict[str, str]]:
    """Log lines that each stand alone: ordinary text, or one secret in a one-line layout."""
    env_secret = draw(env_secrets)
    lines, secrets = [], []
    plain = st.text(st.characters(codec="utf-8", exclude_characters="\n\"'{}[]\\:=@-"), max_size=30)
    for _ in range(draw(st.integers(min_value=1, max_value=6))):
        how = draw(st.sampled_from(["plain", "env", "token", "layout"]))
        if how == "plain":
            lines.append(draw(plain))
            continue
        secret = env_secret if how == "env" else draw(tokens() if how == "token" else opaque)
        layout = "{}" if how != "layout" else draw(st.sampled_from([line for line in LAYOUTS if "\n" not in line]))
        lines.append(f"{draw(plain)} {layout.format(secret)}")
        secrets.append(secret)
    return "\n".join(lines) + draw(st.sampled_from(["", "\n"])), secrets, env_of(env_secret)


def shape(out: str) -> list[object]:
    """Lines, with JSON ones parsed. Known limit: a JSON line that arrives alone is written back compactly,
    while one that arrives together with other lines keeps its spacing."""
    def parsed(line: str) -> object:
        try:
            return json.loads(line) if line.lstrip().startswith("{") else line
        except ValueError:
            return line

    return [parsed(line) for line in out.split("\n")]


@PROPERTY
@given(self_contained_lines(), cut_points)
def test_the_stream_filter_output_does_not_depend_on_where_the_bytes_are_cut(case, cuts):
    text, secrets, env = case
    values, raw = sensitive_env_values(env), text.encode()
    out = stream(StreamSanitizer(values), raw, cuts)
    assert shape(out) == shape(stream(StreamSanitizer(values), raw, []))
    assert not any(secret in out for secret in secrets)


@PROPERTY
@given(env_secrets, st.lists(st.tuples(st.integers(0, 40), st.sampled_from(["\n", "\r\n", "\x1b[0m\r\n", "\x1b[31m"])),
                             max_size=4), noise, cut_points)
def test_the_terminal_log_redacts_a_secret_wrapped_across_lines(secret, breaks, before, cuts):
    wrapped = list(secret)
    for position, mark in breaks:
        wrapped.insert(1 + position % (len(secret) - 1), mark)
    # Known limit: an unfinished control sequence right before a wrapped secret takes its first character as the
    # sequence's last one, and the rest is then not recognized ("ESC[ Z<newline>q9..."). The "ok" ends it first.
    raw = f"{before} ok {''.join(wrapped)}\ndone\n".encode()
    out = stream(_TerminalSanitizer(sensitive_env_values(env_of(secret))), raw, cuts)
    assert secret not in re.sub(r"\x1b\[[0-9;]*m|\r|\n", "", out)


# No ":", "=" or "@", so no string here can be an assignment, a header, a URL or a curl credential; 15
# characters is too short for any token format. Quotes, backslashes, newlines and Unicode stay in.
harmless_text = st.text(st.characters(codec="utf-8", exclude_characters=":=@"), max_size=15)
harmless_keys = st.sampled_from(["user", "note", "path", "count", "items", "é", "a b", "key_name", "max_tokens"])
prompts = st.sampled_from(["password: ", "Enter token: ", "api_key=", "x-api-key:", "password='"])  # no value follows
harmless_leaves = (st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False)
                   | harmless_text | prompts)


@st.composite
def documents(draw) -> tuple[object, object]:
    """``(document, expected)``: a JSON document and what redacting it must give."""
    def node(depth: int):
        kind = draw(st.sampled_from(["leaf", "list", "dict"] if depth else ["list", "dict"]))
        if kind == "leaf" or depth > 2:
            value = draw(harmless_leaves)
            return value, value
        if kind == "list":
            pairs = [node(depth + 1) for _ in range(draw(st.integers(0, 3)))]
            return [p[0] for p in pairs], [p[1] for p in pairs]
        value, expected = {}, {}
        for key in draw(st.lists(harmless_keys, max_size=3, unique=True)):
            value[key], expected[key] = node(depth + 1)
        if draw(st.booleans()):
            key = draw(st.sampled_from(["password", "api_key", "Access-Token", "client_secret"]))
            value[key] = "Zq9" + draw(harmless_text)
            expected[key] = REDACTED_SECRET
        return value, expected

    return node(0)


@PROPERTY
@given(documents(), st.sampled_from([None, 2]), st.booleans())
@example((["x-api-key: ", ""], ["x-api-key: ", ""]), None, True)  # came back as ["x-api-key: "[REDACTED_SECRET]""]
def test_redacted_json_keeps_its_structure_and_other_values(case, indent, ascii_only):
    value, expected = case
    text = json.dumps(value, indent=indent, ensure_ascii=ascii_only)
    for out in (redact_output(text, ()), redact_text(text, env={})):
        assert json.loads(out) == expected
    assert redact_data(value, env={})[0] == expected


# Near misses: words and shapes redaction looks for, none of them holding a secret.
_ORDINARY = [
    "the token expired", "password required", "the bearer of news", "a basic check", "max_tokens: 4096",
    "token_count: 1234567", "key: abcdefgh12", "username: alice1234", "see https://host.example/a?b=1",
    "mail ops@host.example", "http://localhost:3000", "commit 9f2c1e7b4a0d3f6c8e5b2a9d1c4f7e0b3a6d9c2f",
    "src/asw/redact.py:1108:", "curl -sS https://host.example", "curl -u alice https://host.example",
    "password: ${DB_PASSWORD}", "api_key: changeme", '{"user": "alice", "n": 1}', "risk-assessment-for-the-release",
    "\x1b[31mFAILED\x1b[0m tests/test_a.py::test_b - AssertionError", "-----BEGIN CERTIFICATE-----",
]
_TRIGGERS = re.compile(r"(?i)[:=@]|bearer|basic|\.eyj|private key|sk-|sk_|rk_|gh[pousr]_|github_pat_|"
                       r"glpat-|aiza|akia|asia|xox|hf_|npm_|pypi-")
ordinary = st.lists(
    st.sampled_from(_ORDINARY) | st.text(max_size=20).filter(lambda s: not _TRIGGERS.search(s)), max_size=8)


@PROPERTY
@given(ordinary, st.sampled_from([" ", "\n"]), cut_points)
def test_ordinary_text_is_left_alone(items, joiner, cuts):
    text = joiner.join(items)
    assert redact_text(text, env={}) == text
    assert redact_data(text, env={}) == (text, False)
    assert stream(StreamSanitizer(()), text.encode(), cuts) == text


# --- claim ledger ------------------------------------------------------------

ROLES, CLAIMS = st.sampled_from(["a", "b"]), st.sampled_from(["c1", "c2"])
VERDICTS = st.sampled_from(["VERIFIED", "NOT_VERIFIED", "INCONCLUSIVE"])
EVIDENCE = {
    "replay": {"mode": "REPLAY_VERIFIED", "command": "make test", "exit_code": 0},
    "artifact": {"mode": "ARTIFACT_VERIFIED", "command": "q", "artifact_hash": "a" * 64,
                 "time_window": ["2027-01-01T00:00:00Z", "2027-01-02T00:00:00Z"]},
    "failed": {"mode": "REPLAY_VERIFIED", "command": "make test", "exit_code": 1},
    "redacted": {"mode": "REPLAY_VERIFIED", "command": f"run {REDACTED_SECRET}", "exit_code": 0},
    "self": {"mode": "SELF_REPORTED", "command": "make test", "exit_code": 0},
    "none": None,
}
GOOD_EVIDENCE = ("replay", "artifact")
completions = st.tuples(st.just("complete"), ROLES, st.dictionaries(CLAIMS, VERDICTS, max_size=2))
verifications = st.tuples(st.just("verify"), ROLES, CLAIMS, VERDICTS, st.sampled_from(list(EVIDENCE)),
                          st.sampled_from(["weak", "strong", None]))
steps = st.one_of(completions, verifications, st.tuples(st.just("supersede"), ROLES))
# Both roles report first and most steps after that verify, so a claim is often verified more than once.
opening = st.tuples(st.just(("complete", "a", {"c1": "VERIFIED", "c2": "INCONCLUSIVE"})),
                    st.just(("complete", "b", {"c1": "VERIFIED"})))
histories = st.builds(lambda first, rest: [*first, *rest], opening,
                      st.lists(st.one_of(verifications, verifications.filter(lambda v: v[3] == "VERIFIED"), steps),
                               max_size=14)) | st.lists(steps, max_size=8)


def ledger_event(seq: int, step: tuple) -> LedgerEvent:
    kind, role = step[0], step[1]
    if kind == "complete":
        claims = [{"claim_id": cid, "summary": "s", "verdict": verdict} for cid, verdict in step[2].items()]
        event_type = EventType.WORKER_COMPLETE
        payload = {"result": {"role": role, "status": "PASS", "summary": "s", "claims": claims}}
    elif kind == "verify":
        _, _, cid, verdict, evidence, contrast = step
        event_type = EventType.CLAIM_VERIFIED
        payload = {"claim_id": cid, "verdict": verdict, "evidence": EVIDENCE[evidence], "contrast": contrast}
    else:
        event_type, payload = EventType.CLAIM_SUPERSEDED, {"why": "replaced"}
    return LedgerEvent(seq=seq, mission_id="m", event_type=event_type, role=role,
                       timestamp="2027-01-01T00:00:00Z", payload=payload)


def model(history: list[tuple]) -> dict[tuple[str, str], str]:
    """The rule in a few lines: each claim of a role's latest completion is open, verified, weak or superseded."""
    claims: dict[tuple[str, str], str] = {}
    for step in history:
        kind, role = step[0], step[1]
        if kind == "complete":
            claims = {key: state for key, state in claims.items() if key[0] != role}
            claims.update({(role, cid): "open" for cid in step[2]})
        elif kind == "supersede":
            claims.update({key: "superseded" for key in claims if key[0] == role})
        elif claims.get((role, step[2]), "superseded") != "superseded":
            _, _, cid, verdict, evidence, contrast = step
            stands = verdict == "VERIFIED" and evidence in GOOD_EVIDENCE
            claims[role, cid] = ("weak" if contrast == "weak" else "verified") if stands else "open"
    return claims


@PROPERTY
@given(histories, st.randoms(use_true_random=False))
def test_the_ledger_fold_matches_a_small_model_in_any_input_order(history, random):
    init = LedgerEvent(seq=1, mission_id="m", event_type=EventType.MISSION_INIT,
                       timestamp="2027-01-01T00:00:00Z", payload={"objective": "o"})
    events = [init, *(ledger_event(seq, step) for seq, step in enumerate(history, 2))]
    expected = model(history)

    def keys(*states: str) -> set[str]:
        return {claim_key(*pair) for pair, state in expected.items() if state in states}

    result = evaluate_claims(events)
    coverage = result["coverage"]
    assert result["replayed_keys"] == keys("verified", "weak")
    assert result["superseded_keys"] == keys("superseded")
    assert {claim_key(c["role"], c["claim_id"]) for c in coverage["weak_claims"]} == keys("weak")
    assert coverage["claims_total"] == len(keys("open", "verified", "weak"))
    assert coverage["independently_verified"] == len(keys("verified", "weak"))
    state = fold_events(events)
    assert set(state.claims) == keys("open", "verified", "weak", "superseded")
    shuffled = list(events)
    random.shuffle(shuffled)
    assert fold_events(shuffled) == state
    assert evaluate_claims(shuffled) == result


# --- canonical JSON ----------------------------------------------------------

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(), inner, max_size=4), max_leaves=12)


def reordered(value):
    if isinstance(value, dict):
        return {key: reordered(value[key]) for key in reversed(list(value))}
    return [reordered(item) for item in value] if isinstance(value, list) else value


@PROPERTY
@given(json_values)
def test_canonical_json_round_trips_and_ignores_key_order(value):
    text = to_canonical_json(value)
    assert json.loads(text) == value
    assert to_canonical_json(json.loads(text)) == text
    assert to_canonical_json(reordered(value)) == text
