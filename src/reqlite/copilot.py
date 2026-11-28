# reqlite:begin SC-014
"""
SC-014: Copilot mode — inferential review billed to a GitHub token through the GitHub
Copilot SDK (issue #146, DD-040; the spike and its evidence are issue #145).

One isolated SDK session per call. The option set below is the one the spike measured:
with it, the model request carries the runner's system prompt verbatim and no tools, and
none of 31 configuration canaries reached it (SRC-057, SRC-073). The Copilot CLI cannot be
isolated that way and is not used.

The SDK is the ``reqlite[copilot]`` extra, separate from ``reqlite[review]``, and is
imported lazily in ``load_sdk`` so the module imports without it (DD-031). It is pinned
exactly (DD-032): the SDK pins the runtime it downloads, and the guarantees here were
measured against that pair. A runtime bump re-runs the canary check (DD-040).

Beyond the options, the transport checks what the runtime reports, one level past the
seam: token authentication before any session exists (SRC-072), no enabled MCP server and
no tools before the prompt is sent, and afterwards that the answer finished normally and
came from the model asked for.
"""

import sys
from pathlib import Path

from reqlite.review import (REVIEW_TIMEOUT_S, Copilot, MissingCredentialError,
                            MissingExtraError, ReviewError, _refusal,
                            _remove_stale_config_dirs)

#: The variable the command line reads the token from unless told another name. Not
#: ``GH_TOKEN`` or ``GITHUB_TOKEN``: those also decide how ``gh`` and other tools
#: authenticate, so asking users to set them would change more than reqlite (DD-037).
DEFAULT_TOKEN_ENV = "REQLITE_GITHUB_TOKEN"

#: Copilot's id for the measured model. Copilot ids differ from Anthropic's
#: (``claude-opus-5.5`` against ``claude-opus-5-5``); ids are taken as given, never mapped.
DEFAULT_MODEL = "claude-opus-5.5"

INSTALL_HINT = ('run reqlite through uvx --from "<reqlite directory>[copilot]", or '
                'pip install -e ".[copilot]" in a clone')

#: Characters per token for the prompt-size estimate that decides whether a prompt fits a
#: model's default prompt budget. English runs nearer four; three overestimates on
#: purpose, so a borderline prompt pays the long tier's surcharge instead of being refused.
CHARS_PER_TOKEN = 3

#: The prices compared to tell whether the long-context tier costs anything extra.
_PRICE_FIELDS = ("input_price", "output_price", "cache_read_price", "cache_write_price",
                 "cache_write1_h_price")

#: Variables that make the SDK run, or download, a runtime other than the one it pins.
#: ``COPILOT_CLI_EXTRACT_DIR`` replaces the runtime cache directory, and a cached bundle is
#: accepted if its files are non-empty, without a checksum (SDK 2.0.4 ``_cli_download``).
_REFUSING_VARS = ("COPILOT_CLI_PATH", "COPILOT_CLI_DOWNLOAD_BASE_URL",
                  "COPILOT_CLI_EXTRACT_DIR")

#: Per-call storage: its name prefix. Directories a killed run left are removed by a later
#: run after a day, as in gateway mode.
_DIR_PREFIX = "reqlite-copilot-"

#: Ceiling for starting the runtime process, kept apart from the review's own. The ~200 MB
#: first-use download is not under it: it runs in the client's constructor, bounded by the
#: SDK's own fetch timeout (600 s per attempt, retried).
_START_TIMEOUT_S = 900

#: The only finish reason accepted as a complete answer.
_COMPLETE = "stop"


def copilot_refusal() -> str | None:
    """Why copilot mode would be refused in this environment, or None. Shared by
    ``copilot_from_env``, ``_dispatch`` and ``doctor`` (ORACLES-REVIEW 67)."""
    return _refusal(_REFUSING_VARS,
                    "the review would run on a Copilot runtime other than the one reqlite "
                    "pins and was measured against")


