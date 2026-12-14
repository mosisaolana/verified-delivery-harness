"""Check the harness's GitHub App setup without creating anything.

    python scripts/check_github_app.py      (reads .env)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from harness.server import load_dotenv  # noqa: E402

load_dotenv()
from harness.publish import GitHubApp  # noqa: E402

app = GitHubApp.from_env()
if not app:
    sys.exit("Missing HARNESS_GH_APP_ID, HARNESS_GH_APP_KEY_FILE (file must exist) or HARNESS_GH_ORG in .env")
tok = app.token()
print(f"OK: installation token minted for org {app.org} (token not shown).")
import httpx  # noqa: E402
r = httpx.get(f"https://api.github.com/installation/repositories", headers={"Authorization": f"Bearer {tok}"})
print("Repositories visible to the app:", [x["full_name"] for x in r.json().get("repositories", [])])
