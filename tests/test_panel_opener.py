from pathlib import Path

from dredge.panel import opener


def test_other_platforms_shell_out_to_the_file_opener(monkeypatch):
    calls: list[list[str]] = []
    target = Path("clip.mp4")
    monkeypatch.setattr(opener.subprocess, "Popen", lambda argv: calls.append(argv))
    monkeypatch.setattr(opener.sys, "platform", "linux")

    opener.open_path(target)

    assert calls == [["xdg-open", str(target)]]


def test_the_window_of_the_launched_process_is_raised(monkeypatch):
    """The shell opens a window for the new process; it must end up in front."""
    windows = iter([set(), {11}, {11, 22}])
    monkeypatch.setattr(opener, "_visible_windows", lambda: next(windows))
    monkeypatch.setattr(opener, "_shell_execute", lambda target: 4242)
    monkeypatch.setattr(opener, "_is_app_window", lambda hwnd, **kwargs: True)
    monkeypatch.setattr(opener, "_window_pid", lambda hwnd: 4242 if hwnd == 22 else 1)
    raised: list[int] = []
    monkeypatch.setattr(opener, "_raise", raised.append)
    monkeypatch.setattr(opener.sys, "platform", "win32")

    opener.open_path(Path(r"C:\Downloads\clip.mp4"))

    assert raised == [22]
