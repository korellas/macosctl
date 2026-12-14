"""Production ``macosctl status`` rendering and JSON contract."""

from __future__ import annotations

import json
import io
import runpy
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from macosctl import collect, model, status  # noqa: E402


def _service(
    name: str,
    port: int,
    *,
    managed: bool = True,
    lifecycle: str = "active",
) -> model.MergedService:
    return model.MergedService(
        name=name,
        label=f"com.korellas.{name}",
        port=port,
        group="demo",
        managed=managed,
        exec_argv=("/usr/bin/true",),
        depends_on=(),
        mem_budget=None,
        env=(),
        working_directory="/tmp",
        lifecycle=lifecycle,
        sources=(model.Provenance("name", "30-demo.toml"),),
    )


def _fixture():
    services = (
        _service("litellm", 4000),
        _service("mlx-large", 8011),
        _service("ollama", 11434),
        _service("postgres", 5432),
        _service("redis", 6379, lifecycle="masked"),
        _service("dev-proxy", 8080, managed=False),
    )
    observed = collect.SystemState(
        installed_labels=frozenset({
            "com.korellas.litellm",
            "com.korellas.mlx-large",
            "com.korellas.ollama",
        }),
        jobs={
            "com.korellas.litellm": collect.Job(
                "com.korellas.litellm", True, "running", 100
            ),
            "com.korellas.mlx-large": collect.Job(
                "com.korellas.mlx-large", True, "running", 200
            ),
        },
        listeners=(
            collect.Listener(4000, 101, "python"),
            collect.Listener(11434, 301, "ollama"),
            collect.Listener(8080, 401, "node"),
        ),
        ppids={101: 100, 301: 1, 401: 1},
        disabled_overrides={
            "com.korellas.litellm": False,
            "com.korellas.redis": True,
        },
    )
    return services, observed


def test_build_rows_classifies_every_human_status():
    services, observed = _fixture()

    rows = status.build_rows(services, observed)

    assert {row.name: row.display_state for row in rows} == {
        "litellm": "running",
        "mlx-large": "unknown",
        "ollama": "conflict",
        "postgres": "error",
        "redis": "masked",
        "dev-proxy": "external",
    }


def test_running_row_prefers_the_owned_listener_pid_over_a_foreign_listener():
    service = _service("demo", 7777)
    observed = collect.SystemState(
        installed_labels=frozenset({service.label}),
        jobs={service.label: collect.Job(service.label, True, "running", 100)},
        listeners=(
            collect.Listener(7777, 900, "foreign"),
            collect.Listener(7777, 101, "owned"),
        ),
        ppids={900: 1, 101: 100},
        disabled_overrides={},
    )

    row = status.build_rows((service,), observed)[0]

    assert row.state == "running"
    assert row.pid == 101


def test_render_text_uses_approved_badges_and_right_aligned_numbers():
    services, observed = _fixture()
    output = status.render_text(status.build_rows(services, observed), width=100, color=False)

    for badge in (
        "● RUNNING", "? UNKNOWN", "▲ CONFLICT", "× ERROR", "◎ MASKED", "◇ EXTERNAL"
    ):
        assert badge in output
    assert "STATE" in output and "SERVICE" in output and "PORT" in output and "BOOT" in output
    assert ":4000" not in output
    assert "\x1b[" not in output

    lines = output.splitlines()
    service_rows = [line for line in lines if any(s.name in line for s in services)]
    port_ends = {
        line.index(str(service.port)) + len(str(service.port))
        for line, service in zip(service_rows, services, strict=True)
    }
    assert len(port_ends) == 1


def test_render_json_is_stable_machine_data_without_terminal_formatting():
    services, observed = _fixture()
    payload = json.loads(status.render_json(status.build_rows(services, observed)))

    assert payload["schema"] == 1
    assert payload["summary"] == {
        "total": 6,
        "running": 1,
        "issues": 3,
        "intentional": 2,
        "overrides": 1,
    }
    by_name = {row["name"]: row for row in payload["services"]}
    assert by_name["litellm"]["listeners"] == [
        {"command": "python", "owned": True, "pid": 101}
    ]
    assert by_name["redis"]["disabled_override"] is True
    assert "\x1b[" not in status.render_json(status.build_rows(services, observed))


