# -----------------------------------------------------------------------------
# Predbat Home Battery System
# Copyright Trefor Southwell 2026 - All Rights Reserved
# This application maybe used for personal use only and not for commercial use
# -----------------------------------------------------------------------------
# fmt off
# pylint: disable=consider-using-f-string
# pylint: disable=line-too-long
# pylint: disable=attribute-defined-outside-init

"""Structural tests for the plan page's stale-data warning in get_plan_renderer_js().

Each view (Plan, History, Yesterday without Predbat) is republished on its own cadence, so the warning must be judged
against the data the current view shows and the refresh interval that data carries, and must clear when the view has
no data. Execute the production functions with a small DOM/fetch harness so this checks behavior rather than spelling.
"""

import json
import subprocess

from web_helper import get_plan_renderer_js


def function_source(renderer_js, signature):
    """Return one renderer function, including its body."""
    start = renderer_js.index(signature)
    function_end = len(renderer_js)
    for next_function in ("\n    function ", "\n    async function "):
        candidate = renderer_js.find(next_function, start + len(signature))
        if candidate >= 0:
            function_end = min(function_end, candidate)
    return renderer_js[start:function_end].rstrip()


def test_plan_staleness_js(my_predbat):
    """The warning follows the selected dataset, its refresh cadence and the no-data state."""
    print("**** Testing the plan page stale-data warning JS ****")
    renderer_js = get_plan_renderer_js()
    production_functions = "\n".join(
        function_source(renderer_js, signature)
        for signature in (
            "function currentViewData()",
            "function checkStaleness(data)",
            "function refreshPlan()",
            "async function fetchAndRenderPlan()",
        )
    )
    script = (
        """
        let currentView = 'plan';
        let historyDay = null;
        let newestDataTimestamp = null;
        const warning = {style: {display: 'block'}, textContent: ''};
        const error = {style: {display: 'block'}, textContent: ''};
        const container = {innerHTML: ''};
        const window = {historyDayData: {}};
        const document = {getElementById: id => ({
            staleWarning: warning, planError: error, planContainer: container,
        })[id] || null};
        const fetch = async () => ({ok: true, json: async () => ({unchanged: true})});
        const renderBillingSummary = () => '';
        const renderPlanTable = () => '<table></table>';
        const getSelectedTimeOverrides = () => ({});
        const setSelectedTimeOverrides = () => {};
        const updateTableColors = () => {};
        const adjustResponsiveSizes = () => {};
        const minutesAgo = minutes => new Date(Date.now() - minutes * 60000).toISOString();
    """
        + production_functions
        + """
        (async () => {
            currentView = 'yesterday';
            window.planData = {timestamp: minutesAgo(120), refresh_minutes: 5};
            window.yesterdayData = {timestamp: minutesAgo(10), refresh_minutes: 30};
            await fetchAndRenderPlan();
            const unchangedUsesCurrentView = warning.style.display === 'none';

            window.yesterdayData = {timestamp: minutesAgo(61), refresh_minutes: 30};
            await fetchAndRenderPlan();
            const cadenceWarning = {display: warning.style.display, text: warning.textContent};

            historyDay = '2026-12-10';
            window.historyDayData[historyDay] = {timestamp: minutesAgo(1500), refresh_minutes: 1440};
            refreshPlan();
            const olderHistoryWarning = {display: warning.style.display, text: warning.textContent};

            historyDay = '2026-12-09';
            refreshPlan();
            const noDataClearsWarning = warning.style.display === 'none';

            currentView = 'plan';
            historyDay = null;
            window.planData = {timestamp: minutesAgo(16), refresh_minutes: 5};
            refreshPlan();
            const minimumThresholdWarning = {display: warning.style.display, text: warning.textContent};

            console.log(JSON.stringify({
                unchangedUsesCurrentView, cadenceWarning, olderHistoryWarning,
                noDataClearsWarning, minimumThresholdWarning,
            }));
        })();
    """
    )
    result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=20)
    actual = json.loads(result.stdout)
    assert actual["unchangedUsesCurrentView"] is True
    assert actual["cadenceWarning"]["display"] == "block"
    assert "over 35 minutes" in actual["cadenceWarning"]["text"]
    assert actual["olderHistoryWarning"]["display"] == "block"
    assert "over 24 hours" in actual["olderHistoryWarning"]["text"]
    assert actual["noDataClearsWarning"] is True
    assert actual["minimumThresholdWarning"]["display"] == "block"
    assert "over 15 minutes" in actual["minimumThresholdWarning"]["text"]
