#!/usr/bin/env python3
"""
pow2-report.py — Analyze pow2 Or/Xor CondSelect patterns in Go projects.

Usage:
    pow2-report.py <path-to-go-module | "std" | "std+cmd">

Requires instrumented Go compiler at GOROOT_PATCHED (or default).
Outputs to /tmp/pow2-reports/<name>/
"""

import os
import sys
import json
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path


@dataclass
class PhiCase:
    kind: str        # chain, single, dependent
    chainlen: int
    file: str
    line: int
    op: str
    const: int
    func: str

    @staticmethod
    def parse(line: str) -> "PhiCase":
        parts = line.strip().split("\t")
        if len(parts) != 6:
            return None
        kind = parts[0]
        chainlen = int(parts[1].split("=")[1])
        srcloc = parts[2]
        op = parts[3]
        const_val = int(parts[4].split("=")[1])
        func_name = parts[5].split("=", 1)[1]

        # Split file:line
        idx = srcloc.rfind(":")
        if idx == -1:
            return None
        filepath = srcloc[:idx]
        lineno = int(srcloc[idx+1:])

        return PhiCase(kind, chainlen, filepath, lineno, op, const_val, func_name)


@dataclass
class CondSelHit:
    op: str
    const: int

    @staticmethod
    def parse(line: str) -> "CondSelHit":
        parts = line.strip().split("\t")
        if len(parts) != 3 or parts[0] != "CONDSEL_HIT":
            return None
        op = parts[1]
        const_val = int(parts[2].split("=")[1])
        return CondSelHit(op, const_val)


@dataclass
class Chain:
    """A group of PhiCases that form one accumulator chain in a function."""
    func: str
    file: str
    cases: list = field(default_factory=list)

    @property
    def length(self) -> int:
        return max(c.chainlen for c in self.cases) if self.cases else 0

    @property
    def start_line(self) -> int:
        return min(c.line for c in self.cases)

    @property
    def end_line(self) -> int:
        return max(c.line for c in self.cases)


def compile_project(goroot: str, target: str, phi_log: str, cs_log: str, cores: str = "0-15", parallelism: int = 8):
    """Compile the target project with instrumented compiler."""
    wrapper = tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False)
    wrapper.write(f"""#!/bin/bash
export POW2_PHI_LOG="{phi_log}"
export POW2_CONDSEL_LOG="{cs_log}"
exec "$@"
""")
    wrapper.close()
    os.chmod(wrapper.name, 0o755)

    if target in ("std", "std+cmd"):
        build_args = ["std", "cmd"] if target == "std+cmd" else ["std"]
        cwd = None
    else:
        build_args = ["./..."]
        cwd = target

    env = dict(os.environ, GOROOT=goroot)
    cmd = [
        "taskset", "-c", cores,
        "nice", "-n", "10",
        f"{goroot}/bin/go", "build", "-a",
        f"-p", str(parallelism),
        f"-toolexec={wrapper.name}",
    ] + build_args

    subprocess.run(cmd, cwd=cwd, env=env, capture_output=True)
    os.unlink(wrapper.name)


