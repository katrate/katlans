#!/usr/bin/env python3
"""
Katlans bootstrap verifier.

Stage 0 (always runs):
    Emits C for every .kl file in files/. Any lexer/parser/codegen error —
    including an unknown built-in or an undefined variable — fails the job.
    This is the check that catches typos silently vanishing into the output.

Stage 1+ (runs once the Katlans-written compiler exists):
    Compiles each .kl file twice — once with the Python reference compiler,
    once with the Katlans-written compiler in files/klc/ — and diffs the C.
    Self-hosting is only real if both compilers agree, byte for byte.

Usage:
    python bootstrap_check.py            # stage 0, plus stage 1 if klc exists
    python bootstrap_check.py --list     # show what would be checked
"""

import os
import sys
import glob
import shutil
import argparse
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))          # files/
PROJECT = os.path.dirname(ROOT)                            # repo root
REF_DIR = os.path.join(ROOT, "klc")                        # Katlans-written compiler
KL = os.path.join(ROOT, "katlans.py")

GREEN = "\033[32m" if sys.stdout.isatty() else ""
RED = "\033[31m" if sys.stdout.isatty() else ""
CYAN = "\033[36m" if sys.stdout.isatty() else ""
RESET = "\033[0m" if sys.stdout.isatty() else ""


def all_kl_files():
    return sorted(glob.glob(os.path.join(ROOT, "*.kl")))


def emit(path):
    """Return (ok, c_source_or_error)."""
    r = subprocess.run([sys.executable, KL, "emit", path],
                       capture_output=True, text=True, timeout=90, cwd=PROJECT)
    if r.returncode != 0:
        return False, (r.stderr.strip() or r.stdout.strip())
    out = r.stdout.strip()
    if not out:
        return False, "empty C output"
    return True, out


def stage0_emit_all(verbose=True):
    """Every .kl file must compile through the full pipeline."""
    files = all_kl_files()
    bad = []
    for f in files:
        name = os.path.basename(f)
        ok, res = emit(f)
        if ok:
            if verbose:
                print(f"  {GREEN}OK{RESET}   {name}  "
                      f"({res.count(chr(10)) + 1} lines of C)")
        else:
            bad.append(name)
            print(f"  {RED}FAIL{RESET} {name}")
            for line in res.splitlines()[-8:]:
                print(f"        | {line}")
    return bad, files


def find_klc():
    """Locate a runnable Katlans-written compiler, if the user has built one."""
    for cand in ("klc.exe", "klc"):
        p = os.path.join(REF_DIR, cand)
        if os.path.exists(p):
            return [p]
    klc_py = os.path.join(REF_DIR, "klc.py")
    if os.path.exists(klc_py):
        return [sys.executable, klc_py]
    return None


def stage1_diff(files):
    """Reference compiler and self-hosted compiler must agree on every file."""
    klc = find_klc()
    if not klc:
        print(f"\n{CYAN}[stage 1]{RESET} SKIPPED — the Katlans-written compiler "
              f"does not exist yet ({os.path.relpath(REF_DIR, PROJECT)}/).")
        print("          Implement it in Katlans, then this job starts "
              "diffing it against the Python reference.")
        return []

    out_dir = os.path.join(ROOT, ".bootstrap")
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)

    mismatched = []
    for f in files:
        name = os.path.basename(f)
        ok_ref, ref_c = emit(f)
        if not ok_ref:
            print(f"  {RED}FAIL{RESET} {name}: reference compiler failed")
            mismatched.append(name)
            continue

        r = subprocess.run(klc + ["emit", f], capture_output=True, text=True,
                           timeout=90, cwd=PROJECT)
        if r.returncode != 0:
            print(f"  {RED}FAIL{RESET} {name}: self-hosted compiler failed")
            print(f"        | {(r.stderr.strip() or r.stdout.strip())[:400]}")
            mismatched.append(name)
            continue

        if r.stdout.strip() == ref_c:
            print(f"  {GREEN}OK{RESET}   {name}  identical C from both compilers")
        else:
            print(f"  {RED}DIFF{RESET} {name}")
            with open(os.path.join(out_dir, name + ".ref.c"), "w",
                      encoding="utf-8") as fh:
                fh.write(ref_c)
            with open(os.path.join(out_dir, name + ".klc.c"), "w",
                      encoding="utf-8") as fh:
                fh.write(r.stdout)
            mismatched.append(name)
    return mismatched


def main():
    p = argparse.ArgumentParser(description="Katlans bootstrap verifier")
    p.add_argument("--list", action="store_true")
    args = p.parse_args()

    if args.list:
        for f in all_kl_files():
            print(f"  {os.path.basename(f)}")
        return 0

    print(f"\n{CYAN}== Stage 0: full pipeline on every .kl file =={RESET}")
    bad, files = stage0_emit_all()
    print(f"\n  emit: {len(files) - len(bad)}/{len(files)} passed")

    print(f"\n{CYAN}== Stage 1: self-hosted compiler =={RESET}")
    diff = stage1_diff(files)

    failed = bad + diff
    if failed:
        print(f"\n{RED}FAILED{RESET}: {', '.join(sorted(set(failed)))}")
        return 1
    print(f"\n{GREEN}Bootstrap check passed{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
