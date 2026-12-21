"""
orchestration/portfolio.py

Phase 2 portfolio document: N StrategyInstance workers, shared risk, schedule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from orchestration.schedule import Schedule, ScheduleError, parse_schedule
from orchestration.strategy_instance import (
    StrategyInstance,
    StrategyInstanceError,
    _load_raw,
    load_strategy_instance,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class PortfolioError(ValueError):
    """Invalid portfolio config."""


@dataclass(frozen=True)
class PortfolioRisk:
    daily_loss_limit_cents: int | None = None
    max_concurrent_positions: int | None = None
    max_drawdown_pct: float | None = None
    max_position_cents: int | None = None


@dataclass(frozen=True)
class PortfolioRuntime:
    poll_seconds: float = 15.0
    spawn_stagger_seconds: float = 3.0
    max_runtime_minutes: float | None = None
    restart: Literal["never"] = "never"


@dataclass(frozen=True)
class PortfolioPersistence:
    gate_path: str | None = None
    log_file: str | None = None


@dataclass(frozen=True)
class PortfolioWorker:
    instance_path: Path
    instance: StrategyInstance
    enabled: bool = True


@dataclass(frozen=True)
class Portfolio:
    id: str
    workers: tuple[PortfolioWorker, ...]
    env: str | None = None
    enabled: bool = True
    risk: PortfolioRisk = field(default_factory=PortfolioRisk)
    schedule: Schedule | None = None
    runtime: PortfolioRuntime = field(default_factory=PortfolioRuntime)
    persistence: PortfolioPersistence = field(default_factory=PortfolioPersistence)

    @property
    def enabled_workers(self) -> tuple[PortfolioWorker, ...]:
        return tuple(w for w in self.workers if w.enabled and w.instance.enabled)


def load_portfolio(path: str | Path) -> Portfolio:
    path = Path(path)
    if not path.is_file():
        raise PortfolioError(f"Portfolio file not found: {path}")
    raw = _load_raw(path)
    if not isinstance(raw, dict):
        raise PortfolioError(f"Portfolio file must be a mapping: {path}")
    if "strategy" in raw and "workers" not in raw:
        raise PortfolioError(
            f"{path} looks like a StrategyInstance (has 'strategy'). "
            "Use main.py --instance for a single worker, or a portfolio "
            "document with a 'workers' list."
        )
    return parse_portfolio(raw, source=path)


def parse_portfolio(data: dict[str, Any], *, source: Path | None = None) -> Portfolio:
    if not isinstance(data, dict):
        raise PortfolioError("Portfolio must be a mapping")

    portfolio_id = str(data.get("id") or "").strip()
    if not portfolio_id:
        raise PortfolioError("Portfolio.id is required")

    env = data.get("env")
    if env is not None:
        env = str(env).strip().lower()
        if env not in ("production", "demo"):
            raise PortfolioError("Portfolio.env must be production, demo, or omitted")

    workers_raw = data.get("workers")
    if not isinstance(workers_raw, list) or not workers_raw:
        raise PortfolioError("Portfolio.workers must be a non-empty list")

    base = source.parent if source is not None else REPO_ROOT
    workers: list[PortfolioWorker] = []
    seen: set[str] = set()
    for i, item in enumerate(workers_raw):
        worker = _parse_worker(item, i, base=base)
        if worker.instance.id in seen:
            raise PortfolioError(
                f"Duplicate instance id {worker.instance.id!r} in portfolio"
            )
        seen.add(worker.instance.id)
        workers.append(worker)

    risk_raw = data.get("risk") or {}
    if not isinstance(risk_raw, dict):
        raise PortfolioError("Portfolio.risk must be a mapping")
    risk = PortfolioRisk(
        daily_loss_limit_cents=_opt_int(risk_raw.get("daily_loss_limit_cents")),
        max_concurrent_positions=_opt_int(risk_raw.get("max_concurrent_positions")),
        max_drawdown_pct=_opt_float(risk_raw.get("max_drawdown_pct")),
        max_position_cents=_opt_int(risk_raw.get("max_position_cents")),
    )
    if risk.max_concurrent_positions is not None and risk.max_concurrent_positions < 1:
        raise PortfolioError("risk.max_concurrent_positions must be >= 1")
    if risk.daily_loss_limit_cents is not None and risk.daily_loss_limit_cents < 0:
        raise PortfolioError("risk.daily_loss_limit_cents must be >= 0")

    try:
        schedule = parse_schedule(data.get("schedule"))
    except ScheduleError as exc:
        raise PortfolioError(str(exc)) from exc

    rt_raw = data.get("runtime") or {}
    if not isinstance(rt_raw, dict):
        raise PortfolioError("Portfolio.runtime must be a mapping")
    restart = str(rt_raw.get("restart") or "never").strip().lower()
    if restart != "never":
        raise PortfolioError("runtime.restart must be 'never' (no autostart)")
    poll = _opt_float(rt_raw.get("poll_seconds"))
    stagger = _opt_float(rt_raw.get("spawn_stagger_seconds"))
    runtime = PortfolioRuntime(
        poll_seconds=15.0 if poll is None else poll,
        spawn_stagger_seconds=3.0 if stagger is None else stagger,
        max_runtime_minutes=_opt_float(rt_raw.get("max_runtime_minutes")),
        restart="never",
    )
    if runtime.poll_seconds <= 0 or runtime.spawn_stagger_seconds < 0:
        raise PortfolioError("runtime poll/stagger seconds must be >= 0 (poll > 0)")

    pers_raw = data.get("persistence") or {}
    if not isinstance(pers_raw, dict):
        raise PortfolioError("Portfolio.persistence must be a mapping")
    persistence = PortfolioPersistence(
        gate_path=_opt_str(pers_raw.get("gate_path")),
        log_file=_opt_str(pers_raw.get("log_file")),
    )

    if env == "production":
        for worker in workers:
            if ".demo." in worker.instance_path.name.lower():
                raise PortfolioError(
                    f"Refusing demo instance on a production portfolio: "
                    f"{worker.instance_path}"
                )

    return Portfolio(
        id=portfolio_id,
        env=env,
        enabled=bool(data.get("enabled", True)),
        workers=tuple(workers),
        risk=risk,
        schedule=schedule,
        runtime=runtime,
        persistence=persistence,
    )


def default_gate_path(portfolio: Portfolio) -> Path:
    from config import resolve_runtime_path

    raw = portfolio.persistence.gate_path or f"kalshi_bot_{portfolio.id}.gate.db"
    return Path(resolve_runtime_path(raw))


def _parse_worker(item: Any, index: int, *, base: Path) -> PortfolioWorker:
    if not isinstance(item, dict):
        raise PortfolioError(f"workers[{index}] must be a mapping")
    ref = item.get("instance")
    if not ref or not isinstance(ref, str):
        raise PortfolioError(f"workers[{index}].instance path is required")
    path = _resolve_instance_path(ref, base=base)
    try:
        inst = load_strategy_instance(path)
    except StrategyInstanceError as exc:
        raise PortfolioError(
            f"workers[{index}] failed to load {path}: {exc}"
        ) from exc
    enabled = bool(item.get("enabled", True))
    return PortfolioWorker(instance_path=path, instance=inst, enabled=enabled)


def _resolve_instance_path(ref: str, *, base: Path) -> Path:
    p = Path(ref)
    candidates = []
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(base / p)
        candidates.append(REPO_ROOT / p)
        candidates.append(Path.cwd() / p)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    raise PortfolioError(f"Instance file not found: {ref}")


def _opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
