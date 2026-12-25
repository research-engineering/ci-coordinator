"""Deployment admission of the GitHub repositories that provider traffic may name."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RepositoryAdmission:
    """Admit one exact ``(installation id, repository id)`` scope or every repository of an owner.

    Callers pass only identities that GitHub proved. A workflow identity token proves the
    repository and its owner account, but not the installation that the caller names, so an
    installation alone never admits a repository.
    """

    scopes: frozenset[tuple[int, int]]
    owner_ids: frozenset[int]

    def admits(self, *, installation_id: int, repository_id: int, owner_id: int | None) -> bool:
        return (installation_id, repository_id) in self.scopes or owner_id in self.owner_ids
