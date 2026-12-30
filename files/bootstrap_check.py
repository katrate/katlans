#!/usr/bin/env python3
"""
Katlans bootstrap verifier.

Stage 0 (always runs):
    Emits C for every .kl file in files/ and files/klc/. Any lexer/parser/
    codegen error — including an unknown built-in or an undefined variable —
    fails the job. This is the check that catches typos silently vanishing
    into the output.

Stage 1 (lexer, runs once files/klc/klex.kl exists):
    Builds the Katlans-written lexer with the reference compiler, runs it on
    every .kl file plus a set of edge cases, and diffs its stdout against
    `python files/katlans.py tokens <file>` — byte for byte, exit code for
    exit code. Self-hosting is only real if both agree exactly.

Stage 2a (parser, runs once files/klc/kparse.kl exists):
    Builds the Katlans-written parser with the reference compiler, runs it
    on every .kl file plus edge cases and generated parse-error cases, and
    diffs its stdout against `python files/katlans.py astdump <file>` —
    byte for byte, exit code for exit code, including error output.

Stage 3 (codegen, runs once files/klc/kgen.kl exists):
    Builds the Katlans-written code generator with the reference compiler,
    runs it on every .kl file plus edge cases, parse-error cases, codegen
    error cases, and a missing path — and diffs its raw C output against
    `python files/katlans.py emit <file>` byte for byte, exit code for exit
    code. The only normalization is the `(resolved: ...)` absolute path in
    use-not-found errors, which the reference prints with os.path.normcase
    while k_fjoin joins with `/`.

Stage 4 (legacy, informational):
    Diffs a fully self-hosted `klc` binary against the reference once one
    has been built into files/klc/. Skipped until then.

Usage:
    python bootstrap_check.py            # stage 0, plus whichever later stages exist
    python bootstrap_check.py --list     # show what would be checked
"""

import os
import sys
import re
import glob
import shutil
import argparse
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))          # files/
PROJECT = os.path.dirname(ROOT)                            # repo root
REF_DIR = os.path.join(ROOT, "klc")                        # Katlans-written compiler
KL = os.path.join(ROOT, "katlans.py")
BUILD_DIR = os.path.join(ROOT, ".bootstrap")

GREEN = "\033[32m" if sys.stdout.isatty() else ""
RED = "\033[31m" if sys.stdout.isatty() else ""
CYAN = "\033[36m" if sys.stdout.isatty() else ""
RESET = "\033[0m" if sys.stdout.isatty() else ""

# The reference must encode its stdout the same way the compiled lexer writes
# raw bytes, otherwise a non-ASCII token value would differ purely by codec.
REF_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")

# Synthetic sources that exercise the paths the corpus does not: comments of
# both flavours, escapes, every operator spelling, and the two lexer errors.
EDGE_CASES = {
    "edge_empty.kl": "",
    "edge_newlines.kl": "\n\n\n",
    "edge_comments.kl": (
        "~ single line comment\n"
        "~~ multi\n"
        "line comment ~~\n"
        "~no space after tilde\n"
    ),
    "edge_badchar.kl": 'display "ok" ::\nint x = 5 @ ::\n',
    "edge_unterminated.kl": 'display "oops\n',
    "edge_escapes.kl": (
        'lt a = "tab\\there" ::\n'
        'lt b = "q\\"q and s\'s" ::\n'
        'lt c = "back\\\\slash" ::\n'
        'lt d = "cr\\rhere" ::\n'
    ),
    "edge_floats.kl": "display 1.0 ::\ndisplay 0.001 ::\ndisplay 3.14159 ::\n"
                      "display 9.99 ::\ndisplay 100.0 ::\n",
    "edge_ops.kl": (
        "a = 1 ::\nb == 2 ::\nc => 3 ::\nd =< 4 ::\ne =\\ 5 ::\n"
        "f && g ::\nh &+ i ::\nj !& k ::\nl /// 5 ::\nm // 2 ::\nn ++ o ::\n"
    ),
    "edge_keywords.kl": (
        "fxn dec <f> <a, b> |> return a + b :: <|::\n"
        "deta i belongs range(1; 3; 1) |> display i :: <|::\n"
        "denta i < 3 |> i = i + 1 :: <|::\n"
    ),
}


# Sources that must fail to parse (or fail to lex) with byte-identical
# error output and exit code in both the reference and kparse.
PARSE_ERROR_CASES = {
    "err_nodcolon.kl": 'display "x"\n',
    "err_badname.kl": "int 5 = 6 ::\n",
    "err_nocond.kl": "denta |> <|::\n",
}


