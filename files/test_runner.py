#!/usr/bin/env python3
"""
Katlans Test Runner.

There are two modes:

  --emit   Structural check only — the .kl file must produce C containing
           #include, int main(void) and return 0;. Fast, needs no C compiler.
           This was previously the ONLY mode, which meant "all tests passing"
           only proved the parser didn't crash.

  --exec   Compile the generated C to a real binary and run it. A test passes
           only if the process exits 0 AND reports no failed assertion.
           This is the default whenever a C compiler is available.

Optional golden files live in files/expected/<test>.out. When present the
program's stdout is compared against them, turning every test into a
regression test. Regenerate them with --update-golden.

Usage:
    python test_runner.py                 # run everything (exec if possible)
    python test_runner.py --emit          # structural check only
    python test_runner.py --fast          # skip slow/network/interactive tests
    python test_runner.py hello.kl        # run one test
    python test_runner.py --update-golden # rewrite expected outputs
    python test_runner.py --list          # list test files
"""

import sys
import os
import re
import glob
import argparse
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, 'frozen', False):
    KATLANS = None  # use sys.executable directly
else:
    KATLANS = os.path.join(ROOT, "katlans.py")
FILES_DIR = ROOT
EXPECTED_DIR = os.path.join(ROOT, "expected")

# Tests that touch the network, block on terminal input, or open windows.
# They are real tests, but not deterministic enough to gate every push.
SLOW_TESTS = {
    "test_phase4.kl",   # DNS / ping / live HTTP
    "test_phase5.kl",   # live market data, camera, blocking dialogs
    "test_ui.kl",       # sleeps so the user can see the widgets
    "test_vis.kl",      # camera capture
}

# Tests that require a human at the keyboard: they block until a window is
# closed or a modal dialog is dismissed. Unrunnable in CI, so excluded unless
# explicitly requested with --interactive.
INTERACTIVE_TESTS = {
    "test_ui_window.kl",
}

DEFAULT_TIMEOUT = 120  # seconds; worst case seen is a few seconds


def color(text, code):
    return f"\033[{code}m{text}\033[0m" if sys.stdout.isatty() else text


def green(text):  return color(text, "32")
def red(text):    return color(text, "31")
def yellow(text): return color(text, "33")
def blue(text):   return color(text, "36")


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def normalize(out: str) -> str:
    """Strip colour codes and normalise line endings for comparison."""
    out = ANSI_RE.sub("", out)
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in out.split("\n")).strip()


def find_test_files(path=None):
    """Find all .kl test files."""
    search_dir = path or ROOT
    files = []
    for f in sorted(os.listdir(search_dir)):
        if f.endswith(".kl") and f.startswith("test_"):
            files.append(os.path.join(search_dir, f))
    for f in ["hello.kl", "control.kl", "functions.kl", "test_all.kl"]:
        p = os.path.join(search_dir, f)
        if os.path.exists(p):
            files.append(p)
    return sorted(set(files))


def have_c_compiler() -> bool:
    for cc in ("gcc", "clang", "cc"):
        try:
            r = subprocess.run([cc, "--version"], capture_output=True, timeout=10)
            if r.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return os.path.exists(os.path.join(
        os.path.expanduser("~"), ".katlans", "mingw64", "bin", "gcc.exe"))


def _katlans_cmd(kl_file, mode):
    if getattr(sys, 'frozen', False):
        return [sys.executable, mode, kl_file]
    return [sys.executable, KATLANS, mode, kl_file]


def structural_check(c_code):
    checks = [
        ("Preamble (katlans.h include)", '#include' in c_code),
        ("Main function", 'int main(void)' in c_code),
        ("Return statement", 'return 0;' in c_code),
    ]
    failed = [name for name, ok in checks if not ok]
    if failed:
        return False, f"Missing: {', '.join(failed)}"
    return True, f"{c_code.count(chr(10)) + 1} lines of C generated"


def emit_test(kl_file):
    """Old structural mode: does the file produce plausible C?"""
    cmd = _katlans_cmd(kl_file, "emit")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return False, (result.stderr.strip() or result.stdout.strip())
    c_code = result.stdout.strip()
    if not c_code:
        return False, "Empty C output"
    return structural_check(c_code)


