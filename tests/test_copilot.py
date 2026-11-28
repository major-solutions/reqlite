"""Tests for copilot mode (ORACLES-REVIEW 64-81). The Copilot SDK is faked one level below
the transport: the real ``reqlite.copilot.transport`` runs, and the tests assert on what it
constructs. CI installs neither extra, so nothing here may import the real SDK.
"""

import asyncio
import enum
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import reqlite.copilot as C
import reqlite.review as R
from reqlite.review import (Copilot, MissingCredentialError, MissingExtraError,
                            ReviewError, ReviewRequest, review_item)
from tests.test_review import FakeTransport, _findings, _project


TOKEN = "ghp_test0123456789abcdefTOKEN"
MODEL = "claude-opus-5.5"


class _EventType(enum.Enum):
    ASSISTANT_USAGE = "assistant.usage"
    ASSISTANT_MESSAGE = "assistant.message"


class _AuthType(enum.Enum):
    TOKEN = "token"


class _Runtime:
    @staticmethod
    def for_spawned_stdio(*, base_directory, working_directory=None, env=None):
        return {"stdio": base_directory, "cwd": working_directory, "env": env}


def _usage(**kw):
    return {"model": MODEL, "finish_reason": "stop", "content_filter_triggered": False, **kw}


_PRICES = {"input_price": 400.0, "output_price": 2000.0, "cache_read_price": 20.0,
           "cache_write_price": 500.0, "cache_write1_h_price": 800.0}


def _model(model_id=MODEL, *, long=None, default_budget=200_000, priced=True,
           multiplier=None):
    """A ``list_models`` entry. ``long``: None for no long-context tier, "same" for prices
    equal to the default tier's, "dearer" for higher ones."""
    base = _PRICES if priced else {k: None for k in _PRICES}
    long_tier = None
    if long is not None:
        factor = 1.0 if long == "same" else 2.0
        long_tier = SimpleNamespace(max_prompt_tokens=1_000_000,
                                    **{k: v and v * factor for k, v in base.items()})
    prices = SimpleNamespace(batch_size=1_000_000, max_prompt_tokens=default_budget,
                             long_context=long_tier, **base)
    return SimpleNamespace(
        id=model_id, name=model_id,
        capabilities=SimpleNamespace(limits=SimpleNamespace(max_prompt_tokens=default_budget)),
        billing=SimpleNamespace(multiplier=multiplier, token_prices=prices))


class FakeSDK:
    """A Copilot SDK double that records what the transport builds and calls."""

    def __init__(self, *, auth_type="token", login="octo", authenticated=True,
                 servers=(), tools=(), usage=None, answer=None, hang=False,
                 send_raises=None, start_delay=0.0, on_create=None, models=None):
        self.auth_type, self.login, self.authenticated = auth_type, login, authenticated
        self.servers, self.tools = servers, tools
        self.usage = [_usage()] if usage is None else usage
        self.answer = _findings() if answer is None else answer
        self.hang, self.send_raises, self.start_delay = hang, send_raises, start_delay
        self.on_create = on_create
        self.models = [_model()] if models is None else models
        self.client_kwargs = self.session_kwargs = self.sent = self.timeout = None
        self.order = []

    @property
    def base(self) -> Path:
        """The call's throwaway directory: the runtime's storage and the working
        directory are both inside it, as in the measured spike layout."""
        return Path(self.client_kwargs["runtime"]["stdio"]).parent

    def install(self, monkeypatch):
        sdk = self

        class Session:
            session_id = "s-1"

            def __init__(self):
                self.handlers = []
                self.rpc = SimpleNamespace(
                    mcp=SimpleNamespace(list_configured=self._mcp),
                    tools=SimpleNamespace(initialize_and_validate=self._init,
                                          get_current_metadata=self._tools))

            async def _mcp(self, **_):
                sdk.order.append("mcp")
                return SimpleNamespace(servers=[SimpleNamespace(name=n, enabled=e)
                                                for n, e in sdk.servers])

            async def _init(self, **_):
                sdk.order.append("init_tools")

            async def _tools(self, **_):
                sdk.order.append("tools")
                return SimpleNamespace(tools=None if sdk.tools is None else
                                       [SimpleNamespace(name=t) for t in sdk.tools])

            def on(self, handler):
                self.handlers.append(handler)
                return lambda: None

            async def send_and_wait(self, prompt, *, timeout=60.0):
                sdk.order.append("send")
                sdk.sent, sdk.timeout = prompt, timeout
                if sdk.hang:
                    await asyncio.sleep(3600)
                if sdk.send_raises:
                    raise sdk.send_raises
                for u in sdk.usage:
                    for h in self.handlers:
                        h(SimpleNamespace(type=_EventType.ASSISTANT_USAGE,
                                          data=SimpleNamespace(**u)))
                return SimpleNamespace(data=SimpleNamespace(content=sdk.answer))

            async def disconnect(self):
                sdk.order.append("disconnect")

        class Client:
            def __init__(self, **kw):
                sdk.client_kwargs = kw

            async def start(self):
                sdk.order.append("start")
                await asyncio.sleep(sdk.start_delay)

            async def stop(self):
                sdk.order.append("stop")

            async def get_auth_status(self):
                sdk.order.append("auth")
                return SimpleNamespace(is_authenticated=sdk.authenticated,
                                       auth_type=sdk.auth_type, login=sdk.login)

            async def list_models(self):
                sdk.order.append("models")
                return sdk.models

            async def create_session(self, **kw):
                sdk.order.append("create")
                sdk.session_kwargs = kw
                if sdk.on_create:
                    sdk.on_create(sdk)
                return Session()

            async def delete_session(self, session_id):
                sdk.order.append("delete")

        monkeypatch.setattr(C, "load_sdk", lambda: (Client, _Runtime))
        return self


