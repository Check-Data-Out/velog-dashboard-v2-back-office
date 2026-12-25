import csv
import logging
import plistlib
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import sentry_sdk
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from noti.models import NotiMailLog
from posts.models import Post, PostDailyStatistics
from users.models import QRLoginToken, User

KST = ZoneInfo("Asia/Seoul")
STATS_HEADER = [
    "글 제목",
    "글 주소",
    "날짜",
    "누적 조회수",
    "누적 좋아요 수",
]
READY = "보내도 됨"
ASK_FIRST = "답을 받은 뒤 보냄 (같은 이메일의 계정이 여러 개)"
NO_EMAIL = "맞는 계정 없음 (이메일이 다름)"
NO_USERNAME = "맞는 계정 없음 (velog 아이디가 다름)"


@pytest.fixture
def export(mock_setup_django):
    # 모듈 맨 위의 import setup_django 를 흉내 낸 뒤에만 불러올 수 있다
    from insight.tasks import service_closure_export

    return service_closure_export


@pytest.fixture
def mounted_image(export, tmp_path):
    """tmp_path 를 연결된 디스크 이미지로 보이게 한다. 암호화 여부는 바꿀 수 있다"""
    image = {
        "image-encrypted": True,
        "system-entities": [{}, {"mount-point": str(tmp_path.resolve())}],
    }

    def hdiutil(command, **kwargs):
        assert command == ["hdiutil", "info", "-plist"]
        return CompletedProcess(
            command, 0, plistlib.dumps({"images": [image]})
        )

    with patch.object(export.subprocess, "run", side_effect=hdiutil):
        yield image


@pytest.fixture
def outside(tmp_path_factory):
    """디스크 이미지 밖의 폴더"""
    return tmp_path_factory.mktemp("outside")


@pytest.fixture
def run(export, mounted_image, tmp_path):
    """요청 행으로 내보내기를 실행하고 (요약 행, 파일별 내용)을 돌려준다"""

    def _run(*rows: str) -> tuple[list[list[str]], dict[str, str]]:
        requests = write_requests(tmp_path, *rows)
        output = tmp_path / "files"
        export.main([str(requests), "--output", str(output)])
        files = {
            path.name: path.read_text(encoding="utf-8-sig")
            for path in sorted(output.iterdir())
        }
        summary = parse_csv(files.pop("summary.csv"))
        return summary[1:], files

    return _run


@pytest.fixture
def logs(caplog):
    """newsletter 로거는 전파하지 않으므로 직접 붙여 모든 로그를 모은다"""
    logger = logging.getLogger("newsletter")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def write_requests(folder, *rows: str):
    path = folder / "requests.csv"
    path.write_text("\n".join(["email,velog_username", *rows]))
    return path


def parse_csv(text: str) -> list[list[str]]:
    return list(csv.reader(text.splitlines()))


def create_account(
    email: str | None, username: str | None, title: str | None = None
) -> User:
    """통계가 하루치 있는 글 하나를 가진 계정"""
    user = User.objects.create(
        velog_uuid=uuid.uuid4(),
        access_token=f"access-secret-{username}",
        refresh_token=f"refresh-secret-{username}",
        email=email,
        username=username,
    )
    post = create_post(user, title or f"{username} 의 글")
    add_statistics(post, datetime(2026, 12, 25, tzinfo=KST), 10, 1)
    return user


def create_post(user: User, title: str, slug: str | None = "slug") -> Post:
    return Post.objects.create(
        post_uuid=uuid.uuid4(), user=user, title=title, slug=slug
    )


def add_statistics(post: Post, date: datetime, views: int, likes: int) -> None:
    PostDailyStatistics.objects.create(
        post=post, date=date, daily_view_count=views, daily_like_count=likes
    )


