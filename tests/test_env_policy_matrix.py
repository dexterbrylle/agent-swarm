"""Credential isolation as a matrix: harness x credential family x switch x proxy, judged by what children receive."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, policy, verify
from asw.policy import (
    BASE_ENV_NAMES, HARNESS_ENV_NAMES, SUPPORTED_HARNESSES, EnvPolicy, build_worker_policy, env_policy_from_config,
    git_helper_env, herdr_helper_env, load_config, system_helper_env, terminal_command, validate_env_names,
    verification_env, worker_env, worker_env_spec,
)
from asw.redact import _NON_SECRET_ENV_VARS, is_sensitive_env_name, redact_text
from asw.schema import EventType
from asw.spawn import spawn_worker, wait_worker
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

HARNESSES = sorted(SUPPORTED_HARNESSES)
PROVIDERS = {"claude": ("anthropic", "sonnet"), "codex": ("openai", "gpt-5"), "agy": ("google", "gemini-pro"),
             "pi": ("deepseek", "deepseek")}
FAMILIES = {
    "anthropic": ("claude", ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")),
    "openai": ("codex", ("OPENAI_API_KEY",)),
    "google": ("agy", ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")),
    "pi": ("pi", ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "PI_API_KEY")),
    "aws": (None, ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK")),
    "generic": (None, ("GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN", "HF_TOKEN", "GROQ_API_KEY", "AZURE_OPENAI_API_KEY")),
}
SUFFIXED = [
    "MY_API_KEY", "MY_APIKEY", "MY_SECRET", "MY_SECRET_KEY", "MY_ACCESS_KEY", "MY_PRIVATE_KEY", "MY_PASSWORD",
    "MY_PASSWD", "MY_PASSPHRASE", "MY_PWD", "MY_TOKEN", "MY_AUTH_TOKEN", "MY_PAT", "MY_CREDENTIAL", "MY_CREDENTIALS",
    "MY_DSN", "MY_CONNECTION_STRING", "MY_DATABASE_URL", "my_api_key", "My_Secret", "MY_TOKEN_2", "PGPASSWORD",
    "PASSWORD", "TOKEN", "SECRET", "API_KEY", "DATABASE_URL", "LC_API_KEY", "XDG_SECRET_TOKEN",
]
BLOCKED = ["ASW_ROLE", "HC_TERMINAL_SOCKET", "HERDR_ENV", "CLAUDE_CODE_MESSAGING_TOKEN", "PYTHONPATH", "LD_PRELOAD",
           "DYLD_INSERT_LIBRARIES", "NODE_OPTIONS", "BASH_ENV"]
SWITCHES = {
    "CLAUDE_CODE_USE_BEDROCK": ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"),
    "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_APPLICATION_CREDENTIALS",),
}
SWITCH_VALUES = {"enabled": ("1", True), "word": (" True ", True), "disabled": ("0", False), "false": ("false", False),
                 "empty": ("", False), "garbage": ("AKIA-not-a-switch", False), "absent": (None, False)}
DUMP = [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"]
BASE = {"PATH": os.environ["PATH"], "HOME": "/tmp/synthetic-home"}


def synthetic(*names):
    return {name: f"synthetic-{name.lower()}-value" for name in names}


def headless(harness, source, **kwargs):
    """What a real child started with the headless environment sees."""
    done = subprocess.run(DUMP, env=worker_env(harness, source, **kwargs), capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def in_terminal(harness, source, **kwargs):
    """What a worker sees when the terminal program runs in ``source``, not in the launcher's environment."""
    argv = terminal_command(harness, {"ASW_ROLE": "scout"}, DUMP, **kwargs)
    for value in source.values():
        assert not value.startswith("synthetic-") or value not in json.dumps(argv)
    done = subprocess.run(argv, env=source, cwd="/", capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    assert seen.pop("ASW_ROLE") == "scout"
    return seen


LAUNCHERS = [headless, in_terminal]


def forged(passthrough=(), by_harness=None):
    """An EnvPolicy whose fields were set behind the constructor's back."""
    made = EnvPolicy()
    object.__setattr__(made, "passthrough", tuple(passthrough))
    object.__setattr__(made, "by_harness", by_harness or {})
    return made


# --- every harness against every credential family ---------------------------


@pytest.mark.parametrize("launch", LAUNCHERS)
@pytest.mark.parametrize("harness", HARNESSES)
def test_a_harness_receives_only_its_own_family(harness, launch):
    everything = synthetic(*(name for _, names in FAMILIES.values() for name in names), *SUFFIXED)
    seen = launch(harness, {**BASE, **everything})
    own = {name for owner, names in FAMILIES.values() if owner == harness for name in names}
    assert set(seen) & set(everything) == own
    assert seen["PATH"] == BASE["PATH"]


@pytest.mark.parametrize("family", sorted(FAMILIES))
@pytest.mark.parametrize("harness", HARNESSES)
def test_per_harness_passthrough_accepts_only_credentials_that_harness_owns(harness, family):
    owner, names = FAMILIES[family]
    for name in names:
        allowed = owner == harness or (harness == "claude" and (
            family == "aws" or name == "GOOGLE_APPLICATION_CREDENTIALS"))  # validated, but still switch-gated
        for spelled in (name, name.lower()):
            if allowed:
                EnvPolicy(by_harness={harness: (spelled,)})
                continue
            with pytest.raises(ValueError):
                EnvPolicy(by_harness={harness: (spelled,)})
            source = {**BASE, **synthetic(spelled)}
            assert spelled not in worker_env(harness, source, env_policy=forged(by_harness={harness: (spelled,)}))


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_no_family_is_accepted_for_every_child(family):
    for name in FAMILIES[family][1]:
        for spelled in (name, name.lower()):
            with pytest.raises(ValueError):
                EnvPolicy(passthrough=(spelled,))


# --- custom sensitive names --------------------------------------------------


@pytest.mark.parametrize("name", SUFFIXED)
def test_sensitive_names_are_rejected_for_every_child_and_dropped_at_run_time(name):
    assert is_sensitive_env_name(name)
    with pytest.raises(ValueError):
        validate_env_names([name], "[env].passthrough")
    with pytest.raises(ValueError):
        EnvPolicy(passthrough=(name,))
    source = {**BASE, **synthetic(name)}
    sneaky = forged(passthrough=(name,))
    assert name not in verification_env(source, env_policy=sneaky)
    assert name not in verification_env(source) and name not in herdr_helper_env(source)
    for harness in HARNESSES:
        assert name not in worker_env(harness, source, env_policy=sneaky)
        assert name not in worker_env_spec(harness, env_policy=sneaky)["names"]


@pytest.mark.parametrize("name", ["MY_PROJECT_SETTING", "MY_PROJECT_VAR", "PWD_STYLE", "TOKENIZER_PATH",
                                  "MAX_OUTPUT_TOKENS", "CACHE_KEY", "PATTERN", *sorted(_NON_SECRET_ENV_VARS)])
def test_ordinary_names_are_not_classified_as_sensitive(name):
    assert not is_sensitive_env_name(name)


def test_base_names_hold_no_sensitive_or_reserved_name():
    assert not [n for n in BASE_ENV_NAMES if is_sensitive_env_name(n) or policy._is_reserved_or_startup(n)]


def test_an_ordinary_word_in_an_ordinary_variable_is_not_redacted():
    env = {"MAX_OUTPUT_TOKENS": "complete", "PWD": "/work/project", "OLDPWD": "/work/earlier"}
    text = "complete: built /work/project from /work/earlier"
    assert redact_text(text, env=env) == text


@pytest.mark.parametrize("launch", LAUNCHERS)
def test_an_authorized_extension_reaches_that_harness_only(launch):
    granted = EnvPolicy(by_harness={"codex": ("CODEX_CUSTOM_TOKEN", "VENDOR_API_KEY", "MY_PROJECT_SETTING")})
    names = {"CODEX_CUSTOM_TOKEN", "VENDOR_API_KEY", "MY_PROJECT_SETTING"}
    source = {**BASE, **synthetic(*names)}
    assert names <= launch("codex", source, env_policy=granted).keys()
    assert not names & launch("claude", source, env_policy=granted).keys()
    assert not names & launch("codex", source, env_policy=granted, include_credentials=False).keys()
    assert not names & verification_env(source, env_policy=granted).keys()


@pytest.mark.parametrize("harness, name", [
    ("codex", "ANTHROPIC_CUSTOM_TOKEN"), ("claude", "OPENAI_ADMIN_API_KEY"), ("pi", "GEMINI_OTHER_API_KEY"),
    ("agy", "AWS_CUSTOM_TOKEN"), ("codex", "GITHUB_PAT"), ("claude", "GITLAB_DEPLOY_TOKEN"), ("pi", "NPM_AUTH_TOKEN"),
])
def test_a_sensitive_name_with_a_foreign_or_generic_prefix_is_rejected(harness, name):
    with pytest.raises(ValueError):
        EnvPolicy(by_harness={harness: (name,)})


# --- cloud switches ----------------------------------------------------------


@pytest.mark.parametrize("launch", LAUNCHERS)
@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit-passthrough"])
@pytest.mark.parametrize("state", sorted(SWITCH_VALUES))
@pytest.mark.parametrize("switch", sorted(SWITCHES))
def test_cloud_credentials_follow_the_childs_own_switch(switch, state, explicit, launch, monkeypatch):
    value, on = SWITCH_VALUES[state]
    if on:  # the launcher says the opposite of the environment that counts
        monkeypatch.delenv(switch, raising=False)
    else:
        monkeypatch.setenv(switch, "1")
    cloud = {name for names in SWITCHES.values() for name in names}
    source = {**BASE, **synthetic(*cloud), **({} if value is None else {switch: value})}
    granted = EnvPolicy(by_harness={"claude": tuple(sorted(cloud))}) if explicit else None
    seen = launch("claude", source, env_policy=granted)
    assert set(seen) & cloud == (set(SWITCHES[switch]) if on else set())
    assert not cloud & launch("claude", source, env_policy=granted, include_credentials=False).keys()
    assert not cloud & launch("codex", source, env_policy=granted).keys()


@pytest.mark.parametrize("launch", LAUNCHERS)
def test_an_unlisted_cloud_credential_is_gated_too(launch):
    granted = EnvPolicy(by_harness={"claude": ("AWS_CUSTOM_TOKEN",)})
    source = {**BASE, **synthetic("AWS_CUSTOM_TOKEN")}
    assert "AWS_CUSTOM_TOKEN" not in launch("claude", source, env_policy=granted)
    assert "AWS_CUSTOM_TOKEN" in launch("claude", {**source, "CLAUDE_CODE_USE_BEDROCK": "1"}, env_policy=granted)


def test_a_spec_with_a_known_source_resolves_the_switch():
    granted = EnvPolicy(by_harness={"claude": ("AWS_SECRET_ACCESS_KEY",)})
    off = worker_env_spec("claude", env_policy=granted, source={})
    on = worker_env_spec("claude", env_policy=granted, source={"CLAUDE_CODE_USE_BEDROCK": "1"})
    assert "AWS_SECRET_ACCESS_KEY" not in json.dumps(off) and "AWS_SECRET_ACCESS_KEY" in on["names"]


# --- proxies -----------------------------------------------------------------

PROXIES = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "Http_Proxy",
           "All_Proxy"]
