#!/bin/sh
set -eu
# Fail before workflow import, publication or worker startup on unsafe retention.
node /commerceops-scripts/n8n-retention.cjs
node /commerceops-scripts/n8n-workflows.cjs
exec n8n start
