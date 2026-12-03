"""CI-grade checks for the shipped n8n workflow JSON contract."""

import scripts.validate_workflow_contract as contract


def test_workflow_jsons_load_and_contract_holds():
    assert contract.validate() == 3
