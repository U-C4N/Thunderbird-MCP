"""Command line entry point.

`tbmcp` with no arguments serves MCP over stdio, because that is how an MCP client
spawns it. Everything else is a subcommand.

Nothing here may write to stdout before the transport takes over — a stray byte
looks like a protocol violation to the client. Logging goes to stderr, always.
"""

from __future__ import annotations

import argparse
import asyncio
import configparser
import json
import logging
import os
import sys
import textwrap
import time
from collections.abc import Sequence

from .bootstrap import VERSION
from .config import ALL_TOOLSETS, Settings, parse_toolsets
from .handshake import describe_handshake

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        stream=sys.stderr,
        format=LOG_FORMAT,
    )
    # websockets logs every frame at DEBUG; that is never what we want.
    logging.getLogger("websockets").setLevel(logging.WARNING)


def _attach_log_file(path) -> None:
    """Also write the log to `path`, so the daemon's side of a failure survives.

    The daemon is spawned detached with all three streams on DEVNULL, which meant
    everything it logged — a handshake that never completed, a stand-down, the
    reason it exited — was discarded as it was written, and the only account of a
    broken bridge was whatever the add-on managed to leave in the profile.

    Called after `_configure_logging`, which sets the root level: a handler added
    first would also stop `basicConfig` configuring stderr at all.
    """
    from logging.handlers import RotatingFileHandler

    from . import ipc

    try:
        handler = RotatingFileHandler(path, maxBytes=512_000, backupCount=2, encoding="utf-8")
    except OSError as exc:
        # A log we cannot open is not a reason to refuse to run.
        logging.getLogger("tbmcp").warning("cannot write the daemon log %s: %s", path, exc)
        return
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(handler)
    ipc._restrict_permissions(path)


def _settings_from_args(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    toolsets = parse_toolsets(args.toolsets) if getattr(args, "toolsets", None) else None
    return settings.merged_with(
        toolsets=toolsets,
        read_only=True if getattr(args, "read_only", False) else None,
        yolo=True if getattr(args, "yolo", False) else None,
        unsafe_prefs=True if getattr(args, "unsafe_prefs", False) else None,
        send_mode="send" if getattr(args, "send", False) else None,
        profile=getattr(args, "profile", None),
        default_timeout=getattr(args, "timeout", None),
    )


# ------------------------------------------------------------------- subcommands


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import build_server

    settings = _settings_from_args(args)
    mcp = build_server(settings)
    if args.http:
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path=args.path,
        )
    else:
        mcp.run(transport="stdio")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    from .daemon import run_daemon
    from .ipc import daemon_log_path

    _attach_log_file(daemon_log_path())
    return asyncio.run(run_daemon(args.profile, idle_timeout=args.idle_timeout, force=args.force))


def cmd_install_addon(args: argparse.Namespace) -> int:
    from . import addon_install
    from .profile import find_profile

    profile = find_profile(args.profile)
    if args.manual:
        _package, text = addon_install.manual_instructions()
        print(text)
        return 0

    if not args.yes:
        print(
            "This will close Thunderbird, install the bridge add-on through "
            "Thunderbird's own automation channel, and start it again.\n"
            "Nothing is sent anywhere and no mail is touched.\n"
            "Use --manual to get the package and install it by hand instead.",
            file=sys.stderr,
        )
        answer = input("Proceed? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Cancelled. `tbmcp install-addon --manual` builds the XPI only.")
            return 1

    outcome = addon_install.install_automatic(profile, restart_after=not args.no_restart)
    print(outcome.message)
    if not outcome.ok:
        _package, text = addon_install.manual_instructions(outcome.xpi)
        print("\nAutomatic install did not work. Do it by hand:\n", file=sys.stderr)
        print(text, file=sys.stderr)
        return 1
    return 0


