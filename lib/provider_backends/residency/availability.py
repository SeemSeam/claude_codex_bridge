"""Capability matrix for resident workers: the Providers without a verified driver.

``BLOCKERS`` maps every such Provider to one short reason code. ``policy``
reports the code unchanged and never starts a worker for that Provider; a
Provider missing from the map is served by the ``<provider>.py`` driver beside
this file. The codes mean:

``no_stdio_rpc``            The inspected build offers no stdio machine
                            protocol: a terminal UI plus one-shot print or
                            headless runs, so a session only continues by
                            starting a new process with a resume flag.
``stdio_rpc_unverified``    No stdio machine protocol is evidenced for the
                            command CCB launches: the repo's source research
                            and backend code describe a terminal UI and
                            one-shot runs, and no build was inspected for a
                            stdio server. That is a gap in evidence, not a
                            finding that the CLI has none or is not installed.
``acp_resume_unproven``     A stdio ACP server is advertised, but native
                            ``session/load`` with history replay is not proven
                            for the inspected or documented build.
``acp_lifecycle_unproven``  ``session/load`` and replay exist in the build, but
                            the live protocol, the process lifecycle (extra
                            child processes, exit on stdin EOF) or model
                            support is not verified at runtime, so a resident
                            child cannot be owned safely yet.

Evidence is the repo's provider source research and backend code, isolated
``--help`` runs and static inspection of such builds as were at hand on the
development host. No agent was started and no ACP handshake was made.
Installation is not part of the matrix: each code states what was evidenced
for the command the Provider's launcher starts (``provider_command_defaults``,
``LAUNCHERS``), never that a CLI is absent. Cursor's driver and its protocol
tests are kept, but Cursor stays blocked until its replay and exit are proven
at runtime.
"""
from __future__ import annotations

LAUNCHERS: dict[str, str] = {
    "agy": "agy",
    "codebuddy": "codebuddy",
    "copilot": "copilot",
    "crush": "crush",
    "cursor": "agent",
    "deepseek": "deepcode",
    "droid": "droid",
    "dsh": "dsh",
    "gemini": "gemini",
    "grok": "grok",
    "kimi": "kimi",
    "kiro": "kiro-cli",
    "mimo": "mimo",
    "qoder": "qodercli",
    "qoderclicn": "qoderclicn",
    "qwen": "qwen",
    "zai": "zai",
}

# Provider -> reason code. Providers with a verified driver are absent.
BLOCKERS: dict[str, str] = {
    # Builds inspected with isolated ``--help`` and a static scan of the bundle:
    # a terminal UI and one-shot runs, no stdio server. ``agy`` has print mode
    # with ``--output-format`` only, ``crush run`` is one-shot and ``crush server``
    # speaks HTTP/TCP/unix sockets, ``zai`` has headless ``-p`` only.
    "agy": "no_stdio_rpc",
    "crush": "no_stdio_rpc",
    "zai": "no_stdio_rpc",
    # Repo evidence only (source research, backend code): a terminal UI and
    # one-shot runs, no stdio server documented. No build was inspected, so the
    # absence of a stdio protocol is not claimed.
    "codebuddy": "stdio_rpc_unverified",  # the repo backend drives a visible session
    "deepseek": "stdio_rpc_unverified",  # ``deepcode -p`` pre-fills a prompt
    "dsh": "stdio_rpc_unverified",  # documented carrier is HTTP with WebSocket downlinks
    "gemini": "stdio_rpc_unverified",
    "kimi": "stdio_rpc_unverified",  # ``--prompt`` with text or stream-json output
    "kiro": "stdio_rpc_unverified",  # ``kiro-cli chat``; no structured chat event stream found
    "mimo": "stdio_rpc_unverified",  # ``mimo run --format json``
    "qoderclicn": "stdio_rpc_unverified",  # print mode with stream-json output
    "qwen": "stdio_rpc_unverified",  # one-shot prompt mode with stream-json output
    # droid 1.31.0: ``droid exec --output-format acp`` is advertised, but only the
    # daemon router in the bundle answers ``session/load``; the exec router offers
    # ``session/resume`` without replay and it is not proven which one serves exec.
    "droid": "acp_resume_unproven",
    # copilot 1.0.124: ``copilot --acp`` is advertised; the native binary embeds
    # its program in a form that cannot be inspected, so ``session/load`` is unproven.
    "copilot": "acp_resume_unproven",
    # Upstream documents ``grok agent stdio``; no evidence of ``session/load``.
    "grok": "acp_resume_unproven",
    # qodercli 1.1.110: a hidden ``--acp`` loads and replays sessions, but it opens
    # every session in a further child process and its exit on stdin EOF is unproven.
    "qoder": "acp_lifecycle_unproven",
    # Cursor Agent 2026.07.23: ``agent acp`` loads and replays sessions in the
    # bundle. The live replay, the exit on stdin EOF and model support have no
    # runtime proof yet, so the kept driver is not selected.
    "cursor": "acp_lifecycle_unproven",
}

REASONS: dict[str, str] = {
    "no_stdio_rpc": "the inspected build has no stdio machine protocol: terminal UI and one-shot runs only",
    "stdio_rpc_unverified": "no stdio machine protocol evidenced in the repo and no build inspected for one",
    "acp_resume_unproven": "stdio ACP server advertised, native session load with history replay unproven",
    "acp_lifecycle_unproven": "session load and replay exist, live protocol, process lifecycle or model support unverified",
}


def blocker(provider: object) -> str:
    """The reason code a Provider has no worker driver, or ``""`` when it may have one."""
    return BLOCKERS.get(str(provider or "").strip().lower(), "")


__all__ = ["BLOCKERS", "LAUNCHERS", "REASONS", "blocker"]
