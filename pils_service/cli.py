"""The `pils-service` command: the operator interface."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from pils_service import __version__
from pils_service.config import ENV_FILE, Settings, get_settings
from pils_service.validate import MALDIVES_TZ

SERVICE = "pils-service"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}

app = typer.Typer(help="Pils Service receipt scanner.", no_args_is_help=True, add_completion=False)
service_app = typer.Typer(help="Control the systemd service.", no_args_is_help=True)
key_app = typer.Typer(help="Manage the API key.", no_args_is_help=True)
app.add_typer(service_app, name="service")
app.add_typer(key_app, name="key")
console = Console()

JsonFlag = typer.Option(False, "--json", help="Print JSON instead of a table.")


def _print_json(value: Any) -> None:
    typer.echo(json.dumps(value, indent=2, ensure_ascii=False))


def _open_store(settings: Settings, readonly: bool = True):
    from pils_service.store import Store

    if readonly and not settings.db_path.exists():
        return None
    try:
        return Store(settings.db_path, readonly=readonly)
    except Exception as exc:
        console.print(f"[red]Cannot open {settings.db_path}: {exc}[/red] Try with sudo.")
        raise typer.Exit(1) from None


def _require_store(settings: Settings):
    store = _open_store(settings)
    if store is None:
        console.print(f"[yellow]No scan log yet at {settings.db_path}.[/yellow]")
        raise typer.Exit(1)
    return store


def _day_start_utc(days_back: int = 0) -> str:
    """UTC timestamp of local (Maldives) midnight, `days_back` days ago."""
    local = datetime.now(MALDIVES_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return _utc_text(local - timedelta(days=days_back))


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_since(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter("use a date such as 2026-10-01 or 2026-10-01T14:00") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=MALDIVES_TZ)
    return _utc_text(moment)


def _local_time(created_at: str) -> str:
    moment = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    return moment.astimezone(MALDIVES_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _result_cell(scan: dict[str, Any]) -> str:
    if not scan["success"]:
        return "[red]failed[/red]"
    if scan["needs_review"]:
        return "[yellow]review[/yellow]"
    return "[green]ok[/green]"


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value} ms"


# --- version / serve -------------------------------------------------------


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def serve() -> None:
    """Run the HTTP service (this is what systemd starts)."""
    import uvicorn

    settings = get_settings()
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    # Create the store before the workers start, so they do not race to do it.
    store = _open_store(settings, readonly=False)
    store.sync_env_key(settings.api_key)
    has_keys = store.has_active_keys()
    store.close()
    if not has_keys:
        console.print("[red]No API key exists.[/red] Create one with: pils-service key create <name>")
        raise typer.Exit(1)
    uvicorn.run(
        "pils_service.main:app",
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,
        log_level="warning",
    )


# --- status ----------------------------------------------------------------


def _systemd_state() -> dict[str, Any]:
    if shutil.which("systemctl") is None:
        return {"state": "unavailable", "detail": "systemd not found on this machine"}
    shown = subprocess.run(
        ["systemctl", "show", SERVICE, "--property=ActiveState,SubState,MemoryCurrent,ActiveEnterTimestamp,LoadState"],
        capture_output=True,
        text=True,
    )
    props = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    if props.get("LoadState") == "not-found":
        return {"state": "not-installed"}
    memory = props.get("MemoryCurrent", "")
    return {
        "state": props.get("ActiveState", "unknown"),
        "sub_state": props.get("SubState"),
        "since": props.get("ActiveEnterTimestamp") or None,
        "memory_mb": round(int(memory) / 1024 / 1024) if memory.isdigit() else None,
    }


def _health(settings: Settings) -> dict[str, Any] | None:
    import httpx

    try:
        return httpx.get(f"http://{settings.host}:{settings.port}/health", timeout=2).json()
    except Exception:
        return None


@app.command()
def status(as_json: bool = JsonFlag) -> None:
    """Service state, health, and today's numbers."""
    settings = get_settings()
    systemd = _systemd_state()
    health = _health(settings)
    store = _open_store(settings)
    today = store.stats(_day_start_utc()) if store else None

    report = {
        "service": systemd,
        "health": health,
        "version": __version__,
        "workers": settings.workers,
        "today": today,
    }
    if as_json:
        _print_json(report)
        return

    running = health is not None and health.get("status") == "ok"
    if running:
        console.print("[bold green]● Pils Service is running[/bold green]")
    elif health is not None:
        console.print("[bold yellow]● Pils Service is degraded[/bold yellow]")
    else:
        console.print(f"[bold red]● Pils Service is down[/bold red] (no answer on {settings.host}:{settings.port})")

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("systemd", str(systemd["state"]) + (f" ({systemd['sub_state']})" if systemd.get("sub_state") else ""))
    table.add_row("version", __version__)
    if health:
        table.add_row("uptime", str(timedelta(seconds=health["uptime_seconds"])))
        table.add_row("engine loaded", str(health["engine_loaded"]))
        table.add_row("database writable", str(health["db_writable"]))
    table.add_row("workers", str(settings.workers))
    if systemd.get("memory_mb") is not None:
        table.add_row("memory", f"{systemd['memory_mb']} MB")
    if today:
        table.add_row("scans today", str(today["count"]))
        table.add_row("success rate today", _percent(today["success_rate"]))
        table.add_row("average", _ms(today["avg_ms"]))
        table.add_row("p95", _ms(today["p95_ms"]))
    else:
        table.add_row("scan log", f"none yet at {settings.db_path}")
    console.print(table)


