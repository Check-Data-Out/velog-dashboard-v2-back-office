"""
통계 파일을 요청한 사람의 일별 통계만 CSV 로 내보낸다. 서비스 종료 뒤 macOS 에서 한 번 실행한다.

CSV 는 암호를 걸지 않고 쓰는 대신, 암호화된 디스크 이미지 안이 아니면 쓰지 않는다.
이미지 암호는 macOS 가 화면에서 직접 묻는다. 이 스크립트는 암호를 받지 않는다.

1. 암호화된 이미지를 만들어 연다
   diskutil image create blank --encrypt --format ASIF --size 5g --volumeName vd-export ~/vd-export.asif
   diskutil image attach ~/vd-export.asif
2. 요청 메일을 보고 /Volumes/vd-export/requests.csv 를 채운다. 메일 한 통에 한 행이고
   첫 행은 email,velog_username 이다. 아이디를 안 적은 사람은 둘째 칸을 비운다.
   한 통에 아이디가 여럿이면 아이디마다 한 행씩 적고, 3번에서 비교할 메일 수에는
   늘어난 행 수만큼만 더한다(아이디가 둘이면 1)
3. 수를 확인한다. 전체 계정 수가 운영 DB 와 같고 요청 수가 요청 메일 수와 같아야 한다
   DJANGO_SETTINGS_MODULE=backoffice.settings.prod poetry run python \
       insight/tasks/service_closure_export.py /Volumes/vd-export/requests.csv
4. 같은 명령 끝에 --output /Volumes/vd-export/files 를 붙여 파일을 만든다.
   summary.csv 가 있고 로그 마지막 줄에 합계(요청 N건 = ...)가 나와야 끝난 것이다
5. 이메일이나 아이디가 맞지 않는 행은 DB 를 지우기 전에 물어보고 바로잡는다. DB 를
   지우면 다시 찾을 수 없다.
   요청 파일을 고친 뒤 새 폴더(files2 등)로 4번을 다시 하고 앞서 만든 폴더는 지운다
6. summary.csv 를 보고 보낸다. 받는 주소는 보낼 파일의 첫 줄에 적힌 이메일이다. 행 번호로
   requests.csv 에서 찾으면 그 파일을 고친 뒤 번호가 어긋나 남에게 보낼 수 있다.
   이름에 ask-first 가 있는 파일은 velog 아이디를 물어, 답과 둘째 줄의 아이디가 같은
   파일만 보낸다. 이메일이나 아이디 앞에 작은따옴표가 붙어 있으면 빼고 본다
7. 다 보내면 이미지를 닫고(diskutil eject /Volumes/vd-export) vd-export.asif 를 지운다
"""

import argparse
import csv
import logging
import plistlib
import subprocess
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path

import sentry_sdk
import setup_django  # noqa
from django.db import connection, transaction
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from posts.models import PostDailyStatistics
from users.models import User

logger = logging.getLogger("newsletter")

REQUEST_COLUMNS = ("email", "velog_username")
# velog 가 알려 준 그날까지의 합계를 날마다 저장한 값이다
STATS_HEADER = ("글 제목", "글 주소", "날짜", "누적 조회수", "누적 좋아요 수")
SUMMARY_HEADER = ("요청 행", "결과", "파일", "통계 행 수")
# 스프레드시트가 수식으로 읽는 첫 글자. 전각 문자도 수식으로 읽힐 수 있다
FORMULA_PREFIXES = ("=", "+", "-", "@", "＝", "＋", "－", "＠")

READY = "보내도 됨"
ASK_FIRST = "답을 받은 뒤 보냄 (같은 이메일의 계정이 여러 개)"
NO_EMAIL = "맞는 계정 없음 (이메일이 다름)"
NO_USERNAME = "맞는 계정 없음 (velog 아이디가 다름)"


class ExportRefused(Exception):
    """조건이 맞지 않아 아무것도 내보내지 않았다. 문구에 개인정보를 넣지 않는다"""


@dataclass(frozen=True)
class ExportRequest:
    """요청 CSV 의 한 행. row 는 엑셀에서 보이는 행 번호"""

    row: int
    email: str
    username: str


