import json

import pytest

from quant_paper_sim import cli, state


@pytest.mark.parametrize("compatible", [True, False])
def test_doctor_without_account(tmp_path, monkeypatch, capsys, compatible):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(state, "paper_sim_version", state.CURRENT_PAPER_SIM_VERSION)
    monkeypatch.setattr(
        state, "execution_version", state.CURRENT_EXECUTION_VERSION if compatible else "9.9.9"
    )
    if compatible:
        cli.main(["doctor"])
    else:
        with pytest.raises(SystemExit) as failure:
            cli.main(["doctor"])
        assert failure.value.code == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == ("compatible" if compatible else "blocked")
    assert report["account_checked"] is False
    assert report["versions"]["quant-execution"]["required"] == state.CURRENT_EXECUTION_VERSION
    assert not list(tmp_path.iterdir())


def test_compare_verified_replays_is_read_only(tmp_path, capsys):
    from test_recovery import account, files

    config, _, root, _ = account(tmp_path)
    before = files(root)
    args = ["verify", "--config", str(config)]
    cli.main(args)
    saved = json.loads(capsys.readouterr().out)
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps(saved))
    cli.main(args + ["--baseline", str(receipt)])
    assert json.loads(capsys.readouterr().out)["baseline_match"]
    for key in ("nav.csv", "holdings.csv", "trades.json"):
        changed = {**saved, "replay_digests": {**saved["replay_digests"], key: "0" * 64}}
        receipt.write_text(json.dumps(changed))
        with pytest.raises(SystemExit) as failure:
            cli.main(args + ["--baseline", str(receipt)])
        assert failure.value.code == 2
    assert files(root) == before
