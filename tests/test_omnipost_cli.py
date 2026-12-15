#!/usr/bin/env python
"""Unit test suite for OmniPost standalone CLI entrypoints.

Tests:
1. Root entrypoint omnipost.py (--help and dispatch)
2. Module entrypoint omnipost/__main__.py (-m omnipost)
3. Parser configuration and subcommand structure
4. Command dispatch for doctor, browser, plan, post/drop
5. Error handling and unknown command handling
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from omnipost.cli import build_parser, main as cli_main


class TestOmniPostCLIParser(unittest.TestCase):
    """Test argument parser definitions and options."""

    def setUp(self):
        self.parser = build_parser()

    def test_parser_has_expected_subcommands(self):
        subparsers_action = [
            action for action in self.parser._actions
            if action.dest == "command"
        ][0]
        commands = set(subparsers_action.choices.keys())
        expected = {"post", "drop", "doctor", "setup", "browser", "plan", "daemon", "radar", "poll", "schedule"}
        self.assertTrue(expected.issubset(commands), f"Missing commands: {expected - commands}")

    def test_radar_subcommand_arguments(self):
        args_default = self.parser.parse_args(["radar"])
        self.assertEqual(args_default.command, "radar")
        self.assertEqual(args_default.per_platform, 5)
        self.assertEqual(args_default.limit, 20)
        self.assertEqual(args_default.max_age_days, 3.0)
        self.assertEqual(args_default.min_score, 35.0)
        self.assertFalse(args_default.telegram)
        self.assertIsNone(args_default.platforms)
        self.assertFalse(args_default.no_llm)

        args = self.parser.parse_args(
            [
                "radar",
                "--per-platform",
                "3",
                "--limit",
                "12",
                "--max-age-days",
                "2.5",
                "--min-score",
                "45",
                "--telegram",
                "--platforms",
                "x,bluesky",
                "--no-llm",
            ]
        )
        self.assertEqual(args.command, "radar")
        self.assertEqual(args.per_platform, 3)
        self.assertEqual(args.limit, 12)
        self.assertEqual(args.max_age_days, 2.5)
        self.assertEqual(args.min_score, 45.0)
        self.assertTrue(args.telegram)
        self.assertEqual(args.platforms, "x,bluesky")
        self.assertTrue(args.no_llm)

    def test_poll_subcommand_arguments(self):
        args = self.parser.parse_args(["poll", "--topic", "Voice AI", "--dry-run", "--telegram", "--json"])
        self.assertEqual(args.command, "poll")
        self.assertEqual(args.topic, "Voice AI")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.telegram)
        self.assertTrue(args.json)

    def test_post_subcommand_arguments(self):
        args = self.parser.parse_args(["post", "--dry-run", "--platforms", "x,bluesky", "--archetype", "framework"])
        self.assertEqual(args.command, "post")
        self.assertTrue(args.dry_run)
        self.assertEqual(args.platforms, "x,bluesky")
        self.assertEqual(args.archetype, "framework")

    def test_drop_alias_shares_post_options(self):
        args = self.parser.parse_args(["drop", "--topic", "Agentic Systems", "--dry-run"])
        self.assertEqual(args.command, "drop")
        self.assertEqual(args.topic, "Agentic Systems")
        self.assertTrue(args.dry_run)

    def test_doctor_subcommand_arguments(self):
        args = self.parser.parse_args(["doctor", "--no-live", "--json"])
        self.assertEqual(args.command, "doctor")
        self.assertFalse(args.live)
        self.assertTrue(args.json)

    def test_browser_subcommand_actions(self):
        for action in ("info", "status", "start", "stop"):
            args = self.parser.parse_args(["browser", action])
            self.assertEqual(args.command, "browser")
            self.assertEqual(args.action, action)

    def test_plan_subcommand_arguments(self):
        args = self.parser.parse_args(["plan", "--make-plan"])
        self.assertEqual(args.command, "plan")
        self.assertTrue(args.make)


class TestOmniPostCLIDispatch(unittest.TestCase):
    """Test internal command handlers dispatch correctly."""

    @patch("scripts.doctor.main", return_value=0)
    def test_dispatch_doctor(self, mock_doctor):
        exit_code = cli_main(["doctor", "--no-live"])
        self.assertEqual(exit_code, 0)
        mock_doctor.assert_called_once()
        call_args = mock_doctor.call_args[0][0]
        self.assertNotIn("--live", call_args)

    @patch("scripts.due.main", return_value=0)
    def test_dispatch_plan_make_plan(self, mock_due):
        exit_code = cli_main(["plan", "--make-plan"])
        self.assertEqual(exit_code, 0)
        mock_due.assert_called_once_with(["make-plan"])

    @patch("scripts.settings.load", return_value={})
    @patch("scripts.publish_now.main_with_args", return_value=0)
    def test_dispatch_post_direct_text(self, mock_pub, _mock_settings):
        exit_code = cli_main(["post", "--text", "Test post content", "--dry-run", "--platforms", "x"])
        self.assertEqual(exit_code, 0)
        mock_pub.assert_called_once()
        kwargs = mock_pub.call_args[1]
        self.assertTrue(kwargs.get("dry_run"))
        self.assertEqual(kwargs.get("platforms"), "x")
        self.assertEqual(kwargs.get("text"), "Test post content")

    def test_dispatch_no_args_shows_help(self):
        exit_code = cli_main([])
        self.assertEqual(exit_code, 0)

    def test_dispatch_analytics_and_radar(self):
        with patch("scripts.profile_audit.run_analytics", return_value=0) as mock_an:
            self.assertEqual(cli_main(["analytics", "--no-sync"]), 0)
            mock_an.assert_called_once_with(sync_samples=False)

        with patch("scripts.profile_audit.run_radar", return_value=0) as mock_rad:
            self.assertEqual(cli_main(["radar", "--limit", "3"]), 0)
            mock_rad.assert_called_once_with(
                limit=3,
                telegram=False,
                per_platform=5,
                max_age_days=3.0,
                min_score=35.0,
            )

        with patch("scripts.profile_audit.run_radar", return_value=0) as mock_rad_tg:
            self.assertEqual(cli_main(["radar", "--limit", "5", "--telegram"]), 0)
            mock_rad_tg.assert_called_once_with(
                limit=5,
                telegram=True,
                per_platform=5,
                max_age_days=3.0,
                min_score=35.0,
            )

    def test_dispatch_radar_v2_defaults_and_flags(self):
        with patch("scripts.profile_audit.run_radar", return_value=0) as mock_rad_default:
            self.assertEqual(cli_main(["radar"]), 0)
            mock_rad_default.assert_called_once_with(
                limit=20,
                telegram=False,
                per_platform=5,
                max_age_days=3.0,
                min_score=35.0,
            )

        with patch("scripts.profile_audit.run_radar", return_value=0) as mock_rad_v2:
            self.assertEqual(
                cli_main([
                    "radar",
                    "--per-platform",
                    "4",
                    "--limit",
                    "16",
                    "--max-age-days",
                    "2",
                    "--min-score",
                    "50",
                    "--telegram",
                    "--platforms",
                    "x,bluesky",
                    "--no-llm",
                ]),
                0,
            )
            mock_rad_v2.assert_called_once_with(
                limit=16,
                telegram=True,
                platforms=["x", "bluesky"],
                use_llm=False,
                per_platform=4,
                max_age_days=2.0,
                min_score=50.0,
            )

        captured = {}

        def legacy_run_radar(limit: int = 5, telegram: bool = False) -> int:
            captured["limit"] = limit
            captured["telegram"] = telegram
            return 0

        with patch("scripts.profile_audit.run_radar", legacy_run_radar):
            self.assertEqual(
                cli_main([
                    "radar",
                    "--per-platform",
                    "4",
                    "--max-age-days",
                    "2",
                    "--min-score",
                    "50",
                    "--platforms",
                    "x",
                    "--no-llm",
                ]),
                0,
            )
            self.assertEqual(captured, {"limit": 20, "telegram": False})

        captured_v21 = {}

        def v21_run_radar(
            limit: int = 20,
            telegram: bool = False,
            platforms: list[str] | None = None,
            use_llm: bool = True,
            per_platform: int = 5,
            max_age_days: float = 3.0,
            min_score: float = 35.0,
        ) -> int:
            captured_v21.update(
                {
                    "limit": limit,
                    "telegram": telegram,
                    "platforms": platforms,
                    "use_llm": use_llm,
                    "per_platform": per_platform,
                    "max_age_days": max_age_days,
                    "min_score": min_score,
                }
            )
            return 0

        with patch("scripts.profile_audit.run_radar", v21_run_radar):
            self.assertEqual(
                cli_main([
                    "radar",
                    "--per-platform",
                    "5",
                    "--limit",
                    "20",
                    "--max-age-days",
                    "3",
                    "--min-score",
                    "35",
                    "--telegram",
                ]),
                0,
            )
            self.assertEqual(
                captured_v21,
                {
                    "limit": 20,
                    "telegram": True,
                    "platforms": None,
                    "use_llm": True,
                    "per_platform": 5,
                    "max_age_days": 3.0,
                    "min_score": 35.0,
                },
            )

    def test_dispatch_schedule_install_windows_fallback_2_slots(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp) / "repo"
            fake_root.mkdir(parents=True, exist_ok=True)
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            mock_res = MagicMock(returncode=0)
            with patch("omnipost.cli.ROOT", fake_root), \
                 patch("platform.system", return_value="Windows"), \
                 patch("pathlib.Path.home", return_value=fake_home), \
                 patch("subprocess.run", return_value=mock_res) as mock_run:
                exit_code = cli_main(["schedule", "--install"])
            self.assertEqual(exit_code, 0)
            mock_run.assert_called_once()
            cmd_list = mock_run.call_args[0][0]
            ps_cmd = cmd_list[-1]
            self.assertIn("@('13:00','21:30')", ps_cmd)
            self.assertNotIn("@('13:00','17:00','21:30')", ps_cmd)
            self.assertIn("Unregister-ScheduledTask -TaskName 'OmniPost-Slot-1700'", ps_cmd)
            self.assertIn("OmniPost-DailyRadar", ps_cmd)
            self.assertIn("09:30", ps_cmd)
            self.assertIn("radar --per-platform 5 --limit 20 --max-age-days 3 --telegram", ps_cmd)
            self.assertIn("OmniPost-WeeklyPoll", ps_cmd)
            self.assertIn("Wednesday", ps_cmd)

    def test_dispatch_schedule_install_uses_ps1_when_present(self):
        mock_res = MagicMock(returncode=0)
        with patch("platform.system", return_value="Windows"), \
             patch("subprocess.run", return_value=mock_res) as mock_run:
            exit_code = cli_main(["schedule", "--install"])
        self.assertEqual(exit_code, 0)
        cmd_list = mock_run.call_args[0][0]
        self.assertTrue(cmd_list[-1].endswith("setup_scheduler.ps1"))

    def test_dispatch_poll_generates_draft_and_sends_telegram(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp) / "repo"
            fake_root.mkdir(parents=True, exist_ok=True)
            fake_cfg = {"weekly_poll": {"enabled": True, "duration_days": 7, "slot": "17:00", "day_of_week": "Wednesday"}}
            with patch("omnipost.cli.ROOT", fake_root), \
                 patch("scripts.settings.load", return_value=fake_cfg), \
                 patch("scripts.notify_webhook.dispatch_webhook", return_value=True) as mock_wh:
                exit_code = cli_main(["poll", "--topic", "Voice AI latency", "--telegram"])
            self.assertEqual(exit_code, 0)
            mock_wh.assert_called_once()
            kwargs = mock_wh.call_args[1]
            self.assertEqual(kwargs["event_type"], "weekly_poll")
            draft_files = list((fake_root / "drafts").glob("*_linkedin_poll.json"))
            self.assertEqual(len(draft_files), 1)
            payload = json.loads(draft_files[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["platform"], "linkedin")
            self.assertEqual(len(payload["options"]), 4)
            self.assertTrue(all(len(opt) <= 30 for opt in payload["options"]))

    def test_two_slot_config_and_scheduler_script(self):
        import json
        cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["slots"], ["13:00", "21:30"])
        self.assertEqual(set(cfg["pillar_rotation"].keys()), {"13:00", "21:30"})
        self.assertEqual(cfg["weekly_poll"]["day_of_week"], "Wednesday")
        self.assertEqual(cfg["weekly_poll"]["slot"], "17:00")

        ps1_text = (ROOT / "scripts" / "setup_scheduler.ps1").read_text(encoding="utf-8")
        self.assertIn('@("13:00", "21:30")', ps1_text)
        self.assertIn("OmniPost-Slot-1700", ps1_text)
        self.assertIn("OmniPost-DailyRadar", ps1_text)
        self.assertIn("radar --per-platform 5 --limit 20 --max-age-days 3 --telegram", ps1_text)
        self.assertIn("09:30", ps1_text)
        self.assertIn("OmniPost-WeeklyPoll", ps1_text)


class TestOmniPostCLIExecutable(unittest.TestCase):
    """Test running omnipost CLI entrypoints as standalone processes."""

    def test_omnipost_py_help(self):
        script = ROOT / "omnipost.py"
        res = subprocess.run(
            [sys.executable, str(script), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("Autonomous Multi-Platform Thought Leadership Engine", res.stdout)
        self.assertIn("doctor", res.stdout)
        self.assertIn("post", res.stdout)

    def test_module_execution_help(self):
        res = subprocess.run(
            [sys.executable, "-m", "omnipost", "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("Autonomous Multi-Platform Thought Leadership Engine", res.stdout)


if __name__ == "__main__":
    unittest.main()
