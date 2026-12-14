"""Run with python3 -B scripts/test_k3s_resource_metrics.py."""
from pathlib import Path
import runpy
import unittest


COLLECTOR = (Path(__file__).resolve().parents[1] / "infrastructure/ansible/playbooks/files"
             / "homelab-k3s-resource-metrics")
LABELS = '{container="web",namespace="spoke-demo",pod="demo-585-abc"}'
CPU = f"container_cpu_usage_seconds_total{LABELS} 2.75 1797278958538"
MEMORY = f"container_memory_working_set_bytes{LABELS} 5.1646464e+07 1797278958538"
OK = "resource_scrape_error 0"


class ResourceMetricsTest(unittest.TestCase):
    def render(self, *lines):
        self.assertTrue(COLLECTOR.is_file(), "Missing K3s textfile collector")
        return runpy.run_path(str(COLLECTOR))["render"]("\n".join(lines), 1800000000)

    def test_keeps_resource_labels_and_values_without_timestamps(self):
        output = self.render(CPU, MEMORY, OK, "node_memory_working_set_bytes 1000")
        self.assertIn(CPU.split(" 179")[0] + "\n", output)
        self.assertIn(MEMORY.split(" 179")[0] + "\n", output)
        self.assertNotIn("1797278958538", output)
        self.assertNotIn("node_memory", output)
        self.assertIn("# TYPE container_cpu_usage_seconds_total counter", output)
        self.assertIn("# TYPE container_memory_working_set_bytes gauge", output)
        self.assertEqual(output.count("# HELP "), 3)
        self.assertIn("homelab_k3s_resource_metrics_timestamp_seconds 1800000000\n", output)

    def test_rejects_failed_or_partial_scrapes(self):
        for lines in [(CPU, MEMORY, "resource_scrape_error 1"), (CPU, MEMORY),
                      (OK,), (OK, CPU), (OK, MEMORY), (OK, CPU, CPU, MEMORY),
                      (OK, CPU, MEMORY.replace("5.1646464e+07", "NaN"))]:
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                self.render(*lines)


if __name__ == "__main__":
    unittest.main()