def _options(timeout_s=30):
    return R._options(SimpleNamespace(model=MODEL, max_tokens=16384, timeout_s=timeout_s))


def _call(monkeypatch, sdk=None, prompt="P", timeout_s=30, token=TOKEN):
    sdk = (sdk or FakeSDK()).install(monkeypatch)
    text = C.transport(prompt=prompt, options=_options(timeout_s), api_key=None,
                       gateway=None, copilot=Copilot(token))
    return text, sdk


@pytest.fixture(autouse=True)
def _private_tempdir(monkeypatch, tmp_path):
    """Throwaway storage and its sweep go to a directory of this test's own."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    return tmp


# --- 64-68: the mode, the token, the environment ------------------------------

def test_oracle_64_copilot_mode_dispatches_without_a_key(tmp_path):
    graph = _project(tmp_path)
    t = FakeTransport(_findings())
    review_item(ReviewRequest(graph_dir=str(graph), item_id="SRC-001", api_key=None,
                              copilot=Copilot(TOKEN)), transport=t)
    assert t.last["copilot"].token == TOKEN
    assert t.last["api_key"] is None and t.last["gateway"] is None


@pytest.mark.parametrize("kw, named", [
    ({"api_key": "sk-ant-test"}, "API key"),
    ({"api_key": None, "use_subscription": True}, "subscription"),
    ({"api_key": None, "gateway": R.Gateway(kind="http")}, "gateway"),
])
def test_oracle_65_copilot_with_another_credential_is_refused(tmp_path, kw, named):
    graph = _project(tmp_path)
    t = FakeTransport(_findings())
    with pytest.raises(ReviewError) as e:
        review_item(ReviewRequest(graph_dir=str(graph), item_id="SRC-001",
                                  copilot=Copilot(TOKEN), **kw), transport=t)
    assert "Copilot" in str(e.value) and named in str(e.value)
    assert t.calls == []


def test_oracle_66_token_from_the_default_variable_stripped(monkeypatch):
    monkeypatch.setenv("REQLITE_GITHUB_TOKEN", f"  {TOKEN}\n")
    assert C.copilot_from_env().token == TOKEN


def test_oracle_66_token_from_a_named_variable(monkeypatch):
    monkeypatch.setenv("GH_CI", TOKEN)
    assert C.copilot_from_env("GH_CI").token == TOKEN


@pytest.mark.parametrize("name", [None, "GH_CI"])
@pytest.mark.parametrize("value", [None, "   "])
def test_oracle_66_unset_or_blank_variable_refuses_naming_it(monkeypatch, name, value):
    var = name or "REQLITE_GITHUB_TOKEN"
    if value is None:
        monkeypatch.delenv(var, raising=False)
    else:
        monkeypatch.setenv(var, value)
    with pytest.raises(MissingCredentialError) as e:
        C.copilot_from_env(name)
    assert var in str(e.value)


@pytest.mark.parametrize("var", ["COPILOT_CLI_PATH", "COPILOT_CLI_DOWNLOAD_BASE_URL",
                                 "COPILOT_CLI_EXTRACT_DIR"])
def test_oracle_67_runtime_swapping_variables_are_refused(tmp_path, monkeypatch, var):
    monkeypatch.setenv("REQLITE_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv(var, "/somewhere/else")
    with pytest.raises(ReviewError) as e:
        C.copilot_from_env()
    assert var in str(e.value)

    graph = _project(tmp_path)
    t = FakeTransport(_findings())
    with pytest.raises(ReviewError) as e:
        review_item(ReviewRequest(graph_dir=str(graph), item_id="SRC-001", api_key=None,
                                  copilot=Copilot(TOKEN)), transport=t)
    assert var in str(e.value)
    assert t.calls == []


def test_oracle_68b_sdk_logging_does_not_fall_through_to_stderr(monkeypatch):
    import logging
    logger = logging.getLogger("copilot")
    monkeypatch.setattr(logger, "handlers", [])
    _call(monkeypatch)
    assert any(isinstance(h, logging.NullHandler) for h in logger.handlers)


def test_oracle_68_the_token_never_appears_in_an_error(tmp_path):
    graph = _project(tmp_path)
    t = FakeTransport(raises=RuntimeError(f"401 for token {TOKEN} at api"))
    with pytest.raises(ReviewError) as e:
        review_item(ReviewRequest(graph_dir=str(graph), item_id="SRC-001", api_key=None,
                                  copilot=Copilot(TOKEN)), transport=t)
    assert TOKEN not in str(e.value)
    assert "at api" in str(e.value), "the rest of the cause is kept"


def test_oracle_68_the_token_never_appears_in_a_repr(tmp_path):
    c = Copilot(TOKEN)
    req = ReviewRequest(graph_dir="g", item_id="SRC-001", api_key=None, copilot=c)
    assert TOKEN not in repr(c) and TOKEN not in repr(req)


# --- 69-71: the session the transport builds, and its credential --------------

def test_oracle_69_the_measured_isolated_session_is_built(monkeypatch):
    seen = {}

    def on_create(sdk):
        cwd = Path(sdk.session_kwargs["working_directory"])
        seen["git"] = (cwd / ".git").is_dir()
        seen["inside"] = cwd.resolve().is_relative_to(sdk.base.resolve())
        seen["base_existed"] = sdk.base.is_dir()

    _, sdk = _call(monkeypatch, FakeSDK(on_create=on_create))
    ck = sdk.client_kwargs
    assert ck["mode"] == "empty"
    assert ck["github"] == {"token": TOKEN, "use_logged_in_user": False}
    assert seen == {"git": True, "inside": True, "base_existed": True}
    assert ck["runtime"]["cwd"] == sdk.session_kwargs["working_directory"], \
        "the runtime process must not start in the caller's directory"


def test_oracle_69b_the_runtime_inherits_the_environment_as_measured(monkeypatch):
    _, sdk = _call(monkeypatch)
    assert sdk.client_kwargs["runtime"]["env"] is None

    sk = dict(sdk.session_kwargs)
    sk.pop("working_directory")
    assert sk == ISOLATED


ISOLATED = {
        "model": MODEL,
        "system_message": {"mode": "replace", "content": R.SYSTEM_PROMPT},
        "tools": {"available_tools": []},
        "enable_config_discovery": False,
        "instructions": {"skip_custom_instructions": True},
        "skills": {"enabled": False},
        "hooks": {"enable_repository_hooks": False},
        "mcp": {"disabled_servers": ["github-mcp-server"]},
        "github": {"fetch_managed_settings": False, "telemetry_enabled": False},
        "state": {"enable_cross_session_store": False, "memory": {"enabled": False}},
    }


def test_oracle_69_the_prompt_is_sent_as_given(monkeypatch):
    _, sdk = _call(monkeypatch)
    assert sdk.sent == "P"


@pytest.mark.parametrize("auth_type", ["token", _AuthType.TOKEN])
def test_oracle_70_token_auth_proceeds(monkeypatch, auth_type):
    text, sdk = _call(monkeypatch, FakeSDK(auth_type=auth_type))
    assert text == _findings()
    assert sdk.order.index("auth") < sdk.order.index("create")


@pytest.mark.parametrize("kw", [{"auth_type": "user"}, {"auth_type": None},
                                {"authenticated": False}])
def test_oracle_70_anything_but_token_auth_is_refused_before_a_session(monkeypatch, kw):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, sdk := FakeSDK(**kw))
    assert "token" in str(e.value)
    assert "create" not in sdk.order and "send" not in sdk.order


def test_oracle_71_who_paid_names_the_login(monkeypatch, capsys):
    _call(monkeypatch, FakeSDK(login="octo-user"))
    err = capsys.readouterr().err
    assert "octo-user" in err and TOKEN not in err


def _usage_line(capsys):
    return next(l for l in capsys.readouterr().err.splitlines() if "usage" in l)


def test_oracle_71b_usage_is_reported_per_call(monkeypatch, capsys):
    usage = [_usage(input_tokens=12345, output_tokens=1234, cache_read_tokens=100, cost=15.0,
                    copilot_usage=SimpleNamespace(total_nano_aiu=21_400_000_000))]
    _call(monkeypatch, FakeSDK(usage=usage))
    line = _usage_line(capsys)
    for part in ("1 request", "15 premium", "12,345 in", "1,234 out", "100 cached",
                 "21.4 credits"):
        assert part in line, (part, line)


def test_oracle_71b_premium_falls_back_to_the_listing_multiplier(monkeypatch, capsys):
    """Live, the listing's multiplier was None (PR #153 review); the event's cost is the
    figure. Only without it does the listing count."""
    _call(monkeypatch, FakeSDK(models=[_model(multiplier=15.0)]))
    assert "15 premium" in _usage_line(capsys)


def test_oracle_71b_no_premium_figure_without_cost_or_multiplier(monkeypatch, capsys):
    _call(monkeypatch)
    assert "premium" not in _usage_line(capsys)


def test_oracle_71c_a_refused_answer_still_reports_payer_and_usage(monkeypatch, capsys):
    """Billed is billed: a filtered, cut-off or other-model answer is refused, but the
    call was paid for (PR #153 review)."""
    with pytest.raises(ReviewError):
        _call(monkeypatch, FakeSDK(usage=[_usage(finish_reason="length", cost=15.0)]))
    err = capsys.readouterr().err
    assert "billed to" in err and "15 premium" in err


def test_oracle_71b_usage_without_cost_data_omits_credits(monkeypatch, capsys):
    _call(monkeypatch, FakeSDK(usage=[_usage(input_tokens=10, output_tokens=5)]))
    line = next(l for l in capsys.readouterr().err.splitlines() if "usage" in l)
    assert "10 in" in line and "credits" not in line


def test_oracle_71b_usage_goes_to_stderr_only(monkeypatch, capsys):
    text, _ = _call(monkeypatch)
    assert "usage" not in capsys.readouterr().out and "usage" not in text


def test_oracle_71_without_a_login_it_is_an_installation_token(monkeypatch, capsys):
    _call(monkeypatch, FakeSDK(login=None))
    err = capsys.readouterr().err
    assert "installation token" in err and "organisation" in err and TOKEN not in err


# --- 72-75: what the runtime reports, past the seam ---------------------------

def test_oracle_72_an_enabled_mcp_server_is_refused_before_sending(monkeypatch):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, sdk := FakeSDK(servers=[("github-mcp-server", False),
                                                   ("new-builtin", True)]))
    assert "new-builtin" in str(e.value)
    assert "send" not in sdk.order


