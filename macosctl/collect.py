"""시스템 실측 수집 — 파서와 라이브 수집기.

설계 근거: docs/design.md

파서를 라이브 수집과 분리한 이유: doctor를 픽스처로 회귀 테스트하기 위해서다.
따라서 파서는 raw 명령 출력을 그대로 먹어야 하며, 라이브 경로도 같은 파서를 쓴다.
"""

from __future__ import annotations

import csv
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

from macosctl.model import MergedService


@dataclass(frozen=True)
class Listener:
    port: int
    pid: int
    command: str


@dataclass(frozen=True)
class Job:
    label: str
    loaded: bool
    state: str | None = None
    pid: int | None = None


@dataclass(frozen=True)
class SystemState:
    installed_labels: frozenset[str]
    jobs: dict[str, Job]
    listeners: tuple[Listener, ...]
    ppids: dict[int, int]
    disabled_overrides: dict[str, bool]
    # macosctl의 **의도** 두 축. 실제 사실(job/PID/포트/오버라이드)과 섞지 않는다.
    stopped_this_boot: frozenset[str] = frozenset()
    disabled_by_macosctl: frozenset[str] = frozenset()
    errors: dict[str, str] = field(default_factory=dict)

    def listeners_on(self, port: int) -> tuple[Listener, ...]:
        return tuple(l for l in self.listeners if l.port == port)

    def is_descendant(self, pid: int, ancestor: int) -> bool | None:
        """pid가 ancestor의 자손(또는 자신)인가.

        PID 동일성으로 소유권을 판정하면 안 된다 — run-mtplx.sh는 부트 락을 쥐기
        위해 exec을 쓰지 않고 부모 래퍼를 남기므로, launchd job PID와 포트를 쥔
        PID가 정상적으로 다르다. 조상 경로가 끊기거나 순환하면 소유권은 미확인이다.
        """
        seen = set()
        cur = pid
        while cur:
            if cur == ancestor:
                return True
            if cur == 1:
                return False
            if cur in seen or cur not in self.ppids:
                return None
            seen.add(cur)
            cur = self.ppids[cur]
        return False

    def listener_owned(self, label: str, pid: int) -> bool | None:
        job = self.jobs.get(label)
        if job and job.pid:
            return self.is_descendant(pid, job.pid)
        if (job and job.loaded) or f"job/{label}" in self.errors:
            return None
        return False


# --- 파서 -----------------------------------------------------------------------

_LSOF_NAME = re.compile(r":(\d+)\s+\(LISTEN\)")


def parse_listeners(text: str) -> tuple[Listener, ...]:
    """`lsof -nP -iTCP -sTCP:LISTEN` 출력을 읽는다.

    IPv4/IPv6로 같은 프로세스가 두 줄 잡히는 경우를 (포트, PID)로 중복 제거한다 —
    안 하면 정상 postgres가 '중복 인스턴스'로 오탐된다.
    """
    found: dict[tuple[int, int], Listener] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("COMMAND"):
            continue
        m = _LSOF_NAME.search(line)
        if not m:
            continue
        parts = line.split()
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        port, pid = int(m.group(1)), int(parts[1])
        found.setdefault((port, pid), Listener(port=port, pid=pid, command=parts[0]))
    return tuple(found.values())


def parse_jobs(text: str) -> dict[str, Job]:
    """`launchctl print system/<label>` 출력을 읽는다.

    픽스처는 `## <label>` 헤더로 여러 블록을 이어붙인 형태다. 블록 안에서 첫
    `state =` 만 job의 상태다 — 그 뒤 더 깊이 들여쓰인 `state = active`는
    endpoint의 것이라 이걸 job 상태로 읽으면 전부 active로 오독한다.
    """
    jobs: dict[str, Job] = {}
    label: str | None = None
    state: str | None = None
    pid: int | None = None
    loaded = False

    def flush() -> None:
        if label:
            jobs[label] = Job(label=label, loaded=loaded, state=state, pid=pid)

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            label, state, pid, loaded = line[3:].strip(), None, None, False
            continue
        stripped = line.strip()
        if stripped == "(not loaded)":
            loaded = False
        elif stripped.startswith("state = ") and state is None:
            state, loaded = stripped[len("state = "):].strip(), True
        elif stripped.startswith("pid = ") and pid is None:
            value = stripped[len("pid = "):].strip()
            if value.isdigit():
                pid, loaded = int(value), True
    flush()
    return jobs


def parse_installed_labels(text: str) -> frozenset[str]:
    """`ls -la /Library/LaunchDaemons` 출력에서 설치된 label을 뽑는다."""
    labels = set()
    for line in text.splitlines():
        for token in line.split():
            if token.endswith(".plist"):
                labels.add(token[: -len(".plist")])
    return frozenset(labels)