# Sources that parse but must fail in codegen with byte-identical error
# output and exit code in both the reference and kgen. (`range` as a
# statement is excluded: the reference adds a difflib hint that kgen does
# not reproduce, and the construct is unreachable — `range` is a keyword,
# so a bare range statement never reaches codegen.)
CODEGEN_ERROR_CASES = {
    "err_undefvar.kl": "display zzz ::\n",
    "err_unknownbuiltin.kl": "zzbogus(1) ::\n",
    # The reference prints the resolved include path through os.path.normcase
    # (lowercased, backslashes); k_fjoin joins with `/`. The path itself is
    # normalized away before comparing.
    "err_use_missing.kl": 'use "no_such_file_here.kl" ::\ndisplay "hi" ::\n',
}


# The reference lowercases the absolute path in "File not found ... (resolved: ...)"
# on Windows; kgen keeps the on-disk case and joins with '/'. Everything else
# in that message must still match byte for byte.
_RESOLVED_RE = re.compile(rb"\(resolved: [^)]*\)")


def _norm_resolved(data: bytes) -> bytes:
    return _RESOLVED_RE.sub(b"(resolved: <path>)", data)


def all_kl_files():
    files = sorted(glob.glob(os.path.join(ROOT, "*.kl")))
    files += sorted(glob.glob(os.path.join(REF_DIR, "*.kl")))
    return files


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
        name = os.path.relpath(f, ROOT)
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


def build_tool(name):
    """Compile files/klc/<name>.kl with the reference compiler.

    Returns the path to the binary, or None if it could not be built.
    """
    src = os.path.join(REF_DIR, name + ".kl")
    if not os.path.exists(src):
        return None
    if os.path.exists(BUILD_DIR):
        shutil.rmtree(BUILD_DIR)
    os.makedirs(BUILD_DIR)
    out = os.path.join(BUILD_DIR, name + (".exe" if os.name == "nt" else ""))
    r = subprocess.run([sys.executable, KL, "build", src, "-o", out],
                       capture_output=True, text=True, timeout=300, cwd=PROJECT)
    if r.returncode != 0 or not os.path.exists(out):
        print(f"  {RED}FAIL{RESET} could not build {name}.kl")
        for line in (r.stderr or r.stdout).strip().splitlines()[-12:]:
            print(f"        | {line}")
        return None
    return out


def build_klex():
    """Compile files/klc/klex.kl with the reference compiler."""
    return build_tool("klex")


def run_ref_tokens(path):
    """stdout bytes + exit code of `katlans.py tokens <path>`."""
    r = subprocess.run([sys.executable, KL, "tokens", path],
                       capture_output=True, timeout=90, cwd=PROJECT, env=REF_ENV)
    return r.stdout, r.returncode


def run_klex_tokens(klex, path):
    """stdout bytes + exit code of the compiled lexer."""
    r = subprocess.run([klex, path], capture_output=True, timeout=90,
                       cwd=PROJECT)
    return r.stdout, r.returncode


def _first_diffs(a, b, limit=4, label="klex"):
    la = a.split(b"\n")
    lb = b.split(b"\n")
    out = []
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else b"<missing>"
        y = lb[i] if i < len(lb) else b"<missing>"
        if x != y:
            out.append(f"line {i + 1}\n"
                       f"        |   ref: {x!r}\n"
                       f"        |   {label}: {y!r}")
            if len(out) >= limit:
                out.append("        |   ...")
                break
    return out


def stage1_lex(files):
    """The Katlans-written lexer must reproduce the reference token stream."""
    print(f"\n{CYAN}== Stage 1: Katlans-written lexer vs reference =={RESET}")
    klex = build_klex()
    if not klex:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'klex.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in EDGE_CASES.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must klex.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_tokens(f)
            klex_out, klex_rc = run_klex_tokens(klex, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        if ref_out == klex_out and ref_rc == klex_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical tokens "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, klex exit {klex_rc})")
            for d in _first_diffs(ref_out, klex_out):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


def run_ref_ast(path):
    """stdout bytes + exit code of `katlans.py astdump <path>`."""
    r = subprocess.run([sys.executable, KL, "astdump", path],
                       capture_output=True, timeout=90, cwd=PROJECT, env=REF_ENV)
    return r.stdout, r.returncode