# --- logs / show / stats ---------------------------------------------------


def _logs_table(scans: list[dict[str, Any]]) -> Table:
    table = Table()
    for column in ("Time", "ID", "Key", "Format", "Result", "Duration", "Error"):
        table.add_column(column, no_wrap=True)
    for scan in scans:
        table.add_row(*_log_cells(scan))
    return table


def _log_cells(scan: dict[str, Any]) -> list[str]:
    return [
        _local_time(scan["created_at"]),
        scan["id"],
        scan.get("key_name") or "-",
        scan["format"] or "-",
        _result_cell(scan),
        _ms(scan["duration_ms"]),
        scan["error_code"] or "",
    ]


@app.command()
def logs(
    last: int = typer.Option(20, "--last", help="How many scans to show."),
    failed: bool = typer.Option(False, "--failed", help="Only failed scans."),
    review: bool = typer.Option(False, "--review", help="Only scans that need review."),
    format_name: Optional[str] = typer.Option(None, "--format", help="Only this bank format."),
    since: Optional[str] = typer.Option(None, "--since", help="Only scans since this date."),
    key: Optional[str] = typer.Option(None, "--key", help="Only scans made with this API key (by name)."),
    follow: bool = typer.Option(False, "-f", "--follow", help="Live feed of scans."),
    as_json: bool = JsonFlag,
) -> None:
    """Most recent scans."""
    settings = get_settings()
    store = _require_store(settings)
    filters = {
        "failed": failed,
        "review": review,
        "format": format_name,
        "since": _parse_since(since) if since else None,
        "key": key,
    }
    scans = list(reversed(store.recent(last, **filters)))
    if as_json and not follow:
        _print_json(scans)
        return
    if not follow:
        console.print(_logs_table(scans))
        return

    for scan in scans:
        _follow_line(scan, as_json)
    last_id = scans[-1]["id"] if scans else ""
    try:
        while True:
            time.sleep(1)
            for scan in reversed(store.recent(200, after_id=last_id, **filters)):
                _follow_line(scan, as_json)
                last_id = scan["id"]
    except KeyboardInterrupt:
        pass


def _follow_line(scan: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(scan, ensure_ascii=False))
    else:
        console.print("  ".join(_log_cells(scan)))


