"""Run every repository acceptance driver in a stable order."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from nyx.eval.acceptance import (
    REPORT_PATH,
    AcceptanceDriver,
    AcceptanceReport,
    write_report,
)
from nyx.policy import policy


def acceptance_scripts(root: Path) -> list[Path]:
    return sorted(
        script
        for script in (root / "scripts" / "e2e").glob("nyx-p*.py")
        if not script.name.endswith("-red.py")
    )


def run_driver(script: Path, root: Path, env: dict[str, str], timeout: int) -> int:
    with subprocess.Popen(
        [sys.executable, str(script)], cwd=root, env=env,
        start_new_session=os.name != "nt",
    ) as process:
        try:
            return process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # Drivers can spawn crash probes or a frontend preview.
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False,
                )
                process.kill()
            else:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout", type=int,
        default=policy("eval", "e2e.driver_timeout_seconds", int),
    )
    root = Path(__file__).resolve().parents[1]
    core = {path.stem: path for path in acceptance_scripts(root)}
    if not core:
        parser.error("no acceptance drivers found")
    browser = root / "scripts" / "e2e" / "nyx-browser-acceptance.py"
    drivers = {**core, browser.stem: browser}
    parser.add_argument("--list", action="store_true", help="list acceptance drivers")
    parser.add_argument(
        "--only", action="append", metavar="DRIVER", choices=drivers,
        help="run a listed driver by name, repeat for more than one",
    )
    parser.add_argument(
        "--browser", action="store_true",
        help="also run the built frontend in Chromium",
    )
    parser.add_argument(
        "--report", nargs="?", type=Path, const=root / REPORT_PATH,
        help=f"publish a JSON summary (default path: {REPORT_PATH.as_posix()})",
    )
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if args.list:
        print("\n".join(drivers))
        return 0
    selected = list(dict.fromkeys(args.only)) if args.only else list(core)
    if args.browser and browser.stem not in selected:
        selected.append(browser.stem)
    results = {
        name: AcceptanceDriver(name=name, status="not_run")
        for name in drivers
    }
    started_at = datetime.now(UTC)
    try:
        return run_selected(drivers, selected, results, root, args.timeout)
    finally:
        if args.report is not None:
            write_report(args.report, AcceptanceReport(
                started_at=started_at,
                finished_at=datetime.now(UTC),
                drivers=list(results.values()),
            ))


def run_selected(
    drivers: dict[str, Path],
    selected: list[str],
    results: dict[str, AcceptanceDriver],
    root: Path,
    timeout: int,
) -> int:
    with tempfile.TemporaryDirectory(prefix="nyx-e2e-") as directory:
        config = Path(directory) / "config.yaml"
        config.write_text("{}\n", encoding="utf-8")
        env = os.environ.copy()
        env.update(
            NYX_CONFIG=str(config),
            NYX_DB=":memory:",
            NYX_DATABASE_URL="",
            NYX_AUTH_TOKEN="",
            NYX_PUBLIC_ORIGIN="",
            NYX_ONEBOT_WS_URL="",
            ONEBOT_ACCESS_TOKEN="",
            PYTHON_DOTENV_DISABLED="1",
            PYTHONIOENCODING="utf-8",
            TMPDIR=directory,
            TEMP=directory,
            TMP=directory,
        )
        for key in ("NYX_CANON_DIR", "NYX_LAUNCH_NONCE"):
            env.pop(key, None)
        for name in selected:
            script = drivers[name]
            print(f"==> {script.relative_to(root)}", flush=True)
            result = results[name]
            started = monotonic()
            try:
                returncode = run_driver(script, root, env, timeout)
            except subprocess.TimeoutExpired:
                result.status = "timed_out"
                print(f"TIMEOUT: {name} ({timeout}s)", flush=True)
                return 1
            except KeyboardInterrupt:
                result.status = "interrupted"
                raise
            except OSError:
                result.status = "failed"
                raise
            finally:
                result.duration_ms = round((monotonic() - started) * 1000)
            if returncode:
                result.status = "failed"
                print(f"FAILED: {name} ({returncode})", flush=True)
                return 1
            result.status = "passed"
    print(f"PASS: {len(selected)} acceptance drivers", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