LEAKY = ["http://alice:synthetic-pass@proxy.internal:8080", "http://alice@proxy.internal", "alice:pw@proxy.internal:1",
         "socks5h://alice:pw@proxy.internal", "http://alice:p/w@proxy.internal:8080", "http://[alice:pw@proxy.internal"]


@pytest.mark.parametrize("name", PROXIES)
def test_proxies_pass_without_credentials_and_never_with_them(name):
    clean = {**BASE, name: "http://proxy.internal:8080"}
    assert headless("codex", clean)[name] == in_terminal("codex", clean)[name] == clean[name]
    assert verification_env(clean)[name] == clean[name]
    for url in LEAKY:
        leaky = {**BASE, name: url}
        for env in (worker_env("codex", leaky), worker_env("codex", leaky, include_credentials=False),
                    verification_env(leaky), git_helper_env(leaky), system_helper_env(leaky), herdr_helper_env(leaky)):
            assert name not in env, url
    assert name not in in_terminal("codex", {**BASE, name: LEAKY[0]})


@pytest.mark.parametrize("launch", LAUNCHERS)
@pytest.mark.parametrize("name", ["FTP_PROXY", "ftp_proxy", "Socks_Proxy", "npm_config_proxy", "XDG_HTTP_PROXY"])
def test_an_explicitly_passed_proxy_is_checked_too(name, launch):
    granted = EnvPolicy(passthrough=(name,), by_harness={"codex": (name,)})
    assert name in launch("codex", {**BASE, name: "http://proxy.internal:21"}, env_policy=granted)
    assert name not in launch("codex", {**BASE, name: LEAKY[0]}, env_policy=granted)


