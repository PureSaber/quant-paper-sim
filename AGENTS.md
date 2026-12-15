# quant-paper-sim

Thin paper-trading CLI over the exact `quant-execution` v0.5.1 dependency.

## Invariants

- `state/execution_log.json` is authoritative; compatibility JSON/CSV files are projections.
- New logs record exact versions 0.2.2/0.5.1. Prior 0.2.1/0.4.1 logs keep causal opening;
  historical 0.2.0/0.2.0 logs use only the explicit frozen-opening compatibility profile.
  Unknown tuples fail closed.
- `status` must not rewrite prior authoritative bytes. The first appended step must preserve a
  byte-identical, hash-anchored immediate archive and verify any nested historical archive before
  committing migrated authority.
- Missing journals plus any v2 pending/projection evidence must fail closed; never migrate v2
  projection cash as a legacy portfolio.
- Cash, positions, NAV, orders, fills and fees must come from `quant-execution` replay.
- Never add a direct signal-to-holdings or signal-to-cash mutation path.
- Preserve `quant-paper init|step|status --config ...` and `configs/pipeline.yaml` path behavior.
- Generated signal-close bars must remain explicitly marked research-only and not-live.
- Sell fills must settle into the ledger before buy intents are risk-checked.
- Code-range rule profiles classify product rules only and must never establish instrument
  identity or tradability.
- Instrument identity must resolve uniquely through the configured versioned PIT catalog before
  rule metadata is checked. Catalog identity and canonical content hash belong in the
  authoritative execution configuration; local filesystem paths do not.
- The bundled catalog is fixture-certified only. Its 2025-01-01 effective boundary is fixture
  applicability, not listing history; never describe it as full-market or market-data-certified.
- Board lot and price precision must come from the resolved `InstrumentSpec`; stocks use scale 2
  and certified ETFs use scale 3.
- Quote currency, settlement currency and calendar must match the versioned rule profile; current
  A-share/ETF profiles require `CNY`, `CNY` and `CN-A-SHARE` respectively.
- Commission and stamp-duty rates must remain finite, non-negative and capped before replay.
- CSV `top_n`, factors, prices and explicit weights must be validated without fallback weighting.
- Do not add broker credentials, live adapters or order-transmission code.

## Commands

按 README 的 Commands 安装锁定依赖。Studio 的 paper-sim 模板使用同一组 preflight、step、verify 命令。
只检查现有账户时使用 preflight 和 verify。init、step 会写入状态，status 可重建投影，测试写入请使用独立临时目录。

```bash
quant-paper preflight --config configs/default.yaml
python -m pytest -q tests/test_preflight.py tests/test_recovery.py
ruff check src tests
pytest --cov=quant_paper_sim --cov-branch --cov-report=term-missing --cov-fail-under=80 -q
```

CI must remain green on Python3.10,3.11 and3.12.
