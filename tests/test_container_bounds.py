import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


def service_block(compose: str, name: str) -> str:
    lines = compose.splitlines()
    start = lines.index(f"  {name}:") + 1
    end = len(lines)
    for index in range(start, len(lines)):
        line = lines[index]
        if line.strip() and not line.lstrip().startswith("#"):
            indent = len(line) - len(line.lstrip())
            if indent <= 2:
                end = index
                break
    return "\n".join(lines[start:end])


class ContainerBoundsTests(unittest.TestCase):
    def setUp(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.connector = service_block(compose, "connector")
        self.proxy = service_block(compose, "caddy")

    def assert_log_rotation(self, block: str):
        self.assertIn("    logging:\n", block)
        self.assertIn("      driver: json-file\n", block)
        self.assertIn("        max-size: \"10m\"\n", block)
        self.assertIn("        max-file: \"3\"", block)

    def test_connector_has_memory_process_and_log_bounds(self):
        self.assertIn("    mem_limit: 512m", self.connector)
        self.assertIn("    pids_limit: 128", self.connector)
        self.assert_log_rotation(self.connector)

    def test_proxy_has_memory_process_and_log_bounds(self):
        self.assertIn("    mem_limit: 256m", self.proxy)
        self.assertIn("    pids_limit: 128", self.proxy)
        self.assert_log_rotation(self.proxy)


if __name__ == "__main__":
    unittest.main()
