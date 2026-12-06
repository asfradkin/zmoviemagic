"""Synthetic equivalents of the user-observed player; no real ADB operations."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from services.disney_restart import read_player
from services.firetv_service import CommandBudget, FireTVService
from services.playback_service import APIError, CooldownError, PlaybackService
from tests.test_catalog_v2 import load_catalog, row
from tests.test_dispatcher import terminal
from tests.test_firetv_bounded import FakeConnection, FakeDevice


PACKAGE = "com.disney.disneyplus"
REVEAL = ["input keyevent 19", "input keyevent 19", "input keyevent 127"]


def player(state="paused", title="Coco", position="5:05", hidden=False):
    root = ET.Element("hierarchy", rotation="0")

    def node(parent, name, **attributes):
        return ET.SubElement(parent, "node", package=PACKAGE,
                             **{"resource-id": PACKAGE + ":id/" + name, "enabled": "true",
                                "focused": "false", "clickable": "false", "focusable": "false",
                                **attributes})

    body = node(root, "playbackRoot")
    view = node(body, "playback_view", focusable="true", focused="true" if hidden else "false")
    node(view, "videoView", **{"content-desc": state})
    if not hidden:
        node(body, "topBarTitle", text=title)
        controls = node(body, "controlsContainer")
        node(controls, "restartButton", focused="true", clickable="true", focusable="true",
             **{"content-desc": "Restart"})
        node(controls, "currentTimeTextView", text=position)
    return ET.tostring(root, encoding="unicode")


def test_recognizes_captured_player_shapes():
    hidden = read_player(player(state="playing", hidden=True))
    assert hidden.controls_hidden and hidden.state == "playing" and not hidden.restart_focused
    assert hidden.title == "" and hidden.position_seconds is None
    paused = read_player(player())
    assert (paused.title, paused.state, paused.position_seconds) == ("Coco", "paused", 305)
    assert paused.restart_focused and not paused.controls_hidden


@pytest.mark.parametrize("position,seconds", [("0:00", 0), ("00:02", 2), ("1:02:03", 3723),
                                                ("invalid", None), ("0:99", None), ("1:60:00", None)])
def test_timer_is_parsed_conservatively(position, seconds):
    assert read_player(player(position=position)).position_seconds == seconds


@pytest.mark.parametrize("xml", ["", "<broken", "x" * 65537, "<hierarchy/>",
    '<!DOCTYPE hierarchy [<!ENTITY x "Coco">]><hierarchy/>', '<another-root/>'])
def test_malformed_or_oversized_ui_is_unknown(xml):
    assert read_player(xml) is None


@pytest.mark.parametrize("name", ["playbackRoot", "videoView", "playback_view", "restartButton",
                                   "topBarTitle", "currentTimeTextView"])
def test_duplicate_identity_or_evidence_is_ambiguous(name):
    root = ET.fromstring(player())
    target = next(n for n in root.iter("node") if n.get("resource-id") == PACKAGE + ":id/" + name)
    root[0].append(ET.fromstring(ET.tostring(target)))
    assert read_player(ET.tostring(root, encoding="unicode")) is None


@pytest.mark.parametrize("foreign", [False, True])
def test_dialog_siblings_are_not_a_recognized_player(foreign):
    root = ET.fromstring(player())
    ET.SubElement(root, "node", package="other.package" if foreign else PACKAGE,
                  focused="true", text="Enter PIN")
    assert read_player(ET.tostring(root, encoding="unicode")) is None


@pytest.mark.parametrize("flag,value", [("focused", "false"), ("enabled", "false"),
                                        ("clickable", "false"), ("focusable", "false"),
                                        ("content-desc", "Settings")])
def test_unactionable_or_wrong_restart_is_never_selected(flag, value):
    root = ET.fromstring(player())
    button = next(n for n in root.iter("node") if n.get("content-desc") == "Restart")
    button.set(flag, value)
    assert not read_player(ET.tostring(root, encoding="unicode")).restart_focused


def test_multiple_focused_nodes_are_not_a_focused_restart():
    root = ET.fromstring(player())
    ET.SubElement(root[0], "node", package=PACKAGE, focused="true")
    assert not read_player(ET.tostring(root, encoding="unicode")).restart_focused


@pytest.fixture
def restart_clock(monkeypatch):
    now = [0.0]

    def clock():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr("services.firetv_service.time", SimpleNamespace(monotonic=clock, sleep=sleep))
    return now


@pytest.fixture
def restart_service(restart_clock):
    return FireTVService("192.0.2.1", restart_enabled=True)


def scripted_transport(monkeypatch, service, screens, fail_at=None):
    screens = iter(screens)
    calls = []

    def shell(command, budget):
        budget.remaining()
        calls.append(command)
        if len(calls) == fail_at:
            raise TimeoutError("private XML, title, provider ID and device address")
        if command.startswith("uiautomator dump "):
            assert budget.inactivity == 15
            return next(screens)
        assert budget.inactivity == service.timeout_seconds
        return ""

    monkeypatch.setattr(service, "_profile_shell", shell)
    return calls


def inputs(calls):
    return [command for command in calls if command.startswith("input ")]


def test_verified_sequence_waits_for_player_and_sends_each_input_once(restart_service, monkeypatch, caplog):
    calls = scripted_transport(monkeypatch, restart_service, ["<hierarchy/>",
        player(state="playing", hidden=True), player(), player(position="0:00")])
    with caplog.at_level("INFO"):
        assert restart_service.restart_movie("Coco") == "play_sent"
    assert inputs(calls) == REVEAL + ["input keyevent 23", "input keyevent 126"]
    dumps = [command for command in calls if command.startswith("uiautomator dump ")]
    assert len(set(dumps)) == len(dumps) == 4
    assert all(">/dev/null && cat " in command and "; rm -f " in command for command in dumps)
    assert "action=play_sent" in caplog.text and "Coco" not in caplog.text


@pytest.mark.parametrize("initial_state", ["playing", "paused"])
def test_already_focused_restart_avoids_unnecessary_navigation(restart_service, monkeypatch, initial_state):
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state=initial_state), player(), player(position="0:00")])
    assert restart_service.restart_movie("Coco") == "play_sent"
    expected = (["input keyevent 127"] if initial_state == "playing" else [])
    assert inputs(calls) == expected + ["input keyevent 23", "input keyevent 126"]


@pytest.mark.parametrize("bad_screen", [player(title="Other"), player(state="playing"),
                                        player().replace('content-desc="Restart"', 'content-desc="Settings"'),
                                        player(position="unknown"), "<hierarchy/>"])
def test_no_select_or_play_without_fresh_paused_title_and_restart(restart_service, monkeypatch, bad_screen):
    calls = scripted_transport(monkeypatch, restart_service, [player(state="playing", hidden=True), bad_screen])
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert inputs(calls) == REVEAL


@pytest.mark.parametrize("bad_screen", [player(title="Other", position="0:00"),
                                        player(state="playing", position="0:00"), "<hierarchy/>"])
def test_no_play_without_same_title_paused_at_beginning(restart_service, monkeypatch, bad_screen):
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state="playing", hidden=True), player(), bad_screen])
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert inputs(calls) == REVEAL + ["input keyevent 23"]


def test_nonzero_position_polls_without_repeating_select(restart_service, monkeypatch):
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state="playing", hidden=True), player(), player(), player(position="0:00")])
    assert restart_service.restart_movie("Coco") == "play_sent"
    assert inputs(calls) == REVEAL + ["input keyevent 23", "input keyevent 126"]


@pytest.mark.parametrize("fail_at", range(1, 9))
def test_every_ambiguous_stage_stops_without_repeating_inputs(restart_service, monkeypatch, caplog, fail_at):
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state="playing", hidden=True), player(), player(position="0:00")], fail_at)
    with caplog.at_level("INFO"):
        assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert len(calls) == fail_at
    expected = REVEAL + ["input keyevent 23", "input keyevent 126"]
    assert inputs(calls) == expected[:len(inputs(calls))]
    if fail_at < 8:
        assert "input keyevent 126" not in calls
    assert "private XML" not in caplog.text and "Coco" not in caplog.text
    assert "reason=TimeoutError" in caplog.text


def test_visible_wrong_title_causes_no_input(restart_service, monkeypatch):
    calls = scripted_transport(monkeypatch, restart_service, [player(title="Coco Sing-Along")])
    assert restart_service.restart_movie("Coco") == "skipped"
    assert not inputs(calls)


@pytest.mark.parametrize("enabled,title", [(False, "Coco"), (True, ""), (True, None),
                                          (True, "x" * 257), (True, "Coco\ncommand")])
def test_disabled_or_missing_identity_never_contacts_device(monkeypatch, enabled, title):
    service = FireTVService("192.0.2.1", restart_enabled=enabled)
    monkeypatch.setattr(service, "_profile_shell", lambda *a: pytest.fail("Unexpected device work"))
    assert service.restart_movie(title) in ("disabled", "skipped")


@pytest.mark.parametrize("value", [None, "true", 1])
def test_restart_setting_requires_boolean(value):
    with pytest.raises(ValueError, match="DISNEY_RESTART_ENABLED"):
        FireTVService("192.0.2.1", restart_enabled=value)


def test_title_is_never_shell_text(restart_service, monkeypatch):
    title = "Title; input keyevent 3"
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state="playing", hidden=True), player(title=title), player(title=title, position="0:00")])
    assert restart_service.restart_movie(title) == "play_sent"
    assert all(title not in command for command in calls)


def test_unknown_ui_wait_is_bounded_without_input(restart_service, restart_clock, monkeypatch):
    calls = []
    monkeypatch.setattr(restart_service, "_profile_shell", lambda command, budget: calls.append(command) or "<hierarchy/>")
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert restart_clock[0] == 15 and not inputs(calls)


def test_late_player_does_not_start_navigation_without_time(restart_service, restart_clock, monkeypatch):
    calls = []

    def slow_capture(command, budget):
        calls.append(command)
        restart_clock[0] = 8
        return player(state="playing", hidden=True)

    monkeypatch.setattr(restart_service, "_profile_shell", slow_capture)
    assert restart_service.restart_movie("Coco") == "skipped"
    assert not inputs(calls)


def test_post_select_wait_is_bounded_and_never_plays_old_position(restart_service, restart_clock, monkeypatch):
    screens = iter([player(state="playing", hidden=True), player()])
    calls = []

    def shell(command, budget):
        calls.append(command)
        return next(screens, player()) if command.startswith("uiautomator dump ") else ""

    monkeypatch.setattr(restart_service, "_profile_shell", shell)
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert restart_clock[0] == 15
    assert inputs(calls) == REVEAL + ["input keyevent 23"]


def test_command_error_output_stops_before_select(restart_service, monkeypatch):
    calls = []

    def shell(command, budget):
        calls.append(command)
        return player(state="playing", hidden=True) if command.startswith("uiautomator dump ") else "Error: rejected"

    monkeypatch.setattr(restart_service, "_profile_shell", shell)
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert inputs(calls) == [REVEAL[0]]


@pytest.mark.parametrize("rows,expected", [
    ([row(title="Coco")], "Coco"),
    ([{"title": "Coco", "id": "private-id"}], "Coco"),
    ([row(title="Coco"), row("other", title="Other")], ""),
    ([row(title="Coco"), row("other", title="COCO", id="another-id")], ""),
    ([row(title="Coco", id="another-id")], ""),
    ([row(title="Coco\ncommand")], ""),
])
def test_catalog_supplies_only_unique_safe_restart_identity(tmp_path, rows, expected):
    assert load_catalog(tmp_path, rows).restart_title_for_id("private-id") == expected


@pytest.mark.parametrize("legacy_first", [False, True])
def test_restart_holds_reservation_and_deduplicates_both_entry_points(tmp_path, monkeypatch, legacy_first):
    fire = FireTVService("192.0.2.1", restart_enabled=True)
    catalog = load_catalog(tmp_path, [row(title="Coco")])
    playback = PlaybackService(fire, movie_service=catalog, cooldown_seconds=0)
    entered, release = Event(), Event()
    launches, restarts = [], []
    monkeypatch.setattr(fire, "launch_movie_bounded", lambda *a, **k: launches.append(a[0]) or {"connection": "connected"})
    monkeypatch.setattr(fire, "launch_movie", lambda video_id: launches.append(video_id) or {"retried": False})

    def restart(title):
        restarts.append(title)
        entered.set()
        assert release.wait(3)
        return "play_sent"

    monkeypatch.setattr(fire, "restart_movie", restart)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            if legacy_first:
                future = pool.submit(playback.play, "private-id")
            else:
                accepted = playback.submit_play("luca", "lan-household", "restart-job-001")
            try:
                assert entered.wait(2)
                with pytest.raises(APIError) as busy:
                    playback.submit_play("luca", "lan-household", "restart-job-002")
                assert busy.value.code == "busy"
                with pytest.raises(CooldownError):
                    playback.play("private-id")
                if not legacy_first:
                    assert playback.submit_play("luca", "lan-household", "restart-job-001") == accepted
                    assert playback.status(accepted["request_id"])["request"]["command_state"] == "dispatching"
            finally:
                release.set()
            if legacy_first:
                assert future.result()["status"] == "success"
            else:
                assert terminal(playback, accepted["request_id"])["command_state"] == "command_sent"
                assert playback.status()["playback"] == {"state": "unknown", "evidence": "none"}
        assert launches == ["private-id"] and restarts == ["Coco"]
    finally:
        release.set()
        playback.shutdown()


@pytest.mark.parametrize("legacy", [False, True])
def test_restart_failure_never_relaunches_or_reclassifies_delivery(tmp_path, monkeypatch, legacy):
    fire = FireTVService("192.0.2.1", restart_enabled=True)
    playback = PlaybackService(fire, movie_service=load_catalog(tmp_path, [row(title="Coco")]), cooldown_seconds=0)
    launches = []
    monkeypatch.setattr(fire, "launch_movie_bounded", lambda *a, **k: launches.append(1) or {"connection": "connected"})
    monkeypatch.setattr(fire, "launch_movie", lambda *a: launches.append(1) or {"retried": False})
    monkeypatch.setattr(fire, "restart_movie", lambda *a: (_ for _ in ()).throw(TimeoutError("private")))
    try:
        if legacy:
            assert playback.play("private-id") == {"status": "success", "message": "Playing video private-id"}
        else:
            accepted = playback.submit_play("luca", "lan-household", "restart-job-003")
            assert terminal(playback, accepted["request_id"])["command_state"] == "command_sent"
        assert launches == [1] and playback._active is None
    finally:
        playback.shutdown()


def test_unknown_legacy_id_still_launches_without_restart_inspection(tmp_path, monkeypatch):
    fire = FireTVService("192.0.2.1", restart_enabled=True)
    playback = PlaybackService(fire, movie_service=load_catalog(tmp_path, [row()]), cooldown_seconds=0)
    launches = []
    monkeypatch.setattr(fire, "launch_movie", lambda video_id: launches.append(video_id) or {"retried": False})
    monkeypatch.setattr(fire, "_profile_shell", lambda *a: pytest.fail("Unknown legacy title inspected"))
    assert playback.play("not-in-catalog")["status"] == "success"
    assert launches == ["not-in-catalog"]


def test_restart_transport_closes_connection_and_checks_deadline(restart_service, monkeypatch):
    connection = FakeConnection(error=TimeoutError("private"))
    monkeypatch.setattr(restart_service, "_get_budget_device", lambda *a, **k: FakeDevice(connection))
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert connection.closed and len(connection.commands) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_real_services_run_launch_then_restart_without_changing_contract(
        tmp_path, restart_service, monkeypatch, legacy):
    calls = scripted_transport(monkeypatch, restart_service,
        [player(state="playing", hidden=True), player(), player(position="0:00")])
    connection = FakeConnection()
    monkeypatch.setattr(restart_service, "_get_budget_device", lambda *a, **k: FakeDevice(connection))
    monkeypatch.setattr(restart_service, "get_device", lambda *a, **k: (object(), None))
    monkeypatch.setattr(restart_service, "_shell", lambda device, command: connection.commands.append(command))
    playback = PlaybackService(restart_service, cooldown_seconds=0,
                               movie_service=load_catalog(tmp_path, [row(title="Coco")]))
    try:
        if legacy:
            assert playback.play("private-id") == {"status": "success", "message": "Playing video private-id"}
        else:
            accepted = playback.submit_play("luca", "lan-household", "restart-real-001")
            assert terminal(playback, accepted["request_id"])["command_state"] == "command_sent"
        assert len(connection.commands) == 1
        assert "https://www.disneyplus.com/play/private-id?startTime=0" in connection.commands[0]
        assert inputs(calls) == REVEAL + ["input keyevent 23", "input keyevent 126"]
    finally:
        playback.shutdown()


def test_expired_key_transport_never_sends_later_navigation(restart_service, restart_clock, monkeypatch):
    calls = []

    def shell(command, budget):
        calls.append(command)
        if command.startswith("uiautomator dump "):
            return player(state="playing", hidden=True)
        # A response arrives only after the stage deadline. Do not send another Up.
        restart_clock[0] = 15
        budget.remaining()

    monkeypatch.setattr(restart_service, "_profile_shell", shell)
    assert restart_service.restart_movie("Coco") == "unconfirmed"
    assert inputs(calls) == ["input keyevent 19"]
    assert all("sleep" not in command for command in calls)
