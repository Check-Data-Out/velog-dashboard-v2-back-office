#!/bin/bash

# 운영 BO 서버 crontab 이 매분 불러 일일 통계 20세트를 GitHub workflow_dispatch API 로 차례로 실행 요청하는 script
# 예약(on.schedule)만으로는 전달이 10~14시간씩 늦어 세트가 하루 몇 번만 돌았다(2026-12 실측). dispatch 는 예약과 다른 경로라 바로 run 이 생긴다
# 일일 통계 세트 워크플로에는 예약(on.schedule)을 두지 않는다. 늦게 온 예약이 주기 사이에 끼고, 60일 무활동 자동 비활성화 대상이 되기 때문이다.
# 같은 세트는 워크플로 concurrency 로 겹치지 않는다
#
# crontab 예시 (매분)
#   * * * * *  <레포 폴더>/run-daily-dispatch.sh
# 끄려면 이 crontab 줄을 지운다
#
# 주기 50분, 세트 20개. 이번 분(Unix 시각/60)을 50 으로 나눈 나머지가 세트 N 의 오프셋 (5*(N-1))/2 (0,2,5,7,…,47) 과 같으면
# 그 세트 하나만 요청한다. 세트마다 정확히 50분 간격이고 1분에 최대 1건이다. 할 일 없는 분에는 아무것도 쓰지 않고 끝난다
#
# 토큰은 .env.prod 의 GH_DISPATCH_TOKEN 을 쓴다 (fine-grained PAT, 이 저장소만, Actions: Read and write)
# 없으면 로그 한 줄만 남기고 건너뛴다. 토큰은 명령줄 인자·로그에 남기지 않는다
# 실패 Slack 은 .env.prod 의 SLACK_WEBHOOK_URL 로 한 시간에 한 번까지만 보낸다. 웹훅이 없으면 알림만 생략한다
# 로그는 ~/daily-dispatch/logs, 마지막 실패 알림 시각은 ~/daily-dispatch/last-alert 수정 시각에 남는다
set -euo pipefail
# 로그·알림 시각·임시 파일을 본인만 읽게 한다
umask 077

cd "$(dirname "$(readlink -f "$0")")"

readonly DISPATCH_HOME="$HOME/daily-dispatch"
readonly LOG_DIR="$DISPATCH_HOME/logs"
readonly ALERT_STAMP="$DISPATCH_HOME/last-alert"
readonly PYTHON=./.venv/bin/python
readonly REPO=Check-Data-Out/velog-dashboard-v2-back-office
# 주기(분). DB 연결이나 velog 부하가 문제면 이 값만 늘린다. 세트 시작 분은 주기 안에 고르게 나뉜다
readonly PERIOD=50
readonly SETS=20

# 이번 분 차례인 세트를 찾는다. 없으면 로그도 남기지 않고 끝낸다
slot=$(($(date +%s) / 60 % PERIOD))
set_no=""
for ((n = 1; n <= SETS; n++)); do
    if ((PERIOD * (n - 1) / SETS == slot)); then
        set_no=$n
        break
    fi
done
if [[ -z "$set_no" ]]; then
    exit 0
fi
readonly set_no

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/dispatch-$(TZ=Asia/Seoul date +%Y%m%d).log"
readonly LOG
exec >>"$LOG" 2>&1

# 줄 앞에 KST 시각을 붙여 로그에 남긴다
log() {
    echo "[$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S')] $*"
}

# 15일 지난 로그는 지운다
find "$LOG_DIR" -name 'dispatch-*.log' -mtime +15 -delete

# 선택 환경변수라 없으면 실패로 치지 않고 건너뛴다
token="$(sed -n 's/^GH_DISPATCH_TOKEN=//p' .env.prod 2>/dev/null | tail -n 1 | tr -d "\"'" || true)"
if [[ -z "$token" ]]; then
    log "토큰 없음, 건너뜀"
    exit 0
fi

body_file="$(mktemp)"
payload_file="$(mktemp)"
trap 'rm -f "$body_file" "$payload_file"' EXIT

# 토큰과 주소는 표준입력 설정(-K -)으로 넘겨 명령줄·로그에 나오지 않게 한다. 입력값을 생략하면 세트의 기본 그룹 범위로 돈다
url="https://api.github.com/repos/$REPO/actions/workflows/run-daily-aggre-set$set_no.yaml/dispatches"
set +e
code="$(printf 'header = "Authorization: Bearer %s"\nurl = "%s"\n' "$token" "$url" \
    | curl -s --max-time 20 \
        -H 'Accept: application/vnd.github+json' \
        -H 'X-GitHub-Api-Version: 2022-11-28' \
        --data '{"ref":"main"}' \
        -o "$body_file" -w '%{http_code}' -K -)"
rc=$?
set -e

if [[ $rc -eq 0 && "$code" == 2?? ]]; then
    log "set $set_no 실행 요청 성공"
    exit 0
fi

# 응답 본문 전체는 남기지 않고 message 필드만 꺼낸다
if [[ $rc -ne 0 ]]; then
    message="curl 실패 (exit $rc)"
else
    message="$("$PYTHON" -c '
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as f:
        print(json.load(f).get("message", ""))
except (OSError, ValueError, AttributeError):
    print("")
' "$body_file")"
fi
log "set $set_no 실행 요청 실패: HTTP $code, message: $message"

# 토큰이 만료되면 차례가 올 때마다(2~3분마다) 실패하므로 Slack 은 마지막 알림에서 한 시간이 지났을 때만 보낸다
if [[ -n "$(find "$ALERT_STAMP" -mmin -60 2>/dev/null)" ]]; then
    log "1시간 안에 보낸 알림이 있어 Slack 생략"
    exit 1
fi

webhook="$(sed -n 's/^SLACK_WEBHOOK_URL=//p' .env.prod 2>/dev/null | tail -n 1 | tr -d "\"'" || true)"
if [[ -z "$webhook" ]]; then
    log "Slack 웹훅 없음, 알림 생략"
    exit 1
fi

# Slack 텍스트에서 & < > 는 이스케이프해야 그대로 보인다. JSON 은 파이썬 json.dumps 로 만든다
{
    printf '%s\n\n' "*Daily Stats Dispatch*"
    printf '❌ *Status:* set %s 실행 요청 실패\n' "$set_no"
    printf '🔢 *HTTP:* %s\n' "$code"
    printf '💬 *Message:* %s\n' "$message"
    printf '🔑 HTTP 401·403 이면 토큰(GH_DISPATCH_TOKEN) 만료나 권한을 확인하세요\n'
    printf '📅 *Timestamp (KST):* %s\n' "$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S')"
    printf '🖥 *실행 위치:* BO 서버\n'
    printf '📄 *Log:* %s\n' "$LOG"
} | "$PYTHON" -c '
import json
import sys

text = sys.stdin.read()
text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
print(json.dumps({"text": text}))
' >"$payload_file"

# 웹훅 주소도 표준입력 설정(-K -)으로 넘긴다. 보낸 뒤에만 알림 시각을 남겨, 전송이 실패하면 다음 실패 때 다시 보낸다
if printf 'url = "%s"\n' "$webhook" \
    | curl -fsS --max-time 15 -H 'Content-Type: application/json' --data @"$payload_file" -K - >/dev/null; then
    touch "$ALERT_STAMP"
    log "Slack 전송 완료"
else
    log "Slack 전송 실패"
fi

exit 1