@pytest.mark.django_db
class TestMatching:
    @pytest.mark.parametrize(
        ("saved", "requested"),
        [
            ("me@example.com", "me@example.com"),
            ("me@example.com", "  Me@Example.COM "),
            (" Me@Example.com ", "me@example.com"),
        ],
    )
    def test_exports_when_email_and_username_both_match(
        self, run, saved, requested
    ):
        """이메일은 대소문자와 앞뒤 공백을 무시하고, 아이디까지 맞으면 내보낸다"""
        create_account(saved, "me")

        summary, files = run(f"{requested},me")

        assert summary == [["2", READY, "velog-dashboard-002-1.csv", "1"]]
        assert "me 의 글" in files["velog-dashboard-002-1.csv"]

    @pytest.mark.parametrize("username", ["other", "ME", "m"])
    def test_exports_nothing_when_username_differs(self, run, username):
        """이메일이 맞아도 velog 아이디가 다르면 내보내지 않는다"""
        create_account("me@example.com", "me")
        create_account("other@example.com", "other")

        summary, files = run(f"me@example.com,{username}")

        assert summary == [["2", NO_USERNAME, "", ""]]
        assert files == {}

    def test_exports_nothing_when_email_differs(self, run):
        """velog 아이디만 맞으면 내보내지 않는다"""
        create_account("me@example.com", "me")

        summary, files = run("thief@example.com,me")

        assert summary == [["2", NO_EMAIL, "", ""]]
        assert files == {}

    def test_blank_username_exports_the_only_account(self, run):
        """아이디를 안 적었고 그 이메일의 계정이 하나면 내보낸다"""
        create_account("me@example.com", "me")

        summary, files = run("me@example.com, ")

        assert summary == [["2", READY, "velog-dashboard-002-1.csv", "1"]]
        assert list(files) == ["velog-dashboard-002-1.csv"]

    def test_blank_username_with_several_accounts_is_marked(self, run):
        """아이디를 안 적었고 계정이 여럿이면 모두 내보내되 답을 받아야 한다고 표시한다"""
        create_account("me@example.com", "first")
        create_account("ME@example.com", "second")

        summary, files = run("me@example.com,")

        names = [
            "velog-dashboard-002-1-ask-first.csv",
            "velog-dashboard-002-2-ask-first.csv",
        ]
        assert summary == [["2", ASK_FIRST, name, "1"] for name in names]
        assert list(files) == names
        assert "first 의 글" in files[names[0]]
        assert "second 의 글" in files[names[1]]

    def test_username_picks_one_of_accounts_sharing_an_email(self, run):
        """같은 이메일의 계정이 여럿이어도 아이디를 적었으면 그 계정만 내보낸다"""
        create_account("me@example.com", "first")
        create_account("me@example.com", "second")

        summary, files = run("me@example.com,second")

        assert summary == [["2", READY, "velog-dashboard-002-1.csv", "1"]]
        assert "first" not in files["velog-dashboard-002-1.csv"]

    @pytest.mark.parametrize("saved_email", ["", None])
    def test_blank_email_never_matches(self, run, saved_email):
        """이메일을 안 적은 행은 이메일이 없는 계정과 맞는 것으로 보지 않는다"""
        create_account(saved_email, "me")

        summary, files = run(",me")

        assert summary == [["2", NO_EMAIL, "", ""]]
        assert files == {}

    def test_accounts_nobody_asked_for_are_not_exported(self, run):
        """요청하지 않은 계정의 정보는 어느 파일에도 없다"""
        create_account("me@example.com", "me")
        create_account("stranger@example.com", "stranger")

        _, files = run("me@example.com,me")

        assert "stranger" not in "".join(files.values())

    def test_inactive_account_is_exported(self, run):
        """비활성 계정도 종료 안내를 받으므로 요청하면 내보낸다"""
        user = create_account("me@example.com", "me")
        User.objects.filter(pk=user.pk).update(is_active=False)

        summary, _ = run("me@example.com,me")

        assert summary[0][1] == READY


