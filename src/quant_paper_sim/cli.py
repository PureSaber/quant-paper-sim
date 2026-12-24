from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml
from quant_execution import ReplayError

from quant_paper_sim import state
from quant_paper_sim.engine import initialize, preflight, run_step, status
from quant_paper_sim.recovery import backup_state, restore_state, verify_state
from quant_paper_sim.state import StateError


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Paper trading simulator")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Check imported package versions without reading any account")
    for command, help_text in (
        ("step", "Load research-close signals and execute a paper rebalance"),
        ("init", "Initialize a new cash account in an empty state directory"),
        ("status", "Replay authoritative state and print its portfolio projection"),
        ("preflight", "Read and validate inputs without replaying or modifying the account"),
        ("verify", "Replay and inspect saved account evidence without modifying files"),
        ("backup", "Create an independent verified authoritative journal backup"),
        ("restore", "Restore a verified backup to an empty state directory"),
    ):
        item = sub.add_parser(command, help=help_text)
        item.add_argument("--config", required=True)
        if command == "verify":
            item.add_argument(
                "--baseline",
                type=Path,
                help="Compare with a previous verify JSON for the identical journal",
            )
        if command == "backup":
            item.add_argument("--out", required=True, type=Path)
        elif command == "restore":
            item.add_argument("--backup", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.command == "doctor":
        versions = {
            "quant-paper-sim": {
                "required": state.CURRENT_PAPER_SIM_VERSION,
                "imported": state.paper_sim_version,
            },
            "quant-execution": {
                "required": state.CURRENT_EXECUTION_VERSION,
                "imported": state.execution_version,
            },
        }
        compatible = all(item["required"] == item["imported"] for item in versions.values())
        print(
            json.dumps(
                {
                    "status": "compatible" if compatible else "blocked",
                    "versions": versions,
                    "account_checked": False,
                    "next_step": (
                        "版本匹配。请用 preflight 检查配置，已有账户再用 verify 核对账本。"
                        if compatible
                        else "版本不匹配。切换到该仓锁定的独立环境，检查 Python 搜索路径，保留原始账户文件。"
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if not compatible:
            raise SystemExit(2)
        return
    config_path = Path(args.config)
    try:
        if args.command in {"verify", "backup", "restore"}:
            if args.command == "backup":
                evidence = backup_state(config_path, args.out)
            elif args.command == "restore":
                evidence = restore_state(config_path, args.backup)
            else:
                evidence = verify_state(config_path)
                if args.baseline:
                    baseline = json.loads(args.baseline.read_text(encoding="utf-8-sig"))
                    if not isinstance(baseline, dict):
                        raise StateError("Expected a verify JSON object")
                    for report in (baseline, evidence):
                        if (
                            report.get("replay_verified") is not True
                            or report.get("projection_status") != "complete"
                            or report.get("pending_commit") is not False
                        ):
                            raise StateError("Both receipts require complete, verified projections")
                    if baseline.get("journal_file_sha256") != evidence["journal_file_sha256"]:
                        raise StateError("Journal changed. Compare identical saved account inputs.")
                    known = baseline.get("replay_digests")
                    if not isinstance(known, dict):
                        raise StateError(
                            "Baseline has no replay digests. Re-run verify in the original environment."
                        )
                    changes = [
                        name
                        for name, digest in evidence["replay_digests"].items()
                        if known.get(name) != digest
                    ]
                    if changes:
                        raise StateError(f"Replay mismatch: {', '.join(changes)}")
                    evidence["baseline_match"] = True
            print(json.dumps(evidence, indent=2, ensure_ascii=False))
            return
        if args.command == "preflight":
            print(json.dumps(preflight(config_path), indent=2, ensure_ascii=False))
            return
        if args.command == "init":
            result = initialize(config_path)
            print(f"initialized authoritative paper ledger cash={result.portfolio.cash:.2f}")
            return
        if args.command == "step":
            result = run_step(config_path)
            print(
                f"paper step as_of={result.portfolio.as_of} nav={result.portfolio.nav:.2f} "
                f"holdings={len(result.portfolio.holdings)} fills={len(result.trades)}"
            )
            return
        portfolio = status(config_path)
        print(json.dumps(portfolio.to_dict(), indent=2, ensure_ascii=False))
    except (StateError, ReplayError, ValueError, OSError, yaml.YAMLError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
