"""CLI uses one new, private directory per run. No implicit online fallback."""

import argparse
import sys
from pathlib import Path

from .demo import demo
from .discovery import BraveProvider
from .localio import read_local, reserve
from .models import Goal, Options, ResearchError
from .readers import HttpsReader, validate_url
from .service import Service
from .storage import Archive, encode


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ResearchError("invalid_arguments")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)


def parser():
    root = Parser(
        prog="web-research", description="Search and read pages with offline evidence recall."
    )
    cmds = root.add_subparsers(required=True, dest="cmd")
    for name, help_text in (
        ("demo", "Use synthetic examples offline"),
        ("read", "Read one public HTTPS URL"),
        ("fetch", "Return a title and Markdown body for one public URL"),
        ("search", "Search with an explicitly configured provider"),
        ("import-snapshot", "Read a local UTF-8 HTML or text file offline"),
        ("recall", "Read an archived block offline"),
    ):
        sub = cmds.add_parser(name, help=help_text)
        if name == "recall":
            sub.add_argument("--run", type=Path, required=True)
            sub.add_argument("--snapshot", required=True)
            sub.add_argument("--block", required=True)
            continue
        sub.add_argument("--out", type=Path, required=True, help="New private directory")
        if name in {"read", "search", "fetch"}:
            sub.add_argument(
                "--fetch-first",
                choices=("deepseek",),
                help="Send public URLs to DeepSeek Fetch, then use P1 and native P2",
            )
            sub.add_argument(
                "--p2-mode",
                choices=("standard", "compat"),
                help="P2 policy for cascades (default: standard). Compat permits public cross-site requests and temporary cookies.",
            )
            sub.add_argument("--fetch-key-file", type=Path, help="Local DeepSeek key file")
        if name == "demo":
            sub.add_argument("--case", choices=["release", "music"], required=True)
        elif name == "search":
            sub.add_argument("question")
            sub.add_argument("--provider", choices=["brave"], required=True)
            sub.add_argument("--locale", default="en-US")
            sub.add_argument(
                "--isolated", choices=("auto",), help="Opt in to at most two isolated reads"
            )
            sub.add_argument(
                "--recipe", action="append", default=[], help="Enable an exact reviewed template"
            )
        elif name == "fetch":
            sub.add_argument(
                "--reader",
                choices=("auto", "p1", "p2"),
                default="auto",
                help="Run the cascade or measure a single reader",
            )
            sub.add_argument("url")
            sub.set_defaults(
                cmd="read",
                mode="fetch",
                query="",
                isolated=None,
                recipe=None,
                script_url=None,
                script_sha256=None,
            )
        elif name == "read":
            sub.add_argument("url")
            sub.add_argument(
                "--mode",
                choices=("fetch", "search"),
                default="search",
                help="Markdown body or ranked keyword excerpts (default)",
            )
            sub.add_argument("--query", default="", help="Rank excerpts for this question")
            sub.add_argument(
                "--isolated",
                choices=("auto", "browser"),
                help="Opt in to networkless replay on Linux or WSL2 Ubuntu",
            )
            sub.add_argument("--script-url", help="Optional approved same-origin JS file")
            sub.add_argument("--script-sha256", help="Digest of the decoded UTF-8 script")
            sub.add_argument("--recipe", help="Reviewed read-only template bound to the exact page")
        else:
            sub.add_argument("--file", type=Path, required=True)
    return root


