"""Generate a unique token and its hash locally; never commit the output."""
import hashlib
import secrets

token = secrets.token_urlsafe(32)
print("OPHELIA_DB_TOKEN=" + token)
print("SHA256=" + hashlib.sha256(token.encode("utf-8")).hexdigest())
