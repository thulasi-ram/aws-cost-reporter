import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Never let a test reach a real account.
os.environ.update(
    AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
    AWS_SESSION_TOKEN="test", AWS_DEFAULT_REGION="ap-south-1",
)
for name in ("AWS_PROFILE", "AWS_CREDENTIAL_EXPIRATION", "AWS_VAULT"):
    os.environ.pop(name, None)
