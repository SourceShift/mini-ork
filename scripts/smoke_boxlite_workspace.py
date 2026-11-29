#!/usr/bin/env python3
"""Live smoke for the BoxLite workspace backend (opt-in; boots a real micro-VM).

Not collected by pytest: this boots a BoxLite box (Hypervisor.framework on
macOS, KVM on Linux) and pulls an OCI image, so it needs the BoxLite SDK
installed — ``pip install 'mini-ork[boxlite]'`` — plus a bootable host. Without
the SDK it exits 2 with a clear message and no traceback.

With the SDK installed it builds ``get_workspace("boxlite", image=<argv or
alpine:latest>, drive_root=<tmp dir under $HOME>)``, runs ``up()``, asserts the
six live behaviours through the ``Workspace`` API, then ``down()`` and confirms
the box is gone from ``list_info()``. One ``PASS``/``FAIL`` line per check;
exit non-zero on any failure.

Usage:

    python3.11 scripts/smoke_boxlite_workspace.py [IMAGE]

See docs/operator/boxlite.md.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time


def main() -> int:
    try:
        import boxlite  # noqa: F401
    except ImportError:
        print("boxlite SDK not installed: `pip install 'mini-ork[boxlite]'`")
        return 2

    # Resolve mini_ork against the repo root so this runs standalone (not under
    # pytest's pythonpath=["."]).
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mini_ork.runtime.backends import boxlite as boxlite_backend
    from mini_ork.runtime.sandbox import get_workspace

    image = sys.argv[1] if len(sys.argv) > 1 else "alpine:latest"
    drive_root = os.path.join(
        os.path.expanduser("~"), f"boxlite-smoke-{os.getpid()}-{int(time.time())}"
    )
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")

    ws = get_workspace("boxlite", image=image, drive_root=drive_root)
    try:
        ws.up()

        # 1. exec returns the command's rc faithfully (3), streams merged.
        rc, out = ws.exec("echo out; echo err >&2; exit 3", cwd="/workspace", timeout=30)
        check("exec rc 3 and merged streams",
              rc == 3 and "out" in out and "err" in out,
              f"rc={rc} out={out!r}")

        # 2. a host-seeded file is readable in the box, and a VM-written file
        #    appears on the host (the drive is read-write in BOTH directions).
        with open(os.path.join(drive_root, "host-seed.txt"), "w", encoding="utf-8") as fh:
            fh.write("from-host\n")
        rc, out = ws.exec("cat /workspace/host-seed.txt", cwd="/workspace", timeout=30)
        check("host file visible in the box", rc == 0 and "from-host" in out,
              f"rc={rc} out={out!r}")
        rc, _ = ws.exec("echo from-vm > /workspace/vm-write.txt",
                        cwd="/workspace", timeout=30)
        vm_write = os.path.join(drive_root, "vm-write.txt")
        check("VM-written file visible on the host",
              rc == 0 and os.path.isfile(vm_write)
              and open(vm_write, encoding="utf-8").read().strip() == "from-vm")

        # 3. spawn with a stdin prompt, streams separate.
        rc, out, err = ws.spawn(
            ["sh", "-c", 'read line; echo "stdout:$line"; echo stderr-line >&2'],
            stdin="prompt\n", timeout=30, env={}, cwd=None,
        )
        check("spawn stdin prompt + separate streams",
              rc == 0 and "stdout:prompt" in out and "stderr-line" in err,
              f"rc={rc} out={out!r} err={err!r}")

        # 4. exec timeout → 124 within timeout + 10 s.
        t0 = time.monotonic()
        rc, out = ws.exec("sleep 300", cwd="/workspace", timeout=5)
        elapsed = time.monotonic() - t0
        check("exec timeout → 124", rc == 124 and elapsed < 15,
              f"rc={rc} elapsed={elapsed:.1f}s out={out!r}")

        # 5. a missing binary → 127 (never an exception).
        rc, out = ws.exec("no-such-binary-xyz", cwd="/workspace", timeout=30)
        check("missing binary → 127", rc == 127, f"rc={rc} out={out!r}")

        # 6. sweep_boxes(dry_run=True, max_age_s=0) lists this box's name.
        names = boxlite_backend.sweep_boxes(max_age_s=0, dry_run=True)
        check("sweep_boxes lists this box", ws.session_id() in names, f"names={names}")
    finally:
        ws.down()

    # After down(), the box must be gone from list_info(). The SDK's native
    # async methods need a running loop at CALL time, so call it inside one.
    async def _list_infos():
        return await boxlite.Boxlite.default().list_info()

    infos = asyncio.run(_list_infos())
    remaining = [b.name for b in infos if getattr(b, "name", None) == ws.session_id()]
    check("down() removes the box", not remaining, f"remaining={remaining}")

    failed = [n for n, ok, _ in results if not ok]
    if failed:
        print(f"FAILED: {failed}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
