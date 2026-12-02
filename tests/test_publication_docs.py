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
        self.assertIn("docker compose -f compose.yaml -f compose.build.yaml up -d --build", guide)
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

    def test_install_text_names_no_version_and_its_files_exist(self):
        readme = (ROOT / "README.md").read_text()
        install = readme[readme.index("## Install it"):readme.index("## Use it")]
        self.assertNotRegex(install, r"v?\d+\.\d+\.\d+")
        for name in ("update.sh", "config.example.toml", "compose.yaml", "compose.build.yaml", "Caddyfile"):
            self.assertTrue((ROOT / name).is_file(), name)
        self.assertTrue((ROOT / "update.sh").stat().st_mode & 0o100)

    def test_update_takes_an_image_by_digest_and_publishes_one_port(self):
        update = (ROOT / "update.sh").read_text()
        self.assertIn("@sha256:[0-9a-f]{64}", update)
        self.assertIn("ssh-keygen -Y verify -f release-key ", update)
        self.assertRegex((ROOT / "release-key").read_text(), r'^release namespaces="open-mcp-release" ssh-ed25519 [A-Za-z0-9+/=]+\n$')
        compose = (ROOT / "compose.yaml").read_text()
        self.assertEqual(re.findall(r'- "([0-9.:]+)"$', compose, re.M)[1:], ["443:443"])
        # Both have a fixed address: with only one fixed, the other can take it first and the start fails.
        self.assertEqual([int(n) for n in re.findall(r"ipv4_address: .*\.(\d+)$", compose, re.M)], [3, 2])
        port = re.search(r'"127\.0\.0\.1:(\d+):8000"', compose).group(1)
        self.assertIn(f"\nPORT={port}\n", update)

    def test_the_key_of_the_readme_is_the_key_updates_are_checked_with(self):
        key = (ROOT / "release-key").read_text().split(" ", 2)[2].strip()
        self.assertIn(f"`{key}`", (ROOT / "README.md").read_text())

    def test_everything_the_image_installs_is_locked_by_hash(self):
        installs = re.findall(r"pip install ([^&\n]+)", (ROOT / "Dockerfile").read_text())
        self.assertEqual(len(installs), 3)
        for options in installs:
            self.assertRegex(options, r"--require-hashes --no-deps -r \w+\.lock|--no-deps --no-build-isolation \.")
        self.assertRegex((ROOT / "build.lock").read_text(), r"\nsetuptools==[0-9.]+ --hash=sha256:[0-9a-f]{64}\n$")

    def test_base_images_are_taken_by_digest(self):
        for name, start in (("Dockerfile", r"FROM (\S+)"), ("compose.yaml", r"image: (caddy\S*)")):
            found = re.findall(start, (ROOT / name).read_text())
            self.assertEqual(len(found), 1)
            self.assertRegex(found[0], r"@sha256:[0-9a-f]{64}$")

    def test_the_container_user_is_numeric_for_data_restore(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertRegex(dockerfile, r"(?m)^USER 10001:10001$")

    def test_assistant_steps_link_official_sources(self):
        guide = (ROOT / "docs" / "assistants.md").read_text()
        for words in ("Customize > Connectors", "Add custom MCP server", "Custom MCP Connector",
                      "support.claude.com", "help.openai.com", "docs.mistral.ai", "/mcp"):
            self.assertIn(words, guide)

    def test_readme_keeps_its_order_and_its_links_open(self):
        readme = (ROOT / "README.md").read_text()
        order = ["What your assistant can do", "Install it", "Use it", "Rather not run it yourself?", "Security", "Licence"]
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
        self.assertNotRegex((ROOT / "SECURITY_REVIEW.md").read_text(), r"@[A-Z]+@")


if __name__ == "__main__":
    unittest.main()