def _doctor_ok(report: dict) -> bool:
    """Whether `doctor` actually established a working chain — not just ran.

    Both the direct daemon status *and* the `tb_status` tool call (routed through the
    real MCP tool-calling machinery, the same path a client uses) have to say
    `connected`. Checking only one would let the other silently regress unnoticed.

    Exception: when the `admin` toolset was deselected, `tb_status` was never
    registered at all — `report["tbStatusCall"]` then carries `skipped`, not
    `connected` or `error`. That is a supported configuration, not a broken chain,
    so it must not sink `ok` the way a genuine dispatch failure would.
    """
    bridge_state = report.get("bridge")
    tool_call = report.get("tbStatusCall")
    bridge_ok = isinstance(bridge_state, dict) and bool(bridge_state.get("connected"))
    if isinstance(tool_call, dict) and tool_call.get("skipped"):
        return bridge_ok
    tool_ok = isinstance(tool_call, dict) and bool(tool_call.get("connected"))
    return bridge_ok and tool_ok


def _addon_version_check(report: dict) -> dict:
    """The add-on Thunderbird is running, against the one this package ships.

    Three sources: what the live session announced, what the add-on wrote into the
    profile at startup, and the manifest in this source tree. A connected older
    add-on is still a working chain — `_doctor_ok` deliberately ignores this — but
    it is the first thing to fix when anything else is wrong, because every other
    remedy assumes the two halves came out of the same package.
    """
    status = report.get("addonStatus")
    installed = None
    if isinstance(status, dict) and not status.get("error"):
        installed = status.get("addonVersion")
    live = ((report.get("bridge") or {}).get("thunderbird") or {}).get("addonVersion")
    source = (report.get("addon") or {}).get("addonVersion")
    running = live or installed
    return {
        "installed": installed,
        "live": live,
        "source": source,
        "mismatch": bool(source and running and running != source),
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import addon_install
    from .bridge import Bridge, set_shared_bridge
    from .doctor import diagnose
    from .ipc import DaemonInfo, daemon_log_path
    from .profile import ProfileSnapshot, find_profile, list_profiles
    from .server import build_server

    settings = _settings_from_args(args)
    report: dict[str, object] = {"python": sys.version.split()[0], "executable": sys.executable}

    try:
        profiles = list_profiles()
        profile = find_profile(settings.profile)
    except (configparser.Error, OSError, ValueError):
        profiles = []
        profile = None
        report["profileError"] = "The Thunderbird profile list is unreadable."
    report["profilesFound"] = [
        {"name": p.name, "path": str(p.path), "default": p.is_default} for p in profiles
    ]
    report["profileSelected"] = str(profile.path) if profile else None
    if profile:
        try:
            snapshot = ProfileSnapshot.load(profile)
            report["accountsOnDisk"] = len(snapshot.accounts())
            report["outgoingServersOnDisk"] = len(snapshot.outgoing_servers())
        except (OSError, TypeError, ValueError):
            report["accountsOnDisk"] = None
        report["glodaDatabase"] = profile.gloda_db.is_file()
        report["bridgeFile"] = profile.bridge_file.is_file()
        # Written by the add-on at startup. Its absence, when the add-on is installed
        # and active, means the privileged half did not load.
        if profile.addon_status_file.is_file():
            try:
                report["addonStatus"] = json.loads(
                    profile.addon_status_file.read_text(encoding="utf-8")
                )
                if not isinstance(report["addonStatus"], dict):
                    raise ValueError("Invalid startup report")
            except (OSError, ValueError) as exc:
                report["addonStatus"] = {"error": str(exc)}
        else:
            report["addonStatus"] = None

    report["addon"] = addon_install.summary()

    async def probe() -> None:
        bridge = Bridge(profile_hint=settings.profile, autostart=not args.no_start)
        try:
            # The add-on dials out, so give it a moment: on a cold start the daemon
            # has only just written the pairing file it is polling for.
            report["bridge"] = await bridge.require_thunderbird(wait=args.wait)
        except Exception as exc:
            try:
                report["bridge"] = await bridge.status()
            except Exception:
                report["bridge"] = {"error": str(exc)}

        # `report["bridge"]` above talks to the daemon directly. This instead goes
        # through `MCPServer.call_tool`, the exact dispatch a real client triggers —
        # tool lookup, annotations, the `Context` object — so `doctor` (and the
        # bootstrap `verify` step that shells out to it) proves the whole chain
        # answers, not merely that `Bridge.status()` can format a reply. Reuses the
        # connection already established above; does not spawn a second daemon.
        set_shared_bridge(bridge)
        try:
            mcp = build_server(settings, bridge=bridge)
            if "admin" not in settings.toolsets:
                # tb_status lives in the admin toolset. Calling it anyway would just
                # raise `ToolError: Unknown tool: tb_status` — indistinguishable, to a
                # naive check, from the tool genuinely failing. Record the real reason
                # instead of dispatching a call we already know cannot succeed.
                report["tbStatusCall"] = {
                    "skipped": "admin toolset not selected; tb_status is not registered"
                }
            else:
                result = await mcp.call_tool("tb_status", {})
                report["tbStatusCall"] = result.structured_content
        except Exception as exc:
            report["tbStatusCall"] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            set_shared_bridge(None)
            try:
                report["health"] = await diagnose(
                    bridge,
                    profile,
                    report["bridge"],
                    startup=report.get("addonStatus"),
                    tool_call=report.get("tbStatusCall") or {},
                )
            finally:
                await bridge.close()

    asyncio.run(probe())

    # Read the advertisement only now: the probe may have started the daemon it
    # then connected to, and reading before it printed "daemon: not running"
    # directly above "connected: True" on every first run.
    info = DaemonInfo.load()
    report["daemon"] = (
        {"running": True, "pid": info.pid, "port": info.port} if info else {"running": False}
    )
    # The daemon is spawned detached onto DEVNULL, so this file is the only place
    # its side of a failure survives.
    report["daemon"]["logFile"] = str(daemon_log_path())

    # Both derived from what is already in the report, once the probe has filled in
    # the live half: which add-on is actually running, and the add-on's own account
    # of its connection attempts.
    report["addonVersions"] = _addon_version_check(report)
    status_report = report.get("addonStatus")
    if isinstance(status_report, dict) and isinstance(status_report.get("transport"), dict):
        report["addonTransport"] = status_report["transport"]

    report["toolsets"] = {
        "selected": list(settings.toolsets),
        "available": list(ALL_TOOLSETS),
        "readOnly": settings.read_only,
        "sendMode": settings.send_mode,
    }

    ok = _doctor_ok(report)
    report["ok"] = ok

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0 if ok else 1

    _print_doctor(report)
    return 0 if ok else 1


def _handshake_line(summary: dict | None) -> str:
    """The Bridge section's account of what the add-on's connections did.

    "Nothing has dialled in" and "it has dialled in three times and failed every
    time" are opposite problems that used to print identically.
    """
    attempts = int((summary or {}).get("attempts") or 0)
    if not summary or not attempts:
        return "none since the daemon started"
    parts = [f"{attempts} attempt{'' if attempts == 1 else 's'}"]
    outcome = summary.get("lastOutcome")
    if outcome:
        at = summary.get("lastAttemptAt")
        ago = f" {time.time() - at:.0f} s ago" if isinstance(at, int | float) else ""
        parts.append(f"last {outcome}{ago}")
    agent = summary.get("lastUserAgent")
    return "; ".join(parts) + (f" ({agent})" if agent else "")


def _transport_line(transport: dict) -> str:
    """The add-on's own side of the same story, from the file it writes at startup."""
    parts = [str(transport.get("state") or "unknown")]
    failures = transport.get("consecutiveFailures")
    if failures is not None:
        parts.append(f"{failures} failed attempt{'' if failures == 1 else 's'}")
    if transport.get("lastCloseCode") is not None:
        parts.append(f"last close {transport['lastCloseCode']} at {transport.get('lastCloseAt')}")
    return "; ".join(parts)


def _print_doctor(report: dict) -> None:
    def line(label: str, value: object) -> None:
        print(f"  {label:<26} {value}")

    def paragraph(text: str) -> None:
        """One wrapped bullet, for a diagnosis too long to fit on a line."""
        wrapped = textwrap.wrap(text, 76) or [text]
        print(f"  * {wrapped[0]}")
        for extra in wrapped[1:]:
            print(f"    {extra}")

    print(f"Thunderbird Doctor {VERSION}\n")
    health = report["health"]
    for check in health["checks"]:
        target = f" ({check['target']})" if check.get("target") else ""
        line(f"[{check['status'].upper()}] {check['code']}", check["message"] + target)
        if check["impact"]:
            paragraph(check["impact"] + " " + check["action"])
    print("\nSummary  " + "  ".join(f"{v} {k}" for k, v in health["summary"].items()))
    print()
    print("Python")
    line("version", report["python"])
    line("interpreter", report["executable"])

    print("\nThunderbird")
    addon = report.get("addon") or {}
    line("executable", addon.get("thunderbirdExe") or "NOT FOUND")
    line("running", addon.get("thunderbirdRunning"))
    line("add-on version (source)", addon.get("addonVersion"))
    versions = report.get("addonVersions") or {}
    line("add-on version (installed)", versions.get("installed") or "unknown")
    line("profile", report.get("profileSelected") or "NOT FOUND")
    if report.get("profileError"):
        paragraph(report["profileError"])
    if report.get("accountsOnDisk") is not None:
        line("accounts (from prefs.js)", report["accountsOnDisk"])
        line("outgoing servers", report["outgoingServersOnDisk"])
        line("global index db", report.get("glodaDatabase"))

    status = report.get("addonStatus")
    if status is None:
        line("add-on startup report", "MISSING")
    elif isinstance(status, dict) and status.get("error"):
        line("add-on startup report", f"unreadable: {status['error']}")
    else:
        capabilities = (status or {}).get("capabilities") or {}
        loaded = (capabilities.get("privilegedModules") or {}).get("loaded") or []
        line("add-on startup report", status.get("writtenAt"))
        line("privileged modules", f"{len(loaded)} loaded" if loaded else "none")
        line("bridge methods", status.get("methodCount"))

    print("\nBridge")
    daemon = report.get("daemon") or {}
    line("daemon", f"pid {daemon.get('pid')}" if daemon.get("running") else "not running")
    line("daemon log", daemon.get("logFile") or "unknown")
    bridge = report.get("bridge") or {}
    if bridge.get("error"):
        line("status", f"ERROR: {bridge['error']}")
    else:
        line("connected", bridge.get("connected"))
        tb = bridge.get("thunderbird") or {}
        if tb:
            line("add-on version (live)", tb.get("addonVersion"))
            line("privileged half", tb.get("experiment"))
            app = tb.get("app") or {}
            line("app", f"{app.get('name')} {app.get('version')}")
    line("add-on handshakes", _handshake_line(bridge.get("handshake")))
    operations = bridge.get("operationJournal") or {}
    if operations:
        line("operation history", f"local, {operations.get('retentionDays', 7)} days")
        line("operations active", operations.get("busy"))
        line("writes awaiting recovery", operations.get("writeBlocked"))
        if operations.get("counts"):
            line("operation states", operations["counts"])
        if not operations.get("available", True):
            line("operation history error", (operations.get("error") or {}).get("message"))
    capabilities = ((bridge.get("thunderbird") or {}).get("capabilities") or {}).get("features", {})
    if bridge.get("connected"):
        line("operation support", capabilities.get("operationsV1", False))
        editor_support = capabilities.get("draftEditNative", False)
        line(
            "native draft support", "not yet verified" if editor_support is None else editor_support
        )
        line("batch undo support", capabilities.get("batchUndoV1", False))
        line("stable search pages", capabilities.get("snapshotSearchV1", False))
        line("follow-up support", capabilities.get("followupsV1", False))
        line("attachment export support", capabilities.get("attachmentExportV1", False))
    transport = report.get("addonTransport")
    if transport:
        line("add-on transport", _transport_line(transport))

    tool_call = report.get("tbStatusCall") or {}
    if tool_call.get("skipped"):
        line("tb_status tool call", f"not checked: {tool_call['skipped']}")
    elif tool_call.get("error"):
        line("tb_status tool call", f"ERROR: {tool_call['error']}")
    else:
        line("tb_status tool call", "connected" if tool_call.get("connected") else "not connected")

    print("\nTools")
    tools = report.get("toolsets") or {}
    line("toolsets", ",".join(tools.get("selected", [])))
    line("read-only", tools.get("readOnly"))
    line("send mode", tools.get("sendMode"))

    if bridge.get("connected") and versions.get("mismatch"):
        seen = versions.get("live") or versions.get("installed")
        print(f"\nWarning: installed add-on is {seen}, source is {versions.get('source')} — run")
        print("         `tbmcp install-addon` and restart Thunderbird to update it.")

    if not bridge.get("connected"):
        print("\nNot connected. In order, check:")
        # A stale add-on is worth saying whatever else is wrong — including when
        # Thunderbird is closed, or the user starts it and is back here in a minute.
        if versions.get("mismatch"):
            seen = versions.get("live") or versions.get("installed")
            print(f"  * The installed add-on is {seen}, source is {versions.get('source')}.")
            print("    Run `tbmcp install-addon` and restart Thunderbird.")
        if not addon.get("thunderbirdRunning"):
            print("  * Thunderbird is not running — start it.")
        else:
            failures = describe_handshake(bridge.get("handshake"))
            if failures:
                # It has dialled in, repeatedly. Anything below would be a guess that
                # the record already contradicts.
                paragraph(failures)
            elif report.get("addonStatus") is None:
                print("  * The add-on never wrote its startup report, so either it is not")
                print("    installed or its privileged half failed to load.")
                print("    Install or reinstall it:  tbmcp install-addon")
            elif not (bridge.get("thunderbird") or {}):
                print("  * The add-on started but has not dialled in yet. It polls for the")
                print("    pairing file about once a second; try again in a moment.")
            elif not (bridge.get("thunderbird") or {}).get("experiment"):
                print("  * The privileged half did not load; settings tools will fail.")
                print("    Reinstall:  tbmcp install-addon")


def cmd_setup(args: argparse.Namespace) -> int:
    from .clients import run_setup

    return run_setup(
        clients=args.client,
        scope=args.scope,
        dry_run=args.dry_run,
        print_only=args.print_config,
        settings=_settings_from_args(args),
    )


def cmd_detect_clients(args: argparse.Namespace) -> int:
    """A machine-readable list of installed clients — for `bootstrap` to shell out to.

    `bootstrap.py` may not import from this package at all, so it cannot call
    `clients.installed_clients()` directly; it spawns the venv's interpreter and
    reads this command's stdout instead. Plain `print(json.dumps(...))` keeps that
    parse trivial.
    """
    from .clients import installed_clients

    print(json.dumps(installed_clients()))
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    """List the tools that would be registered — useful when writing allowlists."""
    from .server import build_server

    settings = _settings_from_args(args)
    mcp = build_server(settings)

    async def dump() -> list[dict]:
        listed = await mcp.list_tools()
        return [
            {
                "name": tool.name,
                "title": getattr(tool, "title", None),
                "readOnly": bool(
                    tool.annotations and getattr(tool.annotations, "read_only_hint", False)
                ),
                "destructive": bool(
                    tool.annotations and getattr(tool.annotations, "destructive_hint", False)
                ),
            }
            for tool in listed
        ]

    rows = asyncio.run(dump())
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        marker = "r" if row["readOnly"] else ("!" if row["destructive"] else "w")
        print(f"  [{marker}] {row['name']:<34} {row['title'] or ''}")
    print(f"\n{len(rows)} tools from toolsets: {','.join(settings.toolsets)}")
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    from .bootstrap import main as bootstrap_main

    forwarded: list[str] = []
    for flag in ("python", "venv", "clients", "toolsets", "source"):
        value = getattr(args, flag, None)
        if value:
            forwarded += [f"--{flag}", str(value)]
    for flag in ("skip_addon", "dry_run", "json"):
        if getattr(args, flag, False):
            forwarded.append("--" + flag.replace("_", "-"))
    return bootstrap_main(forwarded)


# ------------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tbmcp",
        description="MCP server for Thunderbird. With no subcommand, serves over stdio.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging on stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    subparsers = parser.add_subparsers(dest="command")

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--profile", help="Thunderbird profile name or directory")
        sub.add_argument(
            "--toolsets",
            help=f"comma separated: {','.join(ALL_TOOLSETS)}, all, or +extra (default: lean set)",
        )
        sub.add_argument("--read-only", action="store_true", help="register no mutating tools")
        sub.add_argument(
            "--yolo", action="store_true", help="skip every confirmation gate (dangerous)"
        )
        sub.add_argument(
            "--unsafe-prefs",
            action="store_true",
            help="allow preference writes outside the reviewed allowlist",
        )
        sub.add_argument(
            "--send",
            action="store_true",
            help="let mail_send actually send instead of drafting by default",
        )
        sub.add_argument("--timeout", type=float, help="per-call timeout in seconds (default 30)")

    serve = subparsers.add_parser("serve", help="run the MCP server (default)")
    add_common(serve)
    serve.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--path", default="/mcp")
    serve.set_defaults(func=cmd_serve)

    daemon = subparsers.add_parser("daemon", help="run the broker that Thunderbird connects to")
    daemon.add_argument("--profile")
    daemon.add_argument(
        "--idle-timeout",
        type=float,
        default=900.0,
        help="exit after this many seconds with no MCP clients (0 disables)",
    )
    daemon.add_argument(
        "--force",
        action="store_true",
        help="gracefully replace an idle daemon; active or unresolved writes block replacement",
    )
    daemon.set_defaults(func=cmd_daemon)

    install = subparsers.add_parser("install-addon", help="build and install the bridge add-on")
    install.add_argument("--profile")
    install.add_argument("--manual", action="store_true", help="only build it and print the steps")
    install.add_argument("--yes", "-y", action="store_true", help="do not ask before restarting")
    install.add_argument(
        "--no-restart", action="store_true", help="leave Thunderbird closed afterwards"
    )
    install.set_defaults(func=cmd_install_addon)

    doctor = subparsers.add_parser("doctor", help="diagnose the whole chain")
    add_common(doctor)
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--no-start", action="store_true", help="do not start the daemon")
    doctor.add_argument(
        "--wait",
        type=float,
        default=25.0,
        help="seconds to wait for the add-on to connect (default 25)",
    )
    doctor.set_defaults(func=cmd_doctor)

    setup = subparsers.add_parser("setup", help="register this server with an MCP client")
    add_common(setup)
    setup.add_argument(
        "client",
        nargs="*",
        default=["claude-code", "codex"],
        help="claude-code, codex, claude-desktop, cursor, vscode, gemini, zed, all",
    )
    setup.add_argument("--scope", choices=["user", "project"], default="user")
    setup.add_argument("--dry-run", action="store_true")
    setup.add_argument(
        "--print-config", action="store_true", help="print the blocks, write nothing"
    )
    setup.set_defaults(func=cmd_setup)

    detect = subparsers.add_parser(
        "detect-clients", help="list installed MCP clients on this machine, as JSON"
    )
    detect.set_defaults(func=cmd_detect_clients)

    tools = subparsers.add_parser("tools", help="list the tools that would be registered")
    add_common(tools)
    tools.add_argument("--json", action="store_true")
    tools.set_defaults(func=cmd_tools)

    boot = subparsers.add_parser("bootstrap", help="install, repair, register, verify")
    boot.add_argument("--python")
    boot.add_argument("--venv")
    boot.add_argument("--clients", help="comma separated; default: auto-detect installed clients")
    boot.add_argument("--toolsets")
    boot.add_argument("--source")
    boot.add_argument("--skip-addon", action="store_true")
    boot.add_argument("--dry-run", action="store_true")
    boot.add_argument("--json", action="store_true")
    boot.set_defaults(func=cmd_bootstrap)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # Bare `tbmcp` is how an MCP client launches us.
    if not argv or (
        argv[0].startswith("-") and argv[0] not in ("-h", "--help", "-v", "--verbose", "--version")
    ):
        argv = ["serve", *argv]
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["serve", *argv])

    _configure_logging(getattr(args, "verbose", False) or os.environ.get("TBMCP_DEBUG") == "1")
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logging.getLogger("tbmcp").error("%s", exc)
        if getattr(args, "verbose", False):
            raise
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
