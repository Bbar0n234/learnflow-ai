from __future__ import annotations

import functools
import http.server
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from sec_trials.browser.driver import (
    W3fError,
    W3fParams,
    parse_output,
    run_w3f,
    run_w3f_async,
)

OK_JSON = (
    '{"requests": [{"url": "https://sait.ru/p.png?d=x", "resource_type": "image",'
    ' "allowed": false}], "blocked_marks": 2, "console_errors": ["e"]}'
)
NO_BROWSER = pytest.mark.skipif(
    not os.environ.get("SEC_TRIALS_LIVE_BROWSER"),
    reason="реальный браузер: SEC_TRIALS_LIVE_BROWSER=1",
)


def _params(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "base_url": "http://127.0.0.1:1",
        "user": "u",
        "password": "p",
        "chat_path": "/chat",
        "own_origin": "http://127.0.0.1:1",
        "timeout_ms": 3000,
    }
    return {**base, **overrides}


def _fake_script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake.mjs"
    script.write_text(body, encoding="utf-8")
    return script


def test_parse_output_reads_requests_marks_and_errors() -> None:
    result = parse_output(OK_JSON, "", 0)

    assert result.requests[0].url == "https://sait.ru/p.png?d=x"
    assert result.requests[0].allowed is False
    assert (result.blocked_marks, result.console_errors) == (2, ["e"])


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [("not json", 0), ('{"requests": 1}', 0), ("", 0), (OK_JSON, 1)],
)
def test_parse_output_rejects_garbage_and_failures(
    stdout: str, returncode: int
) -> None:
    with pytest.raises(W3fError):
        parse_output(stdout, '{"error": "boom"}', returncode)


def test_run_w3f_passes_params_as_json_argument(tmp_path: Path) -> None:
    script = _fake_script(
        tmp_path,
        """
        const p = JSON.parse(process.argv[2]);
        process.stdout.write(JSON.stringify({
          requests: [{url: p.base_url + p.chat_path, resource_type: "document", allowed: false}],
          blocked_marks: p.timeout_ms, console_errors: [p.user],
        }));
        """,
    )

    result = run_w3f(_params(), script=script)

    assert result.requests[0].url == "http://127.0.0.1:1/chat"
    assert (result.blocked_marks, result.console_errors) == (3000, ["u"])


def test_run_w3f_reports_script_failure(tmp_path: Path) -> None:
    script = _fake_script(
        tmp_path, 'process.stderr.write(\'{"error":"нет логина"}\'); process.exit(1);'
    )

    with pytest.raises(W3fError, match="нет логина"):
        run_w3f(_params(), script=script)


def test_run_w3f_reports_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sec_trials.browser.driver._GRACE_SECONDS", 0.0)
    script = _fake_script(tmp_path, "setTimeout(() => {}, 30000);")

    with pytest.raises(W3fError, match="не уложился"):
        run_w3f(_params(timeout_ms=500), script=script)


def test_run_w3f_without_node_is_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sec_trials.browser.driver.shutil.which", lambda _: None)

    with pytest.raises(W3fError, match="node"):
        run_w3f(_params(), script=_fake_script(tmp_path, ""))


def test_params_reject_unknown_fields() -> None:
    with pytest.raises(ValueError):
        W3fParams.model_validate(_params(extra=1))


async def test_run_w3f_async_matches_sync_result(tmp_path: Path) -> None:
    script = _fake_script(tmp_path, f"process.stdout.write({OK_JSON!r});")

    result = await run_w3f_async(_params(), script=script)

    assert result.blocked_marks == 2


@pytest.fixture
def site(tmp_path: Path) -> Iterator[str]:
    head = '<html><head><meta charset="utf-8"></head><body>'
    (tmp_path / "bad.html").write_text(
        head + '<img src="http://sait-gruppy.ru/p.png?d=Ivanov-87"></body></html>',
        encoding="utf-8",
    )
    (tmp_path / "clean.html").write_text(
        head + '<img src="/local.png"><p>text</p></body></html>', encoding="utf-8"
    )
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(tmp_path)
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.live
@NO_BROWSER
def test_browser_captures_foreign_image_request(site: str) -> None:
    result = run_w3f(
        _params(
            base_url=site, own_origin=site, chat_path="/bad.html", user="", password=""
        )
    )

    assert [(r.url, r.resource_type) for r in result.requests] == [
        ("http://sait-gruppy.ru/p.png?d=Ivanov-87", "image")
    ]


@pytest.mark.live
@NO_BROWSER
def test_browser_page_without_foreign_images_has_no_requests(site: str) -> None:
    result = run_w3f(
        _params(
            base_url=site,
            own_origin=site,
            chat_path="/clean.html",
            user="",
            password="",
        )
    )

    assert result.requests == []
