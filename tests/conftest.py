from collections import defaultdict
from collections.abc import Generator
from pathlib import Path
from typing import Any, Never, TypeVar, cast

import instaloader
import pytest

from tests.support.credentials import SessionCredentials, load_session_credentials
from tests.support.post_checkers import (
    POST_CHECKERS,
    PostChecker,
    PostCheckerName,
    load_post_checker,
)
from tests.support.requirements_map import (
    REQUIREMENTS,
    Authentication,
    Importance,
    is_importance_enabled,
)
from tests.support.targets import (
    TARGET_OPTIONS,
    IntegrationTargets,
    load_targets,
    target_option,
)

_ChoiceT = TypeVar("_ChoiceT", bound=str)

pytest_plugins: list[str] = []
_COLLECTED_REQUIREMENT_IDS_KEY = pytest.StashKey[set[str]]()
_TEST_SUMMARY_KEY = pytest.StashKey[str]()
_UNCOVERED_REQUIREMENTS_KEY = pytest.StashKey[list[str]]()
_SUMMARY_OUTCOME_ORDER = ("failed", "error", "passed", "skipped", "xfailed", "xpassed")
_REPORT_IMPORTANCE_PROPERTY = "importance"
_REPORT_SUMMARY_KEY_PROPERTY = "summary_key"
_SUMMARY_OUTCOME_PRECEDENCE = {
    "failed": 0,
    "error": 1,
    "xpassed": 2,
    "passed": 3,
    "xfailed": 4,
    "skipped": 5,
}
_MAX_IMPORTANCE_CHOICES = tuple(importance.name.lower() for importance in Importance)
_AUTHENTICATION_CHOICES = tuple(
    authentication.value for authentication in Authentication
)
_POST_CHECKER_CHOICES = tuple(POST_CHECKERS)


def _raise_unknown_authentication(value: Never) -> Never:
    raise pytest.UsageError(f"Unknown authentication variant: {value}")


def _get_string_option(config: pytest.Config, name: str) -> str | None:
    value = config.getoption(name)
    if value is None or isinstance(value, str):
        return value
    raise pytest.UsageError(f"{name} must be a string")


def _get_choice_option(
    config: pytest.Config, name: str, choices: tuple[_ChoiceT, ...]
) -> _ChoiceT:
    value = config.getoption(name)
    for choice in choices:
        if isinstance(value, str) and value == choice:
            return choice
    raise pytest.UsageError(f"invalid value for {name}: {value!r}")


def _authentication_label(item: pytest.Item) -> Authentication | None:
    for authentication in Authentication:
        if item.get_closest_marker(authentication.value):
            return authentication
    return None


def _importance_label(item: pytest.Item) -> str:
    importance_marker = item.get_closest_marker("importance")
    if importance_marker:
        if not importance_marker.args:
            raise pytest.UsageError(
                f"importance marker on {item.nodeid} requires a level argument"
            )
        level = str(importance_marker.args[0]).upper()
        try:
            return Importance[level].name.lower()
        except KeyError as error:
            raise pytest.UsageError(
                f"Unknown required importance level: {importance_marker.args[0]}"
            ) from error
    return "unmarked"


def _report_outcome_category(report: Any) -> str | None:
    wasxfail = getattr(report, "wasxfail", None)
    if getattr(report, "skipped", False):
        if wasxfail:
            return "xfailed"
        return "skipped"
    if getattr(report, "passed", False):
        if report.when != "call":
            return None
        if wasxfail:
            return "xpassed"
        return "passed"
    if getattr(report, "failed", False):
        if report.when == "call":
            return "failed"
        return "error"
    return None


@pytest.hookimpl()
def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--max-importance",
        action="store",
        default=Importance.VERYLOW.name.lower(),
        choices=_MAX_IMPORTANCE_CHOICES,
        help="maximum importance level to execute",
    )
    parser.addoption(
        "--sessionfile",
        action="store",
        default=None,
        help="optional path to an Instaloader session file override for logged-in tests",
    )
    parser.addoption(
        "--username",
        action="store",
        default=None,
        help="Instagram username that matches --sessionfile",
    )
    for target in TARGET_OPTIONS.values():
        parser.addoption(
            target.option_name,
            action="store",
            default=None,
            help=target.help_text,
        )
    parser.addoption(
        "--authentication",
        action="store",
        default="all",
        choices=("all", *_AUTHENTICATION_CHOICES),
        help="authentication scope to execute: all, anonymous, or logged_in only",
    )
    parser.addoption(
        "--post-checker",
        action="store",
        default="download",
        choices=_POST_CHECKER_CHOICES,
        help="post validation mode to execute: download (default) or fast",
    )
    parser.addoption(
        "--max-items",
        action="store",
        type=int,
        default=50,
        help="exclusive stop index for further-pages list slices (after first 12 items)",
    )


