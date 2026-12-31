"""Native problem cases used by the imported-contract and chart tests."""

from sregym.conductor.problems.apps.frappe.desk_and_queue_outage import FrappeDeskAndQueueOutage
from sregym.conductor.problems.apps.frappe.writes_and_queue_oom import FrappeWritesAndQueueOOM
from sregym.conductor.problems.apps.saleor.statement_timeout import SaleorCheckoutStatementTimeoutCanary
from sregym.conductor.problems.apps.slack_spine.lock_leaks import SlackDistractorVolumeSeqLock
from sregym.conductor.problems.apps.slack_spine.sequencer import SlackSplitSequencer

# In task order.
SCENARIO_PROBLEM_CLASSES = (
    FrappeDeskAndQueueOutage,
    FrappeWritesAndQueueOOM,
    SaleorCheckoutStatementTimeoutCanary,
    SlackSplitSequencer,
    SlackDistractorVolumeSeqLock,
)

SCENARIO_PROBLEMS = {cls.PROBLEM_ID: cls for cls in SCENARIO_PROBLEM_CLASSES}
