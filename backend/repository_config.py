# author: Ole Schuett

import re
from dataclasses import dataclass
from typing import List


# ======================================================================================
@dataclass
class RepositoryConfig:
    name: str
    targets_config: str
    required_checks: List[str]

    def supports_branch(self, branch: str) -> bool:
        return branch == "master" or (
            self.name == "cp2k"
            and re.fullmatch(r"support/[0-9]{4}\.[0-9]+", branch) is not None
        )


# ======================================================================================

REPOSITORY_CONFIGS: List[RepositoryConfig] = [
    RepositoryConfig(
        name="cp2k",
        targets_config="/tools/docker/cp2k-ci.conf",
        required_checks=["precommit", "misc", "pdbg", "conventions"],
    ),
    RepositoryConfig(
        name="cp2k-website",
        targets_config="/cp2k-ci.conf",
        required_checks=["build"],
    ),
]


# ======================================================================================
def get_repository_config_by_name(name: str) -> RepositoryConfig:
    matches = [r for r in REPOSITORY_CONFIGS if r.name == name]
    assert len(matches) == 1
    return matches[0]


# EOF
