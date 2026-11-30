import re
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


class PublicationDocsTests(unittest.TestCase):
    def test_one_command_install_is_bounded_and_keeps_state(self):
        guide = (ROOT / "docs" / "run-your-own.md").read_text()
        compose = (ROOT / "compose.yaml").read_text()
        config = (ROOT / "config.example.toml").read_text()
        self.assertIn("docker compose up -d --build", guide)
        self.assertIn("127.0.0.1:", compose)
        self.assertIn("read_only: true", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("cap_drop:", compose)
        self.assertIn("connector-data:/data", compose)
        self.assertIn('state_dir = "/data"', config)

    def test_every_setting_of_the_example_is_explained(self):
        guide = (ROOT / "docs" / "run-your-own.md").read_text()
        example = (ROOT / "config.example.toml").read_text()
        for name in re.findall(r"^(?:# )?([a-z_]+) = ", example, re.M):
            if name not in {"app", "maker_label"}:
                self.assertIn(f"`{name}`", guide)

    def test_assistant_steps_link_official_sources(self):
        guide = (ROOT / "docs" / "assistants.md").read_text()
        for words in ("Customize > Connectors", "Add custom MCP server", "Custom MCP Connector",
                      "support.claude.com", "help.openai.com", "docs.mistral.ai", "/mcp"):
            self.assertIn(words, guide)

    def test_readme_keeps_its_order_and_its_links_open(self):
        readme = (ROOT / "README.md").read_text()
        order = ["What your assistant can do", "hosted copy", "Run your own", "Security", "Licence"]
        titles = re.findall(r"^## (.+)$", readme, re.M)
        self.assertEqual(len(titles), len(order))
        for title, words in zip(titles, order):
            self.assertIn(words, title)
        for page in ROOT.glob("**/*.md"):
            for link in re.findall(r"\]\(([^)#:]+)\)", page.read_text()):
                self.assertTrue((page.parent / link).exists(), f"{page.name}: {link}")

    def test_one_version_is_named_everywhere(self):
        for name in ("README.md", "SECURITY_REVIEW.md"):
            text = (ROOT / name).read_text()
            self.assertEqual(set(re.findall(r"\*\*(\d+\.\d+\.\d+)\*\*", text)), {VERSION}, name)
            self.assertNotRegex(text, r"\b[0-9a-f]{40}\b")          # a version, never a commit that moves
        self.assertIn(f":{VERSION}\n", (ROOT / "compose.yaml").read_text())
        self.assertNotRegex((ROOT / "SECURITY_REVIEW.md").read_text(), r"@[A-Z]+@")


if __name__ == "__main__":
    unittest.main()