def copilot_from_env(token_env: str | None = None) -> Copilot:
    """The token held in ``token_env`` (default ``REQLITE_GITHUB_TOKEN``), stripped.
    Refuses, naming only the variable, when it is unset or blank (ORACLES-REVIEW 66)."""
    import os

    reason = copilot_refusal()
    if reason:
        raise ReviewError(f"copilot mode refused: {reason}.")
    name = token_env or DEFAULT_TOKEN_ENV
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise MissingCredentialError(
            f"no GitHub token in the environment variable {name}. Set it in your own shell, "
            "system settings or CI secrets, never by pasting the token into a chat. In "
            "GitHub Actions, map it into the step: env: "
            f"{name}: ${{{{ github.token }}}}. A process only sees variables that were set "
            "before it started, so restart the terminal or editor that runs this command "
            "afterwards."
        )
    return Copilot(token=value)


def load_sdk():
    """Import the Copilot SDK, or explain how to install it (ORACLES-REVIEW 79)."""
    try:
        from copilot import CopilotClient, RuntimeConnection
    except ImportError as e:
        raise MissingExtraError(
            f"the copilot extra is not installed. Copilot mode needs it: {INSTALL_HINT}"
        ) from e
    return CopilotClient, RuntimeConnection


def sdk_versions() -> tuple[str, str]:
    """(SDK version, pinned runtime version), for ``doctor``."""
    from importlib.metadata import version

    from copilot._cli_version import CLI_VERSION
    return version("microsoft-copilot-sdk"), str(CLI_VERSION)


def transport(*, prompt: str, options: dict, api_key=None, gateway=None,
              copilot: Copilot) -> str:
    """One isolated Copilot session, returning the answer's text.

    ``options`` is the runner's own (``review._options``); only the system prompt, the
    model and the timeout apply here. ``api_key`` and ``gateway`` are always None in this
    mode and are accepted for the transport's common shape.
    """
    import asyncio
    import logging
    import shutil
    import tempfile

    client_cls, runtime_cls = load_sdk()
    # The SDK logs failed requests with tracebacks; with no handler configured, Python's
    # last resort prints them to stderr, past _dispatch's redaction. A host that configured
    # logging still receives them (ORACLES-REVIEW 68b).
    sdk_logger = logging.getLogger("copilot")
    if not any(isinstance(h, logging.NullHandler) for h in sdk_logger.handlers):
        sdk_logger.addHandler(logging.NullHandler())
    _remove_stale_config_dirs(_DIR_PREFIX)
    base = Path(tempfile.mkdtemp(prefix=_DIR_PREFIX))
    try:
        return asyncio.run(_run(client_cls, runtime_cls, base, prompt, options, copilot))
    finally:
        # The runtime writes the prompt and the answer to session-state here.
        shutil.rmtree(base, ignore_errors=True)


