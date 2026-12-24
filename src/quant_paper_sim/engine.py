"""Public paper-sim API backed exclusively by quant-execution replay."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Callable
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_data_kit import dataclass_payload
from quant_execution import (
    RUN_RESULT_SCHEMA_ID,
    SCHEMA_VERSION,
    execution_payload,
    validate_json_record,
)

from quant_paper_sim.execution import (
    MONEY_SCALE,
    CompiledReplay,
    artifact_payloads,
    compile_log,
    decimal_value,
    fixed,
    instrument_spec,
    parse_as_of,
    validate_target_inputs,
    validated_fee_rate,
)
from quant_paper_sim.execution import normalize_symbol as _normalize_symbol
from quant_paper_sim.instrument_catalog import (
    INSTRUMENT_RULE_PROFILE_VERSION,
    InstrumentCatalog,
    load_bundled_catalog,
    load_configured_catalog,
)
from quant_paper_sim.models import Holding, PortfolioState, RebalanceResult, SignalBundle
from quant_paper_sim.state import (
    PENDING_FILE,
    StateError,
    StatePaths,
    VerifiedRegularFile,
    atomic_write_bytes,
    atomic_write_json,
    durable_unlink,
    file_sha256,
    install_or_open_archive,
    is_compat_migrated_log,
    load_log,
    migrate_compatible_log,
    new_log,
    read_regular_bytes,
    regular_file_exists,
    replay_profile,
    requires_compat_migration,
    seal_log,
    sha256_payload,
    state_writer_lock,
    step_input_payload,
    validate_log,
)

_PROJECTION_FILES = (
    "execution_artifacts.json",
    "holdings.csv",
    "nav.csv",
    "portfolio.json",
    "trades.json",
)
_V2_PORTFOLIO_MARKERS = {
    "authoritative",
    "execution_log_sha256",
    "_execution",
    "authoritative_sha256",
}


def _state_paths(config_path: Path, cfg: dict[str, Any]) -> StatePaths:
    repo_root = config_path.resolve().parent.parent
    state_dir = Path(str(cfg.get("state_dir", "state")))
    if not state_dir.is_absolute():
        state_dir = repo_root / state_dir
    return StatePaths(state_dir.resolve())


def _execution_config(cfg: dict[str, Any], catalog: InstrumentCatalog) -> dict[str, object]:
    policy = str(cfg.get("stale_exit_price_policy", "last_known_signal_close"))
    if policy != "last_known_signal_close":
        raise StateError("stale_exit_price_policy must be 'last_known_signal_close'")
    profile = str(cfg.get("instrument_rule_profile", ""))
    if profile != INSTRUMENT_RULE_PROFILE_VERSION:
        raise StateError(f"instrument_rule_profile must be {INSTRUMENT_RULE_PROFILE_VERSION!r}")
    return {
        "commission_rate": validated_fee_rate(
            cfg.get("commission_rate", "0.0003"), "commission_rate"
        ),
        "stamp_duty_rate": validated_fee_rate(
            cfg.get("stamp_duty_rate", "0.0005"), "stamp_duty_rate"
        ),
        "instrument_rule_profile": profile,
        "instrument_catalog": catalog.execution_identity,
        "price_precision": "per_instrument_spec",
        "money_scale": MONEY_SCALE,
        "bar_participation_rate": "1",
        "slippage_ticks": 0,
        "seed": 42,
        "market_data_mode": "paper_research_close_not_live",
        "stale_exit_price_policy": policy,
    }


def _assert_config_compatible(
    log: dict[str, Any], cfg: dict[str, Any], catalog: InstrumentCatalog
) -> None:
    if log["execution_config"] != _execution_config(cfg, catalog):
        raise StateError(
            "execution configuration differs from the authoritative log; "
            "restore the original configuration, or back up this account and use a new empty state_dir"
        )


def _source_provenance(cfg: dict[str, Any], config_path: Path) -> dict[str, str]:
    from quant_paper_sim.readers.signals import resolve_data_path

    signal_cfg = cfg.get("signals") or {}
    if "path" not in signal_cfg:
        raise StateError("signals.path is required")
    source_path = resolve_data_path(str(signal_cfg["path"]), config_path)
    if not source_path.is_file():
        raise StateError(f"signal source does not exist: {source_path}")
    return {
        "kind": str(signal_cfg.get("source", "yaml")),
        "path": str(source_path.resolve()),
        "sha256": file_sha256(source_path),
        "market_data_semantics": "paper_research_close_not_live",
    }


def _step_record(
    signals: SignalBundle,
    *,
    source: dict[str, str],
    catalog: InstrumentCatalog,
    execution_config: dict[str, object],
) -> dict[str, Any]:
    at, trading_day = parse_as_of(signals.as_of)
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for target in signals.targets:
        spec = instrument_spec(
            target.symbol,
            commission_rate=str(execution_config["commission_rate"]),
            stamp_duty_rate=str(execution_config["stamp_duty_rate"]),
            catalog=catalog,
            observation_time=at,
            as_of_time=at,
        )
        code = spec.native_symbol.split(".", 1)[0]
        venue = spec.venue
        instrument_id = spec.instrument_id
        if instrument_id in seen:
            raise StateError(f"duplicate target instrument: {instrument_id}")
        seen.add(instrument_id)
        price_scale = int(spec.metadata["price_scale"])
        price_fixed = fixed(target.price, price_scale, f"target[{target.symbol}].price")
        price = price_fixed.to_decimal()
        weight = decimal_value(target.weight, f"target[{target.symbol}].weight")
        if weight < 0:
            raise StateError("target weights must be non-negative")
        targets.append(
            {
                "symbol": str(target.symbol).strip(),
                "native_symbol": f"{code}.{venue}",
                "instrument_id": instrument_id,
                "weight": format(weight, "f"),
                "price": format(price, "f"),
                "price_fixed": {"units": price_fixed.units, "scale": price_fixed.scale},
                "price_scale": price_scale,
                "rule_profile_id": spec.metadata["rule_profile_id"],
                "lot_size": int(spec.metadata["lot_size"]),
                "instrument_spec_sha256": sha256_payload(dataclass_payload(spec)),
            }
        )
    if not targets:
        raise StateError("signal targets are empty")
    step: dict[str, Any] = {
        "as_of": at.isoformat(),
        "trading_day": trading_day.isoformat(),
        "signal_source": {**source, **signals.regime_source},
        "targets": sorted(targets, key=lambda item: item["instrument_id"]),
        "regime_scale": format(decimal_value(signals.regime_scale, "regime_scale"), "f"),
        "cash_reserve": format(decimal_value(signals.cash_reserve, "cash_reserve"), "f"),
    }
    validate_target_inputs(step)
    step["input_sha256"] = sha256_payload(step_input_payload(step))
    return step


def _validate_replay_evidence(log: dict[str, Any], compiled: CompiledReplay) -> None:
    if len(log["steps"]) != len(compiled.steps):
        raise StateError("compiled step count differs from authoritative log")
    for persisted, view in zip(log["steps"], compiled.steps, strict=True):
        evidence = persisted.get("replay_evidence")
        if evidence is not None and evidence.get("fill_ids") != list(view.fill_ids):
            raise StateError(f"replayed fills differ at {persisted['as_of']}")
    if log["steps"]:
        expected = log["steps"][-1].get("cumulative_result")
        artifacts = compiled.runtime.engine.artifacts
        if artifacts is None:
            raise StateError("quant-execution did not produce replay artifacts")
        actual = execution_payload(artifacts.result, version=SCHEMA_VERSION)
        validate_json_record(RUN_RESULT_SCHEMA_ID, actual, SCHEMA_VERSION)
        if expected is not None and expected != actual:
            raise StateError("replayed order/fill/ledger hashes differ from authoritative evidence")


def normalize_symbol(symbol: str) -> tuple[str, str, str]:
    """Compatibility export backed by the bundled fixture-certified catalog."""

    return _normalize_symbol(symbol)


def _compile(log: dict[str, Any], catalog: InstrumentCatalog | None = None) -> CompiledReplay:
    active_catalog = catalog if catalog is not None else load_bundled_catalog()
    validated = validate_log(log)
    compiled = compile_log(validated, catalog=active_catalog)
    _validate_replay_evidence(validated, compiled)
    if (
        compiled.runtime.engine.sends_live_orders
        or compiled.runtime.engine.broker.sends_live_orders
    ):
        raise StateError("live order path is forbidden")
    return compiled


def _portfolio_from(compiled: CompiledReplay, log: dict[str, Any], as_of: str) -> PortfolioState:
    snapshot = compiled.runtime.snapshot
    cash = snapshot.cash_balances.get("CNY")
    holdings = [
        Holding(
            symbol=compiled.instrument_symbols[instrument_id],
            shares=int(quantity.to_decimal()),
            price=float(compiled.latest_prices[instrument_id]),
        )
        for instrument_id, quantity in sorted(snapshot.positions.items())
        if quantity.units != 0
    ]
    return PortfolioState(
        as_of=as_of,
        cash=float(cash.to_decimal() if cash is not None else Decimal(0)),
        holdings=holdings,
        initial_capital=float(decimal_value(log["initial_cash"], "initial_cash")),
        authoritative=True,
        execution_log_sha256=log["content_sha256"],
    )


def _latest_trades(compiled: CompiledReplay) -> list[dict[str, Any]]:
    if not compiled.steps:
        return []
    fill_ids = set(compiled.steps[-1].fill_ids)
    artifacts = compiled.runtime.engine.artifacts
    if artifacts is None:
        return []
    fees = {fee.fill_id: fee for fee in artifacts.fees}
    rows: list[dict[str, Any]] = []
    for fill in artifacts.fills:
        if fill.fill_id not in fill_ids:
            continue
        fee = fees.get(fill.fill_id)
        rows.append(
            {
                "symbol": compiled.instrument_symbols[fill.instrument_id],
                "instrument_id": fill.instrument_id,
                "side": fill.side.value,
                "shares": int(fill.quantity.to_decimal()),
                "price": float(fill.price.to_decimal()),
                "fee": float(fee.amount.to_decimal()) if fee is not None else 0.0,
                "fill_id": fill.fill_id,
                "order_id": fill.order_id,
                "event_time": fill.event_time.isoformat(),
                "source": "quant-execution actual fill",
            }
        )
    return rows


def _csv_bytes(fieldnames: list[str], rows: list[dict[str, object]]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


def _projection_bytes(
    compiled: CompiledReplay,
    log: dict[str, Any],
    portfolio: PortfolioState,
    trades: list[dict[str, Any]],
) -> dict[str, bytes]:
    portfolio_payload = portfolio.to_dict()
    artifacts = artifact_payloads(compiled)
    run_artifacts = compiled.runtime.engine.artifacts
    result = (
        execution_payload(run_artifacts.result, version=SCHEMA_VERSION)
        if run_artifacts is not None
        else None
    )
    portfolio_payload["_execution"] = {
        "authoritative_log": "execution_log.json",
        "authoritative_sha256": log["content_sha256"],
        "quant_execution_version": log["quant_execution_version"],
        "execution_schema_version": SCHEMA_VERSION,
        "market_data_mode": "paper_research_close_not_live",
        "run_result": result,
    }
    nav_rows: list[dict[str, object]] = []
    for step, view in zip(log["steps"], compiled.steps, strict=True):
        snapshot = view.snapshot
        cash = snapshot.cash_balances.get("CNY")
        nav_rows.append(
            {
                "date": step["as_of"],
                "nav": format(snapshot.nav.to_decimal(), "f"),
                "cash": format(cash.to_decimal() if cash is not None else Decimal(0), "f"),
            }
        )
    holding_rows: list[dict[str, object]] = []
    for holding in portfolio.holdings:
        market_value = Decimal(holding.shares) * Decimal(str(holding.price))
        holding_rows.append(
            {
                "symbol": holding.symbol,
                "shares": holding.shares,
                "price": format(Decimal(str(holding.price)), "f"),
                "market_value": format(market_value, "f"),
                "weight": (
                    format(market_value / Decimal(str(portfolio.nav)), "f")
                    if portfolio.nav > 0
                    else "0"
                ),
            }
        )
    return {
        "portfolio.json": json.dumps(portfolio_payload, indent=2, ensure_ascii=False).encode(
            "utf-8"
        ),
        "nav.csv": _csv_bytes(["date", "nav", "cash"], nav_rows),
        "holdings.csv": _csv_bytes(
            ["symbol", "shares", "price", "market_value", "weight"], holding_rows
        ),
        "trades.json": json.dumps(trades, indent=2, ensure_ascii=False).encode("utf-8"),
        "execution_artifacts.json": json.dumps(
            {
                "authoritative_sha256": log["content_sha256"],
                "execution_schema_version": SCHEMA_VERSION,
                **artifacts,
            },
            indent=2,
            ensure_ascii=False,
        ).encode("utf-8"),
    }


def _commit(
    paths: StatePaths,
    log: dict[str, Any],
    compiled: CompiledReplay,
    portfolio: PortfolioState,
    trades: list[dict[str, Any]],
    *,
    write_authoritative: bool = True,
    pre_authority_check: Callable[[], None] | None = None,
) -> None:
    sealed = validate_log(log)
    projections = _projection_bytes(compiled, sealed, portfolio, trades)
    paths.root.mkdir(parents=True, exist_ok=True)
    pending = {
        "schema": "quant-paper-commit/1.0.0",
        "target_authoritative_sha256": sealed["content_sha256"],
        "files": sorted(projections),
    }
    atomic_write_json(paths.pending, pending)
    for name, data in projections.items():
        atomic_write_bytes(paths.root / name, data)
    manifest = {
        "schema": "quant-paper-projections/1.0.0",
        "authoritative_sha256": sealed["content_sha256"],
        "files": {
            name: hashlib.sha256(data).hexdigest() for name, data in sorted(projections.items())
        },
    }
    atomic_write_json(paths.projection_manifest, manifest)
    if write_authoritative:
        if pre_authority_check is None:
            atomic_write_json(paths.log, sealed)
        else:
            atomic_write_json(paths.log, sealed, before_replace=pre_authority_check)
    durable_unlink(paths.pending)


def _verify_migration_archive(paths: StatePaths, log: dict[str, Any]) -> None:
    if not is_compat_migrated_log(log):
        return
    migration = log["migration"]
    archive = paths.root / migration["source_archive"]
    if not regular_file_exists(archive, "compatibility migration source archive"):
        raise StateError("compatibility migration source archive is missing")
    archive_bytes = read_regular_bytes(archive, "compatibility migration source archive")
    if hashlib.sha256(archive_bytes).hexdigest() != migration["source_file_sha256"]:
        raise StateError("compatibility migration source archive hash mismatch")
    try:
        archived = validate_log(json.loads(archive_bytes))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError("compatibility migration source archive is not valid JSON") from exc
    source_identity = (
        archived.get("schema"),
        archived.get("quant_paper_sim_version"),
        archived.get("quant_execution_version"),
    )
    expected_identity = (
        migration["source_schema"],
        migration["source_quant_paper_sim_version"],
        migration["source_quant_execution_version"],
    )
    if (
        source_identity != expected_identity
        or archived["content_sha256"] != migration["source_content_sha256"]
    ):
        raise StateError("compatibility migration source archive identity mismatch")
    if replay_profile(archived) != migration["replay_profile"]:
        raise StateError("compatibility migration source archive replay profile mismatch")
    _verify_migration_archive(paths, archived)


def _migrate_compatible_authority(
    paths: StatePaths, prior: dict[str, Any]
) -> tuple[dict[str, Any], VerifiedRegularFile]:
    source_bytes = read_regular_bytes(paths.log, "prior authoritative execution log")
    try:
        source_log = validate_log(json.loads(source_bytes))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError("prior authoritative execution log changed during migration") from exc
    if source_log != prior:
        raise StateError("prior authoritative execution log changed during migration")
    source_file_hash = hashlib.sha256(source_bytes).hexdigest()
    migrated = migrate_compatible_log(prior, source_file_sha256=source_file_hash)
    archive = paths.root / migrated["migration"]["source_archive"]
    try:
        archive_guard = install_or_open_archive(archive, source_bytes)
    except StateError as exc:
        if "content changed" in str(exc):
            raise StateError("prior authoritative log archive conflicts with source bytes") from exc
        raise
    try:
        _verify_migration_archive(paths, migrated)
        archive_guard.read_and_verify()
    except Exception:
        archive_guard.close()
        raise
    return migrated, archive_guard


def _validate_pending_marker(paths: StatePaths) -> dict[str, Any] | None:
    if not regular_file_exists(paths.pending, f"pending commit marker {PENDING_FILE}"):
        return None
    try:
        pending = json.loads(
            read_regular_bytes(paths.pending, f"pending commit marker {PENDING_FILE}")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"damaged pending commit marker {PENDING_FILE}: {exc}") from exc
    expected_keys = {"schema", "target_authoritative_sha256", "files"}
    target = pending.get("target_authoritative_sha256") if isinstance(pending, dict) else None
    valid_hash = (
        isinstance(target, str)
        and len(target) == 64
        and all(character in "0123456789abcdef" for character in target)
    )
    if (
        not isinstance(pending, dict)
        or set(pending) != expected_keys
        or pending.get("schema") != "quant-paper-commit/1.0.0"
        or pending.get("files") != list(_PROJECTION_FILES)
        or not valid_hash
    ):
        raise StateError("damaged pending commit marker")
    return pending


def _read_legacy_portfolio(paths: StatePaths) -> dict[str, Any]:
    try:
        legacy = json.loads(read_regular_bytes(paths.portfolio, "legacy portfolio projection"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"legacy portfolio cannot be read for migration: {exc}") from exc
    if not isinstance(legacy, dict):
        raise StateError("legacy portfolio must be a JSON object")
    return legacy


def _assert_no_v2_residue_without_log(paths: StatePaths, pending: dict[str, Any] | None) -> None:
    residue: list[str] = []
    if pending is not None:
        residue.append(PENDING_FILE)
    if regular_file_exists(paths.projection_manifest, "projection manifest"):
        residue.append(paths.projection_manifest.name)
    if regular_file_exists(paths.execution_artifacts, "execution artifacts projection"):
        residue.append(paths.execution_artifacts.name)
    if regular_file_exists(paths.portfolio, "portfolio projection"):
        portfolio = _read_legacy_portfolio(paths)
        markers = sorted(_V2_PORTFOLIO_MARKERS & portfolio.keys())
        if markers:
            residue.append(f"portfolio.json markers={markers}")
    if residue:
        raise StateError(
            "authoritative execution log is missing while v2 state residue exists "
            f"({', '.join(residue)}); do not trust projections or recreate the log—"
            "restore execution_log.json from backup or archive the state directory and run init"
        )


def _legacy_cash_only_log(
    paths: StatePaths, cfg: dict[str, Any], catalog: InstrumentCatalog
) -> dict[str, Any]:
    if not regular_file_exists(paths.portfolio, "legacy portfolio projection"):
        raise StateError(
            "authoritative execution log is missing; run quant-paper init --config <path>"
        )
    legacy = _read_legacy_portfolio(paths)
    holdings = legacy.get("holdings") or []
    if any(int(row.get("shares", 0)) != 0 for row in holdings):
        raise StateError(
            "legacy portfolio contains holdings and cannot be migrated losslessly; "
            "archive the state directory, then run quant-paper init"
        )
    if "cash" not in legacy:
        raise StateError(
            "legacy cash-only portfolio has no explicit cash; archive the state directory, "
            "then run quant-paper init"
        )
    return new_log(
        initial_cash=legacy["cash"],
        execution_config=_execution_config(cfg, catalog),
        migration={
            "kind": "legacy_cash_only",
            "source": "portfolio.json",
            "source_sha256": file_sha256(paths.portfolio),
        },
    )


def _load_or_migrate(
    paths: StatePaths,
    cfg: dict[str, Any],
    catalog: InstrumentCatalog,
    *,
    initial_capital: float,
    allow_fresh_step_bootstrap: bool = False,
) -> dict[str, Any]:
    pending = _validate_pending_marker(paths)
    if regular_file_exists(paths.log, "authoritative execution log path"):
        log = load_log(paths.log)
        _verify_migration_archive(paths, log)
        _assert_config_compatible(log, cfg, catalog)
        return log
    _assert_no_v2_residue_without_log(paths, pending)
    if allow_fresh_step_bootstrap and not regular_file_exists(
        paths.portfolio, "legacy portfolio projection"
    ):
        return new_log(
            initial_cash=initial_capital,
            execution_config=_execution_config(cfg, catalog),
            migration={"kind": "fresh_step_bootstrap", "source": "quant-paper step"},
        )
    return _legacy_cash_only_log(paths, cfg, catalog)


def initialize(config_path: Path) -> RebalanceResult:
    from quant_paper_sim.readers.signals import load_config

    cfg = load_config(config_path)
    catalog = load_configured_catalog(cfg, config_path)
    paths = _state_paths(config_path, cfg)
    initial_capital = float(cfg.get("initial_capital", 100_000))
    with state_writer_lock(paths.root):
        if any(entry.name != ".paper_state.lock" for entry in paths.root.iterdir()):
            raise StateError(
                "init requires an empty state directory; existing account files were preserved. "
                "Use quant-paper backup, then configure a new empty state_dir for a new account"
            )
        log = new_log(
            initial_cash=initial_capital,
            execution_config=_execution_config(cfg, catalog),
        )
        compiled = _compile(log, catalog)
        portfolio = _portfolio_from(compiled, log, "init")
        result = RebalanceResult(portfolio=portfolio, trades=[])
        _commit(paths, log, compiled, portfolio, [])
        return result


def status(config_path: Path) -> PortfolioState:
    from quant_paper_sim.readers.signals import load_config

    cfg = load_config(config_path)
    catalog = load_configured_catalog(cfg, config_path)
    paths = _state_paths(config_path, cfg)
    initial_capital = float(cfg.get("initial_capital", 100_000))
    with state_writer_lock(paths.root):
        authority_existed = regular_file_exists(paths.log, "authoritative execution log path")
        log = _load_or_migrate(paths, cfg, catalog, initial_capital=initial_capital)
        compiled = _compile(log, catalog)
        as_of = log["steps"][-1]["as_of"] if log["steps"] else "init"
        portfolio = _portfolio_from(compiled, log, as_of)
        trades = _latest_trades(compiled)
        _commit(
            paths,
            log,
            compiled,
            portfolio,
            trades,
            write_authoritative=not authority_existed,
        )
        return portfolio


def _is_existing_step(log: dict[str, Any], step: dict[str, Any]) -> bool:
    matching = [item for item in log["steps"] if item["as_of"] == step["as_of"]]
    if matching:
        if matching[0]["input_sha256"] != step["input_sha256"]:
            raise StateError("conflicting paper step content for the same as_of")
        return True
    if log["steps"] and step["as_of"] <= log["steps"][-1]["as_of"]:
        raise StateError("paper steps must be appended in strictly increasing as_of order")
    return False


def preflight(config_path: Path) -> dict[str, Any]:
    """Read inputs and saved state prerequisites, without replay, locks or writes."""
    from quant_paper_sim.readers.signals import load_config, load_signals, resolve_data_path

    config_hash = file_sha256(config_path)
    cfg = load_config(config_path)
    catalog = load_configured_catalog(cfg, config_path)
    execution_config = _execution_config(cfg, catalog)
    paths = _state_paths(config_path, cfg)
    log = _load_or_migrate(
        paths,
        cfg,
        catalog,
        initial_capital=float(cfg.get("initial_capital", 100_000)),
        allow_fresh_step_bootstrap=True,
    )
    source = _source_provenance(cfg, config_path)
    regime_path = (cfg.get("regime") or {}).get("path")
    inputs = {config_path: config_hash, Path(source["path"]): source["sha256"]}
    if regime_path:
        path = resolve_data_path(str(regime_path), config_path)
        inputs[path] = file_sha256(path)
    step = _step_record(
        load_signals(cfg, config_path),
        source=source,
        catalog=catalog,
        execution_config=execution_config,
    )
    existing = _is_existing_step(log, step)
    if any(file_sha256(path) != digest for path, digest in inputs.items()):
        raise StateError("paper input changed during preflight; retry with stable inputs")
    return {
        "schema_version": "quant.paper-preflight/v1",
        "software_preflight": "pass",
        "read_only": True,
        "investable": False,
        "scope": "signals_configuration_and_saved_state_prerequisites",
        "market_data_semantics": "paper_research_close_not_live",
        "as_of": step["as_of"],
        "symbols": len(step["targets"]),
        "rows": len(step["targets"]),
        "config_sha256": config_hash,
        "signal_source": step["signal_source"],
        "input_sha256": step["input_sha256"],
        "instrument_catalog": catalog.execution_identity,
        "saved_state": {
            "authoritative_log_exists": paths.log.is_file(),
            "steps": len(log["steps"]),
            "compatible_migration_required": requires_compat_migration(log),
            "same_step_already_saved": existing,
        },
        "limitations": [
            "No strategy execution, account replay, order generation or state writes",
            "Saved state structure, configuration and archives checked; replay evidence not checked",
            "Preflight does not lock inputs; step revalidates before execution",
            "Research-close prices and fixture catalog do not certify real market tradability",
        ],
    }


def run_step(config_path: Path) -> RebalanceResult:
    from quant_paper_sim.readers.signals import load_config, load_signals

    cfg = load_config(config_path)
    catalog = load_configured_catalog(cfg, config_path)
    execution_config = _execution_config(cfg, catalog)
    paths = _state_paths(config_path, cfg)
    initial_capital = float(cfg.get("initial_capital", 100_000))
    with state_writer_lock(paths.root):
        archive_guard: VerifiedRegularFile | None = None
        try:
            log = _load_or_migrate(
                paths,
                cfg,
                catalog,
                initial_capital=initial_capital,
                allow_fresh_step_bootstrap=True,
            )
            if requires_compat_migration(log):
                log, archive_guard = _migrate_compatible_authority(paths, log)
            source = _source_provenance(cfg, config_path)
            signals = load_signals(cfg, config_path)
            step = _step_record(
                signals,
                source=source,
                catalog=catalog,
                execution_config=execution_config,
            )

            if _is_existing_step(log, step):
                compiled = _compile(log, catalog)
                portfolio = _portfolio_from(compiled, log, step["as_of"])
                trades = _latest_trades(compiled)
                _commit(
                    paths,
                    log,
                    compiled,
                    portfolio,
                    trades,
                    pre_authority_check=(
                        archive_guard.read_and_verify if archive_guard is not None else None
                    ),
                )
                return RebalanceResult(portfolio=portfolio, trades=trades)
            candidate = deepcopy(log)
            candidate["steps"].append(step)
            candidate = seal_log(candidate)
            compiled = compile_log(candidate, catalog=catalog)
            artifacts = compiled.runtime.engine.artifacts
            if artifacts is None:
                raise StateError("quant-execution did not produce artifacts")
            candidate["steps"][-1]["replay_evidence"] = {
                "fill_ids": list(compiled.steps[-1].fill_ids),
                "event_ids": list(compiled.steps[-1].event_ids),
            }
            candidate["steps"][-1]["cumulative_result"] = execution_payload(
                artifacts.result, version=SCHEMA_VERSION
            )
            validate_json_record(
                RUN_RESULT_SCHEMA_ID,
                candidate["steps"][-1]["cumulative_result"],
                SCHEMA_VERSION,
            )
            candidate = seal_log(candidate)
            compiled = _compile(candidate, catalog)
            portfolio = _portfolio_from(compiled, candidate, step["as_of"])
            trades = _latest_trades(compiled)
            _commit(
                paths,
                candidate,
                compiled,
                portfolio,
                trades,
                pre_authority_check=(
                    archive_guard.read_and_verify if archive_guard is not None else None
                ),
            )
            return RebalanceResult(portfolio=portfolio, trades=trades)
        finally:
            if archive_guard is not None:
                archive_guard.close()


def rebalance(
    portfolio: PortfolioState,
    signals: SignalBundle,
    *,
    commission_rate: float = 0.0003,
) -> RebalanceResult:
    """Compatibility API; cash-only input is executed through quant-execution."""

    if portfolio.holdings:
        raise StateError(
            "rebalance compatibility input with holdings cannot be migrated losslessly; "
            "use run_step with an authoritative execution log"
        )
    initial = decimal_value(portfolio.cash, "portfolio.cash")
    if initial <= 0:
        raise StateError(
            "portfolio.cash must be positive for cash-only compatibility rebalance; "
            "initial_capital cannot recreate depleted cash"
        )
    catalog = load_bundled_catalog()
    execution_config = _execution_config(
        {
            "commission_rate": commission_rate,
            "stamp_duty_rate": "0.0005",
            "instrument_rule_profile": INSTRUMENT_RULE_PROFILE_VERSION,
            "stale_exit_price_policy": "last_known_signal_close",
        },
        catalog,
    )
    log = new_log(initial_cash=initial, execution_config=execution_config)
    step = _step_record(
        signals,
        source={
            "kind": "python_api",
            "path": "in_memory",
            "sha256": sha256_payload(signals.to_dict()),
            "market_data_semantics": "paper_research_close_not_live",
        },
        catalog=catalog,
        execution_config=execution_config,
    )
    log["steps"].append(step)
    log = seal_log(log)
    compiled = _compile(log, catalog)
    result_portfolio = _portfolio_from(compiled, log, step["as_of"])
    return RebalanceResult(portfolio=result_portfolio, trades=_latest_trades(compiled))


def load_portfolio(path: Path, initial_capital: float) -> PortfolioState:
    """Read a legacy projection only; never used to restore authoritative execution state."""

    if not path.is_file():
        return PortfolioState(as_of="", cash=initial_capital, initial_capital=initial_capital)
    data = json.loads(path.read_text(encoding="utf-8"))
    holdings = [
        Holding(
            symbol=str(row["symbol"]),
            shares=int(row["shares"]),
            price=float(row["price"]),
        )
        for row in data.get("holdings") or []
    ]
    return PortfolioState(
        as_of=str(data.get("as_of", "")),
        cash=float(data.get("cash", initial_capital)),
        holdings=holdings,
        initial_capital=float(data.get("initial_capital", initial_capital)),
        authoritative=False,
        execution_log_sha256="",
    )


def save_portfolio(path: Path, portfolio: PortfolioState) -> None:
    """Compatibility projection writer; authoritative CLI state uses `_commit`."""

    atomic_write_json(path, portfolio.to_dict())


def append_nav(nav_path: Path, portfolio: PortfolioState) -> None:
    rows: list[dict[str, object]] = []
    if nav_path.is_file():
        with nav_path.open(encoding="utf-8", newline="") as handle:
            rows.extend(csv.DictReader(handle))
    rows.append({"date": portfolio.as_of, "nav": portfolio.nav, "cash": portfolio.cash})
    atomic_write_bytes(nav_path, _csv_bytes(["date", "nav", "cash"], rows))


def write_holdings_csv(path: Path, portfolio: PortfolioState) -> None:
    rows = [
        {
            "symbol": holding.symbol,
            "shares": holding.shares,
            "price": holding.price,
            "market_value": holding.market_value,
            "weight": holding.market_value / portfolio.nav if portfolio.nav > 0 else 0,
        }
        for holding in portfolio.holdings
    ]
    atomic_write_bytes(
        path,
        _csv_bytes(["symbol", "shares", "price", "market_value", "weight"], rows),
    )
