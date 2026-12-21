"""CLI entrypoint for reading-framework (`reader serve`, `reader build`, `reader usage`)."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from reader import ailog
from reader.config import load_dotenv_file, resolve_workspace
from reader.pipeline import generate_book
from reader.serve import run_serve


def _cmd_serve(args: argparse.Namespace) -> int:
    ws = resolve_workspace(args.root)
    return run_serve(ws, port=args.port, base_url=args.base_url)


def _cmd_build(args: argparse.Namespace) -> int:
    ws = resolve_workspace(args.root)
    load_dotenv_file(ws.env_path, override=False)
    mark = ailog.session_mark()
    meta = generate_book(ws, args.slug)
    print(
        f"Built '{meta.get('title')}' ({meta.get('word_count', 0):,} words, "
        f"~{meta.get('reading_minutes', 0)} min read, {ailog.fmt_cost(meta.get('cost_usd'))})"
    )
    line = ailog.summary_line(ailog.session_since(mark))
    if line:
        print(line)
    return 0


def _cmd_usage(args: argparse.Namespace) -> int:
    ws = resolve_workspace(args.root)
    entries = ailog.load_log(ws.data_dir)
    if not entries:
        print("No AI calls recorded yet.")
        return 0
    s = ailog.usage_summary(entries)
    cfg = ws.load_config()
    cap = (cfg.get("vertex_ai") or {}).get("daily_cost_cap_usd")
    cap_str = f" / ${float(cap):.2f} cap" if cap else ""
    print(
        f"Today:      {s['today']['calls']} calls · "
        f"{ailog.fmt_cost(s['today']['cost'])}{cap_str} "
        f"({s['today']['input_tokens']:,} in / {s['today']['output_tokens']:,} out + "
        f"{s['today']['thinking_tokens']:,} thinking)"
    )
    print(
        f"This month: {s['this_month']['calls']} calls · {ailog.fmt_cost(s['this_month']['cost'])}"
    )
    print(
        f"All time:   {s['all_time']['calls']} calls · {ailog.fmt_cost(s['all_time']['cost'])}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reader", description="Personal historical reading framework")
    p.add_argument("--root", default=None, help="Workspace root directory (default: cwd or READER_ROOT)")
    sub = p.add_subparsers(dest="command", required=True)

    sp_serve = sub.add_parser("serve", help="Run the mobile-first web UI on 127.0.0.1")
    sp_serve.add_argument("--port", type=int, default=None, help="Localhost port (default from config.yaml: 8091)")
    sp_serve.add_argument("--base-url", default=None, help="Public tailnet base URL override")
    sp_serve.set_defaults(func=_cmd_serve)

    sp_build = sub.add_parser("build", help="Generate or resume a mini-book from CLI")
    sp_build.add_argument("slug", help="Book slug under data/books/")
    sp_build.set_defaults(func=_cmd_build)

    sp_usage = sub.add_parser("usage", help="Show Gemini Helium token and cost totals")
    sp_usage.set_defaults(func=_cmd_usage)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