def _run(args):
    if args.cmd == "recall":
        block = Archive().recall(args.run, args.snapshot, args.block)
        sys.stdout.write(encode(block))
        return 0
    if args.cmd in {"read", "search"}:
        standalone = getattr(args, "reader", "auto")
        if (standalone != "auto" and args.fetch_first) or (
            args.p2_mode
            and (
                standalone == "p1"
                or not (args.fetch_first or (args.cmd == "read" and args.mode == "fetch"))
            )
        ):
            raise ResearchError("invalid_arguments")
        if args.fetch_key_file and not args.fetch_first:
            raise ResearchError("invalid_arguments")
        if args.fetch_first and (
            args.isolated
            or args.recipe
            or getattr(args, "script_url", None)
            or getattr(args, "script_sha256", None)
        ):
            raise ResearchError("invalid_arguments")
    if args.cmd == "read":
        validate_url(args.url)
        if args.mode == "fetch" and (args.query or args.isolated or args.recipe):
            raise ResearchError("invalid_arguments")
        goal = Goal(query=args.query)
        reader = HttpsReader()
        if args.script_url is not None or args.script_sha256 is not None:
            if not (args.isolated and args.script_url and args.script_sha256):
                raise ResearchError("invalid_script_pin")
        recipe = None
        if args.recipe is not None:
            from .browser.recipes import RECIPES

            if not args.isolated or args.recipe not in RECIPES:
                raise ResearchError("invalid_recipe")
            recipe = RECIPES[args.recipe]
        if args.isolated:
            from .browser.isolated import IsolatedReader, ScriptPin

            pin = ScriptPin(args.script_url, args.script_sha256) if args.script_url else None
            reader = IsolatedReader(
                args.url, goal, strategy=args.isolated, script=pin, recipe=recipe
            )
    elif args.cmd == "search":
        reader = HttpsReader()
        if args.recipe and not args.isolated:
            raise ResearchError("invalid_recipe")
        if args.isolated:
            from .browser.isolated import AdaptiveReader
            from .browser.recipes import RECIPES

            if any(name not in RECIPES for name in args.recipe):
                raise ResearchError("invalid_recipe")
            reader = AdaptiveReader(recipes=[RECIPES[name] for name in args.recipe])
    elif args.cmd == "import-snapshot":
        data = read_local(args.file)
        if args.file.suffix.lower() not in (".txt", ".html", ".htm"):
            raise ResearchError("unsupported_content")
    if args.cmd in {"read", "search"}:
        from .browser.native import NativeReader

        browser = NativeReader(compat=args.p2_mode == "compat")
    if getattr(args, "fetch_first", None):
        from .cascade import CascadeReader
        from .readers.deepseek import DeepSeekFetch

        key = (
            read_local(args.fetch_key_file, 2048).decode("utf-8-sig").strip()
            if args.fetch_key_file
            else None
        )
        reader = CascadeReader(DeepSeekFetch(key=key), p2=browser)
    elif args.cmd == "read" and args.mode == "fetch":
        from .cascade import CascadeReader

        if standalone == "p2":
            reader = browser
        elif standalone == "p1":
            reader = HttpsReader(retry_transient=False)
        else:
            reader = CascadeReader(p2=browser)
    reserve(args.out)
    if args.cmd == "demo":
        service, question, goal = demo(args.case)
        report = service.research(question, goal=goal)
    elif args.cmd == "search":
        service = Service(provider=BraveProvider(), reader=reader)
        report = service.research(args.question, options=Options(locale=args.locale))
    elif args.cmd == "read":
        service = Service(reader=reader)
        report = service.read_url(args.url, goal=goal, mode=args.mode)
    else:
        service = Service()
        mime = "text/plain" if args.file.suffix.lower() == ".txt" else "text/html"
        report = service.import_snapshot(data, content_type=mime)
    result = service.save(report, args.out, reserved=True)
    sys.stdout.write(encode(report.payload() if getattr(args, "mode", None) == "fetch" else result))
    if report.status != "complete":
        hint = " (set BRAVE_SEARCH_API_KEY)" if report.stop_reason == "missing_key" else ""
        print(report.stop_reason + hint, file=sys.stderr)
    return {"complete": 0, "partial": 2, "cancelled": 130, "failed": 1}[report.status]


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "reconfigure", None):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        return _run(parser().parse_args(argv))
    except ResearchError as exc:
        print(exc.reason, file=sys.stderr)
    except (ValueError, OSError):
        print("invalid_input_or_storage_error", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1