def run_kparse(kparse, path):
    """stdout bytes + exit code of the compiled parser."""
    r = subprocess.run([kparse, path], capture_output=True, timeout=90,
                       cwd=PROJECT)
    return r.stdout, r.returncode


def stage2a_parse(files):
    """The Katlans-written parser must reproduce the reference AST dump."""
    print(f"\n{CYAN}== Stage 2a: Katlans-written parser vs reference =={RESET}")
    kparse = build_tool("kparse")
    if not kparse:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'kparse.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    # build_tool() re-created BUILD_DIR, so regenerate every case here.
    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in {**EDGE_CASES, **PARSE_ERROR_CASES}.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must kparse.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_ast(f)
            kparse_out, kparse_rc = run_kparse(kparse, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        if ref_out == kparse_out and ref_rc == kparse_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical AST dump "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, kparse exit {kparse_rc})")
            for d in _first_diffs(ref_out, kparse_out, label="kparse"):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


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


def run_ref_emit_raw(path):
    """Raw stdout bytes + exit code of `katlans.py emit <path>`.

    Unlike emit() this keeps the trailing newline and every byte of error
    output, because stage 3 compares byte for byte.
    """
    r = subprocess.run([sys.executable, KL, "emit", path],
                       capture_output=True, timeout=90, cwd=PROJECT,
                       env=REF_ENV)
    return r.stdout, r.returncode


def run_kgen(kgen, path):
    """Raw stdout bytes + exit code of the compiled code generator."""
    runtime = os.path.join(ROOT, "runtime", "katlans.h")
    r = subprocess.run([kgen, path, runtime], capture_output=True,
                       timeout=90, cwd=PROJECT)
    return r.stdout, r.returncode


def stage3_kgen(files):
    """The Katlans-written code generator must emit byte-identical C."""
    print(f"\n{CYAN}== Stage 3: Katlans-written codegen vs reference =={RESET}")
    kgen = build_tool("kgen")
    if not kgen:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'kgen.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    # build_tool() re-created BUILD_DIR, so regenerate every case here.
    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in {**EDGE_CASES, **PARSE_ERROR_CASES,
                      **CODEGEN_ERROR_CASES}.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must kgen.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_emit_raw(f)
            kgen_out, kgen_rc = run_kgen(kgen, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        ref_out = _norm_resolved(ref_out)
        kgen_out = _norm_resolved(kgen_out)
        if ref_out == kgen_out and ref_rc == kgen_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical C "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, kgen exit {kgen_rc})")
            for d in _first_diffs(ref_out, kgen_out, label="kgen"):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


def stage4_diff(files):
    """Legacy stage: a fully self-hosted `klc` binary vs the reference."""
    klc = find_klc()
    if not klc:
        print(f"\n{CYAN}== Stage 4: self-hosted compiler (klc) =={RESET}")
        print(f"  {CYAN}SKIPPED{RESET} - the Katlans-written compiler "
              f"does not exist yet ({os.path.relpath(REF_DIR, PROJECT)}).")
        print("          Implement it in Katlans, then this job starts "
              "diffing it against the Python reference.")
        return []

    out_dir = os.path.join(BUILD_DIR, "c-diff")
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)

    mismatched = []
    for f in files:
        name = os.path.relpath(f, ROOT)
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
            print(f"  {os.path.relpath(f, ROOT)}")
        for name in sorted(EDGE_CASES):
            print(f"  .bootstrap/cases/{name}  (generated edge case)")
        for name in sorted(PARSE_ERROR_CASES):
            print(f"  .bootstrap/cases/{name}  (generated parse-error case)")
        for name in sorted(CODEGEN_ERROR_CASES):
            print(f"  .bootstrap/cases/{name}  (generated codegen-error case)")
        return 0

    print(f"\n{CYAN}== Stage 0: full pipeline on every .kl file =={RESET}")
    bad, files = stage0_emit_all()
    print(f"\n  emit: {len(files) - len(bad)}/{len(files)} passed")

    lex_bad = stage1_lex(files)

    parse_bad = stage2a_parse(files)

    comp_bad = stage3_kgen(files)

    legacy_bad = stage4_diff(files)

    failed = bad + lex_bad + parse_bad + comp_bad + legacy_bad
    if failed:
        print(f"\n{RED}FAILED{RESET}: {', '.join(sorted(set(failed)))}")
        return 1
    print(f"\n{GREEN}Bootstrap check passed{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