# --- helper processes --------------------------------------------------------


def test_the_herdr_call_gets_its_control_names_and_no_secret(monkeypatch):
    secrets = synthetic("LC_API_KEY", "XDG_SECRET_TOKEN", "OPENAI_API_KEY", "HERDR_TOKEN")
    wanted = {"HC_TERMINAL_SOCKET": "/tmp/hc.sock", "HC_TERMINAL_ID": "t1", "HERDR_ENV": "1",
              "XDG_RUNTIME_DIR": "/tmp/x"}
    for name, value in {**secrets, **wanted, "XDG_HTTP_PROXY": LEAKY[0], "PYTHONPATH": "/x"}.items():
        monkeypatch.setenv(name, value)
    seen = {}

    def runner(args, **kwargs):
        done = subprocess.run(DUMP, env=kwargs["env"], capture_output=True, text=True, timeout=30)
        seen.update(json.loads(done.stdout))
        return SimpleNamespace(returncode=0, stdout='{"terminals": []}', stderr="")

    assert herdr.list_mission_terminals("m1", runner=runner) == []
    assert wanted.items() <= seen.items()
    assert not {*secrets, "XDG_HTTP_PROXY", "PYTHONPATH"} & seen.keys()


# --- constructed policies ----------------------------------------------------


@pytest.mark.parametrize("name", BLOCKED)
def test_no_policy_passes_host_control_or_startup_names(name):
    for spelled in (name, name.lower()):
        with pytest.raises(ValueError):
            EnvPolicy(passthrough=(spelled,))
        with pytest.raises(ValueError):
            EnvPolicy(by_harness={"claude": (spelled,)})
        source = {**BASE, spelled: "synthetic-control"}
        sneaky = forged((spelled,), {"claude": (spelled,)})
        assert spelled not in worker_env("claude", source, env_policy=sneaky)
        assert spelled not in verification_env(source, env_policy=sneaky)