@pytest.mark.django_db
class TestFileContents:
    def test_opens_in_excel_with_korean_headers(self, run, tmp_path):
        """BOM 이 있는 UTF-8 이고 글, 날짜 순서로 한국 날짜와 글 주소를 적는다"""
        user = create_account("me@example.com", "me", "첫 글")
        post = user.posts.get()
        # 저장된 값은 한국 시각 자정이라 UTC 로는 하루 전이다
        add_statistics(post, datetime(2026, 12, 24, tzinfo=KST), 7, 0)
        hidden = create_post(user, '쉼표, "따옴표"', slug=None)
        Post.objects.filter(pk=hidden.pk).update(is_active=False)
        add_statistics(hidden, datetime(2026, 12, 1, tzinfo=KST), 3, 2)

        _, files = run("me@example.com,me")

        raw = (tmp_path / "files/velog-dashboard-002-1.csv").read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")
        url = "https://velog.io/@me/slug"
        assert parse_csv(files["velog-dashboard-002-1.csv"]) == [
            ["이메일", "me@example.com"],
            ["velog 아이디", "me"],
            [],
            STATS_HEADER,
            ["첫 글", url, "2026-12-24", "7", "0"],
            ["첫 글", url, "2026-12-25", "10", "1"],
            ['쉼표, "따옴표"', "", "2026-12-01", "3", "2"],
        ]

    def test_large_account_is_exported_in_full(self, run):
        """통계가 많은 계정도 마지막 행까지 빠짐없이 쓴다"""
        user = create_account("me@example.com", "me")
        last_day = datetime(2026, 12, 25, tzinfo=KST)
        PostDailyStatistics.objects.bulk_create(
            PostDailyStatistics(
                post=user.posts.get(),
                date=last_day - timedelta(days=days),
                daily_view_count=1,
            )
            for days in range(1, 2501)
        )

        summary, files = run("me@example.com,me")

        assert summary == [["2", READY, "velog-dashboard-002-1.csv", "2501"]]
        rows = parse_csv(files["velog-dashboard-002-1.csv"])[4:]
        assert len(rows) == 2501
        assert rows[-1][2] == "2026-12-25"

    def test_account_without_statistics_gets_header_only(self, run):
        """통계가 없는 계정은 표 머리글까지만 있고 요약에 0행으로 남는다"""
        user = create_account("me@example.com", None)
        PostDailyStatistics.objects.all().delete()
        assert user.posts.count() == 1

        summary, files = run("me@example.com,")

        assert summary == [["2", READY, "velog-dashboard-002-1.csv", "0"]]
        assert parse_csv(files["velog-dashboard-002-1.csv"]) == [
            ["이메일", "me@example.com"],
            ["velog 아이디", ""],
            [],
            STATS_HEADER,
        ]

    @pytest.mark.parametrize(
        "title",
        [
            '=HYPERLINK("http://evil.example","클릭")',
            "+1+1",
            "-1+1",
            "@SUM(1)",
            "\t=1+1",
            "\r=1+1",
            "\n=1+1",
            " =1+1",
            "＝1+1",
        ],
    )
    def test_titles_are_not_run_as_formulas(self, run, tmp_path, title):
        """수식으로 읽힐 수 있는 제목은 앞에 작은따옴표를 붙여 글자로 만든다"""
        create_account("me@example.com", "me", title)

        run("me@example.com,me")

        path = tmp_path / "files/velog-dashboard-002-1.csv"
        with open(path, encoding="utf-8-sig", newline="") as f:
            assert list(csv.reader(f))[-1][0] == f"'{title}"

    def test_profile_is_not_run_as_formula(self, run):
        """이메일과 아이디도 수식으로 읽히지 않는다"""
        create_account("+me@example.com", "-me")

        _, files = run("+me@example.com,-me")

        profile = parse_csv(files["velog-dashboard-002-1.csv"])[:2]
        assert [row[1] for row in profile] == ["'+me@example.com", "'-me"]

    def test_never_reads_tokens_or_other_records(self, run):
        """토큰, QR 로그인 기록, 메일 본문, 관리자 계정은 읽지도 쓰지도 않는다"""
        user = create_account("me@example.com", "me")
        QRLoginToken.objects.create(user=user, token="QRSECRET01")
        NotiMailLog.objects.create(
            user=user, subject="제목", body="메일 본문", is_success=True
        )

        with CaptureQueriesContext(connection) as queries:
            _, files = run("me@example.com,me")

        sql = " ".join(query["sql"] for query in queries)
        for name in ("token", "noti_", "auth_user", "velog_uuid"):
            assert name not in sql
        text = "".join(files.values())
        for secret in ("secret", "QRSECRET01", "메일 본문"):
            assert secret not in text


