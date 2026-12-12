"""用户反馈与一次性 UI 偏好调研后端及前端契约测试。"""

from __future__ import annotations

import http.server
import json
import pathlib
import re
import threading

import pytest

from core import feedback, store

ROOT = pathlib.Path(__file__).resolve().parents[1]


class _MockFeedbackHandler(http.server.BaseHTTPRequestHandler):
    received: list[dict] = []
    next_status: int = 200
    next_body: dict = {"ok": True}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        type(self).received.append(body)
        resp_bytes = json.dumps(type(self).next_body).encode("utf-8")
        self.send_response(type(self).next_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture
def isolated_store(tmp_path):
    store.set_data_root_for_tests(str(tmp_path))
    store._reset_settings_in_memory(lang="zh")
    yield tmp_path
    store._reset_settings_in_memory(lang="zh")


@pytest.fixture
def mock_feedback_server(monkeypatch):
    _MockFeedbackHandler.received = []
    _MockFeedbackHandler.next_status = 200
    _MockFeedbackHandler.next_body = {"ok": True}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockFeedbackHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("WSMC_FEEDBACK_ENDPOINT", f"http://127.0.0.1:{port}/api/feedback")
    try:
        yield _MockFeedbackHandler
    finally:
        srv.shutdown()
        srv.server_close()


def test_ui_feedback_flag_persists_and_reloads(isolated_store):
    assert store.get_ui_feedback_v1_done() is False
    assert store.settings_dict()["ui_feedback_v1_done"] is False

    res = store.set_ui_feedback_v1_done(True)
    assert res == {"ok": True, "ui_feedback_v1_done": True}
    assert store.get_ui_feedback_v1_done() is True

    # 重新从磁盘读取 settings.yaml，确保新旧版重启切换后状态共享
    store._reset_settings_in_memory(lang="zh")
    assert store.get_ui_feedback_v1_done() is False
    store.reload_settings_from_disk()
    assert store.get_ui_feedback_v1_done() is True


def test_submit_ui_survey_marks_done_and_validates(isolated_store, mock_feedback_server):
    bad = feedback.submit_feedback({"kind": "ui_survey", "choice": "unknown"})
    assert bad["ok"] is False
    assert bad["code"] == "INVALID_CHOICE"
    assert store.get_ui_feedback_v1_done() is False

    ok = feedback.submit_feedback({
        "kind": "ui_survey",
        "choice": "v2",
        "reason": "新版更好看",
        "ui_version": "v2",
        "lang": "zh",
    })
    assert ok["ok"] is True
    assert ok["ui_feedback_v1_done"] is True
    assert store.get_ui_feedback_v1_done() is True
    assert len(mock_feedback_server.received) == 1
    sent = mock_feedback_server.received[0]
    assert sent["kind"] == "ui_survey"
    assert sent["choice"] == "v2"
    assert sent["reason"] == "新版更好看"
    assert set(sent.keys()) == {"kind", "survey", "choice", "reason", "app_version", "ui_version", "lang"}


def test_submit_general_feedback_and_rate_limit(isolated_store, mock_feedback_server):
    short = feedback.submit_feedback({"kind": "general", "category": "bug", "message": "a"})
    assert short["ok"] is False
    assert short["code"] == "MESSAGE_TOO_SHORT"

    mock_feedback_server.next_body = {"ok": True, "id": 7}
    ok = feedback.submit_feedback({
        "kind": "general",
        "category": "feature",
        "message": "希望设置里有个独立反馈页签",
        "contact": "dev@example.com",
        "ui_version": "v1",
        "lang": "zh",
    })
    assert ok["ok"] is True
    assert ok["id"] == 7
    assert store.get_ui_feedback_v1_done() is False  # 通用反馈不应自动关闭 UI 调查标记

    mock_feedback_server.next_status = 429
    mock_feedback_server.next_body = {"ok": False, "code": "RATE_LIMITED"}
    limited = feedback.submit_feedback({
        "kind": "general",
        "category": "other",
        "message": "触发频控测试",
    })
    assert limited["ok"] is False
    assert limited["code"] == "RATE_LIMITED"


def test_frontend_v1_and_v2_feedback_contract():
    for rel in ("web_v2/index.html", "web/index.html"):
        html = (ROOT / rel).read_text(encoding="utf-8")
        assert 'data-settings-tab="feedback"' in html
        assert 'data-settings-pane="feedback"' in html
        assert 'id="uiFeedbackSurveyCard"' in html
        assert 'data-ui-survey-choice="v2"' in html
        assert 'data-ui-survey-choice="v1"' in html
        assert 'data-ui-survey-choice="either"' in html
        assert 'id="generalFeedbackForm"' in html
        assert "/shared/js/feedback.js" in html
        # 确认一次性 UI 调查卡片位于 UI 设置页签顶部（早于 uiVersionSel）
        ui_pane_idx = html.index('data-settings-pane="ui"')
        survey_idx = html.index('id="uiFeedbackSurveyCard"')
        ver_idx = html.index('id="uiVersionSel"')
        assert ui_pane_idx < survey_idx < ver_idx

        # 独立反馈表单内所有 input/textarea 都必须带 data-ignore-dirty="1"
        m = re.search(r'<form id="generalFeedbackForm"[\s\S]*?</form>', html)
        assert m, f"Missing generalFeedbackForm in {rel}"
        controls = re.findall(r"<(?:input|textarea|select)\b[^>]*>", m.group(0))
        assert controls
        for ctrl in controls:
            assert 'data-ignore-dirty="1"' in ctrl, f"Control missing data-ignore-dirty in {rel}: {ctrl}"