def test_oracle_72_disabled_servers_proceed(monkeypatch):
    text, _ = _call(monkeypatch, FakeSDK(servers=[("github-mcp-server", False)]))
    assert text == _findings()


@pytest.mark.parametrize("tools", [["bash"], None])
def test_oracle_73_tools_or_unknown_tools_are_refused_before_sending(monkeypatch, tools):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, sdk := FakeSDK(tools=tools))
    assert "tool" in str(e.value)
    assert "send" not in sdk.order
    assert sdk.order.index("init_tools") < sdk.order.index("tools")


def test_oracle_73_no_tools_proceeds(monkeypatch):
    text, _ = _call(monkeypatch, FakeSDK(tools=[]))
    assert text == _findings()


@pytest.mark.parametrize("usage", [
    [_usage(content_filter_triggered=True)],
    [_usage(finish_reason="content_filter")],
    [_usage(finish_reason="length")],
    [],
    [_usage(finish_reason="length"), _usage()],                 # a cut-off attempt, retried
    [_usage(content_filter_triggered=True), _usage()],          # a filtered attempt, retried
])
def test_oracle_74_filtered_cut_off_or_unreported_answers_fail(monkeypatch, usage):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, FakeSDK(usage=usage))
    assert "incomplete" in str(e.value)


def test_oracle_75_a_different_model_answering_is_refused(monkeypatch):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, FakeSDK(usage=[_usage(model="gpt-5-mini")]))
    assert "gpt-5-mini" in str(e.value) and MODEL in str(e.value)