@pytest.mark.parametrize("kwargs", [
    {"passthrough": "MY_PROJECT_SETTING"}, {"passthrough": ("A=b",)}, {"passthrough": ("A\n",)}, {"passthrough": (1,)},
    {"by_harness": {"nonesuch": ("A",)}}, {"by_harness": {"codex": "A"}}, {"by_harness": ["codex"]},
])
def test_malformed_policies_are_refused(kwargs):
    with pytest.raises(ValueError):
        EnvPolicy(**kwargs)


def test_a_policy_cannot_be_changed_after_validation():
    names = {"codex": ["MY_PROJECT_SETTING"]}
    made = EnvPolicy(by_harness=names)
    names["codex"].append("ANTHROPIC_API_KEY")
    names["claude"] = ["OPENAI_API_KEY"]
    assert made == EnvPolicy((), {"codex": ("MY_PROJECT_SETTING",)}) and made.by_harness.get("claude") is None
    with pytest.raises(TypeError):
        made.by_harness["claude"] = ("OPENAI_API_KEY",)


def test_there_is_no_process_wide_policy():
    assert not hasattr(policy, "_ENV_POLICY") and not hasattr(policy, "configure_env")
    assert not hasattr(cli, "_configure_env")


def test_concurrent_policies_do_not_mix():
    count = 8
    barrier = threading.Barrier(count)
    names = [f"MY_PROJECT_SETTING_N{i}X" for i in range(count)]
    source = {**BASE, **synthetic(*names)}

    def one(i):
        mine = EnvPolicy(passthrough=(names[i],))
        barrier.wait(timeout=30)
        return [set(env) & set(names) for _ in range(50)
                for env in (worker_env("codex", source, env_policy=mine), verification_env(source, env_policy=mine))]

    with ThreadPoolExecutor(count) as pool:
        for i, seen in enumerate(pool.map(one, range(count))):
            assert all(found == {names[i]} for found in seen)


# --- custom commands, replay and project config ------------------------------


@pytest.mark.parametrize("dispatch", ["headless", "herdr-core"])
@pytest.mark.parametrize("authorized", [False, True])
@pytest.mark.parametrize("harness", HARNESSES)
def test_a_custom_command_gets_credentials_only_when_authorized(harness, authorized, dispatch, tmp_path, monkeypatch):
    secrets = synthetic(*(n for _, names in FAMILIES.values() for n in names), "VENDOR_TOKEN",
                        "LC_API_KEY", "MY_SECRET")
    for switch in SWITCHES:
        monkeypatch.delenv(switch, raising=False)
    for name, value in {**secrets, "MY_PROJECT_SETTING": "ordinary"}.items():
        monkeypatch.setenv(name, value)
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    out = tmp_path / "seen.json"
    dump = "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w'))"
    command = [sys.executable, "-c", dump, str(out)]
    fake = FakeHerdr()
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    provider, model = PROVIDERS[harness]
    record = spawn_worker(
        store, "m1", build_worker_policy("scout", "codebase_readonly", provider, model), "brief", tmp_path,
        command_override=command, allow_provider_env=authorized, dispatch_mode=dispatch, herdr_runner=fake,
        env_policy=EnvPolicy(("MY_PROJECT_SETTING",), {harness: ("VENDOR_TOKEN",)}),
    )
    if dispatch == "headless":
        wait_worker(record, wall_timeout_s=30)
    else:
        run = fake.calls[0]
        assert not any(value in json.dumps(fake.calls) for value in secrets.values())
        subprocess.run(run[run.index("--") + 1:], check=True, timeout=30)
    seen = json.loads(out.read_text())
    assert seen["MY_PROJECT_SETTING"] == "ordinary"
    family = {n for owner, names in FAMILIES.values() if owner == harness for n in names}
    assert set(seen) & set(secrets) == (family | {"VENDOR_TOKEN"} if authorized else set())


