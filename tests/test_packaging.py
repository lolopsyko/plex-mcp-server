import re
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

    def test_workflows_pin_actions_to_commits(self):
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            for action in re.findall(r"uses: (\S+)", workflow.read_text(encoding="utf-8")):
                if not action.startswith("./"):
                    self.assertRegex(action, r"@[0-9a-f]{40}$", workflow.name)


if __name__ == "__main__":
    unittest.main()