# --- 76-78: time, storage, context tier --------------------------------------

def test_oracle_76_send_gets_the_runners_timeout(monkeypatch):
    _, sdk = _call(monkeypatch, timeout_s=123)
    assert sdk.timeout == 123


def test_oracle_76_a_hung_session_times_out(monkeypatch):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, FakeSDK(hang=True), timeout_s=0.2)
    assert "timed out" in str(e.value)


def test_oracle_76_starting_the_runtime_is_not_counted(monkeypatch):
    text, _ = _call(monkeypatch, FakeSDK(start_delay=0.4), timeout_s=0.2)
    assert text == _findings()


@pytest.mark.parametrize("failure", [None, "raises", "hangs"])
def test_oracle_77_base_directory_is_removed_after_every_call(monkeypatch, failure):
    seen = {}
    sdk = FakeSDK(on_create=lambda s: seen.setdefault("existed", s.base.is_dir()),
                  send_raises=RuntimeError("boom") if failure == "raises" else None,
                  hang=failure == "hangs")
    try:
        _call(monkeypatch, sdk, timeout_s=0.2)
    except (ReviewError, RuntimeError):     # _dispatch wraps the raw one
        assert failure is not None
    else:
        assert failure is None
    assert seen["existed"] is True
    assert not sdk.base.exists()


