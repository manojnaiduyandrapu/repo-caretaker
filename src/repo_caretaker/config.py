"""Settings, read from the environment once at startup."""

import os
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal


@dataclass(frozen=True)
class Settings:
    database_url: str = "postgresql://caretaker:caretaker@localhost:5544/caretaker"
    webhook_secret: str = ""
    admin_token: str = ""
    allowed_repos: frozenset[str] = frozenset()
    # An issue in the owner's repo where the agent leaves notes for them. 0 turns notes off.
    control_issue: int = 0
    model: str = "claude-sonnet-5-6"
    input_usd_per_mtok: Decimal = Decimal("2")
    output_usd_per_mtok: Decimal = Decimal("10")
    max_usd_per_issue: Decimal = Decimal("0.50")
    follow_up_after: timedelta = timedelta(days=7)
    lease_seconds: float = 120
    # Renewed before every step, so it only has to outlast one model call or test run.
    investigation_lease_seconds: float = 300
    max_attempts: int = 5

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        d = cls()
        return cls(
            database_url=env.get("DATABASE_URL", d.database_url),
            webhook_secret=env.get("GITHUB_WEBHOOK_SECRET", ""),
            admin_token=env.get("CARETAKER_ADMIN_TOKEN", ""),
            allowed_repos=frozenset(
                r.strip().lower() for r in env.get("ALLOWED_REPOS", "").split(",") if r.strip()
            ),
            control_issue=int(env.get("CONTROL_ISSUE") or 0),
            model=env.get("CARETAKER_MODEL") or d.model,
            input_usd_per_mtok=Decimal(env.get("INPUT_USD_PER_MTOK") or d.input_usd_per_mtok),
            output_usd_per_mtok=Decimal(env.get("OUTPUT_USD_PER_MTOK") or d.output_usd_per_mtok),
            max_usd_per_issue=Decimal(env.get("MAX_USD_PER_ISSUE") or d.max_usd_per_issue),
            follow_up_after=timedelta(days=float(env.get("FOLLOW_UP_DAYS") or 7)),
            lease_seconds=float(env.get("LEASE_SECONDS") or d.lease_seconds),
        )