def parse_ppids(text: str) -> dict[int, int]:
    """`ps -Ao pid,ppid,...` 출력에서 pid→ppid 매핑을 만든다."""
    ppids: dict[int, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            ppids[int(parts[0])] = int(parts[1])
    return ppids


_OVERRIDE = re.compile(r'"([^"]+)"\s*=>\s*(\w+)')


def parse_disabled_overrides(text: str) -> dict[str, bool]:
    """`launchctl print-disabled system` 출력 → {label: disabled 여부}."""
    return {
        m.group(1): m.group(2).lower() == "disabled"
        for m in (_OVERRIDE.search(line) for line in text.splitlines())
        if m
    }


# --- 라이브 수집 ----------------------------------------------------------------

DAEMON_DIR = Path("/Library/LaunchDaemons")


def collect_live(labels: tuple[str, ...], ports: tuple[int, ...]) -> SystemState:
    """Collect a snapshot and retain the source of any observation failure."""
    errors: dict[str, str] = {}

    def query(key: str, argv: list[str], *, absent_rc: int | None = None) -> str:
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=20, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors[key] = str(exc)
            return ""
        if result.returncode == 0:
            return result.stdout
        if result.returncode == absent_rc:
            if argv[0] != "/usr/sbin/lsof" or not (result.stdout or result.stderr).strip():
                return ""
        errors[key] = f"{Path(argv[0]).name} exit {result.returncode}"
        return ""

    try:
        installed = frozenset(p.stem for p in DAEMON_DIR.iterdir() if p.suffix == ".plist")
    except OSError as exc:
        errors["installed"] = str(exc)
        installed = frozenset()

    job_blocks = []
    for label in labels:
        job_blocks.append(f"## {label}")
        out = query(f"job/{label}", ["/bin/launchctl", "print", f"system/{label}"], absent_rc=113)
        job_blocks.append(out if out.strip() else "(not loaded)")

    listeners = ()
    if ports:
        # Multiple -i selectors can produce exit 1 when only some ports match.
        output = query("listeners", ["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], absent_rc=1)
        wanted = set(ports)
        listeners = tuple(item for item in parse_listeners(output) if item.port in wanted)

    return SystemState(
        installed_labels=installed,
        jobs=parse_jobs("\n".join(job_blocks)),
        listeners=listeners,
        ppids=parse_ppids(query("processes", ["/bin/ps", "-Ao", "pid,ppid,command"])),
        disabled_overrides=parse_disabled_overrides(
            query("boot-policy", ["/bin/launchctl", "print-disabled", "system"])
        ),
        **_operator_intent(errors),
        errors=errors,
    )


def confirm_job_listeners(state: SystemState, services: tuple[MergedService, ...]) -> SystemState:
    """일반 계정의 lsof에서 누락된 리스너만 launchd PID별로 확인한다."""
    if state.errors.keys() & {"listeners", "processes", "installed"}:
        return state
    expected = {}
    for service in services:
        if not service.managed or state.listeners_on(service.port):
            continue
        job = state.jobs.get(service.label)
        if job and job.loaded and job.pid and f"job/{service.label}" not in state.errors:
            expected[str(job.pid)] = service.port
    if not expected:
        return state

    argv = ["/usr/bin/nettop", "-n", "-m", "tcp", "-L", "1", "-J", "state"]
    for pid in expected:
        argv.extend(("-p", pid))
    found = {}
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=True)
        # nettop groups sockets under command.PID rows. Only the local port
        # of a Listen row in the matching PID group proves ownership.
        rows = csv.reader(result.stdout.splitlines(), strict=True)
        if next(rows, None) != ["", "state", ""]:
            return state
        command = pid = ""
        for row in rows:
            if len(row) != 3 or row[2]:
                return state
            name, socket_state, _ = row
            if not socket_state:
                command, _, pid = name.rpartition(".")
                if not command:
                    return state
            elif socket_state == "Listen" and pid in expected:
                match = re.fullmatch(r"tcp[46] \S+[:.](\d+)<->\*[:.]\*", name)
                if match and match[1] == str(expected[pid]):
                    found[pid] = Listener(expected[pid], int(pid), command)
    except (OSError, subprocess.SubprocessError, UnicodeError, csv.Error):
        return state
    return replace(state, listeners=state.listeners + tuple(found.values()))


def _operator_intent(errors: dict[str, str]) -> dict[str, frozenset[str]]:
    """macosctl이 남긴 의도를 읽는다 — 실제 사실이 아니라 의도다.

    정지 의도는 **현재 boot session에 귀속된 것만** 스냅샷에 넣는다. 다른 부팅에서
    남은 마크를 그대로 들이면 doctor가 이미 만료된 의도를 근거로 "운영자가
    정지시켰다"고 말한다 — 재부팅이 RunAtLoad로 되살린 서비스에 대고.

    의도를 읽지 못하면 errors에 남겨 doctor가 출처를 추측하지 않게 한다.
    """
    from macosctl import state

    try:
        boot_uuid = state.boot_session_uuid()
        desired = state.read(boot_uuid=boot_uuid)
        if desired.stopped and not boot_uuid:
            errors["intent"] = "현재 boot session을 확인할 수 없다"
    except state.StateCorrupt as exc:
        errors["intent"] = str(exc)
        return {
            "stopped_this_boot": frozenset(),
            "disabled_by_macosctl": frozenset(),
        }
    return {
        "stopped_this_boot": desired.stopped_this_boot(boot_uuid),
        "disabled_by_macosctl": desired.disabled_by_macosctl,
    }


def collect_fixture(directory: Path) -> SystemState:
    """캡처된 드리프트 픽스처를 doctor 입력으로 되살린다."""

    def read(name: str) -> str:
        path = directory / name
        return path.read_text() if path.exists() else ""

    return SystemState(
        installed_labels=parse_installed_labels(read("installed-plists.txt")),
        jobs=parse_jobs(read("launchctl-print.txt")),
        listeners=parse_listeners(read("lsof-listen.txt")),
        ppids=parse_ppids(read("processes.txt")),
        disabled_overrides=parse_disabled_overrides(read("print-disabled.txt")),
    )
