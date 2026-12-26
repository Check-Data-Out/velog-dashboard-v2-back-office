import os
import re
import signal
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import sentry_sdk
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    HTTPClientError,
    ReadTimeoutError,
    SSLError,
)
from django.db import DatabaseError

from modules.mail.exceptions import (
    AuthenticationError,
    SendError,
    SendingBlockedError,
)
from modules.mail.ses.client import SESClient
from noti.models import NotiMailLog
from users.models import User

KST = ZoneInfo("Asia/Seoul")
RESULT_FILE = "service_closure_result.txt"


@pytest.fixture
def ses_client():
    """메일을 실제로 보내지 않는 SES 클라이언트"""
    return MagicMock(spec=SESClient)


@pytest.fixture
def no_wait(closure):
    """재시도 전 대기를 건너뛴다"""
    with patch.object(closure, "sleep"):
        yield


@pytest.fixture
def send_open(closure):
    """지금을 전체 발송이 열리는 순간(2026-12-28 09:00 KST)으로 고정한다"""
    now = datetime(2026, 12, 28, 9, 0, tzinfo=KST)
    with patch.object(closure, "get_local_now", return_value=now):
        yield now


@pytest.fixture
def closure(mock_setup_django, ses_client, work_dir):
    # 모듈 맨 위의 import setup_django 를 흉내 낸 뒤에만 불러올 수 있다
    from insight.tasks import service_closure_notice

    # main() 이 바꾸는 SIGTERM 처리를 테스트 뒤에 되돌린다
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with patch.object(
        service_closure_notice, "SESClient", return_value=ses_client
    ):
        yield service_closure_notice
    signal.signal(signal.SIGTERM, previous)


class TestModeSelection:
    @pytest.mark.parametrize(
        "argv",
        [
            [],
            ["--dry-run", "--send"],
            ["--dry-run", "--to", "me@example.com"],
            ["--to", "me@example.com", "--send"],
            ["--to"],
            # 줄여 쓴 옵션으로 전체 발송이 시작되지 않는다
            ["--se"],
        ],
    )
    def test_fails_without_mail_unless_exactly_one_mode_is_given(
        self, closure, ses_client, argv
    ):
        """실행 방식을 정확히 하나 고르지 않으면 메일 없이 실패한다"""
        with pytest.raises(SystemExit) as exit_info:
            closure.main(argv)

        assert exit_info.value.code != 0
        ses_client.send_email.assert_not_called()


class TestSendGuards:
    @pytest.mark.django_db
    def test_send_is_refused_before_opening_time(
        self, closure, ses_client, user, work_dir
    ):
        """2026-12-28 09:00(KST) 전에는 전체 발송을 거절한다"""
        just_before = datetime(2026, 12, 28, 8, 59, 59, tzinfo=KST)

        with (
            patch.object(closure, "get_local_now", return_value=just_before),
            pytest.raises(closure.ClosureNoticeRefused, match="09:00"),
        ):
            closure.main(["--send"])

        ses_client.send_email.assert_not_called()
        assert "09:00" in (work_dir / RESULT_FILE).read_text()

    @pytest.mark.django_db
    @pytest.mark.usefixtures("send_open")
    def test_send_is_refused_in_debug(
        self, closure, ses_client, user, settings, work_dir
    ):
        """DEBUG 가 켜져 있으면 발송 시각이 지났어도 전체 발송을 거절한다"""
        settings.DEBUG = True

        with pytest.raises(closure.ClosureNoticeRefused, match="DEBUG"):
            closure.main(["--send"])

        ses_client.send_email.assert_not_called()
        assert "DEBUG" in (work_dir / RESULT_FILE).read_text()