class ServiceClosureExport:
    """요청마다 맞는 계정을 찾고, output 이 있으면 계정마다 파일 하나를 만든다"""

    def __init__(
        self, requests: list[ExportRequest], output: Path | None
    ) -> None:
        self.requests = requests
        self.output = output
        self.account_total = 0
        self.file_count = 0
        # 결과별 요청 행 번호
        self.rows: dict[str, list[int]] = {
            READY: [],
            ASK_FIRST: [],
            NO_EMAIL: [],
            NO_USERNAME: [],
        }
        # 계정마다 그 계정을 고른 요청 행 번호
        self.account_rows: dict[int, list[int]] = {}
        self.summary: list[tuple[int, str, str, int | str]] = []

    def run(self) -> None:
        if self.output:
            self._create_output_folder(self.output)
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            self.account_total = User.objects.count()
            for request in self.requests:
                self._export(request)
        if self.output:
            # 마지막에 만들므로 요약이 없는 폴더는 도중에 멈춘 것이다
            self._write_summary(self.output / "summary.csv")
        self._log_result()

    @staticmethod
    def _create_output_folder(output: Path) -> None:
        if not is_in_encrypted_image(output.parent.resolve()):
            raise ExportRefused(
                "--output 은 열려 있는 암호화된 디스크 이미지 안이어야 함"
            )
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise ExportRefused("--output 이 이미 있는 폴더임") from None

    def _export(self, request: ExportRequest) -> None:
        """요청 한 행을 처리하고 결과를 남긴다"""
        accounts, status = self._find_accounts(request)
        self.rows[status].append(request.row)
        self.file_count += len(accounts)
        for account in accounts:
            self.account_rows.setdefault(account["id"], []).append(request.row)
        if not accounts:
            self.summary.append((request.row, status, "", ""))
        if not self.output:
            return
        suffix = "-ask-first" if status == ASK_FIRST else ""
        for number, account in enumerate(accounts, start=1):
            name = f"velog-dashboard-{request.row:03d}-{number}{suffix}.csv"
            count = self._write_statistics(self.output / name, account)
            self.summary.append((request.row, status, name, count))

    @staticmethod
    def _find_accounts(request: ExportRequest) -> tuple[list[dict], str]:
        """이메일과 velog 아이디가 모두 맞는 계정과 결과.

        아이디를 안 적었으면 그 이메일의 계정을 모두 고른다. 둘 이상이면
        누구 것인지 물어봐야 하므로 ASK_FIRST 다.
        """
        # 이메일이 빈 계정이 있어 빈 이메일로 찾으면 남의 계정이 나온다
        if not request.email:
            return [], NO_EMAIL
        accounts = list(
            User.objects.annotate(normalized_email=Lower(Trim("email")))
            .filter(normalized_email=request.email)
            .order_by("id")
            .values("id", "email", "username")
        )
        if not accounts:
            return [], NO_EMAIL
        if not request.username:
            return accounts, ASK_FIRST if len(accounts) > 1 else READY
        accounts = [
            account
            for account in accounts
            if account["username"] == request.username
        ]
        return accounts, READY if accounts else NO_USERNAME

    @staticmethod
    def _write_statistics(path: Path, account: dict) -> int:
        """계정 하나의 일별 통계를 쓰고 통계 행 수를 돌려준다"""
        username = account["username"] or ""
        statistics = (
            PostDailyStatistics.objects.filter(post__user_id=account["id"])
            .order_by("post_id", "date")
            .values_list(
                "post__title",
                "post__slug",
                "date",
                "daily_view_count",
                "daily_like_count",
            )
        )
        count = 0
        # 엑셀은 BOM 이 있어야 한글을 UTF-8 로 읽는다
        with open(path, "x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("이메일", to_text_cell(account["email"])))
            writer.writerow(("velog 아이디", to_text_cell(username)))
            writer.writerow(())
            writer.writerow(STATS_HEADER)
            for title, slug, date, views, likes in statistics.iterator():
                url = (
                    f"https://velog.io/@{username}/{slug}"
                    if username and slug
                    else ""
                )
                writer.writerow(
                    (
                        to_text_cell(title),
                        url,
                        timezone.localdate(date),
                        views,
                        likes,
                    )
                )
                count += 1
        return count

    def _write_summary(self, path: Path) -> None:
        """쓰다가 멈춘 요약이 다 쓴 것처럼 보이지 않게 끝까지 쓴 뒤 이름을 바꾼다"""
        unfinished = path.with_suffix(".tmp")
        with open(unfinished, "x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(SUMMARY_HEADER)
            writer.writerows(self.summary)
        unfinished.rename(path)

    def _log_result(self) -> None:
        """합계는 맨 끝에 남긴다. 마지막 줄이 합계면 끝까지 돈 것이다"""
        exported = self.rows[READY] + self.rows[ASK_FIRST]
        unmatched = self.rows[NO_EMAIL] + self.rows[NO_USERNAME]
        repeated = {
            tuple(rows) for rows in self.account_rows.values() if len(rows) > 1
        }
        if not self.output:
            logger.info("확인만 함 (파일을 만들지 않음)")
        logger.info(f"DB 전체 계정 {self.account_total}개")
        for title, groups in (
            ("답을 받은 뒤 보낼 행", [self.rows[ASK_FIRST]]),
            ("같은 계정을 다시 요청한 행", sorted(repeated)),
            ("이메일이 맞는 계정이 없는 행", [self.rows[NO_EMAIL]]),
            (
                "이메일은 맞고 velog 아이디가 다른 행",
                [self.rows[NO_USERNAME]],
            ),
        ):
            text = " / ".join(", ".join(map(str, rows)) for rows in groups)
            if text:
                logger.info(f"{title}: {text}")
        logger.info(
            f"요청 {len(self.requests)}건 = "
            f"내보내기 {len(exported)}건 (파일 {self.file_count}개) + "
            f"맞는 계정 없음 {len(unmatched)}건"
        )


def is_in_encrypted_image(path: Path) -> bool:
    """path 가 지금 열려 있는 암호화된 디스크 이미지 안인지. 확인할 수 없으면 False.

    이미지 안의 폴더에 다른 볼륨이 연결되어 있을 수 있어 볼륨(st_dev)도 비교한다.
    """
    try:
        info = subprocess.run(
            ["hdiutil", "info", "-plist"], capture_output=True, check=True
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False
    return any(
        path.is_relative_to(entity["mount-point"])
        and path.stat().st_dev == Path(entity["mount-point"]).stat().st_dev
        for image in plistlib.loads(info.stdout)["images"]
        if image.get("image-encrypted")
        for entity in image["system-entities"]
        if "mount-point" in entity
    )


def to_text_cell(value: str) -> str:
    """수식으로 읽힐 수 있는 값 앞에 작은따옴표를 붙여 글자로 남긴다"""
    return (
        f"'{value}" if value.lstrip().startswith(FORMULA_PREFIXES) else value
    )


def read_requests(path: Path) -> list[ExportRequest]:
    """요청 CSV 를 읽는다. 모든 칸이 빈 행만 건너뛰고 이메일은 비교할 모양으로 바꾼다"""
    rows: list[list[str]] = []
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            # strict 가 아니면 닫지 않은 따옴표가 뒤 행을 모두 삼켜도 오류가 없다
            for cells in csv.reader(f, strict=True):
                rows.append(cells)
    except UnicodeDecodeError:
        raise ExportRefused("요청 파일을 UTF-8 CSV 로 저장해야 함") from None
    except csv.Error:
        raise ExportRefused(
            f"요청 파일 {len(rows) + 1}행의 따옴표가 맞지 않음"
        ) from None

    header = [name.strip() for name in rows[0]] if rows else []
    if any(header.count(name) != 1 for name in REQUEST_COLUMNS):
        raise ExportRefused(
            "요청 파일 첫 행에 email, velog_username 열이 하나씩 있어야 함"
        )
    requests = []
    for row, cells in enumerate(rows, start=1):
        # 뒤 행의 따옴표가 닫아 주면 strict 도 모른다. 그때는 칸이 머리글보다
        # 많아지거나, 묻힌 이메일이 줄바꿈과 함께 한 칸에 들어가거나, 머리글에 붙는다
        if len(cells) > len(header) or any(
            "@" in cell and (row == 1 or "\n" in cell or "\r" in cell)
            for cell in cells
        ):
            raise ExportRefused(
                f"요청 파일 {row}행에 다른 행이 묻혔을 수 있음. "
                "따옴표와 칸 수를 확인하고, 이메일이 든 메모는 한 줄로 적을 것"
            )
        if row == 1 or not any(cell.strip() for cell in cells):
            continue
        values = dict(zip(header, cells))
        email, username = (
            values.get(name, "").strip() for name in REQUEST_COLUMNS
        )
        requests.append(ExportRequest(row, email.lower(), username))
    return requests


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """--output 을 적었을 때만 파일을 만든다"""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "requests",
        type=Path,
        help="요청 CSV (열: email, velog_username)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        metavar="FOLDER",
        help="새로 만들 폴더. 암호화된 디스크 이미지 안이어야 한다. 없으면 수만 센다",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """메인 실행 함수"""
    args = parse_args(argv)
    # Sentry 는 오류를 보낼 때 지역 변수에 든 이메일까지 보내므로 끈다
    sentry_sdk.get_global_scope().set_client(None)
    try:
        if not is_in_encrypted_image(args.requests.resolve()):
            if args.output:
                raise ExportRefused(
                    "요청 파일도 열려 있는 암호화된 디스크 이미지 안이어야 함"
                )
            logger.warning(
                "요청 파일이 암호화된 디스크 이미지 밖에 있음. 안으로 옮길 것"
            )
        ServiceClosureExport(read_requests(args.requests), args.output).run()
    except ExportRefused as e:
        logger.error(f"거절: {e}")
        sys.exit(1)
    except Exception as e:
        # 오류 문구에는 DB 값이 섞일 수 있어 종류와 코드 위치만 남긴다
        logger.error(
            f"중단: {type(e).__name__}. 만들다 만 폴더가 있으면 지우고 다시 실행\n"
            + "".join(traceback.format_tb(e.__traceback__))
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
