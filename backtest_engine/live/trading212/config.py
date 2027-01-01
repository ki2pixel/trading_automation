import os
from typing import Optional


class Trading212FailsafeError(ValueError):
    """Raised when Trading 212 failsafe validation must stop the process immediately.

    Subclasses ValueError for backwards compatibility but is always re-raised
    explicitly before generic ValueError handlers in startup paths.
    """


def resolve_t212_env(
    explicit_env: Optional[str] = None,
    *,
    enforce_ingestor_match: bool = False,
) -> str:
    """Resolve and validate the Trading 212 environment.

    ``T212_ENV`` is the canonical variable. At process startup, the legacy
    ``T212_INGESTOR_ENV`` is accepted only when it matches ``T212_ENV``; any
    divergence aborts startup instead of silently routing to the wrong broker.
    """
    raw_env = explicit_env if explicit_env is not None else os.getenv("T212_ENV", "demo")
    env = str(raw_env).strip().lower()
    if env not in {"demo", "live"}:
        raise Trading212FailsafeError(
            f"[Failsafe] CRITICAL: invalid Trading 212 environment {raw_env!r}; expected 'demo' or 'live'."
        )

    if explicit_env is None and enforce_ingestor_match:
        raw_ingestor_env = os.getenv("T212_INGESTOR_ENV")
        if raw_ingestor_env is not None and raw_ingestor_env.strip() != "":
            ingestor_env = raw_ingestor_env.strip().lower()
            if ingestor_env not in {"demo", "live"}:
                raise Trading212FailsafeError(
                    f"[Failsafe] CRITICAL: invalid T212_INGESTOR_ENV {raw_ingestor_env!r}; expected 'demo' or 'live'."
                )
            if ingestor_env != env:
                raise Trading212FailsafeError(
                    "[Failsafe] CRITICAL: T212_INGESTOR_ENV and T212_ENV diverge "
                    f"({ingestor_env!r} != {env!r}); refusing divergent broker environments."
                )
    return env


def ensure_t212_startup_safe(require_credentials: bool = False) -> str:
    """Validate T212 environment and failsafe hashes when credentials are configured."""
    env = resolve_t212_env(enforce_ingestor_match=True)
    credential_vars = (
        "T212_API_KEY_ID",
        "T212_API_SECRET",
        "T212_API_KEY",
        "T212_LIVE_API_KEY_ID",
        "T212_LIVE_API_SECRET",
        "T212_DEMO_API_KEY_ID",
        "T212_DEMO_API_SECRET",
    )
    has_credentials = any(os.getenv(name) for name in credential_vars)
    if has_credentials or require_credentials:
        Trading212Config(env=env).validate()
    return env


class Trading212Config:
    """Configuration loader for the Trading 212 API integration."""

    def __init__(self, dotenv_path: str = None, env: str = None):
        if dotenv_path is None:
            # Try to load using python-dotenv if available
            try:
                from dotenv import load_dotenv
                load_dotenv()
            except ImportError:
                pass
            if os.path.exists(".env"):
                self.dotenv_path = ".env"
            else:
                project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
                self.dotenv_path = os.path.join(project_root, ".env")
        else:
            self.dotenv_path = dotenv_path

        self._load_dotenv()

        self.env = resolve_t212_env(env, enforce_ingestor_match=env is None)

        if self.env == "live":
            self.api_key_id = os.getenv("T212_LIVE_API_KEY_ID") or os.getenv("T212_API_KEY_ID")
            self.api_secret = os.getenv("T212_LIVE_API_SECRET") or os.getenv("T212_API_SECRET")
            self.base_url = "https://live.trading212.com"
        else:
            self.api_key_id = os.getenv("T212_DEMO_API_KEY_ID") or os.getenv("T212_API_KEY_ID")
            self.api_secret = os.getenv("T212_DEMO_API_SECRET") or os.getenv("T212_API_SECRET")
            self.base_url = "https://demo.trading212.com"

        # Try fallbacks for single account keys if any
        if not self.api_key_id:
            self.api_key_id = os.getenv("T212_API_KEY")

    def _load_dotenv(self) -> None:
        """Helper to read .env file and set environment variables if not already set."""
        if os.path.exists(self.dotenv_path):
            with open(self.dotenv_path, "r") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip()
                        if k not in os.environ:
                            os.environ[k] = v

    def validate(self) -> None:
        """Validates that credentials are set."""
        if not self.api_key_id or not self.api_secret:
            raise ValueError(
                "Missing Trading 212 credentials. Ensure T212_API_KEY_ID and "
                "T212_API_SECRET are set in environment or .env file."
            )

        # Failsafe check to prevent environment mismatch
        import hashlib
        # Hash api_secret if configured, else api_key_id
        key_to_hash = self.api_secret or self.api_key_id
        key_hash = hashlib.sha256(key_to_hash.encode("utf-8")).hexdigest()
        expected_live_hash = os.getenv("EXPECTED_T212_LIVE_KEY_HASH")
        expected_demo_hash = os.getenv("EXPECTED_T212_DEMO_KEY_HASH")

        if self.env == "live":
            if not expected_live_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: EXPECTED_T212_LIVE_KEY_HASH is not set in a Live environment! This is strictly forbidden.")
            if expected_demo_hash and key_hash == expected_demo_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: Trading 212 Demo API key/secret detected in Live environment! Shutting down immediately.")
            if key_hash != expected_live_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: Trading 212 API key/secret does not match EXPECTED_T212_LIVE_KEY_HASH in Live environment! Shutting down immediately.")
        else:
            if not expected_demo_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: EXPECTED_T212_DEMO_KEY_HASH is not set in a Demo/Testnet environment! This is strictly forbidden.")
            if expected_live_hash and key_hash == expected_live_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: Trading 212 Live API key/secret detected in Demo/Testnet environment! Shutting down immediately.")
            if key_hash != expected_demo_hash:
                raise Trading212FailsafeError("[Failsafe] CRITICAL: Trading 212 API key/secret does not match EXPECTED_T212_DEMO_KEY_HASH in Demo/Testnet environment! Shutting down immediately.")
