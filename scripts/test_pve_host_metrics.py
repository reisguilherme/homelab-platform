"""Exercise the PVE collector offline with python3 -IB scripts/test_pve_host_metrics.py."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


COLLECTOR = (Path(__file__).resolve().parents[1] / "infrastructure/ansible/playbooks/files"
             / "homelab-pve-host")
S70 = '{device="nvme0",model="s70_blade"}'
WDC = '{device="nvme1",model="sn730"}'


class HostMetricsTest(unittest.TestCase):
    def setUp(self):
        self.render = runpy.run_path(str(COLLECTOR))["render"]
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for disk, name in (("nvme0", "XPG GAMMIX S70 BLADE"),
                           ("nvme1", "WDC PC SN730 SDBPNTY-512G-1101    ")):
            (self.root / disk).mkdir()
            (self.root / disk / "model").write_text(name + "\n", encoding="utf-8")
        self.stats = {
            "nvme0": {"media_errors": 16, "temperature": 51, "percentage_used": 10},
            "nvme1": {"media_errors": 0, "temperature": 50, "percentage_used": 8},
        }
        self.codes = {}
        self.tasks = [{"type": "vzdump", "starttime": 100, "endtime": 200, "status": "OK",
                       "user": "private-marker", "upid": "private-marker"}]
        self.journal = "\n".join([
            "nvme nvme0: I/O tag 202 (00ca) opcode 0x1 QID 16 timeout, aborting req_op:WRITE(1)",
            "nvme nvme0: I/O tag 242 (d0f2) opcode 0x1 QID 16 timeout, reset controller",
            "nvme nvme1: pci function 0000:03:00.0",
            "nvme 0000:03:00.0: [12] Timeout",
            "nvme nvme1: missing or invalid SUBNQN field.",
            "nvme nvme10: I/O tag 1 timeout, reset controller",
            "other: nvme nvme1: I/O tag 2 timeout, reset controller",
        ])

    def run_command(self, args, *, text, capture_output, timeout, check):
        self.assertTrue(text and capture_output)
        self.assertLessEqual(timeout, 3)
        self.assertFalse(check)
        code = 0
        if args[0] == "/usr/sbin/pve-firewall":
            result = "Status: enabled/running"
        elif args[0] == "/usr/sbin/smartctl":
            self.assertEqual(("-A", "-j"), args[1:3])
            device = Path(args[-1]).name
            code = self.codes.get(device, 0)
            result = json.dumps({"nvme_smart_health_information_log": self.stats[device],
                                 "serial_number": "private-marker"})
        elif args[0] == "/usr/bin/journalctl":
            self.assertIn("-b", args)
            self.assertIn("-k", args)
            result = self.journal
        elif args[0] == "/usr/bin/pvenode":
            self.assertEqual(("task", "list", "--source", "archive", "--typefilter", "vzdump",
                              "--limit", "1", "--output-format", "json"), args[1:])
            result = json.dumps(self.tasks)
        else:
            self.fail("Unexpected command")
        return subprocess.CompletedProcess(args, code, result, "private-marker")

    def collect(self):
        errors = io.StringIO()
        with patch.dict(self.render.__globals__, {"package_power": lambda: 11.25}), \
                patch("subprocess.run", side_effect=self.run_command), redirect_stderr(errors):
            output = self.render(self.root)
        self.assertNotIn("private-marker", output + errors.getvalue())
        self.assertIn("pve_firewall_enabled 1\n", output)
        self.assertIn('pve_cpu_package_watts{package="0"} 11.250000\n', output)
        self.assertTrue(output.endswith("\n"))
        self.assertEqual(output.count("# HELP "), output.count("# TYPE "))
        for line in output.splitlines():
            if not line.startswith("#"):
                self.assertRegex(line, r'^[a-z_]+(?:\{[a-z0-9_=",]+\})? \d+(?:\.\d+)?$')
        return output, errors.getvalue()

    def test_controller_events_smart_and_last_completed_job(self):
        output, errors = self.collect()
        self.assertEqual("", errors)
        self.assertEqual(1, output.count("# TYPE pve_nvme_media_errors gauge\n"))
        self.assertIn("# TYPE pve_nvme_resets_total counter\n", output)
        for labels, values in ((S70, (16, 51, 10, 2, 1)), (WDC, (0, 50, 8, 0, 0))):
            for field, expected in zip(("media_errors", "temperature_celsius", "percentage_used",
                                        "timeouts_total", "resets_total"), values):
                self.assertIn(f"pve_nvme_{field}{labels} {expected}\n", output)
        self.assertIn("pve_vzdump_last_success 1\n", output)
        self.assertIn("pve_vzdump_last_timestamp_seconds 200\n", output)

    def test_health_warnings_do_not_hide_failed_drive(self):
        self.codes["nvme0"] = 8
        self.stats["nvme0"].update(media_errors=17, percentage_used=103)
        output, errors = self.collect()
        self.assertIn("health_warning", errors)
        self.assertIn(f"pve_nvme_media_errors{S70} 17\n", output)
        self.assertIn(f"pve_nvme_percentage_used{S70} 103\n", output)

    def test_failed_smart_command_keeps_other_sources_without_false_zero(self):
        self.codes["nvme0"] = 4
        output, errors = self.collect()
        self.assertIn("CalledProcessError", errors)
        self.assertNotIn(f"pve_nvme_media_errors{S70}", output)
        self.assertIn(f"pve_nvme_media_errors{WDC} 0\n", output)
        self.assertIn(f"pve_nvme_timeouts_total{S70} 2\n", output)
        self.assertIn('pve_host_collect_success{source="nvme_smart"} 0\n', output)

    def test_missing_journal_and_unknown_model(self):
        (self.root / "nvme0" / "model").write_text('private-marker"\n', encoding="utf-8")
        self.journal = ""
        output, errors = self.collect()
        self.assertIn("no_controller_records", errors)
        self.assertIn('pve_nvme_media_errors{device="nvme0",model="other"} 16\n', output)
        self.assertIn('pve_host_collect_success{source="nvme_journal"} 0\n', output)
        self.assertNotIn("pve_nvme_timeouts_total", output)

    def test_missing_archive_is_distinct_from_failed_backup(self):
        self.tasks[0]["status"] = "failed at private-marker"
        output, _ = self.collect()
        self.assertIn("pve_vzdump_last_success 0\n", output)
        self.assertIn("pve_vzdump_last_timestamp_seconds 200\n", output)
        for archive in ([], [{"type": "vzdump", "status": "OK"}],
                        [{"type": "other", "endtime": 200, "status": "OK"}]):
            self.tasks = archive
            output, errors = self.collect()
            self.assertIn("vzdump", errors)
            self.assertNotIn("pve_vzdump_last", output)
            self.assertIn('pve_host_collect_success{source="vzdump"} 0\n', output)

    def test_malformed_smart_data_is_not_interpolated(self):
        for value in (True, -1, None, "private-marker\nforged 1"):
            self.stats["nvme1"]["media_errors"] = value
            output, errors = self.collect()
            self.assertIn("ValueError", errors)
            self.assertNotIn(f"pve_nvme_media_errors{WDC}", output)


if __name__ == "__main__":
    unittest.main()
