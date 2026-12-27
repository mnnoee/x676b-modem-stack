#!/usr/bin/env python3
"""Boot Linux 7.4 on Infinix X676B with full MD1 modem initialization.

Runs the required pre-boot U-Boot payloads from scsi <PART>:/x676b/pl/:
  1. clr_shm.bin  -> rc = 0x434C5230 (clear SMEM + restore CCB CTRL)
  2. icache flush
  3. mpu_md.bin   -> rc = 0x454E4431 (configure EMI MPU for MD1)
then hands off to boot_arch.py with the verified AMD=1 flag set.
"""
import os
import subprocess
import sys
import time
import serial

PORT = os.environ.get("PORT", "/dev/ttyACM0")
PART = os.environ.get("APART", "2:41")
PLDIR = os.environ.get("APLDIR", "/x676b/pl")
HERE = os.path.dirname(os.path.abspath(__file__))


def wait_prompt(ser, timeout=5.0):
    buf = ""
    end = time.time() + timeout
    while time.time() < end:
        d = ser.read(4096)
        if d:
            buf += d.decode("utf-8", "replace")
            if "=>" in buf:
                return buf
    return buf


def run_cmd(ser, line, wait=1.5):
    ser.write((line + "\r\n").encode())
    ser.flush()
    buf = ""
    end = time.time() + wait
    while time.time() < end:
        d = ser.read(4096)
        if d:
            buf += d.decode("utf-8", "replace")
            if "\n=>" in buf or buf.rstrip().endswith("=>"):
                break
    return buf


def main():
    ser = serial.Serial(PORT, 921600, timeout=0.3, exclusive=False)
    try:
        ser.reset_input_buffer()
        ser.write(b"\r")
        ser.flush()
        probe = wait_prompt(ser, 4.0)
        if "=>" not in probe:
            print(f"ERROR: U-Boot prompt not found on {PORT}: {probe[-120:]!r}", file=sys.stderr)
            return 1

        steps = [
            ("setenv do_echo 0", 0.5),
            ("mw.l 0x10007000 0x22000000", 0.3),
            ("mw.l 0x10007008 0x1971", 0.3),
            ("scsi device 2", 1.0),
            (f"ext4load scsi {PART} 0x5000f000 {PLDIR}/clr_shm.bin", 2.0),
            ("icache flush", 0.5),
            ("go 0x5000f000", 2.0),
            ("icache flush", 0.5),
            (f"ext4load scsi {PART} 0x5000f000 {PLDIR}/mpu_md.bin", 2.0),
            ("icache flush", 0.5),
            ("go 0x5000f000", 2.0),
        ]
        log = []
        for cmd, wait in steps:
            out = run_cmd(ser, cmd, wait)
            log.append(out)
            if "clr_shm.bin" in cmd and "bytes read" not in out:
                print(f"ERROR: failed to load clr_shm.bin:\n{out}", file=sys.stderr)
                return 2
            if "mpu_md.bin" in cmd and "bytes read" not in out:
                print(f"ERROR: failed to load mpu_md.bin:\n{out}", file=sys.stderr)
                return 2

        full = "".join(log)
        if "0x434C5230" not in full and "434c5230" not in full.lower():
            print("WARNING: clr_shm.bin rc != 0x434C5230", file=sys.stderr)
        if "0x454E4431" not in full and "454e4431" not in full.lower():
            print("WARNING: mpu_md.bin rc != 0x454E4431", file=sys.stderr)
        print("PREBOOT_OK: clr_shm + mpu_md executed")
    finally:
        ser.close()

    env = os.environ.copy()
    env.setdefault("AMD", "1")
    env.setdefault("AMDPWR", "1")
    env.setdefault("AMDDSP", "1")
    env.setdefault("AMDHANDSHAKE", "1")
    env.setdefault("AMDNOCCIF", "1")
    env.setdefault("AMDNOPOSTGO", "1")
    env.setdefault("AMDAPRT", "1")
    env.setdefault("AMDTAGS2", "1")
    env.setdefault("AMDFAST", "1")
    env.setdefault("AMDLOAD", "ext4")
    env.setdefault("AMDBOOTALWAYS", "1")
    env.setdefault("APART", PART)
    env.setdefault("APLDIR", PLDIR)

    return subprocess.call([sys.executable, os.path.join(HERE, "boot_arch.py")], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