def test_replay_and_g3_children_receive_no_credential(tmp_path, monkeypatch):
    everything = synthetic(*(n for names in HARNESS_ENV_NAMES.values() for n in names), *SUFFIXED,
                           *(n for _, names in FAMILIES.values() for n in names))
    for name, value in {**everything, "MY_PROJECT_SETTING": "ordinary", "CLAUDE_CODE_USE_BEDROCK": "1"}.items():
        monkeypatch.setenv(name, value)
    granted = EnvPolicy(("MY_PROJECT_SETTING",), {"codex": ("VENDOR_TOKEN",)})
    code, out, err = verify._run([sys.executable, "-c", "import os; print(*sorted(os.environ))"], tmp_path, 30,
                                 env_policy=granted)
    assert code == 0, err
    seen = set(out.split())
    assert "MY_PROJECT_SETTING" in seen and "PATH" in seen and not seen & set(everything)


def test_project_config_is_found_from_a_subdirectory(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    sub = repo / "deep" / "er"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=git_helper_env())
    config = repo / "agentswarm.toml"
    config.write_text('[env]\npassthrough = ["MY_PROJECT_SETTING"]\n[env.harness]\ncodex = ["CODEX_CUSTOM_TOKEN"]\n')
    monkeypatch.chdir(sub)
    args = cli._build_parser().parse_args(["verify", "scout", "c1", "true"])
    expected = EnvPolicy(("MY_PROJECT_SETTING",), {"codex": ("CODEX_CUSTOM_TOKEN",)})
    assert cli._resolve_mission_config(args)[2] == expected == env_policy_from_config(load_config(config))
    config.write_text('[env]\npassthrough = ["MY_SECRET"]\n')
    with pytest.raises(ValueError):
        cli._resolve_mission_config(args)


# --- the terminal program ----------------------------------------------------


def test_terminal_arguments_survive_separators_and_dashes():
    command = [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", "--", "-x", "--", "--y=1", ""]
    argv = terminal_command("claude", {}, command)
    done = subprocess.run(argv, env=BASE, cwd="/", capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == command[3:]


def test_the_terminal_program_ignores_planted_modules(tmp_path):
    for name in ("asw", "json", "dataclasses"):
        (tmp_path / f"{name}.py").write_text("raise SystemExit('planted')\n")
    argv = terminal_command("claude", {}, [sys.executable, "-I", *DUMP[1:]])  # the child would see cwd too
    done = subprocess.run(argv, env={**BASE, "PYTHONPATH": str(tmp_path)}, cwd=tmp_path, capture_output=True, text=True,
                          timeout=30)
    assert done.returncode == 0 and "PYTHONPATH" not in json.loads(done.stdout), done.stderr


@pytest.mark.parametrize("harness", HARNESSES)
def test_terminal_and_headless_children_see_the_same_names(harness):
    granted = EnvPolicy(("MY_PROJECT_SETTING",), {harness: ("VENDOR_TOKEN",)})
    source = {**BASE, **synthetic(*(n for _, names in FAMILIES.values() for n in names), *SUFFIXED, *BLOCKED,
                                  "VENDOR_TOKEN", "MY_PROJECT_SETTING", "LC_ALL", "XDG_CACHE_HOME"),
              "ALL_PROXY": LEAKY[0], "https_proxy": "http://proxy.internal:1", "CLAUDE_CODE_USE_BEDROCK": "yes"}
    for name in ("BASH_ENV", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "LC_ALL"):
        source.pop(name)
    assert in_terminal(harness, source, env_policy=granted) == headless(harness, source, env_policy=granted)