async def _run(client_cls, runtime_cls, base: Path, prompt: str, options: dict,
               copilot: Copilot) -> str:
    import asyncio

    timeout_s = options.get("timeout_s") or REVIEW_TIMEOUT_S
    cwd = base / "work"
    cwd.mkdir()
    _git_init(cwd)
    client = client_cls(
        mode="empty",
        # The runtime process starts in the throwaway directory, not the caller's, which
        # is usually the repository under review.
        runtime=runtime_cls.for_spawned_stdio(base_directory=str(base / "home"),
                                              working_directory=str(cwd)),
        github={"token": copilot.token, "use_logged_in_user": False},
    )
    try:
        try:
            await asyncio.wait_for(client.start(), _START_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise ReviewError(f"the Copilot runtime did not start within {_START_TIMEOUT_S} s")
        try:
            return await asyncio.wait_for(
                _review(client, cwd, prompt, options, timeout_s), timeout_s)
        except asyncio.TimeoutError:
            raise ReviewError(f"the review timed out after {timeout_s} s")
    finally:
        try:
            await client.stop()
        except Exception:
            pass


def _git_init(cwd: Path) -> None:
    """The working directory is a fresh repository, as measured: the runtime then has no
    reason to look above it for a project."""
    import subprocess
    try:
        subprocess.run(["git", "init", "-q", str(cwd)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise ReviewError(f"copilot mode needs git to prepare its working directory: {e}")


async def _review(client, cwd: Path, prompt: str, options: dict, timeout_s: float) -> str:
    login = await _check_token_auth(client)
    model = options["model"]
    entry = _offered_model(await client.list_models(), model)
    session_options = {
        "model": model,
        "working_directory": str(cwd),
        "system_message": {"mode": "replace", "content": options["system_prompt"]},
        "tools": {"available_tools": []},
        "enable_config_discovery": False,
        "instructions": {"skip_custom_instructions": True},
        "skills": {"enabled": False},
        "hooks": {"enable_repository_hooks": False},
        "mcp": {"disabled_servers": ["github-mcp-server"]},
        "github": {"fetch_managed_settings": False, "telemetry_enabled": False},
        "state": {"enable_cross_session_store": False, "memory": {"enabled": False}},
    }
    # No output-token limit: a capped answer is retried and replaced by a misleading
    # content-filter message (#145).
    if _wants_long_context(entry, len(options["system_prompt"]) + len(prompt)):
        session_options["inference"] = {"context_tier": "long_context"}
    session = await client.create_session(**session_options)
    try:
        await _check_isolation(session)
        usage = []
        session.on(lambda event: usage.append(event.data)
                   if _event_type(event) == "assistant.usage" else None)
        message = await session.send_and_wait(prompt, timeout=float(timeout_s))
        # Billed is billed: who paid and what it used are reported before the answer is
        # judged, so a refused answer still shows its cost (ORACLES-REVIEW 71c).
        if usage:
            _report_payer(login)
            _report_usage(usage, entry)
        _check_completion(usage, model)
    finally:
        try:
            await session.disconnect()
        except Exception:
            pass
    return getattr(getattr(message, "data", None), "content", None) or ""


async def _check_token_auth(client) -> str | None:
    """Refuse unless the runtime reports token authentication; return the login, if any.
    Runs before any session exists, so a refusal bills nothing (ORACLES-REVIEW 70)."""
    auth = await client.get_auth_status()
    auth_type = getattr(auth, "auth_type", None)
    auth_type = getattr(auth_type, "value", auth_type)
    if auth_type != "token" or not getattr(auth, "is_authenticated", False):
        raise ReviewError(
            f"the Copilot runtime reported authentication {auth_type!r} "
            f"(authenticated: {getattr(auth, 'is_authenticated', None)!r}) where an "
            "authenticated 'token' was required, so the review would not be billed to the "
            "token given. Nothing was sent."
        )
    return getattr(auth, "login", None)


def _offered_model(models, model: str):
    """The listing entry for ``model``, refusing before any session exists when the token's
    plan does not offer it (ORACLES-REVIEW 81)."""
    for entry in models or []:
        if getattr(entry, "id", None) == model:
            return entry
    offered = sorted(str(getattr(m, "id", m)) for m in models or [])
    if not offered:
        raise ReviewError(f"the token's Copilot plan offers no model here, so {model!r} cannot "
                          "run. A Copilot Free token offered none when tested; use a token "
                          "whose account or organisation has a paid Copilot plan. Nothing was "
                          "sent.")
    raise ReviewError(f"the token's Copilot plan does not offer {model!r}. Offered: "
                      f"{', '.join(offered)}. Pass one with --model, exactly as written. "
                      "Nothing was sent.")


def _wants_long_context(entry, prompt_chars: int) -> bool:
    """Whether to ask for the long-context tier: when it costs the same as the default
    tier, or when the prompt is estimated over the default prompt budget, and never when
    the model has no such tier (ORACLES-REVIEW 78)."""
    prices = getattr(getattr(entry, "billing", None), "token_prices", None)
    long_tier = getattr(prices, "long_context", None)
    if long_tier is None:
        return False
    pairs = [(getattr(prices, f, None), getattr(long_tier, f, None)) for f in _PRICE_FIELDS]
    # Equal only where the listing shows prices: two absent tables are not evidence.
    if any(a is not None for a, _ in pairs) and all(a == b for a, b in pairs):
        return True
    limits = getattr(getattr(entry, "capabilities", None), "limits", None)
    budget = (getattr(prices, "max_prompt_tokens", None)
              or getattr(limits, "max_prompt_tokens", None))
    # An unknown budget is not a reason to pay the surcharge: a prompt too long for the
    # default tier is then refused by the runtime, loudly.
    return budget is not None and prompt_chars / CHARS_PER_TOKEN > budget


async def _check_isolation(session) -> None:
    """Refuse before sending when the session has an enabled MCP server or any tool
    (ORACLES-REVIEW 72, 73)."""
    configured = await session.rpc.mcp.list_configured()
    enabled = [s.name for s in configured.servers if s.enabled]
    if enabled:
        raise ReviewError(
            f"the Copilot session has MCP servers enabled ({', '.join(enabled)}) although "
            "reqlite disables them; the runtime may have added a built-in one. Nothing was "
            "sent."
        )
    await session.rpc.tools.initialize_and_validate()
    tools = (await session.rpc.tools.get_current_metadata()).tools
    if tools is None:
        raise ReviewError("the Copilot session did not report its tools, so it cannot be "
                          "shown to have none. Nothing was sent.")
    if tools:
        names = ", ".join(str(getattr(t, "name", t)) for t in tools)
        raise ReviewError(f"the Copilot session has tools ({names}) although reqlite gives "
                          "it none. Nothing was sent.")


def _event_type(event) -> str | None:
    kind = getattr(event, "type", None)
    return getattr(kind, "value", kind)


def _check_completion(usage: list, model: str) -> None:
    """Refuse an answer that a filter stopped, that was cut off, whose finish was not
    reported, or that another model gave (ORACLES-REVIEW 74, 75)."""
    if not usage:
        raise ReviewError("the Copilot runtime did not report how the answer finished, so "
                          "it may be incomplete. Its result is discarded.")
    # Every attempt is judged alike: the runtime retries on its own, and an attempt that a
    # filter stopped or that was cut off says the same about the answer as the last one.
    for u in usage:
        if u.content_filter_triggered:
            raise ReviewError("the answer is incomplete: a content filter stopped it. Its "
                              "result is discarded.")
        answered = getattr(u, "model", None)
        if answered != model:
            raise ReviewError(f"the answer came from model {answered!r}, not the requested "
                              f"{model!r}. Its result is discarded.")
        reason = getattr(u, "finish_reason", None)
        if reason != _COMPLETE:
            raise ReviewError(f"the answer is incomplete: it finished with {reason!r}, not "
                              f"{_COMPLETE!r}. Its result is discarded.")


def _report_usage(usage: list, entry) -> None:
    """What the call used, on stderr (ORACLES-REVIEW 71b, #150): requests and premium
    requests, tokens, and credits from the runtime's own cost figure
    (``copilot_usage.total_nano_aiu``, 10^9 per credit) when it reports one. Premium
    requests come from each event's ``cost`` (experimental in SDK 2.0.4; 15 per
    ``claude-opus-5.5`` call in #145); the listing's multiplier, None when checked live,
    is only the fallback."""
    def total(field):
        return sum(getattr(u, field, None) or 0 for u in usage)

    costs = [getattr(u, "cost", None) for u in usage]
    multiplier = getattr(getattr(entry, "billing", None), "multiplier", None)
    if any(c is not None for c in costs):
        premium = sum(c or 0 for c in costs)
    else:
        premium = multiplier * len(usage) if multiplier else None
    parts = [f"{len(usage)} request{'s' if len(usage) != 1 else ''}"
             + (f" ({premium:g} premium)" if premium is not None else ""),
             f"{total('input_tokens'):,} in / {total('output_tokens'):,} out tokens"
             + (f" ({total('cache_read_tokens'):,} cached)" if total('cache_read_tokens') else "")]
    nano = [getattr(getattr(u, "copilot_usage", None), "total_nano_aiu", None) for u in usage]
    if any(n is not None for n in nano):
        parts.append(f"{sum(n or 0 for n in nano) / 1e9:.1f} credits")
    sys.stderr.write(f"reqlite: Copilot usage: {', '.join(parts)}.\n")


def _report_payer(login: str | None) -> None:
    """Who paid, on stderr: stdout carries the findings JSON (ORACLES-REVIEW 71)."""
    if login:
        payer = f"the Copilot account {login}"
    else:
        payer = ("the organisation that issued the token (an installation token, such as "
                 "GITHUB_TOKEN, reports no login)")
    sys.stderr.write(f"reqlite: Copilot review billed to {payer}.\n")
# reqlite:end SC-014