@app.command()
def show(scan_id: str, as_json: bool = JsonFlag) -> None:
    """Full detail of one scan."""
    store = _require_store(get_settings())
    scan = store.get(scan_id)
    if scan is None:
        console.print(f"[red]No scan with ID {scan_id}.[/red]")
        raise typer.Exit(1)
    if as_json:
        _print_json(scan)
        return

    console.print(f"[bold]{scan['id']}[/bold]  {_result_cell(scan)}")
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("time", _local_time(scan["created_at"]))
    table.add_row("source", scan["source"])
    table.add_row("key", scan.get("key_name") or "-")
    table.add_row("format", scan["format"] or "-")
    table.add_row("error", scan["error_code"] or "-")
    table.add_row("image", f"{scan['image_bytes'] or 0} bytes, sha256 {scan['image_sha256'] or '-'}")
    console.print(table)
    if scan["result"]:
        fields = Table(title="Fields", title_justify="left")
        fields.add_column("Field")
        fields.add_column("Value")
        for name, value in scan["result"].items():
            fields.add_row(name, "[dim]null[/dim]" if value is None else str(value))
        console.print(fields)
    for warning in scan["warnings"] or []:
        console.print(f"[yellow]warning:[/yellow] {warning}")
    if scan["timing"]:
        console.print("timing: " + ", ".join(f"{stage} {ms} ms" for stage, ms in scan["timing"].items()))


@app.command()
def stats(
    today: bool = typer.Option(False, "--today", help="Today only (the default)."),
    days: Optional[int] = typer.Option(None, "--days", help="The last N days."),
    as_json: bool = JsonFlag,
) -> None:
    """Totals for a period, by format, with the most common errors."""
    store = _require_store(get_settings())
    since = _day_start_utc(days - 1) if days and not today else _day_start_utc()
    report = store.stats(since)
    if as_json:
        _print_json(report)
        return

    table = Table(title=f"Scans since {_local_time(since + '+00:00')}", title_justify="left")
    for column in ("Format", "Count", "Success", "Review", "Average", "p50", "p95"):
        table.add_column(column)
    rows = [*report["by_format"].items(), ("all", report)]
    for name, group in rows:
        table.add_row(
            name,
            str(group["count"]),
            _percent(group["success_rate"]),
            _percent(group["review_rate"]),
            _ms(group["avg_ms"]),
            _ms(group["p50_ms"]),
            _ms(group["p95_ms"]),
        )
    console.print(table)
    keys = Table(title="By API key", title_justify="left")
    for column in ("Key", "Count", "Success", "Review"):
        keys.add_column(column)
    for name, group in report["by_key"].items():
        keys.add_row(name, str(group["count"]), _percent(group["success_rate"]), _percent(group["review_rate"]))
    console.print(keys)
    if report["errors"]:
        errors = Table(title="Errors", title_justify="left")
        errors.add_column("Code")
        errors.add_column("Count")
        for code, count in report["errors"].items():
            errors.add_row(code, str(count))
        console.print(errors)


# --- test / bench ----------------------------------------------------------


def _local_pool(settings: Settings):
    from pils_service.ocr import TesseractPool

    return TesseractPool(settings.resolve_tessdata(), settings.ocr_langs, settings.ocr_psm, size=1)


@app.command()
def test(
    image: Path = typer.Argument(..., exists=True, dir_okay=False, help="Receipt image."),
    raw_text: bool = typer.Option(False, "--raw-text", help="Include the OCR text."),
    save_debug: Optional[Path] = typer.Option(None, "--save-debug", help="Write the preprocessed image here."),
    format_hint: Optional[str] = typer.Option(None, "--format", help="Skip detection and use this format."),
) -> None:
    """Run a local image through the pipeline without the HTTP layer and print the JSON."""
    from pils_service import pipeline
    from pils_service.models import error_body, new_scan_id, success_body

    settings = get_settings()
    pool = _local_pool(settings)
    scan_id = new_scan_id()
    started = time.perf_counter()
    timing: dict[str, int] = {"fetch": 0}
    try:
        outcome = pipeline.run(
            image.read_bytes(), pool, settings, format_hint=format_hint, timing=timing, debug_dir=save_debug
        )
    except pipeline.ScanError as exc:
        _print_json(error_body(scan_id, exc.code, exc.message))
        raise typer.Exit(1) from None
    timing["total"] = round((time.perf_counter() - started) * 1000)
    _print_json(success_body(scan_id, outcome, include_raw_text=raw_text))


