"""Run pytest again and again while busy loops share the same CPU cores, to catch speed tests that only pass on an idle machine.

    python3 tools/busy_runner_check.py ROUNDS HOGS CPUS [pytest arguments...]

CPUS picks that many cores (0 = all allowed); HOGS busy loops run on them for the whole check and die with it.
The check uses its own temporary folder and fresh config and state folders each round (under BUSY_RUNNER_TMP when set) and counts failures per test.
BUSY_RUNNER_TB=--tb=short prints the failing assertions.
"""
import collections
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HOG = """
import ctypes, signal
ctypes.CDLL(None).prctl(1, signal.SIGKILL)
while True:
    pass
"""


def main():
    rounds, hogs, cpus = map(int, sys.argv[1:4])
    args = sys.argv[4:]
    allowed = sorted(os.sched_getaffinity(0))
    pick = allowed[-cpus:] if cpus else allowed
    os.sched_setaffinity(0, pick)
    work = tempfile.mkdtemp(prefix="busy-runner.", dir=os.environ.get("BUSY_RUNNER_TMP"))
    running = [subprocess.Popen([sys.executable, "-c", HOG]) for _ in range(hogs)]
    failed, bad = collections.Counter(), 0
    try:
        print(f"cpus={pick} of {len(allowed)} hogs={hogs} loadavg={os.getloadavg()}", flush=True)
        for number in range(1, rounds + 1):
            started = time.time()
            env = dict(os.environ, TMPDIR=work, XDG_CONFIG_HOME=f"{work}/cfg{number}", XDG_STATE_HOME=f"{work}/state{number}",
                       PYTHONDONTWRITEBYTECODE="1")
            done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-rfE", os.environ.get("BUSY_RUNNER_TB", "--tb=line"), "-p", "no:cacheprovider",
                                   "--basetemp=" + work + "/b", *args], env=env, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            lines = done.stdout.strip().splitlines() or [""]
            stopped = sum(process.poll() is not None for process in running)
            bad += done.returncode != 0 or stopped > 0
            if stopped:
                print(f"    {stopped} busy loop(s) stopped early; this round ran without full load")
            for line in lines:
                if line.startswith(("FAILED", "ERROR ")):
                    failed[re.sub(r"^(\S+ \S+).*", r"\1", line)] += 1
                    print("   ", line[:260])
            print(f"round {number}: rc={done.returncode} {time.time() - started:.0f}s {lines[-1]}", flush=True)
            if done.returncode not in (0, 1) or "--durations" in " ".join(args) or os.environ.get("BUSY_RUNNER_TB"):
                print("\n".join(line for line in lines[-80:] if "Error" in line or "assert" in line or line.startswith("E "))[:3000])
    finally:
        for process in running:
            process.kill()
        for process in running:
            process.wait()
        shutil.rmtree(work, ignore_errors=True)
    print(f"SUMMARY rounds={rounds} bad_rounds={bad} hogs_left={sum(p.poll() is None for p in running)}")
    for name, count in failed.most_common():
        print(f"{count}/{rounds} {name}")


main()
