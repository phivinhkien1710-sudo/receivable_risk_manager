import frappe

from receivable_risk_manager.services.ai_agent import generate_ai_drafts_for_proposed_actions
from receivable_risk_manager.services.customer_aggregation import recalculate_receivables_customers
from receivable_risk_manager.services.customer_risk import recalculate_all_customer_risks
from receivable_risk_manager.services.follow_up import run_follow_up_check
from receivable_risk_manager.services.invoice_risk import recalculate_all_invoice_risk_assessments


LOGGER_NAME = "receivable_risk_manager"


def run_full_recalculation():
	"""Run the full receivables risk recalculation pipeline.

	This function is safe to run manually with bench execute. It runs each major
	step in order and stops if one step raises an exception, because downstream
	steps depend on the earlier results being fresh.

	Deliberately scoring-only: proposing collection actions from assessments now
	happens in an AI Review Run, which a human starts against one import batch
	(see services/ai_review.py). Nothing that decides what to do about a customer
	fires unattended on a schedule any more — the one exception is
	follow_up_check, which escalates already-approved actions that went stale and
	is fully deterministic. services/collection_actions.py's
	generate_collection_actions() stays importable as a rules-only fallback for
	when the Claude CLI is unavailable.
	"""

	logger = frappe.logger(LOGGER_NAME)
	logger.info("Starting full receivables risk recalculation")

	summary = {
		"status": "running",
		"has_errors": False,
		"customer_aggregation": None,
		"customer_risk_scoring": None,
		"invoice_risk_assessment": None,
		"follow_up_check": None,
		"ai_draft_generation": None,
	}

	try:
		summary["customer_aggregation"] = _run_pipeline_step(
			logger=logger,
			step_key="customer_aggregation",
			step_label="Customer aggregation",
			function=recalculate_receivables_customers,
		)
		summary["has_errors"] = summary["has_errors"] or summary["customer_aggregation"]["has_errors"]

		summary["customer_risk_scoring"] = _run_pipeline_step(
			logger=logger,
			step_key="customer_risk_scoring",
			step_label="Customer risk scoring",
			function=recalculate_all_customer_risks,
		)
		summary["has_errors"] = summary["has_errors"] or summary["customer_risk_scoring"]["has_errors"]

		summary["invoice_risk_assessment"] = _run_pipeline_step(
			logger=logger,
			step_key="invoice_risk_assessment",
			step_label="Invoice risk assessment",
			function=recalculate_all_invoice_risk_assessments,
		)
		summary["has_errors"] = summary["has_errors"] or summary["invoice_risk_assessment"]["has_errors"]

		summary["follow_up_check"] = _run_pipeline_step(
			logger=logger,
			step_key="follow_up_check",
			step_label="Follow-up check",
			function=run_follow_up_check,
		)
		summary["has_errors"] = summary["has_errors"] or summary["follow_up_check"]["has_errors"]

		summary["ai_draft_generation"] = _run_pipeline_step(
			logger=logger,
			step_key="ai_draft_generation",
			step_label="AI draft generation",
			function=generate_ai_drafts_for_proposed_actions,
		)
		summary["has_errors"] = summary["has_errors"] or summary["ai_draft_generation"]["has_errors"]

	except Exception as exc:
		summary["status"] = "failed"
		summary["failed_step"] = _get_failed_step(summary)
		summary["error"] = str(exc)

		logger.error(
			"Full receivables risk recalculation failed at step: %s",
			summary["failed_step"],
		)
		frappe.log_error(
			title="Full receivables risk recalculation failed",
			message=frappe.get_traceback(),
		)
		return summary

	if summary["has_errors"]:
		summary["status"] = "completed_with_errors"
		logger.warning("Completed full receivables risk recalculation with row-level errors")
	else:
		summary["status"] = "success"
		logger.info("Completed full receivables risk recalculation successfully")

	return summary


def daily_recalculate_receivables_risk():
	"""Scheduler entrypoint for daily receivables risk recalculation."""

	logger = frappe.logger(LOGGER_NAME)
	logger.info("Starting daily receivables risk recalculation")

	result = run_full_recalculation()

	if result.get("status") == "success":
		logger.info("Completed daily receivables risk recalculation")
	elif result.get("status") == "completed_with_errors":
		logger.warning("Daily receivables risk recalculation completed with row-level errors")
	else:
		logger.error("Daily receivables risk recalculation failed")

	return result


def _run_pipeline_step(logger, step_key, step_label, function):
	logger.info("Starting step: %s", step_label)

	try:
		result = function()
	except Exception:
		logger.error("Step failed: %s", step_label)
		frappe.log_error(
			title=f"Receivables risk pipeline step failed: {step_label}",
			message=frappe.get_traceback(),
		)
		raise

	has_errors = _result_has_errors(result)
	if has_errors:
		logger.warning("Completed step with row-level errors: %s", step_label)
	else:
		logger.info("Completed step: %s", step_label)

	return {
		"step": step_key,
		"label": step_label,
		"result": result,
		"has_errors": has_errors,
	}


def _result_has_errors(result):
	"""Return True if a service result contains row-level errors or failures."""

	if not isinstance(result, dict):
		return False

	error_count_fields = (
		"customers_failed",
		"failed",
		"invoices_failed",
		"actions_failed",
	)

	for fieldname in error_count_fields:
		if _safe_int(result.get(fieldname)) > 0:
			return True

	errors = result.get("errors")
	if isinstance(errors, list | tuple | dict | set) and len(errors) > 0:
		return True
	if isinstance(errors, str) and errors.strip():
		return True

	for value in result.values():
		if isinstance(value, dict) and _result_has_errors(value):
			return True

	return False


def _safe_int(value):
	if value in (None, ""):
		return 0

	try:
		return int(value)
	except (TypeError, ValueError):
		return 0


def _get_failed_step(summary):
	for step_key in (
		"customer_aggregation",
		"customer_risk_scoring",
		"invoice_risk_assessment",
		"follow_up_check",
		"ai_draft_generation",
	):
		if summary.get(step_key) is None:
			return step_key

	return "unknown"


def hourly_reconcile_import_jobs():
	"""Scheduler entrypoint. See services.import_jobs.reconcile_stuck_import_jobs."""

	from receivable_risk_manager.services.import_jobs import reconcile_stuck_import_jobs

	logger = frappe.logger(LOGGER_NAME)
	result = reconcile_stuck_import_jobs()

	if result["jobs_failed"]:
		logger.warning(
			"Reconciliation failed %s stuck import job(s) with no live queue entry",
			result["jobs_failed"],
		)

	return result
