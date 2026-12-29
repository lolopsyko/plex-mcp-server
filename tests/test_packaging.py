import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent


class PackagingTests(unittest.TestCase):
    def test_lock_file_matches_the_declared_dependencies(self):
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        declared = re.findall(r'"([\w-]+)==([\w.]+)"', project.split("dependencies = [")[1].split("]")[0])
        locked = {name.lower(): version for name, version in re.findall(
            r"^([\w.-]+)==([\w.]+)", (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.M)}
        self.assertGreater(len(declared), 5)
        for name, version in declared:
            self.assertEqual(locked.get(name.lower()), version, f"Regenerate requirements.txt: {name}")

    def test_compose_builds_the_image_from_this_checkout(self):
        for name in ("docker-compose.yml", "nas/docker-compose.yml"):
            compose = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("build: .", compose)
            self.assertNotIn("image: ghcr.io", compose)

    def test_env_file_is_read_from_the_current_directory_once_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            installed, current = Path(directory, "installed"), Path(directory, "current")
            shutil.copytree(ROOT / "modules", installed / "modules")
            shutil.copy(ROOT / "plex_mcp_server.py", installed)
            current.mkdir()
            (current / ".env").write_text("PLEX_URL=http://from-cwd\n", encoding="utf-8")
            script = Path(directory, "run.py")
            script.write_text(f"import sys, os\nsys.path.insert(0, {str(installed)!r})\n"
                              "import plex_mcp_server\nprint(os.environ.get('PLEX_URL'))\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k not in ("PLEX_URL", "PYTHONPATH")}
            env["HOME"] = env["USERPROFILE"] = directory
            output = subprocess.run([sys.executable, str(script)], cwd=current, env=env, text=True,
                                    capture_output=True, check=True, timeout=60).stdout
            self.assertEqual(output.strip(), "http://from-cwd")

    def test_workflows_pin_actions_to_commits(self):
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            for action in re.findall(r"uses: (\S+)", workflow.read_text(encoding="utf-8")):
                if not action.startswith("./"):
                    self.assertRegex(action, r"@[0-9a-f]{40}$", workflow.name)


if __name__ == "__main__":
    unittest.main()
