import tempfile
import unittest
from pathlib import Path

from check_repository import problems


class Problems(unittest.TestCase):
    def check(self, files):
        with tempfile.TemporaryDirectory() as root:
            for name, text in files.items():
                path = Path(root, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, "utf-8")
            return list(problems(root, list(files)))

    def test_good_files(self):
        self.assertEqual([], self.check({
            "README.md": "[here](docs/a.md#part) [there](https://example.com)\n```\n[x](nowhere)\n```\n", "docs/a.md": "",
            "a.json": "{}", ".env.example": ""}))

    def test_problems(self):
        for name, text in {".env": "", "a/.env.production": "", "a.pfx": "", "main.local.json": "", "a.json": "{",
                           "a.md": "[x](gone.md)", "b.md": '<img src="gone.svg">'}.items():
            self.assertEqual(1, len(self.check({name: text})), name)


if __name__ == "__main__":
    unittest.main()