@app.command()
def bench(
    folder: Path = typer.Argument(..., exists=True, file_okay=False, help="Folder of receipt images."),
    repeat: int = typer.Option(5, "--repeat", help="Runs per image."),
    as_json: bool = JsonFlag,
) -> None:
    """Run every image in a folder and report timings."""
    from pils_service import pipeline
    from pils_service.store import percentile

    settings = get_settings()
    images = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
    if not images:
        console.print(f"[red]No images in {folder}.[/red]")
        raise typer.Exit(1)
    pool = _local_pool(settings)

    results: list[dict[str, Any]] = []
    totals: list[int] = []
    for path in images:
        data = path.read_bytes()
        runs: list[int] = []
        entry: dict[str, Any] = {"image": path.name}
        for _ in range(repeat):
            timing: dict[str, int] = {}
            started = time.perf_counter()
            try:
                outcome = pipeline.run(data, pool, settings, timing=timing)
                entry.update(result="review" if outcome.needs_review else "ok", format=outcome.format)
            except pipeline.ScanError as exc:
                entry.update(result=exc.code, format=None)
            runs.append(round((time.perf_counter() - started) * 1000))
            entry["stages"] = timing
        entry.update(p50_ms=percentile(runs, 0.5), max_ms=max(runs))
        totals.extend(runs)
        results.append(entry)

    summary = {
        "images": len(images),
        "runs": len(totals),
        "p50_ms": percentile(totals, 0.5),
        "p95_ms": percentile(totals, 0.95),
    }
    if as_json:
        _print_json({"results": results, "summary": summary})
        return
    table = Table()
    for column in ("Image", "Format", "Result", "p50", "Max", "Preprocess", "OCR", "Parse"):
        table.add_column(column, no_wrap=True)
    for entry in results:
        stages = entry["stages"]
        table.add_row(
            entry["image"],
            entry["format"] or "-",
            entry["result"],
            _ms(entry["p50_ms"]),
            _ms(entry["max_ms"]),
            _ms(stages.get("preprocess")),
            _ms(stages.get("ocr")),
            _ms(stages.get("parse")),
        )
    console.print(table)
    console.print(
        f"{summary['images']} images, {summary['runs']} runs: "
        f"p50 [bold]{summary['p50_ms']} ms[/bold], p95 [bold]{summary['p95_ms']} ms[/bold]"
    )


# --- service ---------------------------------------------------------------


def _systemctl(action: str) -> None:
    if shutil.which("systemctl") is None:
        console.print("[red]systemd is not available on this machine.[/red]")
        raise typer.Exit(1)
    raise typer.Exit(subprocess.run(["systemctl", action, SERVICE]).returncode)


@service_app.command("start")
def service_start() -> None:
    """Start the service."""
    _systemctl("start")


@service_app.command("stop")
def service_stop() -> None:
    """Stop the service."""
    _systemctl("stop")


@service_app.command("restart")
def service_restart() -> None:
    """Restart the service."""
    _systemctl("restart")


@service_app.command("logs")
def service_logs(
    follow: bool = typer.Option(False, "-f", "--follow", help="Follow the log."),
    lines: int = typer.Option(100, "-n", "--lines", help="How many lines to show."),
) -> None:
    """Application logs and errors from journald."""
    if shutil.which("journalctl") is None:
        console.print("[red]journalctl is not available on this machine.[/red]")
        raise typer.Exit(1)
    command = ["journalctl", "-u", SERVICE, "-n", str(lines), "--no-pager"]
    if follow:
        command.append("-f")
    try:
        raise typer.Exit(subprocess.run(command).returncode)
    except KeyboardInterrupt:
        pass