def group_into_chains(cases: list[PhiCase]) -> list[Chain]:
    """Group chain+single cases into logical chains by function."""
    by_func = defaultdict(list)
    for c in cases:
        by_func[(c.func, c.file)].append(c)

    chains = []
    for (func, file), func_cases in by_func.items():
        # Sort by line number
        func_cases.sort(key=lambda c: c.line)

        # Group consecutive cases into chains
        current_chain = Chain(func=func, file=file)
        for c in func_cases:
            if c.kind == "single" and current_chain.cases:
                # Single after chain = start new chain
                chains.append(current_chain)
                current_chain = Chain(func=func, file=file)
            current_chain.cases.append(c)
        if current_chain.cases:
            chains.append(current_chain)

    return chains


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    target = sys.argv[1]
    goroot = os.environ.get("GOROOT_PATCHED", "/home/a/repo/github.com/elee1766/go")

    if target in ("std", "std+cmd"):
        outname = "go-std-cmd"
    elif os.path.isdir(target):
        outname = os.path.basename(os.path.abspath(target))
    else:
        outname = target.replace("/", "-")

    outdir = Path(f"/tmp/pow2-reports/{outname}")
    outdir.mkdir(parents=True, exist_ok=True)

    phi_log = str(outdir / "phi-raw.tsv")
    cs_log = str(outdir / "condsel-raw.tsv")

    # Clean previous
    for f in [phi_log, cs_log]:
        open(f, "w").close()

    # Compile
    print(f"Compiling {target}...")
    compile_project(goroot, target, phi_log, cs_log)

    # Parse results
    phi_cases = []
    with open(phi_log) as f:
        for line in f:
            c = PhiCase.parse(line)
            if c:
                phi_cases.append(c)

    cs_hits = []
    with open(cs_log) as f:
        for line in f:
            h = CondSelHit.parse(line)
            if h:
                cs_hits.append(h)

    if not phi_cases:
        print("No cases found.")
        return

    # Deduplicate
    seen = set()
    unique_cases = []
    for c in phi_cases:
        key = (c.kind, c.chainlen, c.file, c.line, c.op, c.const, c.func)
        if key not in seen:
            seen.add(key)
            unique_cases.append(c)

    # Classify
    wins = [c for c in unique_cases if c.kind == "chain"]
    neutral = [c for c in unique_cases if c.kind == "single"]
    regressions = [c for c in unique_cases if c.kind == "dependent" and c.const != 1]
    unaffected = [c for c in unique_cases if c.kind == "dependent" and c.const == 1]

    # Group wins into logical chains
    win_chains = group_into_chains(wins + neutral)
    actual_win_chains = [ch for ch in win_chains if ch.length > 1]
    single_wins = [ch for ch in win_chains if ch.length == 1]

    # Write per-classification files
    def write_cases(filepath: str, cases: list[PhiCase]):
        with open(filepath, "w") as f:
            for c in sorted(cases, key=lambda x: (x.file, x.line)):
                f.write(f"{c.kind}\tchainlen={c.chainlen}\t{c.file}:{c.line}\t{c.op}\tconst={c.const}\tfunc={c.func}\n")

    write_cases(str(outdir / "wins.tsv"), wins)
    write_cases(str(outdir / "neutral.tsv"), neutral)
    write_cases(str(outdir / "regressions.tsv"), regressions)
    write_cases(str(outdir / "unaffected.tsv"), unaffected)

    # Write chains summary
    with open(str(outdir / "chains.tsv"), "w") as f:
        for ch in sorted(actual_win_chains, key=lambda x: -x.length):
            f.write(f"chainlen={ch.length}\t{ch.file}:{ch.start_line}-{ch.end_line}\tfunc={ch.func}\n")

    # Write JSON for programmatic consumption
    report = {
        "target": target,
        "raw_phi_detections": len(phi_cases),
        "condsel_confirmations": len(cs_hits),
        "unique_cases": len(unique_cases),
        "wins": len(wins),
        "neutral": len(neutral),
        "regressions": len(regressions),
        "unaffected": len(unaffected),
        "chains": len(actual_win_chains),
        "compiled_code_paths": {
            "wins": sum(1 for c in phi_cases if c.kind == "chain"),
            "neutral": sum(1 for c in phi_cases if c.kind == "single"),
            "regressions": sum(1 for c in phi_cases if c.kind == "dependent" and c.const != 1),
            "unaffected": sum(1 for c in phi_cases if c.kind == "dependent" and c.const == 1),
        },
        "regression_details": [
            {"file": c.file, "line": c.line, "op": c.op, "const": c.const, "func": c.func}
            for c in regressions
        ],
        "chain_length_distribution": dict(sorted(
            defaultdict(int, {length: sum(1 for ch in actual_win_chains if ch.length == length)
                              for length in set(ch.length for ch in actual_win_chains)}).items()
        )),
    }

    with open(str(outdir / "report.json"), "w") as f:
        json.dump(report, f, indent=2)

    # Print summary
    summary = f"""=== pow2 Or/Xor Report: {target} ===

Phi detections:       {len(phi_cases):4d} raw, {len(unique_cases)} unique
CondSelect confirms:  {len(cs_hits):4d}

                      unique  (compiled)
  wins (chains):      {len(wins):4d}     ({report['compiled_code_paths']['wins']})   in {len(actual_win_chains)} chains
  neutral (single):   {len(neutral):4d}     ({report['compiled_code_paths']['neutral']})
  regressions:        {len(regressions):4d}     ({report['compiled_code_paths']['regressions']})
  unaffected (c=1):   {len(unaffected):4d}     ({report['compiled_code_paths']['unaffected']})

--- Chains (longest first) ---
"""
    for ch in sorted(actual_win_chains, key=lambda x: -x.length)[:15]:
        summary += f"  len={ch.length}  {ch.file}:{ch.start_line}-{ch.end_line}  func={ch.func}\n"

    if regressions:
        summary += "\n--- Regressions ---\n"
        for c in regressions:
            summary += f"  {c.file}:{c.line}  {c.op} const={c.const}  func={c.func}\n"

    summary += f"""
Output: {outdir}/
  report.json      — machine-readable report
  chains.tsv       — {len(actual_win_chains)} chains (grouped wins)
  wins.tsv         — {len(wins)} individual win entries
  neutral.tsv      — {len(neutral)} neutral entries
  regressions.tsv  — {len(regressions)} regression entries
"""

    print(summary)
    with open(str(outdir / "summary.txt"), "w") as f:
        f.write(summary)


if __name__ == "__main__":
    main()