def _kill_tree(proc):
    """Kill a stuck test and everything it spawned (Windows spawns console procs)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            proc.kill()
    except Exception:
        pass


def exec_test(kl_file, update_golden=False):
    """Compile the .kl file to a real binary and run it."""
    ok, msg = _exec_once(kl_file, update_golden)
    if ok or not msg.startswith("timed out"):
        return ok, msg
    # A timeout can be the machine, not the test (antivirus scanning fresh
    # binaries, a cold compiler cache). Retry once before declaring failure.
    ok, msg2 = _exec_once(kl_file, update_golden)
    return ok, (msg2 + "  [passed on retry]" if ok else msg2 + "  [timed out twice]")


def _exec_once(kl_file, update_golden):
    cmd = _katlans_cmd(kl_file, "run")
    env = dict(os.environ)
    # Never pop a modal dialog at a developer's screen (or block forever on CI).
    env.setdefault("KATLANS_HEADLESS", "1")
    cached_gcc = os.path.join(os.path.expanduser("~"), ".katlans", "mingw64", "bin")
    if os.path.isdir(cached_gcc):
        env["PATH"] = cached_gcc + os.pathsep + env.get("PATH", "")

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, env=env, cwd=ROOT,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        out, err = proc.communicate(timeout=DEFAULT_TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        return False, f"timed out after {DEFAULT_TIMEOUT}s (blocked on I/O or network?)"

    code = proc.returncode
    if code != 0:
        detail = (err.strip() or out.strip()).splitlines()
        return False, "\n".join(detail[-14:])

    # A failing assertion must fail the run even if the process exits 0.
    if "FAILED" in normalize(out):
        failed_lines = [ln for ln in normalize(out).splitlines() if "FAILED" in ln]
        return False, f"{len(failed_lines)} assertion(s) failed: {failed_lines[0].strip()}"

    name = os.path.basename(kl_file)
    expected_path = os.path.join(EXPECTED_DIR, os.path.splitext(name)[0] + ".out")
    actual = normalize(out)

    if update_golden:
        os.makedirs(EXPECTED_DIR, exist_ok=True)
        with open(expected_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(actual + "\n")
        return True, f"golden updated ({len(actual.splitlines())} lines)"

    if os.path.exists(expected_path):
        with open(expected_path, "r", encoding="utf-8", newline="") as f:
            expected = normalize(f.read())
        a, b = actual.splitlines(), expected.splitlines()
        if actual != expected:
            for i in range(max(len(a), len(b))):
                av = a[i] if i < len(a) else "<missing>"
                bv = b[i] if i < len(b) else "<missing>"
                if av != bv:
                    return False, (f"output mismatch at line {i + 1}\n"
                                   f"      expected: {bv}\n"
                                   f"      actual:   {av}")
            return False, "output mismatch"
        return True, f"{len(a)} lines match golden file"

    assertions = normalize(out).count("✓")
    return True, (f"exit 0, {assertions} assertions passed"
                  if assertions else "exit 0")


def run_test(kl_file, mode, update_golden=False):
    name = os.path.basename(kl_file)
    if mode == "exec":
        return exec_test(kl_file, update_golden)
    return emit_test(kl_file)


def main():
    p = argparse.ArgumentParser(description="Katlans Test Runner")
    p.add_argument("file", nargs="?", help="Specific test file to run")
    p.add_argument("--emit", action="store_true",
                   help="Structural check only (no C compiler needed)")
    p.add_argument("--exec", dest="force_exec", action="store_true",
                   help="Compile and run tests (default when a C compiler exists)")
    p.add_argument("--fast", action="store_true",
                   help="Skip slow/network/interactive tests")
    p.add_argument("--interactive", action="store_true",
                   help="Also run tests that block on human input (opens windows)")
    p.add_argument("--update-golden", action="store_true",
                   help="Rewrite expected/<test>.out from the current output")
    p.add_argument("--list", action="store_true", help="List test files")
    args = p.parse_args()

    if args.list:
        print("Katlans Test Files:")
        for f in find_test_files():
            mark = " (slow)" if os.path.basename(f) in SLOW_TESTS else ""
            print(f"  {os.path.relpath(f, ROOT)}{mark}")
        return

    if args.emit:
        mode = "emit"
    elif args.force_exec or have_c_compiler():
        mode = "exec"
    else:
        print(yellow("  [!] No C compiler found — falling back to structural checks."))
        print(yellow("  [!] These tests do NOT execute your program. Run 'katlans setup'."))
        mode = "emit"

    if args.file:
        test_path = args.file if os.path.isabs(args.file) else os.path.join(ROOT, args.file)
        if not os.path.exists(test_path):
            test_path = args.file
        test_files = [test_path]
    else:
        test_files = find_test_files()
        if not args.interactive:
            test_files = [f for f in test_files
                          if os.path.basename(f) not in INTERACTIVE_TESTS]
        if args.fast and not args.update_golden:
            test_files = [f for f in test_files
                          if os.path.basename(f) not in SLOW_TESTS]

    if not test_files:
        print(red("No test files found!"))
        sys.exit(1)

    passed = failed = 0
    cache = {}

    print(blue("\n  ========================================"))
    print(blue(f"  =   Katlans Test Suite  [{mode}]"))
    print(blue("  ========================================\n"))

    for tf in test_files:
        name = os.path.basename(tf)
        print(f"  Testing {name} ... ", end="", flush=True)
        try:
            ok, msg = run_test(tf, mode, args.update_golden)
            cache[tf] = (ok, msg)
            if ok:
                print(green("OK"))
                print(f"    {msg}")
                passed += 1
            else:
                print(red("FAIL"))
                for line in str(msg).splitlines():
                    print(f"    {red(line)}")
                failed += 1
        except subprocess.TimeoutExpired:
            print(red("TIMEOUT"))
            cache[tf] = (False, "Timeout")
            failed += 1
        except Exception as e:
            print(red("ERROR"))
            print(f"    {red(str(e))}")
            cache[tf] = (False, str(e))
            failed += 1

    print()
    print(f"  {green('Passed:')} {passed}  {red('Failed:')} {failed}  "
          f"Total: {passed + failed}")

    if mode == "emit":
        print(yellow("  (structural checks only — nothing was executed)"))

    print()
    print(blue("  Phase Summary:"))
    phases = {
        "1 - Foundation":    ["hello.kl", "control.kl", "functions.kl", "test_all.kl"],
        "2 - Core":          ["test_phase2.kl"],
        "3 - Standard Lib":  ["test_phase3.kl"],
        "4 - Extended":      ["test_phase4.kl"],
        "5 - Power Modules": ["test_phase5.kl"],
    }
    for phase, file_list in phases.items():
        results = []
        for f in file_list:
            path = os.path.join(ROOT, f)
            if path in cache:
                ok, _ = cache[path]
                results.append(green("OK") if ok else red("FAIL"))
            elif os.path.exists(path):
                results.append(yellow("?"))
            else:
                results.append(yellow("-"))
        print(f"    Phase {phase}: {' '.join(results)}")

    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