# --- key / prune -----------------------------------------------------------


def _key_store(settings: Settings):
    return _open_store(settings, readonly=False)


def _no_such_key(name: str) -> None:
    console.print(f"[red]No API key named {name!r}.[/red] See: pils-service key list")
    raise typer.Exit(1)


@key_app.command("create")
def key_create(name: str = typer.Argument(..., help="A name for the key, such as the service that will use it.")) -> None:
    """Create a new API key and print it once. It works immediately, with no restart."""
    from pils_service.store import ENV_KEY_NAME, KeyExists

    if name == ENV_KEY_NAME:
        console.print(f"[red]The name {ENV_KEY_NAME!r} is reserved for PILS_SERVICE_API_KEY.[/red]")
        raise typer.Exit(1)
    store = _key_store(get_settings())
    try:
        key = store.create_key(name)
    except KeyExists:
        console.print(f"[red]A key named {name!r} already exists.[/red]")
        raise typer.Exit(1) from None
    finally:
        store.close()
    console.print(f"API key [bold]{name}[/bold] created. It is shown only once:")
    typer.echo(key)


@key_app.command("list")
def key_list(as_json: bool = JsonFlag) -> None:
    """All API keys with their request counts."""
    store = _open_store(get_settings())
    keys = store.list_keys(_day_start_utc()) if store else []
    if as_json:
        _print_json(keys)
        return
    table = Table()
    for column in ("Name", "Key", "State", "Requests", "Today", "Last used", "Created"):
        table.add_column(column, no_wrap=True)
    for key in keys:
        table.add_row(
            key["name"],
            f"{key['key_prefix']}…",
            "[red]disabled[/red]" if key["disabled"] else "[green]active[/green]",
            str(key["request_count"]),
            str(key["requests_today"]),
            _local_time(key["last_used_at"]) if key["last_used_at"] else "never",
            _local_time(key["created_at"]),
        )
    console.print(table)


@key_app.command("disable")
def key_disable(name: str) -> None:
    """Stop a key from working, keeping its history. Takes effect immediately."""
    store = _key_store(get_settings())
    found = store.set_key_disabled(name, True)
    store.close()
    if not found:
        _no_such_key(name)
    console.print(f"API key [bold]{name}[/bold] disabled.")


@key_app.command("enable")
def key_enable(name: str) -> None:
    """Turn a disabled key back on."""
    store = _key_store(get_settings())
    found = store.set_key_disabled(name, False)
    store.close()
    if not found:
        _no_such_key(name)
    console.print(f"API key [bold]{name}[/bold] enabled.")


@key_app.command("delete")
def key_delete(
    name: str,
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Remove a key for good. Its total request count is lost; its scans stay in the log."""
    from pils_service.store import ENV_KEY_NAME

    if name == ENV_KEY_NAME:
        console.print(f"[red]The {ENV_KEY_NAME!r} key comes from PILS_SERVICE_API_KEY.[/red] Remove that line from {ENV_FILE} and restart.")
        raise typer.Exit(1)
    if not yes:
        typer.confirm(f"Delete API key {name!r}? Callers using it will get 401.", abort=True)
    store = _key_store(get_settings())
    found = store.delete_key(name)
    store.close()
    if not found:
        _no_such_key(name)
    console.print(f"API key [bold]{name}[/bold] deleted.")


@app.command()
def prune() -> None:
    """Delete log rows and saved debug images older than the retention period."""
    from pils_service.main import failed_images_dir
    from pils_service.store import prune_images

    settings = get_settings()
    if not settings.db_path.exists():
        console.print(f"[yellow]No scan log yet at {settings.db_path}.[/yellow]")
        raise typer.Exit(1)
    store = _open_store(settings, readonly=False)
    rows = store.prune(settings.log_retention_days)
    images = prune_images(failed_images_dir(settings), settings.log_retention_days)
    console.print(
        f"Deleted {rows} log rows and {images} saved images older than {settings.log_retention_days} days."
    )


if __name__ == "__main__":
    app()