def test_oracle_77_a_killed_runs_old_directory_is_swept(monkeypatch, _private_tempdir):
    old = _private_tempdir / f"{C._DIR_PREFIX}old"
    recent = _private_tempdir / f"{C._DIR_PREFIX}recent"
    for d in (old, recent):
        d.mkdir()
    past = time.time() - 2 * 86400
    os.utime(old, (past, past))
    _call(monkeypatch)
    assert not old.exists() and recent.exists()


LONG = {"context_tier": "long_context"}


@pytest.mark.parametrize("long, prompt_chars, expected", [
    ("same", 10, LONG),                      # free: always on
    ("dearer", 3 * 200_000 - 3000, None),    # fits the default budget: no surcharge
    ("dearer", 3 * 200_000 + 3, LONG),       # does not fit: pay, rather than be refused
    (None, 3 * 200_000 + 3, None),           # no long tier to ask for
])
def test_oracle_78_long_context_when_free_or_needed(monkeypatch, long, prompt_chars, expected):
    _, sdk = _call(monkeypatch, FakeSDK(models=[_model(long=long)]), prompt="x" * prompt_chars)
    sk = dict(sdk.session_kwargs)
    sk.pop("working_directory")
    assert sk.pop("inference", None) == expected
    assert sk == ISOLATED, "nothing else, in particular no output-token limit"


def test_oracle_78_a_listing_without_prices_is_not_evidence_of_equal_prices(monkeypatch):
    _, sdk = _call(monkeypatch, FakeSDK(models=[_model(long="same", priced=False)]))
    assert "inference" not in sdk.session_kwargs


