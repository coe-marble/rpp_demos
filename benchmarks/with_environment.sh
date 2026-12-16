#!/usr/bin/env bash
# Apply one colcon prefix chain in a child shell so suites never inherit
# registrations or binary search paths from earlier setup steps.
set -eo pipefail
prefix_setup=$1
shift
if [[ -z "${VIRTUAL_ENV:-}" && -f /opt/rpp-venv/bin/activate ]]; then
    source /opt/rpp-venv/bin/activate
fi
if [[ -n "$prefix_setup" ]]; then
    source "$prefix_setup"
fi
exec "$@"
