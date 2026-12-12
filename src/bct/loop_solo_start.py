"""The public handoff from solo source preparation to first-plan submission."""

from bct.loop_evidence import FILE_CONDITION_FIELDS, FILE_CONDITION_GUIDANCE, is_file_test_kind

SOLO_START_TEXT_FIELDS = ("work_id", "entry_context_id", "instruction_text", "direction_text", "overall_plan")

SOLO_START_GUIDANCE = (
    "In this same response call bct_loop_recipe with action=start_solo. "
    "Pass the returned work_id and entry_context_id. Supply three separate top-level text arguments: "
    "instruction_text is the verbatim original instruction (copy the returned instruction_text when present), "
    "direction_text is your own concise statement of the requested work and its checks, "
    "and overall_plan is your sequence of work through verification. "
    "To save the first plan in this call, put both completion_conditions and initial_plan inside plan. "
    "Key plan.completion_conditions by requirement ID. " + FILE_CONDITION_GUIDANCE +
    "Give plan.initial_plan a plan_id, active_stage_id and nonempty stages. Each stage needs id, "
    "depends_on (earlier stage IDs; use [] for the first), goal, work, deliverable, acceptance and "
    "requirements (matching condition IDs). Cover every requirement and activate a stage with no prerequisites. "
    "Omit topology IDs. Confirm the returned first-plan revision and WATCHING before doing the work."
)


def _absent(value):
    return value is None or isinstance(value, str) and not value.strip()


def _missing_keys(obj, keys, prefix=""):
    return {prefix + name for name in keys if _absent(obj.get(name))}


def missing_solo_start_fields(arguments):
    """Return only protocol names. Never copy a caller's map key, stage ID or value."""
    missing = _missing_keys(arguments, SOLO_START_TEXT_FIELDS)
    plan = arguments.get("plan") or {}
    conditions = plan.get("completion_conditions")
    path = "plan.completion_conditions"
    if conditions is None and arguments.get("completion_conditions"):
        conditions, path = arguments["completion_conditions"], "completion_conditions"
    if _absent(conditions) or conditions == {}:
        missing.add(path)
    elif isinstance(conditions, dict):
        for condition in conditions.values():
            if isinstance(condition, dict):
                fields = (FILE_CONDITION_FIELDS if is_file_test_kind(condition.get("test_kind"))
                          else ("description", "test_target", "source_head"))
                missing.update(_missing_keys(condition, fields, path + ".*."))
            elif _absent(condition):
                missing.add(path + ".*")

    initial = plan.get("initial_plan")
    path = "plan.initial_plan"
    if _absent(initial):
        missing.add(path)
    elif isinstance(initial, dict):
        missing.update(_missing_keys(initial, ("plan_id", "active_stage_id"), path + "."))
        stages = initial.get("stages")
        if _absent(stages) or stages == []:
            missing.add(path + ".stages")
        elif isinstance(stages, list):
            for stage in stages:
                if isinstance(stage, dict):
                    prefix = path + ".stages[]."
                    missing.update(_missing_keys(stage, ("id", "depends_on", "goal", "work", "deliverable",
                                                         "acceptance", "requirements"), prefix))
                    if stage.get("requirements") == []:
                        missing.add(prefix + "requirements")
                elif _absent(stage):
                    missing.add(path + ".stages[]")
    return sorted(missing)