def test_oracle_78_the_system_prompt_counts_toward_the_budget(monkeypatch):
    budget_chars = 3 * 200_000
    prompt = "x" * (budget_chars - len(R.SYSTEM_PROMPT) // 2)
    _, sdk = _call(monkeypatch, FakeSDK(models=[_model(long="dearer")]), prompt=prompt)
    assert sdk.session_kwargs.get("inference") == LONG


@pytest.mark.parametrize("models, needle", [
    ([_model("gpt-5-mini"), _model("claude-sonnet-5")], "gpt-5-mini"),
    ([], "no model"),
])
def test_oracle_81_a_model_not_offered_is_refused_before_a_session(monkeypatch, models,
                                                                   needle):
    with pytest.raises(ReviewError) as e:
        _call(monkeypatch, sdk := FakeSDK(models=models))
    assert MODEL in str(e.value) and needle in str(e.value)
    assert "create" not in sdk.order


# --- 79: the extra -------------------------------------------------------------

def test_oracle_79_missing_extra_names_the_copilot_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "copilot", None)
    with pytest.raises(MissingExtraError) as e:
        C.load_sdk()
    assert "[copilot]" in str(e.value)


def test_oracle_79_the_runner_fails_on_the_missing_extra_before_dispatching(tmp_path,
                                                                            monkeypatch):
    monkeypatch.setitem(sys.modules, "copilot", None)
    graph = _project(tmp_path)
    with pytest.raises(MissingExtraError):
        review_item(ReviewRequest(graph_dir=str(graph), item_id="SRC-001", api_key=None,
                                  copilot=Copilot(TOKEN)))


# --- 80: the command line -----------------------------------------------------

def _cli(monkeypatch, transport):
    monkeypatch.setattr(C, "load_sdk", lambda: (object, object))
    monkeypatch.setattr(C, "transport", transport)
    return transport


def _invoke(*args):
    from typer.testing import CliRunner
    from reqlite.cli import app
    return CliRunner().invoke(app, ["review", *args])


def test_oracle_80_copilot_reads_the_default_variable_and_model(tmp_path, monkeypatch):
    monkeypatch.setenv("REQLITE_GITHUB_TOKEN", TOKEN)
    t = _cli(monkeypatch, FakeTransport(_findings()))
    r = _invoke("SRC-001", str(_project(tmp_path)), "--copilot")
    assert r.exit_code == 0, r.output
    assert t.last["copilot"].token == TOKEN
    assert t.last["options"]["model"] == "claude-opus-5.5"
    assert TOKEN not in r.stdout and TOKEN not in r.stderr


def test_oracle_80_token_env_and_model_are_honoured(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_CI", TOKEN)
    t = _cli(monkeypatch, FakeTransport(_findings()))
    r = _invoke("SRC-001", str(_project(tmp_path)), "--copilot",
                "--copilot-token-env", "GH_CI", "--model", "claude-sonnet-4.6")
    assert r.exit_code == 0, r.output
    assert t.last["copilot"].token == TOKEN
    assert t.last["options"]["model"] == "claude-sonnet-4.6"


def test_oracle_80_unset_variable_exits_1_naming_it(tmp_path, monkeypatch):
    t = _cli(monkeypatch, FakeTransport(_findings()))
    r = _invoke("SRC-001", str(_project(tmp_path)), "--copilot")
    assert r.exit_code == 1
    assert "REQLITE_GITHUB_TOKEN" in r.stderr
    assert t.calls == []


@pytest.mark.parametrize("args, needle", [
    (["--copilot-token-env", "GH_CI"], "--copilot"),
    (["--copilot", "--api-key-env", "MY_KEY"], "--api-key-env"),
    (["--copilot", "--subscription"], "--subscription"),
    (["--copilot", "--gateway"], "--gateway"),
])
def test_oracle_80_conflicting_options_are_refused(tmp_path, monkeypatch, args, needle):
    monkeypatch.setenv("REQLITE_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GH_CI", TOKEN)
    monkeypatch.setenv("MY_KEY", "sk-ant-test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.test")
    t = _cli(monkeypatch, FakeTransport(_findings()))
    r = _invoke("SRC-001", str(_project(tmp_path)), *args, "--model", "m")
    assert r.exit_code == 1, r.output
    assert "--copilot" in r.stderr and needle in r.stderr
    assert t.calls == []