def test_macosctl_entrypoint_identifies_itself():
    result = subprocess.run(
        [sys.executable, str(REPO / "bin" / "macosctl"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: macosctl ")


def test_macosctl_rejects_too_narrow_status_width():
    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "bin" / "macosctl"),
            "status",
            "--width",
            "39",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert "40" in result.stderr
    assert "Traceback" not in result.stderr



def test_human_summary_names_boot_disabled_instead_of_overrides():
    """사람이 읽는 줄에서는 'overrides'가 아니라 무엇이 막혔는지를 말한다.

    이제 boot policy와 runtime이 분리됐으므로, 그 칸이 세는 것은 "오버라이드가
    있다"가 아니라 "부팅 때 뜨지 않는다"다.
    """
    services, observed = _fixture()
    text = status.render_text(
        status.build_rows(services, observed), width=120, color=False
    )
    assert "boot-disabled" in text, text
    assert "overrides" not in text, text


def test_json_summary_keeps_the_schema_1_overrides_key():
    """Webtop이 소비하는 키는 그대로다 — 사람용 명칭 변경이 스키마를 흔들면 안 된다."""
    services, observed = _fixture()
    payload = json.loads(
        status.render_json(status.build_rows(services, observed))
    )
    assert payload["schema"] == 1
    assert "overrides" in payload["summary"]


def test_runtime_and_boot_are_independent_and_schema_one_is_unchanged():
    svc = _service("demo", 9999)
    label = svc.label
    observed = collect.SystemState(
        frozenset({label}), {}, (), {}, {label: True},
        disabled_by_macosctl=frozenset({label}),
    )
    stopped = replace(observed, stopped_this_boot=frozenset({label}))
    old_json = status.render_json(status.build_rows([svc], observed))
    assert status.render_json(status.build_rows([svc], stopped)) == old_json
    data = json.loads(old_json)
    assert data["summary"]["issues"] == 1 and data["services"][0]["state"] == "down"
    assert data["services"][0]["detail"] == "process absent"
    for snap, badge in (
        (observed, "INACTIVE"), (stopped, "STOPPED"),
        (replace(observed, jobs={label: collect.Job(label, True)}), "ERROR"),
        (replace(observed, jobs={label: collect.Job(label, True, pid=1)},
                 listeners=(collect.Listener(9999, 1, "demo"),)), "RUNNING"),
    ):
        for width in (40, 80, 110):
            output = status.render_text(status.build_rows([svc], snap), width=width, color=False)
            row = next(line for line in output.splitlines() if "demo" in line)
            assert badge in row and "OFF" in row and len(row) <= width, row


def test_unconfirmed_owner_is_not_a_conflict_and_live_mask_is_not_suppressed():
    svc = _service("demo", 9999)
    snap = collect.SystemState(
        frozenset({svc.label}), {svc.label: collect.Job(svc.label, True, pid=20)},
        (collect.Listener(9999, 31, "child"),), {31: 30}, {},
    )
    row = status.build_rows([svc], snap)[0]
    assert row.display_state == "unknown" and row.state == "rogue"
    assert status.build_rows([svc], replace(snap, ppids={31: 1}))[0].display_state == "conflict"
    masked = replace(svc, managed=False, lifecycle="masked")
    pending = status.build_rows([masked], replace(snap, ppids={31: 20}))[0]
    assert pending.display_state == "error" and pending.state == "masked"


def test_incomplete_snapshot_keeps_human_row_and_rejects_json():
    cmd = runpy.run_path(str(REPO / "bin" / "macosctl"))["cmd_status"]
    svc = _service("demo", 9999)
    for failure in ("job/" + svc.label, "listeners"):
        snap = collect.SystemState(frozenset(), {}, (), {}, {}, errors={failure: "denied"})
        for machine in (False, True):
            output = io.StringIO()
            with (patch.dict(cmd.__globals__, {"_state": lambda services: snap}),
                  patch.object(cmd.__globals__["confd"], "load",
                               return_value=SimpleNamespace(services=(svc,))),
                  redirect_stdout(output), redirect_stderr(io.StringIO())):
                assert cmd(SimpleNamespace(config_root=REPO, json=machine)) == 1
            if machine:
                assert not output.getvalue()
            else:
                assert "UNKNOWN" in output.getvalue() and "demo" in output.getvalue()


def test_missing_boot_policy_is_not_counted_as_zero_disabled():
    services, observed = _fixture()
    snap = replace(observed, disabled_overrides={}, errors={"boot-policy": "denied"})
    rows = status.build_rows(services, snap)
    assert rows[0].display_state == "running" and all(row.boot == "?" for row in rows)
    assert "? boot-disabled" in status.render_text(rows, width=100, color=False)


def test_live_status_confirms_only_the_job_port_and_preserves_json():
    cmd = runpy.run_path(str(REPO / "bin" / "macosctl"))["cmd_status"]
    services, observed = _fixture()
    csv = (
        ",state,\npython3.12.200,,\n"
        "tcp4 127.0.0.1:8011<->*:*,Listen,\n"
        "tcp6 *.8011<->*.*,Listen,\n"
    )
    with (patch.object(cmd.__globals__["confd"], "load", return_value=SimpleNamespace(services=services)),
          patch.object(collect, "collect_live", return_value=observed),
          patch.object(collect.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, csv)) as run):
        output = io.StringIO()
        with redirect_stdout(output):
            assert cmd(SimpleNamespace(config_root=REPO, json=True)) == 0
        assert output.getvalue() == status.render_json(status.build_rows(services, observed))
        run.assert_not_called()
        output = io.StringIO()
        with redirect_stdout(output):
            assert cmd(SimpleNamespace(config_root=REPO, json=False, width=110)) == 0
        row = next(line for line in output.getvalue().splitlines() if "mlx-large" in line)
        assert "RUNNING" in row and "200" in row, row
        assert run.call_count == 1
        argv = run.call_args.args[0]
        assert argv[argv.index("-p"):] == ["-p", "200"]


def test_unverified_or_conflicting_listener_stays_unverified_or_conflicting():
    services, observed = _fixture()
    wrong = (
        ",state,\npython3.12.200,,\n"
        "tcp4 *:18011<->*:*,Listen,\n"
        "tcp4 127.0.0.1:8011<->127.0.0.1:1234,Established,\n"
        "python3.12.999,,\ntcp4 *:8011<->*:*,Listen,\n"
    )
    malformed = ",state,\n200,,\ntcp4 *:8011<->*:*,Listen,\n"
    for response in ("", wrong, malformed, OSError(), subprocess.TimeoutExpired("nettop", 5)):
        result = subprocess.CompletedProcess([], 0, response) if isinstance(response, str) else response
        with patch.object(collect.subprocess, "run", side_effect=[result]):
            assert collect.confirm_job_listeners(observed, services) == observed
    conflict = replace(observed, listeners=observed.listeners + (collect.Listener(8011, 301, "other"),))
    with patch.object(collect.subprocess, "run") as run:
        assert collect.confirm_job_listeners(conflict, services) == conflict
        run.assert_not_called()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc}")
    print(f"\n{failures} failure(s)")
    raise SystemExit(1 if failures else 0)
