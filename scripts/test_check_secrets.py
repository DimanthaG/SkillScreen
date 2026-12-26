import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
CHECK = SCRIPTS / "check_secrets.py"


def run(root):
    return subprocess.run([sys.executable, str(CHECK), str(root)], capture_output=True, text=True, timeout=60)


class CheckSecretsTest(unittest.TestCase):
    def check(self, files):
        with tempfile.TemporaryDirectory() as root:
            for name, text in files.items():
                Path(root, name).write_text(text)
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "-C", root, "add", "-A"], check=True)
            return run(root)

    def test_catches_synthetic_secrets_without_printing_them(self):
        # Assembled at runtime so this file does not trip the check itself
        password, signature, key = "Hunter" + "2abc9", "Ab1%2F" * 8, "0f" * 5 + "msh" + "a1" * 8 + "jsn" + "0c" * 6
        jwt_secret = "s3cr" + "3t-value"
        result = self.check({
            "settings.py": f'URL = "postgresql://admin:{password}@db.internal/app"\n'
                           f'SAS = "sv=2024&sig={signature}"\n'
                           f'SECRET_KEY = os.getenv("SECRET_KEY", "{jwt_secret}")\n',
            "docker-compose.yml": f"      - JUDGE0_RAPIDAPI_KEY={key}\n"
                                  f"      - SECRET_KEY=${{SECRET_KEY:-{jwt_secret}}}\n",
        })
        self.assertEqual(result.returncode, 1, result.stdout)
        for where in ("settings.py:1:", "settings.py:2:", "settings.py:3:", "docker-compose.yml:1:", "docker-compose.yml:2:"):
            self.assertIn(where, result.stdout)
        for value in (password, signature, key, jwt_secret):
            self.assertNotIn(value, result.stdout)

    def test_allows_placeholders_and_env_references(self):
        result = self.check({
            "docker-compose.yml": "      - SECRET_KEY=${SECRET_KEY:?set it}\n"
                                  "      - DATABASE_URL=postgresql://app:${DB_PASSWORD}@db/app\n",
            ".env.example": "SECRET_KEY=your-secret-key-here\n"
                            "DATABASE_URL=postgresql://user:password@localhost/app\n",
            "app.py": 'API_KEY = os.getenv("API_KEY")\n',
        })
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_repository_is_clean(self):
        result = run(SCRIPTS.parent)
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