@pytest.mark.django_db
class TestDryRun:
    def test_writes_only_target_count(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """대상 수만 결과 파일에 남기고 메일도 발송 기록도 만들지 않는다"""
        create_user("other@example.com")

        closure.main(["--dry-run"])

        ses_client.send_email.assert_not_called()
        assert not NotiMailLog.objects.exists()
        assert (work_dir / RESULT_FILE).read_text() == (
            "대상 확인: 대상 2명, 성공 0명, 실패 0명\n"
        )


def sent_emails(ses_client) -> list[str]:
    """실제로 발송을 요청한 이메일"""
    return [
        email
        for call in ses_client.send_email.call_args_list
        for email in call.args[0].to
    ]


def target_emails(closure) -> list[str]:
    """지금 전체 발송을 하면 받을 이메일"""
    return [
        target["email"] for target in closure.ServiceClosureNotice._targets()
    ]


@pytest.mark.django_db
class TestTargets:
    def test_excludes_users_without_email(self, closure, user, create_user):
        """이메일이 NULL 이거나 빈 문자열인 계정은 뺀다"""
        User.objects.filter(pk=create_user("null@example.com").pk).update(
            email=None
        )
        User.objects.filter(pk=create_user("empty@example.com").pk).update(
            email=""
        )

        assert target_emails(closure) == [user.email]

    def test_includes_newsletter_unsubscribed_users(self, closure, user):
        """뉴스레터 수신을 거부한 계정도 넣는다"""
        User.objects.filter(pk=user.pk).update(newsletter_subscribed=False)

        assert target_emails(closure) == [user.email]

    def test_includes_inactive_users(self, closure, user):
        """비활성 계정도 넣는다"""
        User.objects.filter(pk=user.pk).update(is_active=False)

        assert target_emails(closure) == [user.email]

    def test_same_email_is_targeted_once(self, closure, user, create_user):
        """같은 이메일을 쓰는 계정이 여럿이어도 한 번만 넣는다"""
        create_user(user.email)
        create_user(user.email)

        assert target_emails(closure) == [user.email]

    def test_same_email_in_other_case_is_targeted_once(
        self, closure, user, create_user
    ):
        """대소문자만 다른 이메일은 같은 이메일로 보고, 한쪽이 받았으면 다시 넣지 않는다"""
        other = create_user(user.email.upper())

        assert target_emails(closure) == [user.email]

        NotiMailLog.objects.create(
            user=other,
            recipient_email=user.email,
            subject=closure.SUBJECT,
            is_success=True,
        )
        assert target_emails(closure) == []

    def test_excludes_emails_that_already_received(
        self, closure, user, create_user
    ):
        """종료 안내를 받은 이메일만 뺀다. 실패 기록이나 다른 메일 기록만 있으면 다시 넣는다"""
        # 받은 이메일을 쓰는 다른 계정도 다시 받지 않는다
        NotiMailLog.objects.create(
            user=user,
            recipient_email=user.email,
            subject=closure.SUBJECT,
            is_success=True,
        )
        create_user(user.email)
        failed = create_user("failed@example.com")
        NotiMailLog.objects.create(
            user=failed,
            recipient_email=failed.email,
            subject=closure.SUBJECT,
            is_success=False,
        )
        newsletter = create_user("newsletter@example.com")
        NotiMailLog.objects.create(
            user=newsletter,
            recipient_email=newsletter.email,
            subject="벨로그 대시보드 주간 뉴스레터 #1",
            is_success=True,
        )

        assert target_emails(closure) == [failed.email, newsletter.email]

    def test_received_logs_without_email_do_not_hide_other_targets(
        self, closure, user
    ):
        """받는 주소가 없는 기록이 섞여 있어도 나머지 대상은 그대로다"""
        NotiMailLog.objects.create(
            user=None, subject=closure.SUBJECT, is_success=True
        )

        assert target_emails(closure) == [user.email]


@pytest.mark.django_db
class TestSendTest:
    def test_sends_only_to_given_address_without_log(
        self, closure, ses_client, user, work_dir
    ):
        """지정한 주소로만 보내고 기록을 남기지 않아 본 발송 대상에서 빠지지 않는다"""
        closure.main(["--to", user.email])

        assert sent_emails(ses_client) == [user.email]
        assert not NotiMailLog.objects.exists()
        assert target_emails(closure) == [user.email]
        assert (work_dir / RESULT_FILE).read_text() == (
            "시험 발송: 대상 1명, 성공 1명, 실패 0명\n"
        )

    @pytest.mark.usefixtures("no_wait")
    def test_exits_with_error_when_test_mail_fails(
        self, closure, ses_client, work_dir
    ):
        """시험 메일이 실패해도 실패 코드로 끝난다"""
        ses_client.send_email.side_effect = SendError("rejected")

        with pytest.raises(SystemExit) as exit_info:
            closure.main(["--to", "me@example.com"])

        assert exit_info.value.code == 1
        assert not NotiMailLog.objects.exists()
        assert (work_dir / RESULT_FILE).read_text() == (
            "시험 발송: 대상 1명, 성공 0명, 실패 1명\n"
        )


@pytest.mark.django_db
@pytest.mark.usefixtures("send_open")
class TestSendAll:
    def test_sends_once_per_target_and_records_each_mail(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """발송이 열리는 순간부터 대상마다 한 통씩 보내고 성공 기록을 남긴다"""
        create_user("other@example.com")

        closure.main(["--send"])

        assert sent_emails(ses_client) == ["other@example.com", user.email]
        logs = NotiMailLog.objects.filter(
            is_success=True, subject=closure.SUBJECT
        )
        assert sorted(
            (log.user.email, log.recipient_email) for log in logs
        ) == [
            ("other@example.com", "other@example.com"),
            (user.email, user.email),
        ]
        assert target_emails(closure) == []
        assert (work_dir / RESULT_FILE).read_text() == (
            "전체 발송: 대상 2명, 성공 2명, 실패 0명\n"
        )

    def test_rerun_after_crash_does_not_resend(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """도중에 프로세스가 죽은 뒤 다시 돌려도 이미 보낸 이메일로는 다시 보내지 않는다"""
        create_user("other@example.com")
        # 두 번째 메일을 보내다 프로세스가 죽는다
        ses_client.send_email.side_effect = [None, KeyboardInterrupt()]
        with pytest.raises(KeyboardInterrupt):
            closure.main(["--send"])
        ses_client.reset_mock(side_effect=True)

        closure.main(["--send"])

        assert sent_emails(ses_client) == [user.email]

    def test_rerun_does_not_resend_to_email_with_uppercase(
        self, closure, ses_client, create_user
    ):
        """대문자가 섞인 이메일도 보낸 뒤에는 다시 보내지 않는다"""
        create_user("Upper@Example.com")

        closure.main(["--send"])

        assert sent_emails(ses_client) == ["Upper@Example.com"]
        assert target_emails(closure) == []

    def test_rerun_after_email_change_follows_the_address(
        self, closure, ses_client, user
    ):
        """보낸 뒤 계정의 이메일이 바뀌면 실제로 받지 않은 새 주소만 다시 대상이 된다"""
        closure.main(["--send"])
        old_email = user.email
        # 로그인하면 velog 의 이메일로 바뀐다
        User.objects.filter(pk=user.pk).update(email="new@example.com")

        assert target_emails(closure) == ["new@example.com"]

        User.objects.filter(pk=user.pk).update(email=old_email.upper())

        assert target_emails(closure) == []

    def test_rerun_after_account_is_deleted_does_not_resend(
        self, closure, ses_client, user, create_user
    ):
        """받은 계정이 지워져도 같은 이메일을 쓰는 다른 계정으로 또 보내지 않는다"""
        closure.main(["--send"])
        create_user(user.email)
        user.delete()

        assert target_emails(closure) == []

    def test_stops_when_mail_log_cannot_be_saved(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """발송 기록을 저장하지 못하면 다음 메일을 보내지 않고 멈춘다"""
        create_user("other@example.com")

        with (
            patch.object(
                NotiMailLog.objects,
                "create",
                side_effect=DatabaseError("db down"),
            ),
            pytest.raises(DatabaseError, match="db down"),
        ):
            closure.main(["--send"])

        assert ses_client.send_email.call_count == 1
        assert (work_dir / RESULT_FILE).read_text().splitlines() == [
            "전체 발송: 대상 2명, 성공 1명, 실패 0명",
            "중단: DatabaseError (자세한 내용은 로그)",
        ]

    @pytest.mark.parametrize(
        "error_class", [AuthenticationError, SendingBlockedError]
    )
    def test_stops_when_aws_blocks_sending(
        self, closure, ses_client, user, create_user, work_dir, error_class
    ):
        """AWS 인증 실패나 발송 차단이면 재시도 없이 실패를 기록하고 남은 발송을 멈춘다"""
        create_user("other@example.com")
        ses_client.send_email.side_effect = error_class("blocked")

        with pytest.raises(error_class):
            closure.main(["--send"])

        assert ses_client.send_email.call_count == 1
        log = NotiMailLog.objects.get()
        assert (log.is_success, log.error_message) == (False, "blocked")
        assert (work_dir / RESULT_FILE).read_text().splitlines() == [
            "전체 발송: 대상 2명, 성공 0명, 실패 1명",
            f"중단: {error_class.__name__} (자세한 내용은 로그)",
        ]

    @pytest.mark.parametrize(
        "error_code", ["UnrecognizedClientException", "ExpiredTokenException"]
    )
    def test_stops_when_aws_key_is_rejected(
        self, closure, ses_client, user, error_code
    ):
        """AWS 가 키를 거절하면 다른 사람에게도 실패하므로 재시도 없이 바로 멈춘다"""
        boto_client = MagicMock()
        boto_client.send_email.side_effect = ClientError(
            {"Error": {"Code": error_code, "Message": "rejected"}}, "SendEmail"
        )
        ses_client.send_email.side_effect = SESClient(boto_client).send_email

        with pytest.raises(AuthenticationError):
            closure.main(["--send"])

        assert boto_client.send_email.call_count == 1

    @pytest.mark.usefixtures("no_wait")
    def test_failed_mail_is_logged_with_user_id(
        self, closure, ses_client, user
    ):
        """누가 받지 못했는지 로그의 사용자 id 로 알 수 있다"""
        ses_client.send_email.side_effect = SendError("rejected")

        with (
            patch.object(closure.logger, "error") as log_error,
            pytest.raises(SystemExit),
        ):
            closure.main(["--send"])

        assert f"(id: {user.pk})" in log_error.call_args.args[0]

    def test_errors_are_not_sent_to_sentry(self, closure):
        """Sentry 는 오류와 함께 지역 변수(이메일)를 보내므로 끈다"""
        sentry_sdk.init(
            dsn="https://key@sentry.example/1", default_integrations=False
        )

        closure.main(["--send"])

        assert not sentry_sdk.get_client().is_active()

    @pytest.mark.usefixtures("no_wait")
    def test_exits_with_error_when_any_mail_fails(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """세 번 실패한 메일은 실패로 기록하고 나머지는 계속 보낸 뒤 실패 코드로 끝난다"""
        create_user("other@example.com")

        def fail_for_other(message):
            if message.to == ["other@example.com"]:
                raise SendError("rejected: other@example.com")

        ses_client.send_email.side_effect = fail_for_other

        with pytest.raises(SystemExit) as exit_info:
            closure.main(["--send"])

        assert exit_info.value.code == 1
        assert sent_emails(ses_client) == [
            *["other@example.com"] * 3,
            user.email,
        ]
        assert target_emails(closure) == ["other@example.com"]
        # Slack 에 실리므로 이메일 주소는 없다
        assert (work_dir / RESULT_FILE).read_text() == (
            "전체 발송: 대상 2명, 성공 1명, 실패 1명\n"
        )

    @pytest.mark.parametrize(
        "error",
        [
            ReadTimeoutError(endpoint_url="https://ses.example.com"),
            ConnectionClosedError(endpoint_url="https://ses.example.com"),
            SSLError(endpoint_url="https://ses.example.com", error="EOF"),
            HTTPClientError(error="broken response"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_does_not_retry_when_only_response_is_lost(
        self, closure, ses_client, user, work_dir, error
    ):
        """응답만 못 받은 메일은 이미 보내졌을 수 있어 재시도하지 않고 실패로 따로 센다"""
        boto_client = MagicMock()
        boto_client.send_email.side_effect = error
        # 원래 오류를 감싸는 것까지 실제 SESClient 로 확인한다
        ses_client.send_email.side_effect = SESClient(boto_client).send_email

        with pytest.raises(SystemExit):
            closure.main(["--send"])

        assert boto_client.send_email.call_count == 1
        assert NotiMailLog.objects.get().is_success is False
        assert (work_dir / RESULT_FILE).read_text() == (
            "전체 발송: 대상 1명, 성공 0명, 실패 1명\n"
            "실패 중 1명은 응답만 못 받아 이미 갔을 수 있음\n"
        )

    @pytest.mark.usefixtures("no_wait")
    def test_retries_when_connection_was_never_made(
        self, closure, ses_client, user
    ):
        """연결조차 못 했으면 보내지지 않은 것이므로 재시도한다"""
        boto_client = MagicMock()
        boto_client.send_email.side_effect = ConnectTimeoutError(
            endpoint_url="https://ses.example.com"
        )
        ses_client.send_email.side_effect = SESClient(boto_client).send_email

        with pytest.raises(SystemExit):
            closure.main(["--send"])

        assert boto_client.send_email.call_count == 3

    @pytest.mark.usefixtures("no_wait")
    def test_stops_after_five_consecutive_failures(
        self, closure, ses_client, create_user, work_dir
    ):
        """다섯 명이 잇달아 실패하면 남은 발송을 멈추고 결과 파일에 까닭을 남긴다"""
        for i in range(7):
            create_user(f"user{i}@example.com")
        ses_client.send_email.side_effect = SendError("quota exceeded")

        with pytest.raises(SystemExit) as exit_info:
            closure.main(["--send"])

        assert exit_info.value.code == 1
        assert NotiMailLog.objects.filter(is_success=False).count() == 5
        assert (work_dir / RESULT_FILE).read_text().splitlines() == [
            "전체 발송: 대상 7명, 성공 0명, 실패 5명",
            "연속 실패로 중단",
        ]

    @pytest.mark.usefixtures("no_wait")
    def test_success_resets_consecutive_failures(
        self, closure, ses_client, create_user, work_dir
    ):
        """중간에 한 명이라도 성공하면 연속 실패를 다시 세어 끝까지 보낸다"""
        for i in range(9):
            create_user(f"user{i}@example.com")

        def succeed_only_for_fifth(message):
            if message.to != ["user4@example.com"]:
                raise SendError("rejected")

        ses_client.send_email.side_effect = succeed_only_for_fifth

        with pytest.raises(SystemExit):
            closure.main(["--send"])

        assert (work_dir / RESULT_FILE).read_text() == (
            "전체 발송: 대상 9명, 성공 1명, 실패 8명\n"
        )

    @pytest.mark.usefixtures("no_wait")
    def test_rerun_sends_to_untried_before_previously_failed(
        self, closure, ses_client, create_user, work_dir
    ):
        """계속 실패하는 주소가 앞에 모여 있어도 아직 시도하지 않은 사람이 먼저 받는다"""
        failing = [f"a{i}@example.com" for i in range(5)]
        for email in failing:
            NotiMailLog.objects.create(
                user=create_user(email),
                recipient_email=email,
                subject=closure.SUBJECT,
                is_success=False,
            )
        # 같은 이메일을 쓰는 계정이 있어도 한 통만 간다
        for email in ["y@example.com", "z@example.com", "z@example.com"]:
            create_user(email)

        def fail_for_failing(message):
            if message.to[0] in failing:
                raise SendError("rejected")

        ses_client.send_email.side_effect = fail_for_failing

        with pytest.raises(SystemExit):
            closure.main(["--send"])

        assert sent_emails(ses_client)[:2] == [
            "y@example.com",
            "z@example.com",
        ]
        assert target_emails(closure) == failing
        assert (work_dir / RESULT_FILE).read_text().splitlines() == [
            "전체 발송: 대상 7명, 성공 2명, 실패 5명",
            "연속 실패로 중단",
        ]

    def test_previously_failed_email_in_other_case_is_sent_last(
        self, closure, ses_client, create_user
    ):
        """실패 기록에 남은 주소와 대소문자만 다른 이메일은 뒤로 보낸다. 기록의 계정이 지워졌어도 같다"""
        create_user("A@example.com")
        NotiMailLog.objects.create(
            user=None,
            recipient_email="a@example.com",
            subject=closure.SUBJECT,
            is_success=False,
        )
        create_user("b@example.com")

        closure.main(["--send"])

        assert sent_emails(ses_client) == ["b@example.com", "A@example.com"]

    def test_sigterm_records_current_mail_then_stops(
        self, closure, ses_client, user, create_user, work_dir
    ):
        """SIGTERM 을 받으면 보내던 한 통을 기록한 뒤 멈추고 결과 파일과 실패 코드를 남긴다"""
        other = create_user("other@example.com")
        ses_client.send_email.side_effect = lambda message: os.kill(
            os.getpid(), signal.SIGTERM
        )

        with pytest.raises(SystemExit) as exit_info:
            closure.main(["--send"])

        assert exit_info.value.code == 1
        assert sent_emails(ses_client) == [other.email]
        log = NotiMailLog.objects.get()
        assert (log.user_id, log.is_success) == (other.id, True)
        assert target_emails(closure) == [user.email]
        assert (work_dir / RESULT_FILE).read_text().splitlines() == [
            "전체 발송: 대상 2명, 성공 1명, 실패 0명",
            "SIGTERM 으로 중단",
        ]

    def test_waits_for_aws_shorter_than_kill_grace(self, closure):
        """SIGTERM 뒤 60초 안에 끝나도록 AWS 연결과 응답을 짧게 기다린다"""
        closure.ServiceClosureNotice._create_ses_client()

        config = closure.SESClient.call_args.args[0].meta.config
        assert config.connect_timeout + config.read_timeout <= 30

    def test_boto_does_not_retry_by_itself(self, closure, monkeypatch):
        """응답만 끊긴 메일을 boto3 가 또 보내지 않게 환경변수와 관계없이 한 번만 시도한다"""
        monkeypatch.setenv("AWS_MAX_ATTEMPTS", "5")

        closure.ServiceClosureNotice._create_ses_client()

        config = closure.SESClient.call_args.args[0].meta.config
        assert config.retries["total_max_attempts"] == 1

    @pytest.mark.usefixtures("no_wait")
    def test_sigterm_stops_retrying_current_mail(
        self, closure, ses_client, user
    ):
        """SIGTERM 을 받은 뒤에는 실패한 메일을 다시 시도하지 않는다"""

        def fail_on_sigterm(message):
            os.kill(os.getpid(), signal.SIGTERM)
            raise SendError("temporary")

        ses_client.send_email.side_effect = fail_on_sigterm

        with pytest.raises(SystemExit):
            closure.main(["--send"])

        assert ses_client.send_email.call_count == 1
        assert NotiMailLog.objects.get().is_success is False

    def test_sigterm_while_waiting_stops_retrying(
        self, closure, ses_client, user
    ):
        """재시도를 기다리는 동안 SIGTERM 을 받으면 다시 보내지 않고 실패로 남긴다"""
        ses_client.send_email.side_effect = SendError("temporary")

        with (
            patch.object(
                closure,
                "sleep",
                side_effect=lambda _: os.kill(os.getpid(), signal.SIGTERM),
            ),
            pytest.raises(SystemExit),
        ):
            closure.main(["--send"])

        assert ses_client.send_email.call_count == 1
        assert NotiMailLog.objects.get().is_success is False

    @pytest.mark.usefixtures("no_wait")
    def test_retries_until_mail_is_sent(
        self, closure, ses_client, user, work_dir
    ):
        """일시 오류면 다시 보내고 성공 기록 하나만 남긴다"""
        ses_client.send_email.side_effect = [SendError("temporary"), None]

        closure.main(["--send"])

        assert ses_client.send_email.call_count == 2
        assert NotiMailLog.objects.get().is_success is True


class TestMailContent:
    def test_mail_has_closing_guide_in_html_and_text(
        self, closure, ses_client
    ):
        """고정 제목으로 종료 시각과 안내 주소를 HTML 과 텍스트 본문에 모두 담는다"""
        closure.main(["--to", "me@example.com"])

        message = ses_client.send_email.call_args.args[0]
        assert (
            message.subject == "Velog Dashboard 서비스 종료 안내 (12월 31일)"
        )
        for body in (message.html_body, message.text_body):
            assert "2026년 12월 31일 밤 11시에 서비스를 종료합니다." in body
            assert "https://velog.io/stats" in body
            assert "1월 5일 낮 12시까지" in body
            assert "늦어도 1월 23일까지" in body
            assert "hyeon.wo.dev@gmail.com" in body
            assert "함께할 수 있어 영광이었습니다." in body
        assert "<" not in message.text_body
        assert message.text_body.startswith(
            "Velog Dashboard\n서비스 종료 안내\n"
        )
        assert "\nVelog Dashboard 운영팀\n" in message.text_body
        assert message.text_body.endswith("서비스 종료 안내입니다.")

    def test_replies_go_to_contact_address(
        self, closure, ses_client, settings
    ):
        """본문에 적힌 문의 주소와 답장이 가는 주소가 같다"""
        closure.main(["--to", "me@example.com"])

        message = ses_client.send_email.call_args.args[0]
        assert message.from_email == settings.DEFAULT_FROM_EMAIL
        assert message.reply_to == ["hyeon.wo.dev@gmail.com"]
        links = re.findall(r'href="mailto:([^"]+)"', message.html_body)
        assert set(links) == set(message.reply_to)

    def test_mail_has_no_unsubscribe_header_or_link(self, closure, ses_client):
        """수신 설정과 관계없이 한 번 보내는 안내라 수신거부 헤더와 링크가 없다"""
        closure.main(["--to", "me@example.com"])

        message = ses_client.send_email.call_args.args[0]
        assert message.headers is None
        assert "unsubscribe" not in message.html_body
        assert "수신 거부" not in message.html_body
