"""channels.yaml: who is who across platforms (identities), for the relay's commands and the Mandate;
and the watchdog's settings (myorch/watchdog.py)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator


class ChannelsConfig(BaseModel):
    identities: dict[str, dict[str, str]] = Field(default_factory=dict)  # person -> {channel: account}
    watchdog: dict = Field(default_factory=dict)  # settings for myorch/watchdog.py (WatchdogConfig); empty: defaults

    @model_validator(mode="after")
    def _accounts_are_unambiguous(self) -> ChannelsConfig:
        """An account names one person, and is not another person's name: else sign-in (channels/auth.py)
        and deciders (RunState.deciders) could mistake one person for another."""
        owner: dict[tuple[str, str], str] = {}
        people = {p.lower(): p for p in self.identities}
        for person, accounts in self.identities.items():
            for channel, account in (accounts or {}).items():
                a = str(account or "").lower()
                if not a:
                    continue
                if a in people and people[a] != person:
                    raise ValueError(f"channels.yaml: {person}'s {channel} account {account!r} is the name of another person ({people[a]})")
                if (channel, a) in owner and owner[(channel, a)] != person:
                    raise ValueError(f"channels.yaml: {channel} account {account!r} belongs to both {owner[(channel, a)]} and {person}")
                owner[(channel, a)] = person
        # A former name (renamed person) stands for one person on every channel: it may be no one else's account.
        for (channel, a), person in owner.items():
            if channel == "former":
                if not re.match(r"^[a-z0-9][a-z0-9._-]{0,39}$", a):
                    raise ValueError(f"channels.yaml: {person}'s former name {a!r} is not a valid name")
                other = next((p for (c, x), p in owner.items() if x == a and p != person), None)
                if other:
                    raise ValueError(f"channels.yaml: {person}'s former name {a!r} is an account of {other}")
        return self

    def person(self, channel: str, account: str) -> str:
        """The person behind a channel account (falls back to the account itself)."""
        for person, accounts in self.identities.items():
            if accounts.get(channel, "").lower() == account.lower():
                return person
        return account

    def resolve(self, name: str) -> str:
        """The person a name stands for: the person of that name, or the one whose `former:` it is (a
        renamed person: runs, schedules and the CLI's --as keep the old name). Else the name itself."""
        if name in self.identities:
            return name
        for person, accounts in self.identities.items():
            if name and (accounts or {}).get("former", "").lower() == name.lower():
                return person
        return name

    def aliases(self, person: str) -> list[str]:
        """Every account of a person, for the Mandate (approvals from any of them count as theirs)."""
        return sorted({a for a in self.identities.get(person, {}).values() if a and a != person})


def load_config(path: Path) -> ChannelsConfig:
    raw = (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}
    return ChannelsConfig(identities=raw.get("identities") or {}, watchdog=raw.get("watchdog") or {})
