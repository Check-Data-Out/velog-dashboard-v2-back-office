"""
서비스 종료 안내 메일을 이메일마다 한 통씩 보낸다.

서버에서는 run-weekly.sh 로만 실행한다. 직접 부르면 잠금, 로그, Slack 알림을 거치지 않는다.
- ./run-weekly.sh closure --dry-run    대상 수만 센다
- ./run-weekly.sh closure --to 주소    그 주소로만 시험 발송한다
- nohup ./run-weekly.sh closure --send &
  전체 발송한다. nohup 이 없으면 SSH 가 끊길 때 결과 알림이 오지 않는다

다시 돌리면 성공 기록이 없는 이메일에만 보낸다. 응답만 못 받은 메일과, 기록하기 전에
강제로 꺼진 때의 한 통은 이미 갔어도 성공 기록이 없어 한 번 더 간다.
"""

import argparse
import html
import logging
import signal
import sys
from datetime import datetime
from time import sleep
from types import FrameType
from zoneinfo import ZoneInfo

import boto3
import sentry_sdk
import setup_django  # noqa
from botocore.config import Config
from botocore.exceptions import HTTPClientError, SSLError
from django.conf import settings
from django.db.models import QuerySet
from django.db.models.functions import Lower
from django.template.loader import render_to_string

from modules.mail.exceptions import AuthenticationError, SendingBlockedError
from modules.mail.schemas import EmailMessage
from modules.mail.ses.client import SESClient
from noti.models import NotiMailLog
from users.models import User
from utils.utils import get_local_now, strip_html_tags

logger = logging.getLogger("newsletter")

# 발송 기록을 이 제목으로 찾는다. 끝에 #숫자를 붙이면 뉴스레터 기록과 섞인다
SUBJECT = "Velog Dashboard 서비스 종료 안내 (12월 31일)"
# 보내는 주소는 메일을 받지 않으므로 답장도 본문에 적힌 문의 주소로 받는다
REPLY_TO = "hyeon.wo.dev@gmail.com"
SEND_OPENS_AT = datetime(2026, 12, 28, 9, 0, tzinfo=ZoneInfo("Asia/Seoul"))
MAX_ATTEMPTS = 3
# 하루 한도 초과처럼 모두에게 실패할 오류로 보고 멈추는 연속 실패 인원
MAX_CONSECUTIVE_FAILURES = 5
# 요청이 간 뒤에도 날 수 있는 오류(응답 시간 초과, 연결 끊김 등). 이미 보내졌을 수 있다
MAYBE_SENT_ERRORS = (HTTPClientError, SSLError)
# Slack 알림에 그대로 실리는 결과 파일 (현재 폴더). 이메일 주소를 쓰지 않는다
RESULT_FILE = "service_closure_result.txt"


class ClosureNoticeRefused(Exception):
    """발송 조건이 맞지 않아 한 통도 보내지 않았다"""


