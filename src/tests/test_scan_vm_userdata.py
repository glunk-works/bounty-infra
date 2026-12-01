"""Run the scan VM entrypoint template with stubbed external commands.

`infra/scan-vm-userdata.sh.tftpl` must always write a truthful status sentinel
(`runs/<run_id>/status.json`) that `run-scan.yml` polls. These tests render the
template the way the workflow's `envsubst` does, run it with stub executables
first on PATH, and read the sentinel the `aws` stub captured. The real `timeout`
is used so the tests exercise how the template propagates its statuses.
"""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "infra" / "scan-vm-userdata.sh.tftpl"

# The fourteen names run-scan.yml's `vars` list hands to envsubst.
PLACEHOLDERS = (
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "aws_region",
    "s3_bucket_name",
    "run_id",
    "image_ref",
    "target_domain",
    "program",
    "contact_url",
    "severities",
    "scan_timeout",
    "max_findings",
    "operator_ssh_key",
)

# Values hold spaces and shell metacharacters (but no `$`, backtick, quote,
# backslash or newline) so a lost quote around an argument is caught.
VALUES = {
    "aws_access_key_id": "test-access-key-id",
    "aws_secret_access_key": "test-secret-access-key",
    "aws_session_token": "test-session-token",
    "aws_region": "us-test-1",
    "s3_bucket_name": "test-findings-bucket",
    "run_id": "run-test-1",
    "image_ref": "ghcr.io/example/test-image:abc123",
    "target_domain": "sub domain;&|*.example.test",
    "program": "my prog; & | * <x>",
    "contact_url": "https://example.test/a?b=1&c=2",
    "severities": "high, critical;*",
    "scan_timeout": "600",
    "max_findings": "50",
    "operator_ssh_key": "",
}

# Outside 124-127 and 137, so a missing stub (126/127) or a timeout verdict
# cannot pass a failure case by accident.
FAIL_RC = {"update": 41, "install": 42, "curl": 43, "bash": 44}

BASH = shutil.which("bash")


def prerequisite_decision(env, which, timeout_version_line):
    """Return ("proceed"|"skip"|"fail", reason) for the module's prerequisites.

    Inputs are injected: `env` the environment mapping, `which` a PATH lookup,
    `timeout_version_line` a callable giving `timeout --version`'s first line.
    Under CI (non-empty `CI`) a missing prerequisite fails instead of skipping,
    so the cases cannot silently drop out of the required `test` check.
    """
    reason = ""
    if which("bash") is None:
        reason = "needs bash on PATH"
    elif which("timeout") is None:
        reason = "needs GNU coreutils timeout on PATH"
    elif "GNU coreutils" not in timeout_version_line():
        reason = "needs GNU coreutils timeout, found another timeout"
    if not reason:
        return ("proceed", "")
    return ("fail" if env.get("CI") else "skip", reason)


def _timeout_version_line() -> str:
    out = subprocess.run(
        ["timeout", "--version"], capture_output=True, text=True, check=False
    ).stdout
    return out.splitlines()[0] if out else ""


# The decision cases run on any host, so the fixture leaves them alone.
DECISION_CASES = {
    "test_missing_timeout_skips_when_ci_unset",
    "test_missing_timeout_fails_when_ci_set",
}


@pytest.fixture(autouse=True)
def _prerequisites(request: pytest.FixtureRequest) -> None:
    if request.node.name in DECISION_CASES:
        return
    verdict, reason = prerequisite_decision(
        os.environ, shutil.which, _timeout_version_line
    )
    if verdict == "skip":
        pytest.skip(reason)
    if verdict == "fail":
        pytest.fail(reason)


STUB = """#!/bin/sh
name="{name}"
printf '%s\\n' "$name" >> "$STUB_DIR/calls.log"
for a in "$@"; do printf '%s\\n' "$a" >> "$STUB_DIR/$name.args"; done
{body}
"""

RC_BODY = """rc=0
f="$STUB_DIR/$name.rc"
[ -f "$f" ] && rc=$(cat "$f")
exit "$rc"
"""

# apt-get picks its status from its first argument (update / install).
APT_BODY = """rc=0
f="$STUB_DIR/apt-get-$1.rc"
[ -f "$f" ] && rc=$(cat "$f")
exit "$rc"
"""

# aws copies the file it is asked to upload: `aws s3 cp <src> <dst>`.
AWS_BODY = 'cp "$3" "$STUB_DIR/sentinel.json"\nexit 0\n'

DOCKER_BODY = """mode=exit
[ -f "$STUB_DIR/docker.mode" ] && mode=$(cat "$STUB_DIR/docker.mode")
case "$mode" in
  term)
    trap 'exit 143' TERM
    while :; do sleep 1 & wait $!; done
    ;;
  ignore-term)
    trap '' TERM
    while :; do sleep 1 & wait $!; done
    ;;
esac
rc=0
[ -f "$STUB_DIR/docker.rc" ] && rc=$(cat "$STUB_DIR/docker.rc")
exit "$rc"
"""


