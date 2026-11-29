#!/bin/sh
# Lightsail prepends an sh initialization script, so explicitly enter Bash.
exec /bin/bash <<'FIELDNOTE_BOOTSTRAP'
__BOOTSTRAP_SCRIPT__
FIELDNOTE_BOOTSTRAP
