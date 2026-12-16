import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "run-daily-dispatch.sh"
TOKEN = "github_pat_TESTTOKEN"
WEBHOOK = "https://hooks.slack.test/services/TESTHOOK"

# 가짜 curl: 웹훅 요청이면 보낸 글만 적어 두고, 아니면 응답 차례표의 맨 앞을 꺼내 GitHub 응답을 흉내 낸다
FAKE_CURL = """#!{python}
import json
import sys
from pathlib import Path

state = Path({state!r})
args = sys.argv[1:]
config = sys.stdin.read()
with (state / "curl_args.log").open("a") as f:
    f.write(" ".join(args) + "\\n")
if "hooks.slack.test" in config:
    payload = Path(args[args.index("--data") + 1].lstrip("@"))
    with (state / "slack.log").open("a") as f:
        f.write(json.loads(payload.read_text())["text"])
    sys.exit(0)
queue = json.loads((state / "responses.json").read_text())
response = queue.pop(0)
(state / "responses.json").write_text(json.dumps(queue))
if response["code"] != "000":
    Path(args[args.index("-D") + 1]).write_text(
        "HTTP/2 " + response["code"] + "\\r\\nx-github-request-id: " + response["request_id"] + "\\r\\n\\r\\n"
    )
    Path(args[args.index("-o") + 1]).write_text(response["body"])
sys.stdout.write(response["code"])
sys.exit(response["curl_exit"])
"""

# 가짜 date: 차례 계산(date +%s)만 set 1 차례인 0 으로 고정하고 나머지는 진짜 date 에 넘긴다
FAKE_DATE = """#!/bin/bash
if [[ "$*" == "+%s" ]]; then echo 0; else exec {date} "$@"; fi
"""

# 가짜 sleep: 기다리지 않고 초만 적어 둔다
FAKE_SLEEP = """#!/bin/bash
echo "$1" >> "{state}/sleeps.log"
"""


@dataclass
class DispatchResult:
    returncode: int
    log_lines: list[str]
    slack: str
    sleeps: list[str]
    curl_args: str
    unused_responses: int


def github_response(
    code: str, body: str = "", request_id: str = "REQ1", curl_exit: int = 0
) -> dict:
    return {
        "code": code,
        "body": body,
        "request_id": request_id,
        "curl_exit": curl_exit,
    }


@pytest.fixture
def run_dispatch(tmp_path: Path) -> Callable[[list[dict]], DispatchResult]:
    """스크립트 사본을 가짜 curl, date, sleep 으로 돌리고 남긴 것을 돌려준다."""

    def _run(responses: list[dict]) -> DispatchResult:
        repo, state, bin_dir, home = (
            tmp_path / name for name in ("repo", "state", "bin", "home")
        )
        for directory in (repo / ".venv" / "bin", state, bin_dir, home):
            directory.mkdir(parents=True)
        shutil.copy(SCRIPT, repo / SCRIPT.name)
        (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
        (repo / ".env.prod").write_text(
            f"GH_DISPATCH_TOKEN={TOKEN}\nSLACK_WEBHOOK_URL={WEBHOOK}\n"
        )
        (state / "responses.json").write_text(json.dumps(responses))
        fakes = {
            "curl": FAKE_CURL.format(python=sys.executable, state=str(state)),
            "date": FAKE_DATE.format(date=shutil.which("date")),
            "sleep": FAKE_SLEEP.format(state=state),
        }
        for name, source in fakes.items():
            (bin_dir / name).write_text(source)
            (bin_dir / name).chmod(0o755)

        done = subprocess.run(
            ["bash", str(repo / SCRIPT.name)],
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        def read(path: Path) -> str:
            return path.read_text() if path.exists() else ""

        log = "".join(
            read(path)
            for path in sorted(
                (home / "daily-dispatch" / "logs").glob("dispatch-*.log")
            )
        )
        return DispatchResult(
            returncode=done.returncode,
            # 줄 앞의 "[KST 시각] " 은 뗀다
            log_lines=[line.split("] ", 1)[-1] for line in log.splitlines()],
            slack=read(state / "slack.log"),
            sleeps=read(state / "sleeps.log").split(),
            curl_args=read(state / "curl_args.log"),
            unused_responses=len(json.loads(read(state / "responses.json"))),
        )

    return _run


@pytest.mark.parametrize(
    "curl_exit", [0, 23], ids=["정상", "2xx 뒤 curl 오류"]
)
def test_accepted_request_logs_single_success_line(run_dispatch, curl_exit):
    """2xx 를 받으면 curl 종료 코드와 상관없이 재시도 전과 같은 로그 한 줄만 남기는지."""
    result = run_dispatch([github_response("204", curl_exit=curl_exit)])

    assert result.returncode == 0
    assert result.log_lines == ["set 1 실행 요청 성공"]


@pytest.mark.parametrize(
    ("failed", "logged"),
    [
        (
            github_response("500", body='{"message": "Server Error"}'),
            "HTTP 500, message: Server Error, request id: REQ1",
        ),
        (
            github_response("000", curl_exit=28),
            "HTTP 000, message: curl 실패 (exit 28), request id: 없음",
        ),
    ],
    ids=["5xx", "응답 없음"],
)
def test_transient_failure_is_retried_without_alert(
    run_dispatch, failed, logged
):
    """5xx 나 응답 없음은 10초 뒤 다시 보내고, 성공하면 넘어간 응답만 로그에 남기고 알림은 안 보내는지."""
    result = run_dispatch([failed, github_response("204")])

    assert result.returncode == 0
    assert result.sleeps == ["10"]
    assert result.log_lines[0].startswith(f"set 1 일시 오류: {logged}")
    assert result.log_lines[1] == "set 1 실행 요청 성공 (재시도 1회 뒤)"
    assert result.slack == ""


def test_gives_up_after_two_retries_and_alerts_without_secrets(run_dispatch):
    """두 번 다시 보내도 5xx 면 실패로 끝내고, 요청 ID 와 재시도 횟수를 알리되 토큰과 웹훅은 어디에도 없는지."""
    result = run_dispatch(
        [
            github_response("500"),
            github_response("502"),
            github_response(
                "503", body="<html>upstream\nerror</html>", request_id="REQ3"
            ),
        ]
    )

    assert result.returncode == 1
    assert result.sleeps == ["10", "30"]
    assert (
        "set 1 실행 요청 실패: HTTP 503, message: <html>upstream error</html>, request id: REQ3, 재시도 2회"
        in result.log_lines
    )
    assert "*재시도:* 2회" in result.slack
    assert "*Request ID:* REQ3" in result.slack
    assert "GH_DISPATCH_TOKEN" not in result.slack
    for text in (result.curl_args, "\n".join(result.log_lines), result.slack):
        assert TOKEN not in text
        assert WEBHOOK not in text


def test_client_error_is_not_retried(run_dispatch):
    """다시 보내도 같은 4xx 는 재시도 없이 바로 실패하고, 401 이면 토큰 확인 안내가 붙는지."""
    result = run_dispatch(
        [
            github_response("401", body='{"message": "Bad credentials"}'),
            github_response("204"),
        ]
    )

    assert result.returncode == 1
    assert result.unused_responses == 1
    assert "GH_DISPATCH_TOKEN" in result.slack
