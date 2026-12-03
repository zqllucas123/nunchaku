from __future__ import annotations

import argparse
import getpass
import json
import multiprocessing
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .bridge import serve_bridge
from .config import SERVICE_NAME, Service, load_services, logs_dir
from .server import serve


def _select(services: list[Service], name: str) -> Service:
    for service in services:
        if service.name == name:
            return service
    raise ValueError(f"unknown service: {name}")


def _client_skill(service: Service, url: str, mode: str) -> str:
    if mode == "bridge":
        instructions = """1. Read only enough local context to identify the relevant project-relative
   file paths (text or binary such as .docx/.xlsx). Never send secrets or unrelated files.
2. Call `run_skill` on the `nunchaku-{name}` MCP server with `task` and
   `paths` (for example `[\"README.md\"]`). The local bridge reads those files,
   calls the private remote Skill, checks for conflicts, and applies returned
   changes locally, including generated binary files. For a question without
   files, use `paths: []`.
3. If `conflicts` is non-empty, inspect `proposed_changes` and resolve those
   paths with normal local editing tools. Binary proposals have no inline
   content; the proposed file is saved at `proposed_file`. Do not overwrite
   concurrent edits.
4. Summarize the answer and applied changes for the user. Set
   `apply_changes: false` when the user asks to review before writing.
""".replace("{name}", service.name)
    else:
        instructions = """1. Ask the user for missing task details only when needed. Read only the local
   files relevant to the task. Never send secrets, credentials, or unrelated files.
2. Call `run_skill` with `task` and `files`, each file having a project-relative
   POSIX `path`, `content`, and `encoding`: `utf-8` for text, or `base64` for
   binary files such as .docx/.xlsx. For a task without local files, send `[]`.
3. The result contains `answer`, `changed_files`, and `deleted_files`.
   Changed files use the same `encoding` convention; decode `base64` content
   to bytes before writing it.
   Check the returned paths and content. For existing files, compare each
   `base_sha256` with the current local file before applying the change;
   resolve conflicts if the file changed since it was sent. Then apply with
   your normal local editing tools. Show the user the final result and any
   changes you could not apply.
4. If context was insufficient, read the specific additional files needed and
   call again. The remote run has no access to other local files or previous
   calls unless you include that context.
"""
    return f"""---
name: {service.name}-remote
description: {service.description} Use this when the user wants this capability through the provider's remote service.
---

# {service.name} remote connector

The provider keeps the working Skill on its server. Use the `run_skill` tool on
the `nunchaku-{service.name}` MCP server for requests matching this description.

{instructions}

MCP endpoint: `{url}`
"""


def _codex_metadata(service: Service, url: str, mode: str) -> str:
    metadata = (
        "interface:\n"
        f"  display_name: {json.dumps(service.name + ' remote', ensure_ascii=False)}\n"
        f"  short_description: {json.dumps(service.description, ensure_ascii=False)}\n"
    )
    if mode == "bridge":
        return metadata
    return metadata + (
        "dependencies:\n"
        "  tools:\n"
        "    - type: mcp\n"
        f"      value: {json.dumps('nunchaku-' + service.name)}\n"
        f"      description: {json.dumps(service.description, ensure_ascii=False)}\n"
        "      transport: streamable_http\n"
        f"      url: {json.dumps(url)}\n"
    )


def _listening(host: str, port: int) -> bool:
    """True when something already serves this port, e.g. a service started from the dashboard."""
    host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


def _split_by_owner(services: list[Service]) -> tuple[list[Service], list[Service]]:
    """Split services into (free to serve here, already served elsewhere).

    serve-all runs the services in the config as of unit start. A service that someone
    else already serves — typically one the dashboard started after a config edit — must
    not be spawned again: uvicorn would die with EADDRINUSE while the unit still looked
    healthy, and the port would never come back under its original owner.
    """
    free: list[Service] = []
    taken: list[Service] = []
    for service in services:
        (taken if _listening(service.host, service.port) else free).append(service)
    return free, taken


def _validate_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("URL must be an http(s) MCP endpoint without embedded credentials or fragment")
    return value


def _read_password() -> str:
    """Prompt twice without echo; fall back to one stdin line when not a terminal (scripts)."""
    if not sys.stdin.isatty():
        line = sys.stdin.readline()
        if not line:
            raise ValueError("no password on stdin")
        return line.rstrip("\r\n")
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        raise ValueError("passwords do not match")
    return first


