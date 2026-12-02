#!/usr/bin/env python3
"""Write `mini-ork serve`'s OpenAPI schema to a file, without starting a server.

    python3 scripts/dump-openapi.py openapi.json

Imports the engine from the repository this package lives in (two levels up),
so the schema matches the checkout, not an installed package. Run
`npm run gen:types` afterwards to regenerate `src/types.ts`.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO))


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: dump-openapi.py <out.json>\n")
        return 2
    out = Path(argv[1])
    # A throwaway home: create_app only needs one to exist.
    with tempfile.TemporaryDirectory(prefix="mini-ork-openapi-") as tmp:
        os.environ.setdefault("MINI_ORK_HOME", tmp)
        from mini_ork.web.app import create_app  # noqa: PLC0415

        spec = create_app().openapi()
    out.write_text(json.dumps(spec, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    sys.stdout.write(f"{out}: {len(spec.get('paths', {}))} paths\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
