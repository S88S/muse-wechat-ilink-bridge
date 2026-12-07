#!/usr/bin/env python3
"""Run every bridge test file and report the total. Usage: python3 run_all.py"""
import glob
import os
import subprocess
import sys

here = os.path.dirname(os.path.abspath(__file__))
files = sorted(glob.glob(os.path.join(here, "test_*.py")))
total_pass = total_fail = 0
failed_files = []
for f in files:
    print(f"=== {os.path.basename(f)} ===")
    r = subprocess.run([sys.executable, f], capture_output=True, text=True, cwd=here)
    print(r.stdout, end="")
    if r.stderr.strip():
        print("STDERR:", r.stderr[:2000])
    for line in r.stdout.splitlines():
        if " passed, " in line and " failed:" in line:
            p, fl = line.split(" passed, ")
            total_pass += int(p.strip().split()[-1])
            total_fail += int(fl.split(" failed:")[0])
    if r.returncode != 0:
        failed_files.append(os.path.basename(f))
print(f"\nTOTAL: {total_pass} passed, {total_fail} failed; "
      f"failing files: {failed_files or 'none'}")
sys.exit(1 if failed_files else 0)