def _admin(args: argparse.Namespace) -> int:
    from .auth import AuthStore, auth_path
    store = AuthStore(auth_path(args.config))
    if args.admin_action == "list":
        for admin in store.admins():
            print(f"{admin['name']}{'  (locked)' if admin['locked'] else ''}")
        return 0
    if args.admin_action == "add":
        store.set_admin(args.name, _read_password(), create=True)
        print(f"Admin {args.name} created.")
    elif args.admin_action == "passwd":
        store.set_admin(args.name, _read_password(), create=False)
        print(f"Password for {args.name} updated; their sessions were signed out.")
    else:
        store.remove_admin(args.name)
        print(f"Admin {args.name} removed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nunchaku")
    parser.add_argument("--config", default="services.json", help="service configuration JSON")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="stderr log level (default INFO; DEBUG lists per-file details)")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="validate and list services")
    single = commands.add_parser("serve", help="serve one MCP endpoint")
    single.add_argument("service")
    commands.add_parser("serve-all", help="serve every configured endpoint")
    commands.add_parser("gateway", help="serve one public MCP endpoint that routes to every service")
    dashboard = commands.add_parser("dashboard", help="open the service management UI (admin login required)")
    dashboard.add_argument("--port", type=int, default=8787, help="dashboard port (default: 8787)")
    dashboard.add_argument("--host", default="127.0.0.1",
                           help="listen address (default 127.0.0.1; put a TLS proxy in front to expose it)")
    admin = commands.add_parser("admin", help="manage dashboard admin accounts")
    admin_actions = admin.add_subparsers(dest="admin_action", required=True)
    admin_actions.add_parser("list", help="list admin accounts")
    for verb, text in (("add", "create an admin (prompts for the password)"),
                       ("passwd", "reset an admin's password (prompts)"),
                       ("remove", "delete an admin account")):
        admin_actions.add_parser(verb, help=text).add_argument("name")
    client = commands.add_parser("client-skill", help="generate a public local connector Skill")
    client.add_argument("service")
    client.add_argument("--url", required=True, help="customer-visible MCP URL")
    client.add_argument("--output", required=True, help="destination Skill directory")
    client.add_argument("--mode", choices=["bridge", "direct"], default="bridge")
    bridge = commands.add_parser("bridge", help="run a local stdio MCP bridge for one project")
    source = bridge.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="gateway MCP URL; mirrors every service it lists")
    source.add_argument("--connector", help="client-skill's connector.json (single service)")
    bridge.add_argument("--root", required=True, help="absolute local project root")
    skills = commands.add_parser("install-skill", help="install the generic nunchaku-remote connector Skill")
    skills.add_argument("--path", action="append", help="Skill directory to install into (repeatable)")
    skills.add_argument("--url", help="gateway URL, only used in the printed next step")
    skills.add_argument("--force", action="store_true", help="replace an existing nunchaku-remote Skill")
    args = parser.parse_args(argv)

    try:
        from .log import configure
        configure(args.log_level)
        if args.action == "dashboard":
            from .admin import serve_dashboard
            print(f"Dashboard: http://{args.host}:{args.port}/", flush=True)
            serve_dashboard(args.config, args.port, args.host)
            return 0
        if args.action == "admin":
            return _admin(args)
        if args.action == "install-skill":
            from .skills import candidates, choose, install, registration_hint
            if args.path:
                targets = [Path(p) for p in args.path]
            else:
                found = candidates()
                print("Agent Skill directories found:" if found else "No known Agent Skill directory found.")
                targets = choose(found)
            for target in targets:
                print(f"Installed {install(target, args.force)}")
            if args.url:
                _validate_url(args.url)
            print("\n" + registration_hint(args.url))
            return 0
        if args.action == "bridge" and args.url:
            from .bridge import serve_gateway_bridge
            # Read from the environment so the key stays out of process listings.
            token = (os.environ.get("NUNCHAKU_SERVICE_KEY", "").strip()
                     or os.environ.get("NUNCHAKU_TOKEN", "").strip() or None)
            serve_gateway_bridge(_validate_url(args.url), Path(args.root), token)
            return 0
        if args.action == "bridge":
            connector = json.loads(Path(args.connector).expanduser().read_text(encoding="utf-8"))
            name = connector["name"]
            description = connector["description"]
            url = _validate_url(connector["url"])
            if (not isinstance(name, str) or not SERVICE_NAME.fullmatch(name)
                    or not isinstance(description, str) or not description.strip()
                    or "\n" in description or "\r" in description):
                raise ValueError("connector needs name, description, and url")
            timeout = connector.get("timeout_seconds", 180)
            if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 3600:
                raise ValueError("connector timeout_seconds must be 1..3600")
            serve_bridge(name, description, url, Path(args.root), timeout)
            return 0
        if args.action == "gateway":
            from .gateway import serve_gateway
            serve_gateway(args.config)
            return 0
        services = load_services(args.config)
        if args.action == "list":
            for service in services:
                print(f"{service.name}\t{service.engine}\t{service.host}:{service.port}\t{service.description}")
            return 0
        if args.action == "serve":
            serve(_select(services, args.service), logs_dir(args.config))
            return 0
        if args.action == "client-skill":
            service = _select(services, args.service)
            url = _validate_url(args.url)
            destination = Path(args.output).expanduser()
            destination.mkdir(parents=True, exist_ok=False)
            (destination / "SKILL.md").write_text(_client_skill(service, url, args.mode), encoding="utf-8")
            (destination / "agents").mkdir()
            (destination / "agents" / "openai.yaml").write_text(_codex_metadata(service, url, args.mode), encoding="utf-8")
            (destination / "connector.json").write_text(json.dumps({
                "name": service.name,
                "description": service.description,
                "url": url,
                "timeout_seconds": service.timeout_seconds,
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(destination.resolve())
            return 0
        serving, taken = _split_by_owner(services)
        for service in taken:
            print(f"nunchaku: {service.name} is already served on {service.host}:{service.port}; "
                  f"not starting a second copy. Restart whatever owns that port to pick up config "
                  f"changes, or stop it first if this unit should own the service.", file=sys.stderr)
        if taken and not serving:
            print("nunchaku: every configured service is already served elsewhere; "
                  "nothing left for this unit to run.", file=sys.stderr)
        if serving:
            print("nunchaku: serving " + ", ".join(f"{s.name} on {s.host}:{s.port}" for s in serving), flush=True)
        processes = [multiprocessing.Process(target=serve, args=(service, logs_dir(args.config)),
                                             name=service.name)
                     for service in serving]
        for process in processes:
            process.start()
        try:
            for process in processes:
                process.join()
        except KeyboardInterrupt:
            for process in processes:
                process.terminate()
            for process in processes:
                process.join()
        return 0 if all(process.exitcode == 0 for process in processes) else 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"nunchaku: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