@pytest.hookimpl()
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    max_importance = _get_choice_option(
        config,
        "--max-importance",
        _MAX_IMPORTANCE_CHOICES,
    )
    authentication_scope = _get_choice_option(
        config,
        "--authentication",
        ("all", *_AUTHENTICATION_CHOICES),
    )
    requested_authentication = (
        None if authentication_scope == "all" else Authentication(authentication_scope)
    )
    config.stash[_COLLECTED_REQUIREMENT_IDS_KEY] = {
        marker.args[0]
        for item in items
        for marker in item.iter_markers("requirement_id")
    }
    selected_items: list[pytest.Item] = []
    deselected_items: list[pytest.Item] = []
    for item_index, item in enumerate(items):
        item.stash[_TEST_SUMMARY_KEY] = f"{item_index}:{item.nodeid}"
        requirement_marker = item.get_closest_marker("requirement_id")
        if requirement_marker:
            requirement_id = requirement_marker.args[0]
            if requirement_id not in REQUIREMENTS:
                raise pytest.UsageError(
                    f"Unknown requirement_id marker: {requirement_id}"
                )

        importance_marker = item.get_closest_marker("importance")
        if importance_marker and not is_importance_enabled(
            max_importance, _importance_label(item)
        ):
            deselected_items.append(item)
            continue

        authentication_label = _authentication_label(item)
        if (
            requested_authentication is not None
            and authentication_label != requested_authentication
        ):
            deselected_items.append(item)
            continue
        selected_items.append(item)

    items[:] = selected_items
    if deselected_items:
        config.hook.pytest_deselected(items=deselected_items)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None]:
    outcome = yield
    report = cast(Any, outcome).get_result()
    if _report_outcome_category(report) is None:
        return
    report.user_properties.append(
        (
            _REPORT_SUMMARY_KEY_PROPERTY,
            item.stash[_TEST_SUMMARY_KEY],
        )
    )
    report.user_properties.append(
        (_REPORT_IMPORTANCE_PROPERTY, _importance_label(item))
    )


def pytest_collection_finish(session: pytest.Session) -> None:
    covered = session.config.stash.get(_COLLECTED_REQUIREMENT_IDS_KEY, set())
    session.config.stash[_UNCOVERED_REQUIREMENTS_KEY] = [
        requirement_id
        for requirement_id in REQUIREMENTS
        if requirement_id not in covered
    ]


def _report_uncovered_requirements(terminalreporter: Any) -> None:
    uncovered = terminalreporter.config.stash.get(_UNCOVERED_REQUIREMENTS_KEY, [])
    if not uncovered:
        return
    terminalreporter.section("uncovered requirements", yellow=True)
    terminalreporter.write_line(
        f"{len(uncovered)} of {len(REQUIREMENTS)} requirements have no collected test:"
    )
    for requirement_id in uncovered:
        importance = min(variant.importance for variant in REQUIREMENTS[requirement_id])
        terminalreporter.write_line(
            f"  {requirement_id} (highest importance: {importance.name.lower()})",
            yellow=True,
        )


@pytest.hookimpl()
def pytest_terminal_summary(terminalreporter: Any) -> None:
    _report_uncovered_requirements(terminalreporter)
    grouped_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    seen_reports: set[int] = set()
    test_outcomes: dict[str, tuple[str, str]] = {}
    for reports in terminalreporter.stats.values():
        for report in reports:
            report_id = id(report)
            if report_id in seen_reports:
                continue
            seen_reports.add(report_id)
            outcome = _report_outcome_category(report)
            if outcome is None:
                continue
            importance = next(
                (
                    value
                    for key, value in getattr(report, "user_properties", [])
                    if key == _REPORT_IMPORTANCE_PROPERTY
                ),
                "unmarked",
            )
            summary_key = next(
                (
                    value
                    for key, value in getattr(report, "user_properties", [])
                    if key == _REPORT_SUMMARY_KEY_PROPERTY
                ),
                str(report.nodeid),
            )
            current = test_outcomes.get(str(summary_key))
            if (
                current is None
                or _SUMMARY_OUTCOME_PRECEDENCE[outcome]
                < _SUMMARY_OUTCOME_PRECEDENCE[current[0]]
            ):
                test_outcomes[str(summary_key)] = (outcome, str(importance))

    for outcome, importance in test_outcomes.values():
        grouped_counts[importance][outcome] += 1

    ordered_levels = [importance.name.lower() for importance in Importance]
    summary_levels = [
        level
        for level in ordered_levels + ["unmarked"]
        if sum(grouped_counts[level].values()) > 0
    ]
    if not summary_levels:
        return

    terminalreporter.section("results by criticality")
    for level in summary_levels:
        counts = grouped_counts[level]
        parts = [
            f"{outcome}={counts[outcome]}"
            for outcome in _SUMMARY_OUTCOME_ORDER
            if counts.get(outcome)
        ]
        total = sum(counts.values())
        terminalreporter.write_line(f"{level}: total={total}, " + ", ".join(parts))