class ServiceClosureNotice:
    """서비스 종료 안내 메일의 대상을 고르고 보낸다"""

    def __init__(self) -> None:
        self.target_count = 0
        self.success_count = 0
        self.failed_count = 0
        # 실패 가운데 응답만 못 받아 이미 갔을 수 있는 수
        self.maybe_sent_count = 0
        # 다 보내지 못하고 끝내는 까닭. 있으면 다음 메일을 보내지 않는다
        self.stop_reason = ""

    def stop_on_sigterm(self, signum: int, frame: FrameType | None) -> None:
        """시간 제한(timeout)이 보낸 SIGTERM 을 받으면 표시만 한다.

        보내던 한 통은 기록까지 마쳐야 다시 돌릴 때 두 번 보내지 않는다.
        """
        self.stop_reason = "SIGTERM 으로 중단"

    def count_targets(self) -> None:
        """대상 수만 센다"""
        self.target_count = len(self._targets())

    def send_test(self, email: str) -> None:
        """email 로만 한 통 보낸다. 본 발송 대상에서 빠지지 않게 기록은 남기지 않는다"""
        html_body = self._render_body()
        self.target_count = 1
        self._send(
            self._create_ses_client(), self._build_message(email, html_body)
        )

    def send_all(self) -> None:
        """대상 전원에게 한 통씩 보낸다.

        한 통마다 발송 기록을 바로 저장한다. 그래서 도중에 멈춰도 다시 돌리면
        이미 받은 이메일은 대상에서 빠진다. 기록을 저장하지 못하면 중복 발송을
        막을 수 없으므로 예외를 그대로 올려 멈춘다.
        """
        if settings.DEBUG:
            raise ClosureNoticeRefused(
                "DEBUG 가 켜져 있어 전체 발송을 할 수 없음"
            )
        if get_local_now() < SEND_OPENS_AT:
            raise ClosureNoticeRefused(
                "2026-12-28 09:00(KST) 전에는 전체 발송을 할 수 없음"
            )
        html_body = self._render_body()
        failed_emails = set(
            NotiMailLog.objects.filter(
                is_success=False, subject=SUBJECT
            ).values_list("recipient_email", flat=True)
        )
        # 계속 실패하는 주소가 앞에 모이면 다시 돌려도 연속 실패로 멈추므로
        # 실패 기록이 있는 이메일은 뒤로 보낸다
        targets = sorted(
            self._targets(),
            key=lambda target: target["email_key"] in failed_emails,
        )
        self.target_count = len(targets)
        ses_client = self._create_ses_client()
        consecutive_failures = 0

        for target in targets:
            if self.stop_reason:
                break
            message = self._build_message(target["email"], html_body)
            error = self._send(ses_client, message, user_id=target["id"])
            NotiMailLog.objects.create(
                user_id=target["id"],
                recipient_email=target["email_key"],
                subject=message.subject,
                body=message.text_body,
                is_success=error is None,
                error_message=str(error) if error else "",
            )
            # 인증 실패와 발송 차단은 받는 사람을 바꿔도 계속 실패한다
            if isinstance(error, (AuthenticationError, SendingBlockedError)):
                raise error

            consecutive_failures = consecutive_failures + 1 if error else 0
            if consecutive_failures == MAX_CONSECUTIVE_FAILURES:
                self.stop_reason = "연속 실패로 중단"

    @staticmethod
    def _targets() -> QuerySet:
        """이메일이 있고 아직 이 안내를 받지 않은 계정. 이메일마다 하나만 고른다.

        대소문자만 다른 이메일은 같은 이메일로 본다. 계정의 이메일은 보낸 뒤 바뀔 수
        있어, 받았는지는 기록에 남은 주소로 본다. 기록까지 지우면 다시 대상이 된다.
        """
        received_emails = NotiMailLog.objects.filter(
            is_success=True,
            subject=SUBJECT,
            # NULL 이 섞이면 NOT IN 이 모든 대상을 빼므로 주소가 없는 기록은 뺀다
            recipient_email__isnull=False,
        ).values_list("recipient_email", flat=True)
        return (
            User.objects.filter(email__isnull=False)
            .exclude(email="")
            .annotate(email_key=Lower("email"))
            .exclude(email_key__in=received_emails)
            .order_by("email_key", "id")
            .distinct("email_key")
            # distinct 에 쓴 값은 values 에도 있어야 한다
            .values("id", "email", "email_key")
        )

    @staticmethod
    def _render_body() -> str:
        """메일 HTML 본문"""
        return render_to_string("insights/service_closure.html")

    @staticmethod
    def _build_message(email: str, html_body: str) -> EmailMessage:
        return EmailMessage(
            to=[email],
            from_email=settings.DEFAULT_FROM_EMAIL,
            subject=SUBJECT,
            text_body=html.unescape(strip_html_tags(html_body)).strip(),
            html_body=html_body,
            reply_to=[REPLY_TO],
        )

    @staticmethod
    def _create_ses_client() -> SESClient:
        return SESClient(
            boto3.client(
                "sesv2",
                aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
                region_name=settings.AWS_REGION,
                # 기본값(각 60초)이면 SIGTERM 뒤 보내던 한 통을 마치기 전에
                # 강제 종료(timeout -k 60)될 수 있다. boto3 자체 재시도는 응답만
                # 끊겨도 같은 메일을 또 보내므로 끄고, 재시도는 _send 에서만 한다
                config=Config(
                    connect_timeout=5,
                    read_timeout=20,
                    retries={"total_max_attempts": 1},
                ),
            )
        )

    def _send(
        self,
        ses_client: SESClient,
        message: EmailMessage,
        user_id: int | None = None,
    ) -> Exception | None:
        """메일 한 통을 최대 MAX_ATTEMPTS 번 시도하고 성공, 실패 수에 더한다.

        이미 보내졌을 수 있는 오류는 두 번 보내지 않도록 다시 시도하지 않는다.

        Returns:
            보냈으면 None, 끝내 실패했으면 마지막 오류
        """
        last_error: Exception | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                ses_client.send_email(message)
                self.success_count += 1
                return None
            except (AuthenticationError, SendingBlockedError) as e:
                last_error = e
                break
            except Exception as e:
                last_error = e
                # SESClient 는 원래 오류를 __cause__ 에 남긴다
                if isinstance(e.__cause__, MAYBE_SENT_ERRORS):
                    self.maybe_sent_count += 1
                    break
                if attempt < MAX_ATTEMPTS and not self.stop_reason:
                    sleep(attempt)
                # 기다리는 동안 SIGTERM 을 받았을 수도 있다
                if self.stop_reason:
                    break
        logger.error(
            f"Failed to send closure notice (id: {user_id}): {last_error}"
        )
        self.failed_count += 1
        return last_error


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """실행 방식 하나를 읽는다. 없거나 둘 이상이면 사용법을 남기고 끝난다"""
    # 줄여 쓴 옵션(--se)을 받아 주면 실수로 발송할 수 있다
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run", action="store_true", help="대상 수만 세고 보내지 않는다"
    )
    mode.add_argument(
        "--to", metavar="EMAIL", help="이 주소로만 시험 발송한다"
    )
    mode.add_argument(
        "--send", action="store_true", help="대상 전원에게 발송한다"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """메인 실행 함수"""
    args = parse_args(argv)
    # Sentry 는 오류를 보낼 때 지역 변수에 든 이메일까지 보내므로 끈다.
    # 실패는 run-weekly.sh 가 Slack 으로 알린다
    sentry_sdk.get_global_scope().set_client(None)
    notice = ServiceClosureNotice()
    signal.signal(signal.SIGTERM, notice.stop_on_sigterm)
    title = "대상 확인"
    try:
        if args.dry_run:
            notice.count_targets()
        elif args.send:
            title = "전체 발송"
            notice.send_all()
        else:
            title = "시험 발송"
            notice.send_test(args.to)
    except ClosureNoticeRefused as e:
        notice.stop_reason = f"거절: {e}"
        raise
    except Exception as e:
        # 오류 메시지에는 이메일 주소가 들어 있을 수 있어 종류만 적는다
        notice.stop_reason = f"중단: {type(e).__name__} (자세한 내용은 로그)"
        raise
    finally:
        result = (
            f"{title}: 대상 {notice.target_count}명, "
            f"성공 {notice.success_count}명, 실패 {notice.failed_count}명\n"
        )
        if notice.maybe_sent_count:
            result += (
                f"실패 중 {notice.maybe_sent_count}명은 응답만 못 받아 "
                "이미 갔을 수 있음\n"
            )
        if notice.stop_reason:
            result += f"{notice.stop_reason}\n"
        logger.info(result.strip())
        with open(RESULT_FILE, "w", encoding="utf-8") as f:
            f.write(result)

    # 실패가 있거나 도중에 멈췄으면 Slack 에 실패로 알려지게 한다
    if notice.failed_count or notice.stop_reason:
        sys.exit(1)


if __name__ == "__main__":
    main()
