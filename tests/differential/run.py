"""Run the differential scenarios and print the full report (also for passing scenarios).

    uv run python tests/differential/run.py                 # stoop hosts + ASP.NET if dotnet is installed
    STOOP_DIFF_ASPNET_URL=http://127.0.0.1:5099 uv run python tests/differential/run.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import compare, report, scenario, servers  # noqa: E402


def main() -> int:
    started = [servers.stoop_direct(), servers.stoop_rsgi()]
    try:
        gold = servers.aspnet()
        if gold is None:
            print("ASP.NET Core oracle: not run (STOOP_DIFF_ASPNET=off, or no Docker and no local .NET 10+ SDK)\n")
        else:
            started.append(gold)
        failed = 0
        for case in scenario.load():
            result = compare.run(case, started)
            failed += result.failed
            print(("FAIL " if result.failed else "ok   ") + report.render(result, started) + "\n")
        print(f"{failed} failing scenario(s)")
        return 1 if failed else 0
    finally:
        for server in started:
            server.stop()


if __name__ == "__main__":
    sys.exit(main())