def render(overrides: dict[str, str] | None = None) -> str:
    """Substitute the placeholders the way envsubst does: `${name}` and the
    bare `$name` (whole identifier only); nothing else is touched."""
    values = {**VALUES, **(overrides or {})}
    text = TEMPLATE.read_text()
    names = "|".join(PLACEHOLDERS)
    pattern = re.compile(r"\$\{(%s)\}|\$(%s)(?![A-Za-z0-9_])" % (names, names))
    return pattern.sub(lambda m: values[m.group(1) or m.group(2)], text)


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(STUB.format(name=name, body=body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Run:
    def __init__(self, tmp_path: Path):
        self.dir = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name in ("curl", "unzip", "bash", "poweroff"):
            _write_stub(self.bin, name, RC_BODY)
        _write_stub(self.bin, "apt-get", APT_BODY)
        _write_stub(self.bin, "aws", AWS_BODY)
        _write_stub(self.bin, "docker", DOCKER_BODY)

    def set_rc(self, stub: str, rc: int) -> None:
        (self.dir / f"{stub}.rc").write_text(str(rc))

    def run(self, overrides: dict[str, str] | None = None) -> dict:
        # The script writes its sentinel to a fixed host path; point it into
        # the test directory so concurrent runs cannot race on it.
        script = render(overrides).replace(
            "/tmp/status.json", str(self.dir / "status.json")
        )
        script_path = self.dir / "userdata.sh"
        script_path.write_text(script)
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(self.dir),
        }
        subprocess.run(
            [BASH, str(script_path)],
            env=env,
            capture_output=True,
            timeout=120,
            check=False,
        )
        sentinel = json.loads((self.dir / "sentinel.json").read_text())
        assert set(sentinel) == {"exit_code", "stage"}
        assert isinstance(sentinel["exit_code"], int)
        assert isinstance(sentinel["stage"], str)
        return sentinel

    def calls(self) -> list[str]:
        log = self.dir / "calls.log"
        return log.read_text().split() if log.exists() else []

    def args(self, stub: str) -> list[str]:
        path = self.dir / f"{stub}.args"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def vm(tmp_path: Path) -> Run:
    return Run(tmp_path)


def test_apt_update_failure_is_recorded(vm: Run) -> None:
    vm.set_rc("apt-get-update", FAIL_RC["update"])
    assert vm.run() == {"exit_code": 41, "stage": "apt-get-update"}
    assert "install" not in vm.args("apt-get")
    for later in ("curl", "bash", "docker"):
        assert later not in vm.calls()


def test_apt_install_failure_is_recorded(vm: Run) -> None:
    vm.set_rc("apt-get-install", FAIL_RC["install"])
    assert vm.run() == {"exit_code": 42, "stage": "apt-get-install"}
    for later in ("curl", "bash", "docker"):
        assert later not in vm.calls()


def test_awscli_download_failure_is_recorded(vm: Run) -> None:
    vm.set_rc("curl", FAIL_RC["curl"])
    assert vm.run() == {"exit_code": 43, "stage": "awscli-download"}
    for later in ("bash", "docker"):
        assert later not in vm.calls()


def test_awscli_install_failure_is_recorded(vm: Run) -> None:
    vm.set_rc("bash", FAIL_RC["bash"])
    assert vm.run() == {"exit_code": 44, "stage": "awscli-install"}
    assert "docker" not in vm.calls()
    assert "unzip" not in vm.calls()


def test_docker_success(vm: Run) -> None:
    assert vm.run() == {"exit_code": 0, "stage": "docker-run"}
    assert vm.calls().count("docker") == 1


def test_docker_nonzero_status_is_recorded(vm: Run) -> None:
    vm.set_rc("docker", 3)
    assert vm.run() == {"exit_code": 3, "stage": "docker-run"}
    assert vm.calls().count("docker") == 1


def test_docker_receives_rendered_values_as_single_arguments(vm: Run) -> None:
    vm.run()
    args = vm.args("docker")
    for key in ("target_domain", "program", "contact_url", "severities"):
        assert args.count(VALUES[key]) == 1, key


def test_budget_expiry_records_124(vm: Run) -> None:
    (vm.dir / "docker.mode").write_text("term")
    assert vm.run({"scan_timeout": "-179"}) == {"exit_code": 124, "stage": "docker-run"}


def test_kill_after_records_137_and_still_writes_sentinel(vm: Run) -> None:
    # Takes about 31 seconds: the 1-second budget, then the 30-second grace.
    (vm.dir / "docker.mode").write_text("ignore-term")
    assert vm.run({"scan_timeout": "-179"}) == {"exit_code": 137, "stage": "docker-run"}


def test_missing_timeout_skips_when_ci_unset() -> None:
    which = lambda name: None if name == "timeout" else "/bin/" + name  # noqa: E731
    verdict, _ = prerequisite_decision({}, which, lambda: "")
    assert verdict == "skip"


def test_missing_timeout_fails_when_ci_set() -> None:
    which = lambda name: None if name == "timeout" else "/bin/" + name  # noqa: E731
    verdict, _ = prerequisite_decision({"CI": "true"}, which, lambda: "")
    assert verdict == "fail"
