# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Time how long kirak CLI calls take to start and finish, each in a fresh process.

    python scripts/bench_cli_startup.py --kirak venv/bin/kirak --project DIR [--runs 5]
        [--concurrency 8] [--json]

Studio runs the kirak CLI as a subprocess for every validate and catalog call, and each
call spends seconds on imports. This measures that cost: run it before and after an import
change and compare the numbers.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

DEFAULT_RUNS = 5
# kirak exits 1 when validation finds problems; that is a normal result here.
NORMAL_EXIT_CODES = (0, 1)
CONCURRENT_ARGS = ["validate", "manifest"]


def default_python(kirak: Path) -> Path:
    name = "python.exe" if kirak.suffix.lower() == ".exe" else "python"
    return kirak.with_name(name)


def commands(kirak: str, python: str, project: str) -> Dict[str, List[str]]:
    dir_args = ["--dir", project, "--json"]
    return {
        "python -c pass": [python, "-c", "pass"],
        "python -c 'import kirak'": [python, "-c", "import kirak"],
        "validate manifest": [kirak, "validate", "manifest", *dir_args],
        "validate integrations": [kirak, "validate", "integrations", *dir_args],
        "validate": [kirak, "validate", *dir_args],
        "catalog": [kirak, "catalog", "--json"],
        "catalog --dir": [kirak, "catalog", *dir_args],
        "env --dir": [kirak, "env", *dir_args],
    }


def run_once(argv: List[str]) -> Dict[str, float]:
    start = time.perf_counter()
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    code = proc.wait()
    return {"seconds": time.perf_counter() - start, "exit": code}


def summarize(results: List[Dict[str, float]]) -> Dict[str, object]:
    seconds = [result["seconds"] for result in results]
    odd_exits = sorted({result["exit"] for result in results if result["exit"] not in NORMAL_EXIT_CODES})
    return {
        "median": statistics.median(seconds),
        "max": max(seconds),
        "runs": seconds,
        "exits": [result["exit"] for result in results],
        "odd_exits": odd_exits,
    }


def bench_sequential(argv: List[str], runs: int) -> Dict[str, object]:
    return summarize([run_once(argv) for _ in range(runs)])


def bench_concurrent(argv: List[str], copies: int) -> Dict[str, object]:
    results: List[Optional[Dict[str, float]]] = [None] * copies

    def worker(index: int) -> None:
        results[index] = run_once(argv)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(copies)]
    start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.perf_counter() - start
    summary = summarize([result for result in results if result is not None])
    summary["copies"] = copies
    summary["wall"] = wall
    return summary


def kirak_version(kirak: str) -> str:
    try:
        done = subprocess.run([kirak, "--version"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"unknown ({error})"
    return (done.stdout or done.stderr).strip() or f"unknown (exit {done.returncode})"


def format_row(name: str, summary: Dict[str, object]) -> str:
    row = f"{name:<26} median {summary['median']:6.2f} s   max {summary['max']:6.2f} s"
    if summary["odd_exits"]:
        row += f"   UNEXPECTED EXIT {summary['odd_exits']}"
    return row


def print_text(report: Dict[str, object]) -> None:
    print(f"kirak:   {report['kirak']} ({report['version']})")
    print(f"python:  {report['python']}")
    print(f"project: {report['project']}")
    print(f"runs:    {report['runs']}")
    print()
    for name, summary in report["sequential"].items():
        print(format_row(name, summary))
    concurrent = report.get("concurrent")
    if not concurrent:
        return
    per_process = ", ".join(f"{seconds:.2f}" for seconds in concurrent["runs"])
    print()
    print(f"{concurrent['copies']} concurrent {' '.join(CONCURRENT_ARGS)}: wall {concurrent['wall']:.2f} s")
    print(f"  per process: {per_process}")
    print(f"  median {concurrent['median']:.2f} s   max {concurrent['max']:.2f} s")
    if concurrent["odd_exits"]:
        print(f"  UNEXPECTED EXIT {concurrent['odd_exits']}")


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kirak", required=True, type=Path, help="kirak executable to time")
    parser.add_argument("--python", type=Path, help="python of the same venv (default: next to --kirak)")
    parser.add_argument("--project", required=True, type=Path, help="kirak project directory")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="runs per command")
    parser.add_argument("--concurrency", type=int, default=0, help="copies of validate manifest at once (0: skip)")
    parser.add_argument("--json", action="store_true", help="print the results as JSON")
    return parser.parse_args(argv)


def main(argv: List[str]) -> int:
    args = parse_args(argv)
    python = args.python or default_python(args.kirak)
    if args.runs < 1:
        print("--runs must be at least 1", file=sys.stderr)
        return 2
    for path in (args.kirak, python):
        if not path.is_file():
            print(f"not a file: {path}", file=sys.stderr)
            return 2
    if not args.project.is_dir():
        print(f"not a directory: {args.project}", file=sys.stderr)
        return 2

    kirak, project = str(args.kirak), str(args.project)
    report: Dict[str, object] = {
        "kirak": kirak,
        "python": str(python),
        "project": project,
        "runs": args.runs,
        "version": kirak_version(kirak),
        "sequential": {
            name: bench_sequential(command, args.runs)
            for name, command in commands(kirak, str(python), project).items()
        },
    }
    if args.concurrency > 0:
        concurrent_argv = [kirak, *CONCURRENT_ARGS, "--dir", project, "--json"]
        report["concurrent"] = bench_concurrent(concurrent_argv, args.concurrency)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_text(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