@pytest.mark.django_db
class TestSafety:
    @pytest.mark.usefixtures("mounted_image")
    def test_default_run_only_counts(self, export, logs, tmp_path):
        """--output 이 없으면 수만 알리고 파일을 만들지 않는다"""
        create_account("me@example.com", "me")
        create_account("two@example.com", "a")
        create_account("two@example.com", "b")
        requests = write_requests(
            tmp_path,
            "me@example.com,me",
            "two@example.com,",
            "no@x.com,no",
            "me@example.com,wrong",
        )

        export.main([str(requests)])

        assert [path.name for path in tmp_path.iterdir()] == ["requests.csv"]
        assert logs.messages == [
            "확인만 함 (파일을 만들지 않음)",
            "DB 전체 계정 3개",
            "답을 받은 뒤 보낼 행: 3",
            "이메일이 맞는 계정이 없는 행: 4",
            "이메일은 맞고 velog 아이디가 다른 행: 5",
            "요청 4건 = 내보내기 2건 (파일 3개) + 맞는 계정 없음 2건",
        ]

    def test_totals_are_the_last_log_line(self, run, logs):
        """마지막 줄이 합계여서 끝까지 돌았는지 알 수 있고, 아이디가 다른 행도 센다"""
        create_account("me@example.com", "me")

        run("me@example.com,wrong", "me@example.com,me", "no@x.com,me")

        assert logs.messages[-3:] == [
            "이메일이 맞는 계정이 없는 행: 4",
            "이메일은 맞고 velog 아이디가 다른 행: 2",
            "요청 3건 = 내보내기 1건 (파일 1개) + 맞는 계정 없음 2건",
        ]

    def test_repeated_requests_are_reported(self, run, logs):
        """같은 계정을 여러 번 요청해도 행마다 파일을 만들고 겹친 행을 알린다"""
        create_account("me@example.com", "me")
        create_account("you@example.com", "you")

        summary, files = run(
            "me@example.com,me",
            "you@example.com,",
            "ME@example.com,",
            "you@example.com,you",
        )

        assert len(summary) == len(files) == 4
        assert "같은 계정을 다시 요청한 행: 2, 4 / 3, 5" in logs.messages

    def test_refuses_existing_folder(self, run, logs, tmp_path):
        """이미 있는 폴더에는 쓰지 않고 안에 있던 파일도 그대로 둔다"""
        create_account("me@example.com", "me")
        kept = tmp_path / "files/velog-dashboard-002-1.csv"
        kept.parent.mkdir()
        kept.write_text("먼저 만든 파일")

        with pytest.raises(SystemExit) as exit_info:
            run("me@example.com,me")

        assert exit_info.value.code == 1
        assert "이미 있는 폴더" in logs.text
        assert list(kept.parent.iterdir()) == [kept]
        assert kept.read_text() == "먼저 만든 파일"

    def test_refuses_folder_outside_encrypted_image(
        self, run, mounted_image, logs, tmp_path
    ):
        """암호화하지 않은 곳에는 폴더도 만들지 않는다"""
        create_account("me@example.com", "me")
        mounted_image["image-encrypted"] = False

        with pytest.raises(SystemExit) as exit_info:
            run("me@example.com,me")

        assert exit_info.value.code == 1
        assert "암호화된 디스크 이미지" in logs.text
        assert not (tmp_path / "files").exists()

    def test_refuses_volume_with_similar_name(
        self, export, mounted_image, logs, tmp_path
    ):
        """암호화된 볼륨과 이름 앞부분만 같은 다른 볼륨에는 쓰지 않는다"""
        encrypted = tmp_path / "vd-export"
        other = tmp_path / "vd-export 1"
        encrypted.mkdir()
        other.mkdir()
        mounted_image["system-entities"][1]["mount-point"] = str(
            encrypted.resolve()
        )
        requests = write_requests(encrypted)

        with pytest.raises(SystemExit) as exit_info:
            export.main([str(requests), "--output", str(other / "files")])

        assert exit_info.value.code == 1
        assert "--output 은" in logs.text
        assert list(other.iterdir()) == []

    @pytest.mark.usefixtures("mounted_image")
    @pytest.mark.parametrize("inside", ["requests", "output"])
    def test_refuses_other_volume_mounted_inside_the_image(
        self, export, logs, tmp_path, monkeypatch, inside
    ):
        """이미지 안의 폴더에 다른 볼륨이 연결되어 있으면 그 볼륨에는 읽고 쓰지 않는다"""
        plain = tmp_path / "plain"
        plain.mkdir()
        requests = write_requests(plain if inside == "requests" else tmp_path)
        output = (plain if inside == "output" else tmp_path) / "files"
        real_stat = Path.stat

        def stat(path, **kwargs):
            result = real_stat(path, **kwargs)
            if not path.is_relative_to(plain.resolve()):
                return result
            # 다른 볼륨은 st_dev 가 다르다
            return SimpleNamespace(
                st_mode=result.st_mode, st_dev=result.st_dev + 1
            )

        monkeypatch.setattr(Path, "stat", stat)

        with pytest.raises(SystemExit) as exit_info:
            export.main([str(requests), "--output", str(output)])

        assert exit_info.value.code == 1
        assert "암호화된 디스크 이미지 안이어야 함" in logs.text
        assert not output.exists()

    @pytest.mark.usefixtures("mounted_image")
    def test_refuses_link_that_leads_out_of_the_image(
        self, export, logs, tmp_path, outside
    ):
        """이미지 안의 링크가 바깥 폴더를 가리키면 쓰지 않는다"""
        (tmp_path / "link").symlink_to(outside)
        requests = write_requests(tmp_path)

        with pytest.raises(SystemExit) as exit_info:
            export.main(
                [str(requests), "--output", str(tmp_path / "link/files")]
            )

        assert exit_info.value.code == 1
        assert "--output 은" in logs.text
        assert list(outside.iterdir()) == []

    @pytest.mark.usefixtures("mounted_image")
    @pytest.mark.parametrize("linked", [False, True])
    def test_refuses_request_file_outside_the_image(
        self, export, logs, tmp_path, outside, linked
    ):
        """이메일이 적힌 요청 파일이 이미지 밖에 있으면 파일을 만들지 않는다"""
        requests = write_requests(outside)
        if linked:
            link = tmp_path / "requests.csv"
            link.symlink_to(requests)
            requests = link

        with pytest.raises(SystemExit) as exit_info:
            export.main([str(requests), "--output", str(tmp_path / "files")])

        assert exit_info.value.code == 1
        assert "요청 파일" in logs.text
        assert not (tmp_path / "files").exists()

    @pytest.mark.usefixtures("mounted_image")
    def test_counting_warns_about_request_file_outside_the_image(
        self, export, logs, outside
    ):
        """수만 셀 때는 요청 파일이 이미지 밖에 있어도 세고 한 줄로 알린다"""
        export.main([str(write_requests(outside, "no@x.com,no"))])

        assert logs.messages[0] == (
            "요청 파일이 암호화된 디스크 이미지 밖에 있음. 안으로 옮길 것"
        )
        assert logs.messages[-1].startswith("요청 1건")

    @pytest.mark.parametrize(
        "error", [FileNotFoundError, CalledProcessError(1, "hdiutil")]
    )
    def test_counting_works_when_image_cannot_be_checked(
        self, export, logs, tmp_path, error
    ):
        """암호화를 확인할 수 없는 곳에서도 수는 셀 수 있다"""
        requests = write_requests(tmp_path, "no@x.com,no")

        with patch.object(export.subprocess, "run", side_effect=error):
            export.main([str(requests)])

        assert logs.messages[-1].startswith("요청 1건")

    def test_cut_off_summary_does_not_look_complete(
        self, export, run, tmp_path
    ):
        """요약을 쓰다가 멈추면 summary.csv 라는 이름이 남지 않는다"""

        class DiskFull:
            def __str__(self):
                raise OSError("disk full")

        create_account("me@example.com", "me")

        with (
            patch.object(
                export.ServiceClosureExport,
                "_write_statistics",
                side_effect=[1, DiskFull()],
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            run("me@example.com,me", "me@example.com,")

        assert exit_info.value.code == 1
        assert not (tmp_path / "files/summary.csv").exists()

    def test_refuses_when_hdiutil_is_missing(self, export, logs, tmp_path):
        """macOS 가 아니라 암호화를 확인할 수 없으면 거절한다"""
        requests = write_requests(tmp_path, "me@example.com,me")

        with (
            patch.object(
                export.subprocess, "run", side_effect=FileNotFoundError
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            export.main([str(requests), "--output", str(tmp_path / "files")])

        assert exit_info.value.code == 1
        assert "암호화된 디스크 이미지" in logs.text
        assert not (tmp_path / "files").exists()

    def test_files_are_readable_only_by_owner(self, run, tmp_path):
        """폴더는 만든 사람만 열 수 있다"""
        run()

        assert (tmp_path / "files").stat().st_mode & 0o777 == 0o700

    def test_reads_inside_read_only_transaction(self, export, run):
        """DB 가 쓰기를 막는 트랜잭션 안에서 읽는다"""
        create_account("me@example.com", "me")
        modes = []
        exporter = export.ServiceClosureExport
        original = exporter._write_statistics

        def spy(*args):
            with connection.cursor() as cursor:
                cursor.execute("SHOW transaction_read_only")
                modes.append(cursor.fetchone()[0])
            return original(*args)

        with patch.object(exporter, "_write_statistics", side_effect=spy):
            run("me@example.com,me")

        assert modes == ["on"]

    def test_failure_leaves_no_summary_and_hides_error_message(
        self, export, run, logs, tmp_path, capsys
    ):
        """도중에 실패하면 요약을 만들지 않고, 값이 섞일 수 있는 오류 문구는 숨긴다"""
        create_account("me@example.com", "secret_me")

        with (
            patch.object(
                export.ServiceClosureExport,
                "_write_statistics",
                side_effect=DatabaseError("Key (me@example.com) secret_me"),
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            run("me@example.com,secret_me")

        assert exit_info.value.code == 1
        assert not (tmp_path / "files/summary.csv").exists()
        assert "DatabaseError" in logs.text
        output = logs.text + "".join(capsys.readouterr())
        assert "me@example.com" not in output
        assert "secret_me" not in output

    def test_logs_and_summary_have_no_personal_data(
        self, run, logs, capsys, tmp_path
    ):
        """로그, 화면, 요약, 파일 이름에는 행 번호만 있고 이메일과 아이디가 없다"""
        create_account("me@example.com", "me_name")
        create_account("two@example.com", "two_a")
        create_account("two@example.com", "two_b")

        summary, files = run(
            "me@example.com,me_name", "two@example.com,", "no@x.com,no_name"
        )

        output = logs.text + "".join(capsys.readouterr())
        output += str(summary) + str(list(files))
        for personal in ("@", "me_name", "two_a", "two_b", "no_name"):
            assert personal not in output
        assert (
            "요청 3건 = 내보내기 2건 (파일 3개) + 맞는 계정 없음 1건"
            in logs.messages
        )

    def test_errors_are_not_sent_to_sentry(self, export, tmp_path):
        """Sentry 는 오류와 함께 지역 변수(이메일)를 보내므로 끈다"""
        requests = write_requests(tmp_path)
        sentry_sdk.init(
            dsn="https://key@sentry.example/1", default_integrations=False
        )

        export.main([str(requests)])

        assert not sentry_sdk.get_client().is_active()


@pytest.mark.django_db
class TestRequestFile:
    def test_row_numbers_match_the_spreadsheet(self, run, tmp_path):
        """빈 줄은 세지 않지만 행 번호는 엑셀에서 보이는 번호와 같다"""
        create_account("me@example.com", "me")

        summary, _ = run("", ",", "me@example.com,me", " , ", "no@x.com,no")

        assert [(row[0], row[1]) for row in summary] == [
            ("4", READY),
            ("6", NO_EMAIL),
        ]

    def test_accepts_excel_file_with_extra_columns(
        self, export, logs, tmp_path
    ):
        """엑셀이 붙인 BOM, 다른 열, 바뀐 열 순서, 모자란 칸을 받아들인다"""
        create_account("me@example.com", "me")
        create_account("you@example.com", "you")
        requests = tmp_path / "requests.csv"
        requests.write_text(
            "받은 날,velog_username,email\r\n"
            "1/2,me,me@example.com\r\n"
            "1/3,you\r\n",
            encoding="utf-8-sig",
        )

        export.main([str(requests)])

        assert (
            "요청 2건 = 내보내기 1건 (파일 1개) + 맞는 계정 없음 1건"
            in logs.messages
        )

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (b"", "email, velog_username 열"),
            (b"email\nme@example.com\n", "email, velog_username 열"),
            (
                b"email,velog_username,email,velog_username\n"
                b"a@example.com,a,b@example.com,b\n",
                "email, velog_username 열",
            ),
            ("email,velog_username,메모".encode("cp949"), "UTF-8"),
        ],
    )
    def test_refuses_unreadable_file(
        self, export, logs, tmp_path, content, message
    ):
        """열 이름이 없거나 겹치거나 UTF-8 이 아니면 거절한다"""
        requests = tmp_path / "requests.csv"
        requests.write_bytes(content)

        with pytest.raises(SystemExit) as exit_info:
            export.main([str(requests)])

        assert exit_info.value.code == 1
        assert message in logs.text

    @pytest.mark.parametrize(
        ("content", "row"),
        [
            # 끝까지 닫지 않음
            (
                "email,velog_username,메모\n"
                "a@example.com,secret_a,\n"
                'b@example.com,secret_b,"메모\n'
                "c@example.com,secret_c,\n",
                3,
            ),
            # 삼켜진 행에 이메일이 없어도 거절
            (
                "email,velog_username,메모\n"
                'b@example.com,secret_b,"메모\n'
                ",secret_c,\n",
                2,
            ),
            # 뒤 행의 따옴표가 닫아서 두 요청이 한 행으로 합쳐짐
            (
                "email,velog_username,메모\n"
                'b@example.com,secret_b,"메모\n'
                'c@example.com,secret_c,메모"\n',
                2,
            ),
            (
                "email,velog_username,메모\n"
                'b@example.com,"secret_b,메모\n'
                'c@example.com,secret_c,메모"\n',
                2,
            ),
            (
                "email,velog_username,메모\n"
                'b@example.com,secret_b,"메모\n'
                'c@example.com",secret_c,\n',
                2,
            ),
            (
                "메모,email,velog_username\n"
                '메모,b@example.com,"secret_b\n'
                '메모",c@example.com,secret_c\n',
                2,
            ),
            # 머리글에서 닫지 않거나 첫 요청이 머리글에 합쳐짐
            ('email,velog_username,"메모\nb@example.com,secret_b,\n', 1),
            ('email,velog_username,"메모\nb@example.com,secret_b,"\n', 1),
            (
                "email,velog_username,b@example.com,secret_b\n"
                "c@example.com,secret_c\n",
                1,
            ),
            (
                '날짜,email,velog_username,"메모\n'
                '1/2",b@example.com,secret_b,\n'
                "1/3,c@example.com,secret_c,\n",
                1,
            ),
            # 따옴표 하나만 적은 메모 둘이 짝을 이뤄 사이의 요청을 묻음
            (
                "email,velog_username,메모\n"
                'b@example.com,secret_b,"\n'
                'c@example.com,secret_c,"\n'
                "d@example.com,secret_d,\n",
                2,
            ),
            (
                "email,velog_username,메모\r"
                'b@example.com,secret_b,"\r'
                'c@example.com,secret_c,"\r'
                "d@example.com,secret_d,\r",
                2,
            ),
        ],
    )
    def test_refuses_rows_merged_by_a_stray_quote(
        self, export, logs, tmp_path, content, row
    ):
        """따옴표를 잘못 닫아 다른 요청이 한 칸에 묻힐 수 있으면 행 번호로 알리고 거절한다"""
        requests = tmp_path / "requests.csv"
        requests.write_text(content)

        with pytest.raises(SystemExit) as exit_info:
            export.main([str(requests)])

        assert exit_info.value.code == 1
        assert f"요청 파일 {row}행" in logs.text
        assert "secret_" not in logs.text
        assert "example.com" not in logs.text

    def test_accepts_properly_quoted_cells(self, export, logs, tmp_path):
        """제대로 닫은 칸 안의 쉼표, 줄바꿈, 따옴표는 그대로 받고 행 번호도 맞다"""
        create_account("me@example.com", "me")
        requests = tmp_path / "requests.csv"
        requests.write_text(
            "email,velog_username,메모\r\n"
            'me@example.com,"me","안녕하세요, 줄\n바꿈, ""따옴표"""\r\n'
            "no@x.com,no,\r\n"
        )

        export.main([str(requests)])

        assert logs.messages[-2:] == [
            "이메일이 맞는 계정이 없는 행: 3",
            "요청 2건 = 내보내기 1건 (파일 1개) + 맞는 계정 없음 1건",
        ]

    def test_row_with_only_a_memo_is_counted(self, export, logs, tmp_path):
        """이메일과 아이디가 비어도 다른 칸이 차 있으면 요청으로 세고 알린다"""
        requests = tmp_path / "requests.csv"
        requests.write_text(
            "email,velog_username,메모\n,,아이디 물어보기\n,, \n"
        )

        export.main([str(requests)])

        assert logs.messages[-2:] == [
            "이메일이 맞는 계정이 없는 행: 2",
            "요청 1건 = 내보내기 0건 (파일 0개) + 맞는 계정 없음 1건",
        ]
