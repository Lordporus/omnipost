"""Unit tests for M1.1 multi-profile workspace resolution and infra isolation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts import browser, browser_daemon, doctor, ledger, prereq_check, settings, wizard


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect Path.home() / HOME / USERPROFILE to a temporary directory."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("OMNIPOST_PROFILE", raising=False)
    monkeypatch.delenv("BROWSER_PROFILE", raising=False)
    return fake_home


class TestResolvePathsAndValidation:
    def test_named_profile_resolves_all_nine_keys_without_creating_dirs(
        self, isolated_home: Path
    ) -> None:
        paths = settings.resolve_paths("client_alpha")
        expected_root = isolated_home / ".omnipost" / "profiles" / "client_alpha"
        assert set(paths.keys()) == {
            "root",
            "config",
            "state",
            "env",
            "browser_profile",
            "drafts",
            "shots",
            "swipe",
            "scratch",
        }
        assert paths["root"] == expected_root
        assert paths["config"] == expected_root / "config.json"
        assert paths["state"] == expected_root / "state.json"
        assert paths["env"] == expected_root / ".env"
        assert paths["browser_profile"] == expected_root / "browser_profile"
        assert paths["drafts"] == expected_root / "drafts"
        assert paths["shots"] == expected_root / "shots"
        assert paths["swipe"] == expected_root / "swipe"
        assert paths["scratch"] == expected_root / "scratch"
        assert not expected_root.exists()

    def test_profile_precedence_arg_over_env_over_default(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_PROFILE", "env_prof")
        assert settings.resolve_paths()["root"] == (
            isolated_home / ".omnipost" / "profiles" / "env_prof"
        )
        # Empty string falls back to OMNIPOST_PROFILE
        assert settings.resolve_paths("")["root"] == (
            isolated_home / ".omnipost" / "profiles" / "env_prof"
        )
        # Explicit arg overrides OMNIPOST_PROFILE
        assert settings.resolve_paths("arg_prof")["root"] == (
            isolated_home / ".omnipost" / "profiles" / "arg_prof"
        )
        # Explicit "default" overrides OMNIPOST_PROFILE back to default mode
        default_paths = settings.resolve_paths("default")
        assert ".omnipost" not in str(default_paths["config"])

    @pytest.mark.parametrize(
        "bad_name",
        [
            "   ",
            " leading",
            "trailing ",
            " default ",
            ".",
            "..",
            ".hidden",
            "../escape",
            "a/b",
            "a\\b",
            "C:drive",
            "foo..bar",
            "bad\x00name",
            "bad\nname",
        ],
    )
    def test_rejects_traversal_and_invalid_profile_names(
        self, isolated_home: Path, bad_name: str
    ) -> None:
        with pytest.raises(ValueError):
            settings.resolve_paths(bad_name)

    def test_rejects_whitespace_env_profile(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_PROFILE", "   ")
        with pytest.raises(ValueError):
            settings.resolve_paths()

    def test_default_mode_preserves_root_and_supports_cwd_fallback(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Case 1: Fake repo root with local config.json
        fake_repo = tmp_path / "repo"
        fake_repo.mkdir()
        (fake_repo / "config.json").write_text('{"handle": "repo_user"}\n', encoding="utf-8")
        monkeypatch.setattr(settings, "ROOT", fake_repo)
        paths = settings.resolve_paths()
        assert paths["root"] == fake_repo
        assert paths["config"] == fake_repo / "config.json"
        assert paths["state"] == fake_repo / "state.json"

        # Case 2: Installed package ROOT (no config.json, no scripts/config.example.json) -> cwd fallback
        site_pkg = tmp_path / "site_packages" / "omnipost"
        site_pkg.mkdir(parents=True)
        cwd_proj = tmp_path / "cwd_proj"
        cwd_proj.mkdir()
        (cwd_proj / "config.json").write_text('{"handle": "cwd_user"}\n', encoding="utf-8")
        monkeypatch.setattr(settings, "_DEFAULT_ROOT", site_pkg)
        monkeypatch.setattr(settings, "ROOT", site_pkg)
        monkeypatch.chdir(cwd_proj)
        cwd_paths = settings.resolve_paths()
        assert cwd_paths["root"] == cwd_proj
        assert cwd_paths["config"] == cwd_proj / "config.json"
        assert cwd_paths["state"] == cwd_proj / "state.json"


class TestSettingsSaveLoadEnvAndHelpers:
    def test_save_load_save_limit_and_deep_copy_isolation(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        root_cfg = fake_root / "config.json"
        root_cfg.write_text(json.dumps({"handle": "root_handle"}), encoding="utf-8")
        monkeypatch.setattr(settings, "ROOT", fake_root)
        monkeypatch.setattr(settings, "CONFIG_PATH", root_cfg)

        # Missing profile returns a deep copy of DEFAULTS (mutating does not pollute DEFAULTS)
        dflt = settings.load(profile="fresh_prof")
        dflt["platforms"]["x"]["handle"] = "mutated"
        assert settings.DEFAULTS["platforms"]["x"]["handle"] == ""

        # save() writes only to named profile
        written = settings.save(
            {
                "handle": "client1_handle",
                "timezone": "UTC",
                "platforms": {"x": {"enabled": True, "handle": "client1_handle"}},
                "browser": {"port": 9333, "chrome_path": ""},
            },
            profile="client1",
        )
        assert written == isolated_home / ".omnipost" / "profiles" / "client1" / "config.json"
        assert json.loads(root_cfg.read_text(encoding="utf-8"))["handle"] == "root_handle"

        loaded = settings.load(profile="client1")
        assert loaded["handle"] == "client1_handle"
        assert settings.get_browser_config(profile="client1")["port"] == 9333
        assert settings.get_platforms(profile="client1")["x"]["handle"] == "client1_handle"
        assert str(settings.tzinfo(profile="client1")) in ("UTC", "Coordinated Universal Time")

        # save_limit() updates only client1 config.json
        res = settings.save_limit(4000, profile="client1")
        assert Path(res["saved_to"]) == written
        assert settings.limit(profile="client1")["chars"] == 4000
        assert settings.limit(profile="client1")["verified"] is True
        assert "max_chars" not in json.loads(root_cfg.read_text(encoding="utf-8"))

        # data_dir and profile_dir isolate inside profile root (ignoring legacy .tweetytweets)
        legacy_dir = isolated_home / ".tweetytweets" / "edge-profile"
        legacy_dir.mkdir(parents=True)
        prof_browser = settings.profile_dir(profile="client1")
        assert prof_browser == (
            isolated_home / ".omnipost" / "profiles" / "client1" / "browser_profile"
        )
        assert settings.data_dir("drafts", profile="client1") == (
            isolated_home / ".omnipost" / "profiles" / "client1" / "drafts"
        )

    def test_get_env_precedence_and_parsing(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ep = settings.env_path("client_env")
        ep.parent.mkdir(parents=True, exist_ok=True)
        ep.write_text(
            "\n".join(
                [
                    "# comment line",
                    "EMPTY_KEY=",
                    'QUOTED="hello # world"',
                    "SINGLE='single_val # keep'",
                    "export EXPORTED=exp_val # trailing comment",
                    "BSKY_APP_PASSWORD=profile_bsky_pw",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        assert settings.get_env("QUOTED", profile="client_env") == "hello # world"
        assert settings.get_env("SINGLE", profile="client_env") == "single_val # keep"
        assert settings.get_env("EXPORTED", profile="client_env") == "exp_val"
        assert settings.get_env("EMPTY_KEY", default="fallback", profile="client_env") == "fallback"
        assert settings.get_env("MISSING", default="dflt", profile="client_env") == "dflt"

        # os.environ takes precedence over profile .env
        monkeypatch.setenv("EXPORTED", "from_os_env")
        assert settings.get_env("EXPORTED", profile="client_env") == "from_os_env"

        # get_active_adapters passes profile .env password to BlueskyAdapter
        settings.save(
            {
                "platforms": {
                    "x": {"enabled": False},
                    "bluesky": {
                        "enabled": True,
                        "identifier": "alice.bsky.social",
                        "app_password_env": "BSKY_APP_PASSWORD",
                    },
                }
            },
            profile="client_env",
        )
        adapters = settings.get_active_adapters(profile="client_env")
        assert len(adapters) == 1
        assert adapters[0].app_password == "profile_bsky_pw"


class TestLedgerIsolation:
    def test_ledger_operations_isolate_named_profile_from_root(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        root_state = fake_root / "state.json"
        root_state.write_text(
            json.dumps({"version": "3.0", "handle": "root_only", "posts": []}),
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "ROOT", fake_root)
        monkeypatch.setattr(settings, "STATE_PATH", root_state)
        monkeypatch.setattr(ledger, "_DEFAULT_STATE_PATH", fake_root / "state.json")
        monkeypatch.setattr(ledger, "STATE_PATH", fake_root / "state.json")

        settings.save({"handle": "p1_handle"}, profile="p1")

        # Initial load uses profile config handle
        loaded = ledger.load_state(profile="p1")
        assert loaded["handle"] == "p1_handle"

        # reserve_idempotency + record_platform_status + state_transaction isolate to p1
        assert ledger.reserve_idempotency("2026-12-07:13:00:x", "x", profile="p1") is True
        assert ledger.reserve_idempotency("2026-12-07:13:00:x", "x", profile="p1") is False

        state_obj: dict = {}
        ledger.record_platform_status(
            state_obj,
            "2026-12-07",
            "13:00",
            "x",
            {"success": True, "verified": True, "url": "https://x.com/p1/status/1"},
            text="hello p1",
            profile="p1",
        )
        p1_state_path = isolated_home / ".omnipost" / "profiles" / "p1" / "state.json"
        assert p1_state_path.exists()
        assert len(ledger.load_state(profile="p1")["posts"]) == 1

        # Root state.json remains completely untouched
        assert json.loads(root_state.read_text(encoding="utf-8"))["posts"] == []
        assert json.loads(root_state.read_text(encoding="utf-8"))["handle"] == "root_only"

    def test_ledger_honors_monkeypatched_state_path_when_profile_none(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patched = tmp_path / "custom" / "state.json"
        monkeypatch.setattr(ledger, "STATE_PATH", patched)
        ledger.save_state({"version": "3.0", "handle": "patched", "posts": []})
        assert patched.exists()
        assert ledger.load_state()["handle"] == "patched"


class TestBrowserAndDaemonIsolation:
    def test_browser_ensure_chrome_and_info_use_profile_dir(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_chrome = tmp_path / "chrome.exe"
        fake_chrome.write_text("", encoding="utf-8")
        settings.save(
            {"browser": {"port": 9555, "chrome_path": str(fake_chrome), "headless": True}},
            profile="bprof",
        )

        # Not alive first, then alive after Popen
        calls = {"alive": 0, "popen": []}

        def fake_alive(profile=None):
            calls["alive"] += 1
            return calls["alive"] > 1

        monkeypatch.setattr(browser, "alive", fake_alive)
        seen_cleanup_profiles = []
        monkeypatch.setattr(
            browser,
            "cleanup_ephemeral_tabs",
            lambda profile=None: seen_cleanup_profiles.append(profile) or 0,
        )
        monkeypatch.setattr(
            browser.subprocess,
            "Popen",
            lambda flags, **kw: calls["popen"].append(flags) or MagicMock(),
        )
        monkeypatch.setattr(browser.time, "sleep", lambda s: None)

        assert browser.ensure_chrome(wait=2, profile="bprof") is True
        assert seen_cleanup_profiles == ["bprof"]
        launched_flags = calls["popen"][0]
        expected_prof = str(
            isolated_home / ".omnipost" / "profiles" / "bprof" / "browser_profile"
        )
        assert f"--user-data-dir={expected_prof}" in launched_flags
        assert "--remote-debugging-port=9555" in launched_flags
        assert "--headless=new" in launched_flags

    def test_browser_daemon_delegates_to_settings_profile_dir(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_chrome = tmp_path / "chrome.exe"
        fake_chrome.write_text("", encoding="utf-8")
        settings.save({"browser": {"port": 9666, "headless": True}}, profile="dprof")
        env_file = settings.env_path("dprof")
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(f"CHROME_PATH={fake_chrome}\nHEADLESS=1\n", encoding="utf-8")

        running_checks = {"n": 0}

        def fake_is_running(port=9444, timeout=2.0):
            assert port == 9666
            running_checks["n"] += 1
            return running_checks["n"] > 1

        spawned = []
        monkeypatch.setattr(browser_daemon, "is_browser_running", fake_is_running)
        monkeypatch.setattr(browser_daemon.settings, "find_chrome", lambda explicit="": None)
        monkeypatch.setattr(
            browser_daemon.subprocess,
            "Popen",
            lambda cmd, **kw: spawned.append(cmd) or MagicMock(),
        )
        monkeypatch.setattr(browser_daemon.time, "sleep", lambda s: None)

        assert browser_daemon.ensure_browser_running(max_wait_seconds=2, profile="dprof") is True
        cmd = spawned[0]
        expected_prof = str(
            isolated_home / ".omnipost" / "profiles" / "dprof" / "browser_profile"
        )
        assert cmd[0] == str(fake_chrome)
        assert f"--user-data-dir={expected_prof}" in cmd
        assert "--remote-debugging-port=9666" in cmd
        assert "--headless=new" in cmd

    def test_browser_cli_info_with_profile(
        self, isolated_home: Path, capsys
    ) -> None:
        settings.save({"browser": {"port": 9777}}, profile="cliprof")
        proc = subprocess.run(
            [sys.executable, "scripts/browser.py", "info", "--profile", "cliprof"],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HOME": str(isolated_home),
                "USERPROFILE": str(isolated_home),
            },
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        info = json.loads(proc.stdout)
        assert info["port"] == 9777
        assert info["profile_dir"] == str(
            isolated_home / ".omnipost" / "profiles" / "cliprof" / "browser_profile"
        )


class TestDoctorPrereqAndWizardIsolation:
    def test_doctor_creates_only_profile_dirs_and_restores_env(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        monkeypatch.setattr(doctor, "ROOT", fake_root)
        monkeypatch.setattr(settings, "ROOT", fake_root)

        settings.save(
            {"handle": "doc_user", "platforms": {"x": {"enabled": True, "handle": "doc_user"}}},
            profile="docprof",
        )
        monkeypatch.setenv("OMNIPOST_PROFILE", "outer_prof")

        rc = doctor.main(["--profile", "docprof", "--no-live", "--json"])
        assert isinstance(rc, int)
        # OMNIPOST_PROFILE restored after doctor.main
        assert os.environ.get("OMNIPOST_PROFILE") == "outer_prof"

        out = json.loads(capsys.readouterr().out)
        by_check = {item["check"]: item for item in out}
        assert by_check["config"]["status"] == "OK"
        assert "@doc_user" in by_check["config"]["detail"]
        assert by_check["directories"]["status"] == "OK"

        prof_root = isolated_home / ".omnipost" / "profiles" / "docprof"
        for d in ("swipe", "drafts", "shots", "scratch"):
            assert (prof_root / d).is_dir()
            assert not (fake_root / d).exists()

    def test_prereq_check_creates_files_in_named_profile_only(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        monkeypatch.setattr(prereq_check, "ROOT", fake_root)
        monkeypatch.setattr(settings, "ROOT", fake_root)

        res = prereq_check.check_prerequisites(profile="preprof")
        assert res["ledger_writable"]["ok"] is True
        assert res["state_files_guaranteed"]["ok"] is True

        prof_root = isolated_home / ".omnipost" / "profiles" / "preprof"
        assert (prof_root / "state.json").is_file()
        assert (prof_root / ".env").is_file()
        for d in ("drafts", "swipe", "scratch"):
            assert (prof_root / d).is_dir()
            assert not (fake_root / d).exists()
        assert not (fake_root / "state.json").exists()
        assert not (fake_root / ".env").exists()

    def test_wizard_writes_to_profile_and_propagates_env_to_subprocesses(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        monkeypatch.setattr(wizard, "ROOT", fake_root)
        monkeypatch.setattr(settings, "ROOT", fake_root)

        # Non-interactive defaults with profile
        cfg, _ = wizard.run_wizard(non_interactive=True, test_mode=True, defaults=True, profile="wizprof")
        prof_root = isolated_home / ".omnipost" / "profiles" / "wizprof"
        assert (prof_root / "config.json").is_file()
        assert (prof_root / ".env").is_file()
        assert (prof_root / "state.json").is_file()
        assert not (fake_root / "config.json").exists()
        assert not (fake_root / "state.json").exists()

        # Verify subprocess.run receives OMNIPOST_PROFILE in env during Step 3.5 / 6.5
        seen_envs: list[dict[str, str]] = []

        def fake_run(cmd, **kwargs):
            seen_envs.append(dict(kwargs.get("env") or {}))
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            return m

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(wizard, "detect_system_timezone", lambda: "UTC")

        # Interactive inputs when inputs=None: mock builtins.input to drive measure + supervised post
        answers = iter(
            [
                "wiz_x",  # x handle
                "",       # bsky skip
                "",       # linkedin skip
                "",       # threads skip
                "5",      # llm local
                "AI",     # queries
                "concise",  # voice tone
                "n",      # voice calibration skip
                "y",      # measure --save (triggers subprocess #1)
                "13:00",  # slots
                "UTC",    # timezone
                "none",   # webhooks
                "n",      # dry_run = False -> triggers Step 6.5
                "y",      # run supervised test post -> triggers subprocess #2 (compose)
                "hello",  # test post text
                "y",      # confirm live publish -> triggers subprocess #3 (post)
            ]
        )
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers, ""))

        wizard.run_wizard(non_interactive=False, test_mode=False, defaults=False, profile="wiz_sub")
        assert len(seen_envs) == 3
        for env_dict in seen_envs:
            assert env_dict.get("OMNIPOST_PROFILE") == "wiz_sub"

    def test_wizard_and_prereq_cli_main_support_profile(
        self, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        fake_root = tmp_path / "root_ws"
        fake_root.mkdir()
        monkeypatch.setattr(wizard, "ROOT", fake_root)
        monkeypatch.setattr(prereq_check, "ROOT", fake_root)
        monkeypatch.setattr(settings, "ROOT", fake_root)

        monkeypatch.setattr(
            sys,
            "argv",
            ["wizard.py", "--non-interactive", "--test-mode", "--defaults", "--profile", "cli_wiz"],
        )
        wizard.main()
        wiz_root = isolated_home / ".omnipost" / "profiles" / "cli_wiz"
        assert (wiz_root / "config.json").is_file()
        assert (wiz_root / "state.json").is_file()
        assert not (fake_root / "config.json").exists()
        capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            prereq_check.main(["--profile", "cli_pre"])
        assert exc.value.code in (0, 1)
        pre_json = json.loads(capsys.readouterr().out)
        assert pre_json["ledger_writable"]["ok"] is True
        assert pre_json["state_files_guaranteed"]["ok"] is True
        assert (isolated_home / ".omnipost" / "profiles" / "cli_pre" / "state.json").is_file()
        assert not (fake_root / "state.json").exists()