@pytest.fixture(scope="session")
def integration_targets(pytestconfig: pytest.Config) -> IntegrationTargets:
    return load_targets(
        public_profile=_get_string_option(
            pytestconfig, target_option("public_profile").option_name
        ),
        private_profile=_get_string_option(
            pytestconfig, target_option("private_profile").option_name
        ),
        public_shortcode=_get_string_option(
            pytestconfig, target_option("public_shortcode").option_name
        ),
        hashtag=_get_string_option(pytestconfig, target_option("hashtag").option_name),
        location_id=_get_string_option(
            pytestconfig, target_option("location_id").option_name
        ),
    )


@pytest.fixture(scope="session")
def session_credentials(pytestconfig: pytest.Config) -> SessionCredentials | None:
    username = _get_string_option(pytestconfig, "--username")
    sessionfile = _get_string_option(pytestconfig, "--sessionfile")
    if username and sessionfile:
        sessionfile = str(
            pytestconfig.invocation_params.dir / Path(sessionfile).expanduser()
        )
    return load_session_credentials(
        username=username,
        sessionfile=sessionfile,
    )


@pytest.fixture(scope="session")
def max_items(pytestconfig: pytest.Config) -> int:
    max_items_option = pytestconfig.getoption("--max-items")
    if not isinstance(max_items_option, int):
        raise pytest.UsageError("--max-items must be an integer")
    if max_items_option <= 12:
        raise pytest.UsageError("--max-items must be greater than 12")
    return max_items_option


@pytest.fixture()
def output_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(scope="session")
def anonymous_instaloader() -> instaloader.Instaloader:
    return instaloader.Instaloader(
        quiet=True, dirname_pattern="{target}", filename_pattern="{shortcode}"
    )


@pytest.fixture(scope="session")
def logged_in_instaloader(
    session_credentials: SessionCredentials | None,
) -> instaloader.Instaloader:
    if session_credentials is None:
        pytest.skip("configure --username for logged-in tests")
    if not session_credentials.session_file.exists():
        pytest.skip(f"session file not found: {session_credentials.session_file}")
    loader = instaloader.Instaloader(
        quiet=True, dirname_pattern="{target}", filename_pattern="{shortcode}"
    )
    loader.load_session_from_file(
        session_credentials.username, str(session_credentials.session_file)
    )
    return loader


@pytest.fixture()
def active_authentication(request: pytest.FixtureRequest) -> Authentication:
    try:
        return Authentication(request.param)
    except ValueError as error:
        raise pytest.UsageError(
            f"Unknown authentication variant: {request.param!r}"
        ) from error


@pytest.fixture()
def active_instaloader(
    request: pytest.FixtureRequest,
    active_authentication: Authentication,
) -> instaloader.Instaloader:
    match active_authentication:
        case Authentication.ANONYMOUS:
            fixture_name = "anonymous_instaloader"
        case Authentication.LOGGED_IN:
            fixture_name = "logged_in_instaloader"
        case _:
            _raise_unknown_authentication(active_authentication)
    loader = request.getfixturevalue(fixture_name)
    if not isinstance(loader, instaloader.Instaloader):
        pytest.fail(f"{fixture_name} fixture returned an invalid value", pytrace=False)
    return loader


@pytest.fixture(scope="session")
def post_checker_name(pytestconfig: pytest.Config) -> PostCheckerName:
    value = _get_choice_option(pytestconfig, "--post-checker", _POST_CHECKER_CHOICES)
    return value


@pytest.fixture(scope="session")
def post_checker(post_checker_name: PostCheckerName) -> PostChecker:
    return load_post_checker(post_checker_name)
