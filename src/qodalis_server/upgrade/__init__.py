"""What a 3.1.0 server does at its first start after the upgrade from 3.0.0 (the ``qcli`` -> ``qd`` rename): refuse an old configuration, move the data
folder, rename the tables and keys, reinstall the official plugins installed at run time.  Every step is idempotent."""

from .old_variables import OLD_VARIABLES, OLD_VARIABLE_PREFIXES, old_variables
from .qd_upgrade import (
    QdUpgradeRefused,
    move_data_folder,
    pre_start_upgrade,
    refuse_old_configuration,
    reinstall_official_plugins,
)

__all__ = [
    "OLD_VARIABLES",
    "OLD_VARIABLE_PREFIXES",
    "QdUpgradeRefused",
    "move_data_folder",
    "old_variables",
    "pre_start_upgrade",
    "refuse_old_configuration",
    "reinstall_official_plugins",
]
