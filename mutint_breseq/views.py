"""The launcher page, the launch endpoint, and serving what a run left behind.

Shaped like every other page in the suite: function-based views, permission checked inline,
hand-written Bootstrap posting to a `@require_POST` JSON endpoint through `mutintPostJson`. No
Django ``Form`` classes -- there are two fields and a file drop.
"""

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile

from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.utils import timezone
from django.views.decorators.http import require_POST

import mutint_sample.views.common
from mutint_curate.models import MutationEdit
from mutint_common import preferences, read_step_registry, store, tools
from mutint_common.fileserve import serve_file
from mutint_common.read_step_registry import STAGE_TRANSFORM
from mutint_common.util import get_user_context
from mutint_experiment import paths as paths_module
from mutint_experiment.models import Experiment
from mutint_experiment.permissions import (
    can_edit_experiment,
    can_view_project,
    experiment_lock_refusal,
)
from mutint_common.tools import ToolMissing
from mutint_import import metadata
from mutint_import import (accessions, reference_roles, reference_store, sample_names,
                            sra, sra_fetch, staging)
from mutint_jobs import jobs as jobs_api
from mutint_jobs import processes
from mutint_import.upload_session import UploadError

from mutint_breseq import evidence as evidence_module
from mutint_breseq import read_names, runner, storage, tasks
from mutint_breseq.models import (
    COMPONENT,
    KIND_ANALYSIS,
    KIND_CHECK,
    STATUS_QUEUED,
    STATUS_RUNNING,
    BreseqRun,
    Evidence,
)

logger = logging.getLogger("mutint_breseq.views")

# What a sample may be called. Deliberately narrow, and it is doing two jobs at once: this
# string becomes a **directory name** under the store, and it is what
# `mutint_import.sample_names.parse_sample_identity` reads the ALE, flask and isolate out of.
# Both shapes that parser understands -- `3-30000-1-1` and `Ara-2_500gen_763A` -- fit inside
# it, and nothing with a separator or a leading dot does.
#
# **A space is allowed**, matching `sample_names._NAME_PART`, which stopped forbidding one for
# the reason recorded there: the parser, the columns and the sample editor never did. A space
# in a directory name is harmless here because `runner.build_argv` produces a list and nothing
# reaches a shell. A *trailing* space would not be harmless -- it is invisible and some
# filesystems drop it -- so the name is stripped before it is matched, and the anchor refuses a
# leading one.
SAMPLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+ -]{0,99}$")

MAX_ARGUMENTS_CHARS = 2000

#: How the form said what the samples are called: Single sample (`parts`, a coordinate the
#: server composes) or Multiple samples (`read_names`, derived per read file set, or taken
#: from a metadata.csv). A third, `name` -- the name typed whole and stored verbatim -- went:
#: it was the composed name's preview made editable, and a stored preference naming it is
#: answered with a 400 here and normalised to `parts` by the page.
#:
#: `MODE_PARTS` is the default because it is the contract every existing caller posts.
MODE_PARTS = "parts"
MODE_READ_NAMES = "read_names"
INPUT_MODES = (MODE_PARTS, MODE_READ_NAMES)


#: Which way in this reader used last. One key rather than one per experiment: which half of
#: the form somebody fills in is a habit, and a per-experiment key would start every new
#: experiment remembering nothing. The same reasoning as `import.tab` in core.
INPUT_MODE_PREFERENCE = "breseq.input_mode"


def _embedded_preferences(user):
    """This page's stored choices, for the script to read before its first draw.

    Only for a signed-in reader -- an anonymous one gets localStorage from the client half of
    the store, which is the arrangement `mutint_preferences.js` documents. Absent means "never
    chosen", which the page turns into the default mode rather than into nothing.
    """
    if not user.is_authenticated:
        return {}
    stored = preferences.get_preference(user, INPUT_MODE_PREFERENCE)
    return {} if stored is None else {INPUT_MODE_PREFERENCE: stored}


def _experiment_or_none(request):
    try:
        return mutint_sample.views.common.get_experiment(request)
    except (Experiment.DoesNotExist, ValueError):
        return None


@ensure_csrf_cookie
def breseq(request):
    """The launcher: drop reads, name the sample, run breseq. Lists this experiment's runs.

    Signed in first, and only then the experiment. Running breseq is creating data, so the rule
    is the one `project_new` and `experiment_new` state: you must be somebody. It is checked
    before the experiment is resolved, so a signed-out visitor is told the actual reason rather
    than being sent to a page about an experiment they were never going to be able to use.
    """
    if not request.user.is_authenticated:
        return render(request, "403.html", get_user_context(request.user), status=403)

    context = get_user_context(request.user)
    try:
        experiment = mutint_sample.views.common.get_experiment(request)
    except Experiment.DoesNotExist:
        return mutint_sample.views.common.no_experiment_selected(
            request, context, logger, "breseq")

    context.update(experiment.experiment_context())
    context.update({
        "experiment": experiment,
        "experiment_id": experiment.id,
        # The form is replaced by a banner without one. A reference is not a nicety here: it
        # is breseq's `-r`, so there is nothing to call mutations against and a Launch button
        # would refuse every time it was pressed.
        "has_reference": reference_store.has_reference(experiment),
        # Governs whether the form renders at all, and carries the lock: this page writes a
        # sample everybody sees, so a locked experiment offers no form.
        "can_launch": can_edit_experiment(request.user, experiment),
        "lock_refusal": experiment_lock_refusal(experiment),
        # How this experiment's contigs will be handed to breseq. Shown because the grouping
        # changes the analysis and lives on another page: a run is hours, and one launched
        # against the wrong grouping is not corrected by re-annotating anything afterwards.
        # Empty for a reference that is all plain `-r`, which is the case worth saying
        # nothing about.
        "reference_grouping": ("" if reference_roles.is_uniform(experiment)
                               else reference_roles.describe(experiment)),
        "component": COMPONENT,
        # Everything the page's script needs, in one `json_script` element. It used to
        # interpolate `experiment_id` and `component` into an inline `<script>`; the script is
        # a static file now and the template engine does not reach it.
        "launch_config": {
            "experiment_id": experiment.id,
            "component": COMPONENT,
            # The Input type menu is remembered per person through core's preference store,
            # the way the Import data page remembers its tab. Embedded so the first draw is
            # already the mode they last used rather than flicking to it after a fetch.
            "authenticated": request.user.is_authenticated,
            "preferences_url": reverse("preferences"),
            "preferences": _embedded_preferences(request.user),
        },
        "runs": _run_rows(experiment),
        "has_hand_edits": MutationEdit.objects.filter(
            edit_set__experiment=experiment).exists(),
        # One checkbox per registered read step, fastp's among them.
        "read_step_choices": _read_step_choices(),
        # What the Population and Time point boxes offer. Put in the context rather than
        # fetched, which is what every other picker in the suite does -- and these change
        # only when a sample is imported, which reloads the page anyway.
        "population_names": mutint_sample.views.common.get_population_names(experiment.id),
        "time_points": mutint_sample.views.common.get_time_points(experiment.id),
        # For the "this replaces an existing sample" warning; see `_existing_samples`.
        "existing_samples": _existing_samples(experiment),
    })
    return render(request, "breseq/launch.html", context)


def _supersede_in_flight(experiment, sample_name, user, kind=KIND_ANALYSIS):
    """Stop any run already queued or running for this sample. Returns how many were stopped.

    Of this `kind` only: a second check of a sample stops the first, and leaves an analysis
    of the same name alone -- the two write different things.

    Two runs writing one sample race, and the loser is whichever finishes first: the import
    supersedes a sample's calls rather than adding to them, so the older run's output is
    about to be overwritten whatever happens. Letting it finish costs hours of CPU to produce
    something the new run discards.

    **Cooperative, like every other cancellation here.** The flag is set through
    `mutint_jobs`; a running task sees it between slices of breseq's output, and one still
    queued sees it at entry -- `request_cancel` deliberately never touches the queue row. So
    this asks, and the task is what records the cancellation and throws the work away.
    """
    in_flight = BreseqRun.objects.filter(
        experiment=experiment, sample_name=sample_name, kind=kind,
        status__in=(STATUS_QUEUED, STATUS_RUNNING)).exclude(task_result_id="")
    stopped = jobs_api.request_cancel_for(
        list(in_flight.values_list("task_result_id", flat=True)), by=user)
    if stopped:
        logger.info("superseding %d in-flight breseq run(s) for %s in experiment %s",
                    stopped, sample_name, experiment.id)
    return stopped


def _existing_samples(experiment):
    """The coordinates and names a new run could land on top of.

    **A collision is not refused and does not make a second sample: it supersedes the first.**
    `gd_import.import_document_as_sample` reuses the sample at a coordinate and
    `_database_gd_mutations` clears its calls before writing the new ones -- which is how a
    corrected breseq run replaces the one it supersedes, and is a thing people do on purpose.
    So the page warns and does not block; this is what it warns from.

    Both keys, because the importer uses both: a placed name matches on the coordinate, and a
    name carrying none matches on `source_name`.

    The ancestor is included -- `include_ancestor=True` -- because a collision with it is
    still a collision, and it is the one sample every listing otherwise hides.
    """
    from mutint_experiment.coordinates import format_time_point
    from mutint_sample.util import get_ordered_sample_queryset

    rows = []
    for sample in (get_ordered_sample_queryset(experiment.id, include_ancestor=True)
                   .select_related("population")):
        rows.append({
            "population": sample.population.name if sample.population_id else "",
            "time_point": ("" if sample.time_point is None
                           else str(format_time_point(sample.time_point))),
            "sample": sample.name,
            "source_name": sample.source_name or "",
            "label": sample.label,
        })
    return rows


def _queue_status(run):
    """What the queue thinks, or "" when there is nothing to ask.

    This is the whole reason `task_result_id` is a column. A row saying `queued` is either a
    job a worker has not reached yet or a job **no worker will ever reach**, and those look
    identical from the row alone -- so the page asks. `db_worker` not running is this design's
    easiest failure by a distance, and the one a person is least equipped to guess at.
    """
    if not run.task_result_id or run.is_finished:
        return ""
    try:
        return tasks.run_breseq.get_result(run.task_result_id).status.value
    except Exception:
        # A result the backend has reaped, or a backend that cannot answer. Neither is worth
        # a broken page -- the row's own status is still true, just less specific.
        return ""


def _step_labels(names):
    labels = []
    for name in names or []:
        step = read_step_registry.get_step(name)
        labels.append(step.label if step is not None else name)
    return labels


def _read_step_choices():
    """Every registered read step as the launch page draws it: a checkbox, ticked by default
    where the step says so and can run, disabled with the reason where it cannot."""
    choices = []
    for step in read_step_registry.steps():
        available, why = step.available()
        choices.append({"name": step.name, "label": step.label,
                        "description": step.description,
                        "checked": bool(step.default and available),
                        "available": available, "why": why})
    return choices


def _read_steps(payload):
    """The read steps a launch asks for, checked and in run order. Raises ValueError.

    Absent means every step that is on by default and can run here -- what the page would
    have ticked. Named means exactly those, and a name that cannot run here is refused rather
    than dropped, because somebody asked for it.
    """
    if "read_steps" not in payload:
        return [choice["name"] for choice in _read_step_choices() if choice["checked"]]
    names = payload.get("read_steps")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("read_steps must be a list of step names.")
    return [step.name for step in
            read_step_registry.clean_selection(names, check_available=True)]


def _run_rows(experiment, sample=None, kind=None):
    runs = BreseqRun.objects.filter(experiment=experiment).select_related("sample")
    if sample is not None:
        runs = runs.filter(sample=sample)
    if kind is not None:
        runs = runs.filter(kind=kind)
    runs = list(runs)
    # One query for every run's log link, through core rather than by querying `Job` here: a
    # plugin holds the queue's result id, which is what it was handed, and `mutint_jobs` owns
    # the mapping from that to a page. Runs whose job has written nothing are simply absent.
    log_urls = jobs_api.log_urls(run.task_result_id for run in runs)

    rows = []
    for run in runs:
        rows.append({
            "id": run.pk,
            "kind": run.kind,
            # What a check was handed and found; `{}` for an analysis.
            "check_summary": run.check_summary or {},
            "sample_name": run.sample_name,
            "arguments": run.arguments,
            "read_files": run.read_files,
            # Which accessions this run fetched reads for, as `{typed, kind, runs: [...]}`
            # -- the plans it was launched with, for the detail row to name.
            "accessions": [{"typed": plan.get("typed", ""), "kind": plan.get("kind", ""),
                            "runs": [run_entry.get("accession", "")
                                     for run_entry in plan.get("runs") or []]}
                           for plan in (run.accessions or [])],
            # What was done to the reads before breseq saw them, by each step's label -- a
            # step whose component has since been uninstalled is shown by its stored name.
            "read_steps": _step_labels(run.read_steps),
            "population_sample": run.population_sample,
            "keep_edits": run.keep_edits,
            # What the metadata.csv row said the sample should carry, applied after import.
            "sample_details": run.sample_details or {},
            "coverage_limit": run.coverage_limit,
            "status": run.status,
            "queue_status": _queue_status(run),
            "created_at": run.created_at.isoformat(),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "error": run.error,
            # Things worth reading about a run that *worked*, so they are carried separately
            # from `error` and shown whatever the status is.
            "notes": run.notes or [],
            "log": run.log,
            "sample_id": run.sample_id,
            # Core's viewer for the sample this run produced, not a route of our own. The
            # report is stored under the sample by mutint-core's importer, so the link exists
            # exactly when the sample does.
            "report_url": ("/mutations/report/%d/" % run.sample_id
                           if run.sample_id and run.kind == KIND_ANALYSIS else None),
            # A check's results: the Evidence tab, and its own report beside the sample's.
            "evidence_url": ("/breseq/evidence?experiment_id=%d&sample_id=%d"
                             % (experiment.id, run.sample_id)
                             if run.sample_id and run.kind == KIND_CHECK else None),
            "check_report_url": ("/mutations/report/%d/check/" % run.sample_id
                                 if run.sample_id and run.kind == KIND_CHECK
                                 and run.sample is not None
                                 and run.sample.check_report_stored else None),
            # What the run's tools printed, whole and while they are still printing it. The
            # `log` field beside this is the tail, and only after the run has finished.
            "log_url": log_urls.get(run.task_result_id, ""),
        })
    return rows


def runs(request):
    """The run list as JSON, for the page's poll."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "You must be signed in."}, status=403)

    experiment = _experiment_or_none(request)
    if experiment is None:
        return JsonResponse({"error": "Unknown experiment."}, status=404)
    return JsonResponse({"runs": _run_rows(experiment)})


#: One FASTQ record, written only so `--dry-run` has an input file to find.
#:
#: breseq checks that every input file *exists*; it does not read them under `--dry-run`, and a
#: minimal record is measured to satisfy it. A genuinely absent path would fail the check
#: rather than pass it, which is why this is written rather than invented.
PREFLIGHT_FASTQ = "@preflight\nACGTACGTAC\n+\nIIIIIIIIII\n"

#: The preflight is option parsing and a handful of `stat` calls -- measured in milliseconds.
#: A minute is not a budget, it is a guard against a breseq that never returns holding up a
#: web request.
PREFLIGHT_TIMEOUT_SECONDS = 60


def _check_name_is_usable(name, field):
    """Raise SampleNameError unless `name` can be this sample's name and its directory.

    The one check every name passes, and the only thing standing between a typed string
    and a path under the store.
    """
    if not SAMPLE_NAME_RE.match(name):
        if len(name) > 100:
            raise sample_names.SampleNameError(
                field,
                "That name is too long: %d characters, and the limit is 100. It becomes a "
                "directory name as well as this sample's name." % len(name))
        raise sample_names.SampleNameError(
            field,
            "A sample name may use letters, digits, spaces, dot, underscore, plus and hyphen, "
            "and must start with a letter or digit. It becomes a directory name as well as "
            "this sample's name.")
    return name


def _single_sample_name(payload):
    """The one sample's name, composed from the population, time point and sample posted.

    `sample_names.compose_sample_name` decides how the three become one string -- so that
    convention can change without this form changing with it, and the composer refuses the
    combinations no name can spell while saying which field is at fault. A mode that posted
    the name whole and stored it verbatim stood beside this one and went with it: the
    composed name is shown read-only on the page, which is what that mode was for.
    """
    name = sample_names.compose_sample_name(
        payload.get("population"), payload.get("time_point"), payload.get("sample"))
    return _check_name_is_usable(name, "sample")


class CoverageLimitError(Exception):
    """The Limit coverage box did not hold a number this can be run with."""


def _coverage_limit(raw):
    """The Limit coverage box as a float, or None for blank. Raises CoverageLimitError.

    **Blank is a value and it is the default**: no limit, every read, which is what breseq
    does when `-l` is absent. So the empty box has to be told apart from a bad one rather than
    both collapsing to "nothing to do".

    `float()` is not the whole check. It accepts `nan` and `inf`, which would reach breseq's
    command line as words and be refused hours later by a worker rather than here; and a
    limit of zero or less is a number that means nothing anybody wants.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise CoverageLimitError(
            "Limit coverage has to be a number, or blank to use every read.")
    if not math.isfinite(value) or value <= 0:
        raise CoverageLimitError(
            "Limit coverage has to be greater than zero, or blank to use every read.")
    return value


def _preflight(experiment, arguments, polymorphism=False, coverage_limit=None,
               apply_check_text=None):
    """Ask breseq whether it would accept this command line. Returns a refusal, or None.

    **Before the upload is claimed**, which is the whole point of doing it here: a rejected
    launch must cost the person nothing, and by the time the reads have been moved out of
    staging the only way to try again is to upload them again. So this names a throwaway FASTQ
    of its own rather than the reads -- see `PREFLIGHT_FASTQ`.

    The worker checks again before it trims (`tasks.run_breseq`), and that one is not
    redundant: options cannot change in between, but `db_worker` may be on another host, and
    the dry run is also what asks whether bowtie2, samtools and gnuplot are there. This one
    asks about the box; that one asks about the machine.
    """
    try:
        breseq = runner.breseq_path()
    except ToolMissing as missing:
        return str(missing)

    reference = store.experiment_reference_path(experiment.id, store.REFERENCE_GFF3)

    with tempfile.TemporaryDirectory() as scratch:
        reads = os.path.join(scratch, "preflight.fastq")
        with open(reads, "w") as handle:
            handle.write(PREFLIGHT_FASTQ)
        # The same grouping the run will use, rendered into the scratch directory alongside
        # the throwaway FASTQ: breseq checks that every input exists, so a dry run naming
        # files that are not there would fail for the wrong reason.
        references = runner.reference_arguments(
            experiment, os.path.join(scratch, "reference"), reference)
        # A check's curated GenomeDiff, written here for the same reason the FASTQ is: the
        # dry run checks that the file exists, and it is the dry run that says whether this
        # breseq knows the flag at all.
        apply_check = None
        if apply_check_text is not None:
            apply_check = os.path.join(scratch, "curated.gd")
            with open(apply_check, "w") as handle:
                handle.write(apply_check_text)
        argv = runner.build_argv(breseq, os.path.join(scratch, "output"), references,
                                 arguments, [reads],
                                 processors=runner.default_processors(), dry_run=True,
                                 polymorphism=polymorphism, coverage_limit=coverage_limit,
                                 apply_check=apply_check)
        # `run_tool` writes to a file and hands back a returncode, so the output is captured by
        # giving it one in the scratch directory. A launch has no job and so no job log, and
        # this needs no capture mode in core.
        log_path = os.path.join(scratch, "preflight.log")
        try:
            with open(log_path, "wb") as log:
                returncode = processes.run_tool(
                    argv, log, env=tools.tool_environment(),
                    timeout=PREFLIGHT_TIMEOUT_SECONDS, what="breseq --dry-run")
        except subprocess.TimeoutExpired:
            return ("breseq did not answer within %d seconds when asked to check these "
                    "options." % PREFLIGHT_TIMEOUT_SECONDS)
        except OSError as exc:
            return "breseq could not be started: %s" % exc

        if returncode == 0:
            return None

        with open(log_path, "r") as handle:
            output = handle.read()

    logger.info("breseq refused a command line for experiment %s: %r",
                experiment.id, arguments)
    refusal = runner.refusal_from(output) or "it exited %d without saying why." % returncode
    if apply_check_text is not None and "apply-check" in refusal:
        # The one refusal a check can meet that an analysis cannot, named rather than left
        # as breseq's unknown-option text: the installed breseq predates the flag.
        return ("The installed breseq (%s) does not have --apply-check, which arrived in "
                "prerelease g25617bb8. `./mutint start` installs the pinned build."
                % breseq)
    return "breseq will not accept this command line:\n\n%s" % refusal


#: Refused in the arguments box of both launchers: an input-file option given twice is a
#: real ambiguity, and a check is the page that passes it.
_APPLY_CHECK_TYPED = ("--apply-check is what a curation check passes, from the Evidence tab. "
                      "It cannot be typed here.")


@require_POST
def launch(request):
    """Take a staged drop, a list of SRA accessions, or both, and start a run.

    Body: {upload_id, accessions, input_mode, population, time_point, sample, metadata,
    arguments, read_steps, population_sample, coverage_limit}; `read_steps` is a list of
    `mutint_common.read_step_registry` names and defaults to the steps on by default that can
    run here, `population_sample` to false, and `coverage_limit` is blank for every read. `upload_id`
    is blank when nothing was dropped -- the page opens no session for a launch that has no
    bytes to stage -- and `accessions` is blank when nothing was typed; one of them is not.

    Gated on `can_edit_experiment` and **not** `can_edit_project`: what this eventually writes
    is a sample everybody sees, so a locked experiment has to refuse it, and a predicate handed
    the project cannot see a flag on the experiment. That is the call the suite's CLAUDE.md
    notes no plugin had yet had to make. Signed in as well, stated rather than left to be
    inferred from three files -- see `mutint_import.staging.create_staging_session`.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"error": "You must be signed in."}, status=403)

    experiment = _experiment_or_none(request)
    if experiment is None:
        return JsonResponse({"error": "Unknown experiment."}, status=404)
    if not can_edit_experiment(request.user, experiment):
        return JsonResponse(
            {"error": experiment_lock_refusal(experiment)
                      or "You cannot add data to this experiment."}, status=403)

    if not reference_store.has_reference(experiment):
        return JsonResponse(
            {"error": "This experiment has no reference genome yet. breseq calls mutations "
                      "against one, so establish it on the Add Data page first."}, status=400)

    payload = _payload(request)

    mode = payload.get("input_mode") or MODE_PARTS
    if mode not in INPUT_MODES:
        # Named rather than fallen back from: a mode this does not know is a page and a server
        # that disagree about what was asked for, and guessing "parts" would silently launch
        # one sample for a drop somebody meant as ten.
        return JsonResponse(
            {"error": "Unknown input type %r." % mode, "field": "input_mode"}, status=400)

    if mode != MODE_READ_NAMES:
        try:
            sample_name = _single_sample_name(payload)
        except sample_names.SampleNameError as refusal:
            return JsonResponse({"error": str(refusal), "field": refusal.field}, status=400)

    try:
        placement = _metadata(payload)
    except metadata.MetadataError as refusal:
        return JsonResponse({"error": str(refusal), "field": "metadata"}, status=400)

    arguments = (payload.get("arguments") or "").strip()
    if len(arguments) > MAX_ARGUMENTS_CHARS:
        return JsonResponse({"error": "That is a very long argument list."}, status=400)
    try:
        # Parsed now rather than in the worker, so an unbalanced quote is a message beside the
        # box rather than a run that fails four hours later having done nothing.
        typed = runner.split_arguments(arguments)
    except ValueError as exc:
        return JsonResponse({"error": "Those arguments could not be read: %s" % exc},
                            status=400)
    if runner.APPLY_CHECK_FLAG in typed:
        return JsonResponse({"error": _APPLY_CHECK_TYPED, "field": "arguments"}, status=400)

    # The Population sample checkbox. It decides two things at once -- `-p` on breseq's
    # command line, and the clonality the imported sample is recorded with -- so it is read
    # here, before the preflight, and stored on the row rather than derived later from the
    # arguments string.
    population_sample = bool(payload.get("population_sample", False))

    # Checked here rather than left to breseq, which takes `-l notanumber` past its own dry
    # run -- measured -- and fails on it hours later. `field` so the page can point at the box.
    try:
        coverage_limit = _coverage_limit(payload.get("coverage_limit"))
    except CoverageLimitError as refusal:
        return JsonResponse({"error": str(refusal), "field": "coverage_limit"}, status=400)

    # The read steps -- trimming, a QC report, whatever the installed components offer --
    # checked now and not in the worker, so a step whose tool is not installed is refused
    # beside its checkbox before anything is uploaded or claimed.
    try:
        read_steps = _read_steps(payload)
    except ValueError as refusal:
        return JsonResponse({"error": str(refusal), "field": "read_steps"}, status=400)

    # SRA accessions, resolved against ENA now and not in the worker, for the reason the
    # preflight below runs before the claim: a typo should cost the round trip that caught it
    # and nothing else -- no run row, no reads moved, the session still open. After the
    # permission check, deliberately: a visitor who may not write here must not be able to
    # make the installation ask ENA on their behalf. What is stored is the resolved plan, so
    # the worker downloads what this resolved rather than forming a second opinion.
    try:
        plans = _resolve_accessions(payload.get("accessions"))
    except (accessions.AccessionError, sra_fetch.FetchError) as refusal:
        return JsonResponse({"error": str(refusal), "field": "accessions"}, status=400)

    # Asked of breseq itself, and asked here rather than after the upload is claimed so that a
    # typo costs nothing: no run row, no reads moved, the session still open to launch again.
    refusal = _preflight(experiment, arguments, polymorphism=population_sample,
                         coverage_limit=coverage_limit)
    if refusal:
        return JsonResponse({"error": refusal}, status=400)

    # **No session is no files, and is not an error.** The page opens a staging session only
    # when something was dropped: a session exists to receive bytes, and a launch whose reads
    # are all fetched by accession has none to stage. So every refusal from here on abandons
    # a session only if there is one, and "nothing at all" is refused below in one sentence.
    session = None
    staged = {}
    upload_id = (payload.get("upload_id") or "").strip()
    if upload_id:
        session, error = staging.session_for(request, upload_id, COMPONENT)
        if error:
            return error
        if session.experiment_id != experiment.id:
            # Two ids arrive from the client and nothing else stops one experiment's session
            # being launched against another's reference.
            return JsonResponse({"error": "That upload belongs to another experiment."},
                                status=409)

        try:
            staged_root = staging.claim(session)
        except UploadError as exc:
            return JsonResponse({"error": str(exc)}, status=409)
        staged = _staged_files(staged_root)

    def abandon():
        if session is not None:
            staging.abandon(session)

    if not staged and not plans:
        abandon()
        return JsonResponse(
            {"error": "Drop read files, or type an SRA accession."}, status=400)

    # A dropped file may not sit where a download is about to land: both go into one
    # `reads/`, and the download would overwrite the drop. Named now, while the answer is
    # still "rename it", rather than as a checksum failure hours later.
    clashing = sorted(set(staged) & set(sra.filenames_by_run(plans)))
    if clashing:
        abandon()
        return JsonResponse(
            {"error": "%s is also the name of a file %s would download. Rename it, or "
                      "drop it on its own." % (clashing[0], _run_for(plans, clashing[0])),
             "field": "upload"}, status=409)

    # The plan: one (sample, its files, the accession plans whose runs are its) per run row.
    # Under Single sample everything -- dropped and fetched alike -- is that one
    # sample's reads; in read-names mode each accession is a sample of its own beside the
    # samples the dropped names derive, named by ENA's alias or by the accession.
    # Per-sample Population sample flags a metadata.csv row set; the form's checkbox is the
    # default for every run the file did not speak about. What else the row said -- the
    # treatment, description and flags -- rides on the run for the task to apply once the
    # sample exists; see `BreseqRun.sample_details`.
    population_by_name = {}
    details_by_name = {}
    if mode == MODE_READ_NAMES:
        paired = "--no-paired-mapping" not in runner.split_arguments(arguments)
        plan = []
        try:
            named = _apply_metadata(read_names.derive_samples(sorted(staged), paired=paired),
                                    placement)
        except metadata.MetadataError as refusal:
            abandon()
            return JsonResponse({"error": str(refusal), "field": "metadata"}, status=400)
        for sample, _named_by, problem, row in named:
            if problem:
                abandon()
                return JsonResponse({"error": problem, "field": "metadata"}, status=400)
            try:
                _check_name_is_usable(sample.name, "upload")
            except sample_names.SampleNameError as refusal:
                abandon()
                return JsonResponse(
                    {"error": "%s could not be a sample name: %s" % (sample.name, refusal),
                     "field": "upload"}, status=400)
            plan.append((sample, []))
            if row is not None:
                if row.is_clonal is not None:
                    # The row's word for this sample outranks the form's one checkbox.
                    population_by_name[sample.name] = not row.is_clonal
                details_by_name[sample.name] = metadata.details_of(row)
        plan.extend(_accession_samples(plans))
        clash = _name_clash(plan)
        if clash:
            abandon()
            return JsonResponse({"error": clash, "field": "accessions"}, status=400)
    else:
        plan = [(read_names.DerivedSample(
                    sample_name, sorted(staged) + sorted(sra.filenames_by_run(plans))),
                 [p.as_dict() for p in plans])]

    # **Every name superseded before any row exists.** Called inside the loop below, run two's
    # supersede would cancel run one from this same launch -- it matches on the sample name and
    # knows nothing about which launch a row came from.
    superseded = sum(_supersede_in_flight(experiment, sample.name, request.user)
                     for sample, _plans in plan)

    runs = []
    try:
        for sample, plan_dicts in plan:
            run = BreseqRun.objects.create(
                experiment=experiment,
                created_by=request.user if request.user.is_authenticated else None,
                sample_name=sample.name,
                arguments=arguments,
                read_steps=read_steps,
                keep_edits=bool(payload.get("keep_edits", False)),
                population_sample=population_by_name.get(sample.name, population_sample),
                sample_details=details_by_name.get(sample.name, {}),
                coverage_limit=coverage_limit,
                accessions=plan_dicts,
                status=STATUS_QUEUED)
            runs.append(run)
            # Only the dropped share is moved; the rest is fetched by the worker into the
            # same directory. `read_files` lists both, being what a person is shown.
            taken = _take_reads(staged, run, [name for name in sample.files if name in staged])
            run.read_files = sorted(set(taken) | set(sample.files))
            run.save(update_fields=["read_files"])
    except Exception as exc:
        # **All of them, not the one that failed.** Each row owns its own directory and its
        # post_delete receiver takes the files with it, so unwinding the whole launch leaves
        # nothing behind -- and a half-launched drop is worse than none, because the samples
        # that did start would have to be found and cancelled by hand.
        logger.exception("could not stage reads for a breseq launch in experiment %s",
                         experiment.id)
        for run in runs:
            run.delete()
        abandon()
        return JsonResponse({"error": "The uploaded reads could not be stored: %s" % exc},
                            status=500)

    # The staged copy is gone by here; the reads live under each run's own directory, which
    # that run's post_delete receiver owns. Nothing is left for core's reaper to be racing.
    if session is not None:
        staging.close(session)

    for run in runs:
        # Through mutint_jobs rather than `task.enqueue` directly, which is what puts the run on
        # /jobs/ with a name and an owner and makes it stoppable. `cancellable=True` is a promise
        # the task keeps -- see mutint_jobs.processes.run_tool, which polls while the tool runs.
        job = jobs_api.enqueue(
            tasks.run_breseq, run.pk,
            user=request.user,
            label="breseq \u2014 %s" % run.sample_name,
            component=COMPONENT,
            experiment=experiment,
            cancellable=True)
        run.task_result_id = job.task_result_id
        run.save(update_fields=["task_result_id"])

    return JsonResponse({"run_ids": [run.pk for run in runs], "superseded": superseded,
                         "runs": _run_rows(experiment)})


#: A drop bigger than this is not previewed row by row. Nothing breaks past it -- the launch
#: itself is unbounded -- but a table of a thousand rows is not something anybody reads, and
#: the request that builds it is on the page's critical path.
MAX_PREVIEW_FILES = 500


@require_POST
def preview(request):
    """What a drop of read files, or a list of accessions, would be read as -- before a byte
    of it is uploaded or downloaded.

    Body: `{names: [...], accessions, arguments}`. Answers one row per sample the drop would
    produce: its name, the files that make it, the coordinate the importer will read out of
    that name, and the sample it would replace. Rows for accessions carry what ENA said as
    well -- the alias and title the name came from, the runs and their size -- so a person
    can see that the accession is the one they meant before hours are spent on it.

    **This is why there is no JavaScript copy of the derivation.** The suite already carries
    one such copy -- `mutint_sample_names.js` -- and its own agreement test states the cost: it
    can check that the two *specifications* match and never that the JS implementation matches
    its own table. That copy earns its place because a name box needs an answer per keystroke.
    A file drop is a discrete event, so it can afford a round trip, and one derivation with two
    callers cannot drift from itself.

    No session, no upload, no state: names in, rows out. It is gated all the same, because the
    reply names the experiment's existing samples.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"error": "You must be signed in."}, status=403)

    experiment = _experiment_or_none(request)
    if experiment is None:
        return JsonResponse({"error": "Unknown experiment."}, status=404)
    if not can_view_project(request.user, experiment.project):
        return JsonResponse({"error": "You cannot see this experiment."}, status=403)

    payload = _payload(request)
    typed_accessions = (payload.get("accessions") or "").strip()
    if typed_accessions and not can_edit_experiment(request.user, experiment):
        # Resolving talks to ENA. A reader may see what this experiment holds; making the
        # installation ask another service on their behalf is a writer's privilege, the rule
        # `upload_session.create_upload_session` states for NCBI.
        return JsonResponse(
            {"error": experiment_lock_refusal(experiment)
                      or "You cannot add data to this experiment."}, status=403)

    names = payload.get("names") or []
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        return JsonResponse({"error": "Expected a list of file names."}, status=400)
    if len(names) > MAX_PREVIEW_FILES:
        return JsonResponse(
            {"error": "That is %d files; the preview stops at %d."
                      % (len(names), MAX_PREVIEW_FILES)}, status=400)

    try:
        typed = runner.split_arguments(payload.get("arguments") or "")
    except ValueError:
        # The arguments box is refused properly at launch; here an unreadable one only means
        # the pairing rule cannot be told which way to group, so it takes the default.
        typed = []
    paired = "--no-paired-mapping" not in typed

    from mutint_experiment.coordinates import format_time_point

    # The names the *worker* will see, which is what the derivation runs over. A drop with
    # folders in it flattens, and a preview over the unflattened names would promise samples
    # named for files that will not exist by then.
    flat = [name.replace("/", "__").replace(os.sep, "__") for name in names]

    try:
        plans = _resolve_accessions(typed_accessions)
    except (accessions.AccessionError, sra_fetch.FetchError) as refusal:
        return JsonResponse({"error": str(refusal), "field": "accessions"}, status=400)

    try:
        placement = _metadata(payload)
        named = _apply_metadata(read_names.derive_samples(sorted(flat), paired=paired),
                                placement)
    except metadata.MetadataError as refusal:
        return JsonResponse({"error": str(refusal), "field": "metadata"}, status=400)

    existing = _existing_samples(experiment)
    rows = []
    for sample, named_by, problem, metadata_row in named:
        row = _preview_row(existing, sample)
        if named_by:
            row["named_by"] = named_by
        if problem:
            row["error"] = problem
        if metadata_row is not None:
            if metadata_row.is_clonal is not None:
                row["population_sample"] = not metadata_row.is_clonal
            # The rest of what the row said, so the preview promises what the sample will
            # carry rather than only what it will be called.
            row["details"] = metadata.details_of(metadata_row)
        rows.append(row)
    for sample, plan_dicts in _accession_samples(plans):
        row = _preview_row(existing, sample)
        row.update(_accession_detail(plan_dicts))
        rows.append(row)
    return JsonResponse({"samples": rows})


def _metadata(payload):
    """The posted `metadata` text as core's `Metadata`, or None for nothing posted."""
    text = payload.get("metadata") or ""
    if not isinstance(text, str) or not text.strip():
        return None
    return metadata.parse(text, source="metadata.csv")


def _apply_metadata(samples, placement):
    """Rename the derived samples a metadata.csv row covers.

    Returns `[(sample, named_by, problem, row)]` in the derivation's order; `row` is the
    `metadata.Row` that named the sample, or None. Its `is_clonal` (the `sample_type` cell:
    True for a clone, False for a population, None unsaid) sets that run's own Population
    sample flag over the form's checkbox, and `metadata.details_of(row)` -- the treatment,
    description and flags -- is stored on the run for the task to apply once the sample
    exists. A row matches a sample when it names any of its files, exactly or as a stem the
    file starts with or contains; the name becomes `compose_sample_name` of the row, so the
    importer reads the coordinate back out of it exactly as it would from a dropped folder.
    A row that composes to nothing usable is a `problem` on that sample rather than a refusal
    of the drop, so the preview can show it beside the rest. Accession samples are not
    renamed: their files are ENA's names, and a row naming a run is a later feature.
    """
    named = []
    for sample in samples:
        if placement is None:
            named.append((sample, None, None, None))
            continue
        row = placement.lookup_stem(list(sample.files))
        if row is None:
            named.append((sample, None, None, None))
            continue
        try:
            name = sample_names.compose_sample_name(row.population, row.time_point, row.sample)
        except sample_names.SampleNameError as refusal:
            named.append((sample, "metadata",
                          "metadata.csv line %d: %s" % (row.line, refusal), row))
            continue
        named.append((read_names.DerivedSample(name, sample.files), "metadata", None, row))
    return named


def _preview_row(existing, sample):
    from mutint_experiment.coordinates import format_time_point

    identity = sample_names.parse_sample_identity(sample.name)
    return {
        "name": sample.name,
        "files": sample.files,
        "population": identity.population if identity else "",
        "time_point": ("" if identity is None
                       else str(format_time_point(identity.time_point))),
        "sample": (sample_names.sample_label(identity.name, identity.replicate)
                   if identity else sample.name),
        "placed": identity is not None,
        "replaces": _replaced_label(existing, sample.name, identity),
    }


# --- accessions -----------------------------------------------------------------------------

def _resolve_accessions(text):
    """`sra.Plan`s for what was typed in the accessions box; `[]` for nothing.

    Core's parser and core's resolver, so the plugin holds no rule about what an accession
    looks like and no knowledge of ENA. Raises `AccessionError` or `FetchError`, both of
    which are a sentence naming the token at fault.
    """
    tokens = accessions.parse(text or "")
    return sra_fetch.resolve(tokens) if tokens else []


def _accession_samples(plans):
    """`[(DerivedSample, [plan dict]), ...]`: one sample per accession, as a launch or a
    preview would produce it.

    Which runs are one sample is core's rule (`sra.samples_in`); what it is called is ENA's
    alias when that alias could be a sample name *here* -- `SAMPLE_NAME_RE` is this plugin's
    rule, passed in as the `usable` test -- and the accession otherwise. The plan dicts are
    restricted to the sample's own runs, so a study's rows each download their own share.
    The files are ENA's basenames, which are what the worker will find in `reads/` and what
    the mate rule is then applied to.
    """
    samples = []
    for sample in sra.samples_in(plans):
        name = sra.sample_name_for(sample, usable=lambda n: bool(SAMPLE_NAME_RE.match(n)))
        files = sorted(name for run in sample.runs for name in run.filenames)
        plan_dicts = [sra.Plan(sample.typed, sample.kind, sample.runs).as_dict()]
        samples.append((read_names.DerivedSample(name, files), plan_dicts))
    return samples


def _accession_detail(plan_dicts):
    """What the preview says about an accession sample beyond its name and files."""
    plans = sra.as_plans(plan_dicts)
    first_run = plans[0].runs[0] if plans and plans[0].runs else None
    return {
        "accession": plans[0].typed if plans else "",
        "kind": plans[0].kind if plans else "",
        "alias": first_run.alias if first_run else "",
        "title": first_run.title if first_run else "",
        "biosample": first_run.sample_accession if first_run else "",
        "runs": [{"accession": run.accession, "files": run.filenames, "bytes": run.bytes,
                  "layout": run.layout}
                 for plan in plans for run in plan.runs],
        "bytes": sum(plan.total_bytes for plan in plans),
    }


def _name_clash(plan):
    """A sentence if two samples of one launch share a name, else None.

    Two dropped files cannot derive one name -- `derive_samples` merges them into one
    sample -- but an accession's alias can equal a dropped file's derived name, or two
    accessions can share an alias. Two rows with one name would supersede each other: the
    second import replaces the first's calls, and the run list shows two runs for one sample
    with no sign that one of them is gone.
    """
    seen = {}
    for sample, plan_dicts in plan:
        source = plan_dicts[0]["typed"] if plan_dicts else "the dropped files"
        if sample.name in seen:
            return ("%s would be the name of two samples in this launch, from %s and from "
                    "%s. Give one of them a different name -- or launch them separately."
                    % (sample.name, seen[sample.name], source))
        seen[sample.name] = source
    return None


def _run_for(plans, filename):
    return sra.filenames_by_run(plans).get(filename, "an accession")


def _replaced_label(existing, name, identity):
    """The label of the sample this one would supersede, or "".

    Both keys, because the importer uses both: a placed name matches on the coordinate, and a
    name carrying none matches on `source_name`. The same rule `_existing_samples` documents.
    """
    from mutint_experiment.coordinates import format_time_point

    for row in existing:
        if identity is not None:
            if (row["population"] == identity.population
                    and row["time_point"] == str(format_time_point(identity.time_point))
                    and row["sample"] == sample_names.sample_label(
                        identity.name, identity.replicate)):
                return row["label"]
        elif row["source_name"] == name:
            return row["label"]
    return ""


def _flat_name(staged_root, path):
    """The name a staged file takes once it is under a run's flat `reads/` directory.

    Flattened deliberately: a drop may arrive with directory structure (a run folder from a
    sequencing core), and breseq takes read files positionally with no notion of where they
    sat. Basenames are made unique by the directories they came from, so two lanes' `R1.fastq`
    do not collide.

    **One definition, three callers** -- taking the reads, deriving the samples, and the
    preview the page draws. The derivation runs over these names, so a second spelling here
    would make the preview promise names the run would not produce.
    """
    return os.path.relpath(path, staged_root).replace(os.sep, "__")


def _staged_files(staged_root):
    """`{flat name: source path}` for everything in the drop."""
    found = {}
    for dirpath, _dirnames, filenames in os.walk(staged_root):
        for filename in sorted(filenames):
            source = os.path.join(dirpath, filename)
            # A metadata.csv that reached the staging area is not a read file. The page
            # keeps it out of the upload; this keeps a drop from a client that did not.
            if metadata.is_metadata_file(source):
                continue
            found[_flat_name(staged_root, source)] = source
    return found


def _take_reads(staged, run, names):
    """Move this run's share of the drop into its own reads directory. Returns the names.

    **Its share, not all of it** -- one launch can produce several runs, and each owns a
    directory of its own because `BreseqRun`'s post_delete receiver rmtrees the whole thing.
    The shares are disjoint, so the files are moved rather than copied and nothing is stored
    twice.
    """
    reads_dir = store.ensure_dir(run.reads_dir())
    for name in names:
        shutil.move(staged[name], os.path.join(reads_dir, name))
    return sorted(names)


def _payload(request):
    try:
        return json.loads((request.body or b"{}").decode("utf-8")) or {}
    except (ValueError, UnicodeDecodeError):
        return {}


@require_POST
def run_delete(request, pk):
    """Forget a run and remove its files. The row's post_delete receiver does the second."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "You must be signed in."}, status=403)

    run = BreseqRun.objects.filter(pk=pk).select_related("experiment").first()
    if run is None:
        return JsonResponse({"error": "Unknown run."}, status=404)
    if not can_edit_experiment(request.user, run.experiment):
        return JsonResponse(
            {"error": experiment_lock_refusal(run.experiment)
                      or "You cannot change this experiment."}, status=403)

    if not run.is_finished:
        # Refused, because deleting is destructive in a way that is invisible from here: the
        # post_delete receiver rmtrees the run directory, which for a *running* run pulls the
        # reads and the output out from under the live subprocess. breseq then fails on its
        # own, minutes later, with an error naming neither the cause nor the person who caused
        # it. Cancelling stops it properly and leaves the row deletable.
        return JsonResponse(
            {"error": "That run has not finished. Cancel it on the Jobs page first, then "
                      "delete it."}, status=409)

    # Deliberately does not delete the imported Sample. A run is a record of how a sample was
    # made; removing that record must not remove the data, which is deleted through the sample
    # editor by somebody who means to.
    experiment = run.experiment
    run.delete()
    return JsonResponse({"deleted": True, "runs": _run_rows(experiment)})


# --- the Evidence tab -------------------------------------------------------------------------

EVIDENCE_STATUSES = ("open", "resolved", "dismissed", "all")

#: How far from an evidence row's position the Resolve-with menu looks for a mutation.
NEARBY_BASES = 10000


def _sample_in(experiment, sample_id):
    """The sample `sample_id` names, scoped to the experiment, or None."""
    from mutint_sample.models import Sample

    try:
        return (Sample.objects
                .filter(**{paths_module.to_experiment(): experiment}, pk=int(sample_id))
                .select_related("population")
                .first())
    except (TypeError, ValueError):
        return None


def _evidence_summary(row):
    """One line about the row, from what breseq wrote beside its position."""
    record = row.record or {}
    kind = row.evidence_type
    if kind == "MC":
        return "missing coverage, %s bp; range %s..%s; coverage left %s, right %s" % (
            (row.end - row.position + 1) if row.end is not None else "?",
            record.get("start_range", "?"), record.get("end_range", "?"),
            record.get("left_outside_cov", "?"), record.get("right_outside_cov", "?"))
    if kind == "JC":
        return "new junction, %s reads, coverage %s, score %s; overlap %s%s" % (
            record.get("new_junction_read_count", "?"), record.get("new_junction_coverage", "?"),
            record.get("pos_hash_score", "?"), record.get("overlap", "?"),
            ("; %s" % record["unique_read_sequence"]
             if record.get("unique_read_sequence") not in (None, "", ".") else ""))
    if kind == "CN":
        return "copy number %s" % record.get("copy_number", "?")
    if kind in ("SC", "MP"):
        return "%s on strand %s" % (
            "soft-clipped reads" if kind == "SC" else "reads with a missing mate",
            record.get("strand", "?"))
    if kind in ("DP", "PD"):
        return "%s, %s pairs" % (
            "discordant pairs" if kind == "DP" else "pair distance",
            record.get("read_count", record.get("new_junction_read_count", "?")))
    if len(kind) == 3:
        # A residual mutation: its own line, minus breseq's bookkeeping, which is the thing a
        # curator would type.
        from genomediff.records import Record
        fields = {key: value for key, value in record.items()
                  if key not in ("type", "id", "parent_ids") and not key.startswith("original_")}
        try:
            line = str(Record(kind, record.get("id"), parent_ids=None, **fields))
        except Exception:  # noqa: BLE001 -- a record the package will not format still shows
            line = " ".join("%s=%s" % item for item in sorted(fields.items()))
        return "residual %s: %s" % (kind, line.replace("\t", " "))
    return ""


def _locus_text(row):
    offset = (row.record or {}).get("original_position_offset") or \
        (row.record or {}).get("original_start_offset") or \
        (row.record or {}).get("original_side_1_position_offset")
    plus = "+%s" % offset if offset else ""
    if row.is_junction:
        strand = lambda name: "+" if str((row.record or {}).get(name)) == "1" else "-"  # noqa: E731
        offset_2 = (row.record or {}).get("original_side_2_position_offset")
        return "%s:%s%s (%s) ↔ %s:%s%s (%s)" % (
            row.seq_id, row.position, plus, strand("side_1_strand"),
            row.seq_id_2 or row.seq_id, row.position_2, "+%s" % offset_2 if offset_2 else "",
            strand("side_2_strand"))
    if row.end is not None and row.end != row.position:
        return "%s:%s%s-%s" % (row.seq_id, row.position, plus, row.end)
    return "%s:%s%s" % (row.seq_id, row.position, plus)


#: What breseq names an item's evidence page, by type -- `output.cpp`'s `PREFIX`es. The
#: coverage-based kinds have a plot page (and MC and the junction kinds a page per side,
#: which are not linked here); the rest are `<TYPE>_<id>.html`.
_PAGE_PREFIX = {"MC": "MC_PLOT", "CN": "CN_PLOT"}


def _report_url(sample, row):
    """The row's page in the stored report of the run it came from, or None.

    A residual mutation has no page of its own in breseq's report; its row links to the
    report's index, where breseq's own mutation table shows it.
    """
    if row.origin == "check":
        if not sample.check_report_stored:
            return None
        prefix = "/mutations/report/%d/check/" % sample.pk
    else:
        if not sample.report_stored:
            return None
        prefix = "/mutations/report/%d/" % sample.pk
    if row.evidence_type not in Evidence.EVIDENCE_TYPES or row.source_id is None:
        return prefix
    return "%s?page=evidence.html#%s_%s.html" % (
        prefix, _PAGE_PREFIX.get(row.evidence_type, row.evidence_type), row.source_id)


def _browse_url(sample, seq_id, position, end=None):
    if not sample.bam_stored:
        return None
    return "/mutations/browse?sample_id=%d&locus=%s:%d-%d" % (
        sample.pk, seq_id, position, end if end is not None else position)


def _evidence_rows(sample, rows):
    statuses = evidence_module.statuses_for(rows)
    out = []
    for row in rows:
        suggestion = evidence_module.suggested_mutation(row)
        out.append({
            "id": row.pk,
            "type": row.evidence_type,
            "origin": row.origin,
            "locus": _locus_text(row),
            "summary": _evidence_summary(row),
            "status": statuses[row.pk],
            "resolved_mutation_id": row.resolved_mutation_id,
            "dismiss_note": row.dismiss_note,
            "dismissed_by": (row.dismissed_by.username if row.dismissed_by_id and row.dismissed_by
                             else ""),
            "report_url": _report_url(sample, row),
            "browse_url": _browse_url(sample, row.seq_id, row.position, row.end),
            "browse_url_2": (_browse_url(sample, row.seq_id_2 or row.seq_id, row.position_2)
                             if row.is_junction and row.position_2 is not None else None),
            "suggestion": suggestion,
            "suggested_type": suggestion.get("__type", ""),
        })
    return out


def _nearby_mutations(sample):
    """The sample's mutations, as `{id, label, seq_id, position}`, for the Resolve-with menu.

    All of them, once, rather than a query per row: the page filters by distance in the
    browser, where the row's position is already in hand.
    """
    from mutint_sample.merged_calls import counted_calls
    from mutint_sample.models import MutationCall

    calls = (counted_calls(MutationCall.objects.filter(sample=sample)
                           .exclude(review=MutationCall.IGNORED), everything=True)
             .select_related("mutation").order_by("mutation__seq_id", "mutation__start_position"))
    return [{"id": call.mutation_id,
             "label": "%s %s:%s %s" % (call.mutation.mutation_type, call.mutation.seq_id,
                                       call.mutation.start_position,
                                       call.mutation.sequence_change or ""),
             "seq_id": call.mutation.seq_id, "position": call.mutation.start_position}
            for call in calls]


@ensure_csrf_cookie
def evidence(request):
    """The Evidence tab of the Curate page: what breseq could not explain, per sample."""
    from mutint_curate import validation
    from mutint_sample.models import ReferenceSequences
    from mutint_sample.util import get_ordered_sample_dict

    context = get_user_context(request.user)
    try:
        experiment = mutint_sample.views.common.get_experiment(request)
    except Experiment.DoesNotExist:
        return mutint_sample.views.common.no_experiment_selected(
            request, context, logger, "evidence")
    except ValueError:
        return render(request, "403.html", context, status=403)

    sample_dict = get_ordered_sample_dict(experiment.id, include_ancestor=True)
    sample = None
    try:
        sample = sample_dict.get(int(request.GET.get("sample_id")))
    except (TypeError, ValueError):
        pass
    if sample is None and sample_dict:
        sample = next(iter(sample_dict.values()))

    status = request.GET.get("status") or "open"
    if status not in EVIDENCE_STATUSES:
        status = "open"
    type_filter = (request.GET.get("type") or "").upper()[:3]

    rows = []
    counts = {"open": 0, "resolved": 0, "dismissed": 0}
    types = []
    check_record = {}
    if sample is not None:
        every = list(evidence_module.shown(sample).select_related("dismissed_by"))
        statuses = evidence_module.statuses_for(every)
        for row in every:
            counts[statuses[row.pk]] += 1
        types = sorted({row.evidence_type for row in every})
        chosen = [row for row in every
                  if (status == "all" or statuses[row.pk] == status)
                  and (not type_filter or row.evidence_type == type_filter)]
        rows = _evidence_rows(sample, chosen)
        check_record = sample.record(evidence_module.CHECK_RECORD, component=COMPONENT)

    reference_row = ReferenceSequences.objects.filter(experiment=experiment).first()
    can_edit = can_edit_experiment(request.user, experiment)
    context.update(experiment.experiment_context())
    context.update({
        "experiment": experiment,
        "experiment_id": experiment.id,
        "sample_list": list(sample_dict.values()),
        "selected_sample": sample,
        "selected_sample_id": sample.id if sample is not None else None,
        "status": status,
        "statuses": EVIDENCE_STATUSES,
        "type_filter": type_filter,
        "types": types,
        "rows": rows,
        "counts": counts,
        "check_record": check_record,
        "can_edit": can_edit,
        "lock_refusal": experiment_lock_refusal(experiment),
        "has_reference": reference_row is not None,
        "schema": validation.form_schema(),
        "seq_ids": sorted(validation.contig_lengths(reference_row)),
        "nearby": _nearby_mutations(sample) if sample is not None else [],
        "nearby_bases": NEARBY_BASES,
        "check_url": ("/breseq/check?experiment_id=%d&sample_id=%d"
                      % (experiment.id, sample.id)
                      if sample is not None and can_edit and reference_row is not None
                      else ""),
        "title": "Evidence — %s" % experiment.name,
        "template_header": "Evidence",
    })
    return render(request, "breseq/evidence.html", context)


def _evidence_write(request):
    """`(experiment, rows)` for an evidence endpoint, or a JSON refusal.

    Body: `experiment_id`, `evidence_ids` (JSON list). Every row is checked to be the
    experiment's: two ids arrive from the client and nothing else stops one experiment's
    rows being changed through another's page.
    """
    if not request.user.is_authenticated:
        return None, None, JsonResponse({"error": "You must be signed in."}, status=403)
    try:
        experiment = Experiment.objects.get(pk=request.POST.get("experiment_id"))
    except (Experiment.DoesNotExist, ValueError, TypeError):
        return None, None, JsonResponse({"error": "No such experiment."}, status=404)
    if not can_edit_experiment(request.user, experiment):
        return None, None, JsonResponse(
            {"error": experiment_lock_refusal(experiment)
                      or "You cannot change this experiment."}, status=403)
    try:
        ids = [int(value) for value in json.loads(request.POST.get("evidence_ids") or "[]")]
    except (ValueError, TypeError):
        return None, None, JsonResponse({"error": "Malformed request."}, status=400)
    if not ids:
        return None, None, JsonResponse({"error": "Nothing was selected."}, status=400)
    rows = list(Evidence.objects.filter(
        pk__in=ids, **{"sample__" + paths_module.to_experiment(): experiment}))
    if len(rows) != len(set(ids)):
        return None, None, JsonResponse(
            {"error": "Some of that evidence is not in this experiment."}, status=404)
    return experiment, rows, None


@require_POST
def evidence_dismiss(request):
    """Mark evidence as looked at and not worth a mutation, with a note."""
    experiment, rows, refusal = _evidence_write(request)
    if refusal is not None:
        return refusal
    note = (request.POST.get("note") or "").strip()[:2000]
    now = timezone.now()
    for row in rows:
        row.dismissed_at = now
        row.dismissed_by = request.user
        row.dismiss_note = note
        row.save(update_fields=["dismissed_at", "dismissed_by", "dismiss_note"])
    return JsonResponse({"dismissed": len(rows)})


@require_POST
def evidence_reopen(request):
    """Take a dismissal back, or unlink a mutation. The row is open again."""
    experiment, rows, refusal = _evidence_write(request)
    if refusal is not None:
        return refusal
    for row in rows:
        row.dismissed_at = None
        row.dismissed_by = None
        row.dismiss_note = ""
        row.resolved_mutation = None
        row.save(update_fields=["dismissed_at", "dismissed_by", "dismiss_note",
                                "resolved_mutation"])
    return JsonResponse({"reopened": len(rows)})


@require_POST
def evidence_resolve(request):
    """Link evidence to the mutation that accounts for it -- one just added through core's
    Add form, or one the sample already carries.

    `mutation_id` must be one of this experiment's, and the row is resolved only while that
    mutation has a call in the row's sample; linking a mutation the sample does not carry is
    refused rather than recorded as a resolution that would read as open.
    """
    from mutint_sample.merged_calls import primary_calls
    from mutint_sample.models import Mutation, MutationCall

    experiment, rows, refusal = _evidence_write(request)
    if refusal is not None:
        return refusal
    try:
        mutation = Mutation.objects.get(pk=request.POST.get("mutation_id"),
                                        experiment=experiment)
    except (Mutation.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"error": "No such mutation in this experiment."}, status=404)
    carrying = set(primary_calls(MutationCall.objects.filter(mutation=mutation))
                   .values_list("sample_id", flat=True))
    missing = [row for row in rows if row.sample_id not in carrying]
    if missing:
        return JsonResponse(
            {"error": "That mutation is not called in the sample this evidence belongs to, "
                      "so it cannot account for it."}, status=400)
    for row in rows:
        row.resolved_mutation = mutation
        row.dismissed_at = None
        row.dismissed_by = None
        row.dismiss_note = ""
        row.save(update_fields=["resolved_mutation", "dismissed_at", "dismissed_by",
                                "dismiss_note"])
    return JsonResponse({"resolved": len(rows), "mutation_id": mutation.pk})


# --- curation checks ----------------------------------------------------------------------------

def check_sample_links(sample, request):
    """**Check curation** on a sample's page, for somebody who may run one."""
    if request is None or not getattr(request.user, "is_authenticated", False):
        return []
    experiment = sample.experiment
    if not can_edit_experiment(request.user, experiment):
        return []
    if not reference_store.has_reference(experiment):
        return []
    return [("Check curation",
             "/breseq/check?experiment_id=%d&sample_id=%d" % (experiment.id, sample.pk),
             "Re-run breseq with this sample's curated mutations applied, to see what is left")]


def _reads_source_for(sample):
    """How a check of this sample would get its reads: `kept`, `sra` or `drop`, with detail."""
    kept = storage.kept_reads(sample)
    if kept:
        return {"source": "kept",
                "files": [os.path.basename(path) for path in kept],
                "bytes": sum(os.path.getsize(path) for path in kept),
                "accessions": []}
    from mutint_sample import inputs
    sra_values = [entry.get("value") for entry in sample.inputs
                  if entry.get("kind") == inputs.KIND_SRA and entry.get("value")]
    if sra_values:
        return {"source": "sra", "files": [], "bytes": 0,
                "accessions": sorted(set(sra_values))}
    return {"source": "drop", "files": [], "bytes": 0, "accessions": []}


def _curation_counts(sample):
    """How many mutations the curated `.gd` carries, and how many breseq will skip."""
    from mutint_sample.call_sets import exported as export_of

    calls = export_of(sample, evidence_module.checked_sources(sample)).calls
    exported = calls.count()
    polymorphic = calls.filter(frequency__isnull=False).exclude(frequency=1).count()
    return exported, polymorphic


@ensure_csrf_cookie
def check(request):
    """The check launcher: re-run breseq on a sample's reads with its curation applied."""
    if not request.user.is_authenticated:
        return render(request, "403.html", get_user_context(request.user), status=403)

    context = get_user_context(request.user)
    try:
        experiment = mutint_sample.views.common.get_experiment(request)
    except Experiment.DoesNotExist:
        return mutint_sample.views.common.no_experiment_selected(
            request, context, logger, "breseq check")
    except ValueError:
        return render(request, "403.html", context, status=403)

    sample = _sample_in(experiment, request.GET.get("sample_id"))
    if sample is None:
        return render(request, "404.html", context, status=404)

    last = (BreseqRun.objects.filter(sample=sample, kind=KIND_ANALYSIS)
            .order_by("-created_at").first())
    exported, polymorphic = _curation_counts(sample)
    reads = _reads_source_for(sample)

    context.update(experiment.experiment_context())
    context.update({
        "experiment": experiment,
        "experiment_id": experiment.id,
        "sample": sample,
        "has_reference": reference_store.has_reference(experiment),
        "can_launch": can_edit_experiment(request.user, experiment),
        "lock_refusal": experiment_lock_refusal(experiment),
        "reads": reads,
        "exported": exported,
        "polymorphic": polymorphic,
        "arguments": last.arguments if last is not None else "",
        "coverage_limit": last.coverage_limit if last is not None else None,
        "population_sample": not sample.is_clonal,
        # Every registered step, drawn as on the launcher, with the inspecting ones unticked:
        # a QC report of reads already reported on is work for nothing, and trimming is what
        # the analysis did.
        "read_step_choices": [
            dict(choice, checked=choice["checked"]
                 and (last is None or choice["name"] in (last.read_steps or []))
                 and read_step_registry.get_step(choice["name"]).stage == STAGE_TRANSFORM)
            for choice in _read_step_choices()],
        "component": COMPONENT,
        "check_config": {"experiment_id": experiment.id, "sample_id": sample.pk,
                         "component": COMPONENT, "reads_source": reads["source"]},
        "runs": _run_rows(experiment, sample=sample, kind=KIND_CHECK),
        "evidence_url": "/breseq/evidence?experiment_id=%d&sample_id=%d"
                        % (experiment.id, sample.pk),
        "title": "Check curation — %s" % sample.label,
        "template_header": "Check curation",
    })
    return render(request, "breseq/check.html", context)


@require_POST
def check_launch(request):
    """Start a curation check of one sample.

    Body: {upload_id, accessions, arguments, read_steps, population_sample, coverage_limit,
    reads_source}. The order is `launch`'s, and every refusal before the staging claim costs
    nothing. What the run is handed is the sample's current curated GenomeDiff
    (`gd_import.export_gd_text`) and its reads -- the kept copy, a download, or a fresh drop.
    """
    from mutint_import.gd_import import export_gd_text

    if not request.user.is_authenticated:
        return JsonResponse({"error": "You must be signed in."}, status=403)
    experiment = _experiment_or_none(request)
    if experiment is None:
        return JsonResponse({"error": "Unknown experiment."}, status=404)
    sample = _sample_in(experiment, request.GET.get("sample_id"))
    if sample is None:
        return JsonResponse({"error": "Unknown sample."}, status=404)
    if not can_edit_experiment(request.user, experiment):
        return JsonResponse(
            {"error": experiment_lock_refusal(experiment)
                      or "You cannot change this experiment."}, status=403)
    if not reference_store.has_reference(experiment):
        return JsonResponse(
            {"error": "This experiment has no reference genome, so there is nothing to "
                      "apply the curation to."}, status=400)

    payload = _payload(request)
    arguments = (payload.get("arguments") or "").strip()
    if len(arguments) > MAX_ARGUMENTS_CHARS:
        return JsonResponse({"error": "That is a very long argument list."}, status=400)
    try:
        typed = runner.split_arguments(arguments)
    except ValueError as exc:
        return JsonResponse({"error": "Those arguments could not be read: %s" % exc},
                            status=400)
    if runner.APPLY_CHECK_FLAG in typed:
        return JsonResponse({"error": _APPLY_CHECK_TYPED, "field": "arguments"}, status=400)
    population_sample = bool(payload.get("population_sample", False))
    try:
        coverage_limit = _coverage_limit(payload.get("coverage_limit"))
    except CoverageLimitError as refusal:
        return JsonResponse({"error": str(refusal), "field": "coverage_limit"}, status=400)
    try:
        read_steps = _read_steps(payload)
    except ValueError as refusal:
        return JsonResponse({"error": str(refusal), "field": "read_steps"}, status=400)

    # Where the reads come from, decided here and recorded on the row: the task treats a
    # file in `reads/` the same whichever way it arrived.
    source = payload.get("reads_source") or _reads_source_for(sample)["source"]
    upload_id = (payload.get("upload_id") or "").strip()
    plans = []
    kept = []
    if source == "kept":
        kept = storage.kept_reads(sample)
        if not kept:
            return JsonResponse(
                {"error": "This sample's reads are not kept. Drop its read files, or name an "
                          "SRA accession, to run the check."}, status=400)
    elif source == "sra":
        text = payload.get("accessions") or " ".join(_reads_source_for(sample)["accessions"])
        try:
            plans = _resolve_accessions(text)
        except (accessions.AccessionError, sra_fetch.FetchError) as refusal:
            return JsonResponse({"error": str(refusal), "field": "accessions"}, status=400)
        if not plans:
            return JsonResponse(
                {"error": "This sample's reads are not kept and it records no SRA accession. "
                          "Drop its read files to run the check."}, status=400)
    elif source == "drop":
        if not upload_id:
            return JsonResponse(
                {"error": "This sample's reads are not kept and it records no SRA accession. "
                          "Drop its read files to run the check."}, status=400)
    else:
        return JsonResponse({"error": "Unknown reads source %r." % source}, status=400)

    gd_text = export_gd_text(sample, evidence_module.checked_sources(sample))
    exported, polymorphic = _curation_counts(sample)

    refusal = _preflight(experiment, arguments, polymorphism=population_sample,
                         coverage_limit=coverage_limit, apply_check_text=gd_text)
    if refusal:
        return JsonResponse({"error": refusal}, status=400)

    session = None
    staged = {}
    if upload_id:
        session, error = staging.session_for(request, upload_id, COMPONENT)
        if error:
            return error
        if session.experiment_id != experiment.id:
            return JsonResponse({"error": "That upload belongs to another experiment."},
                                status=409)
        try:
            staged_root = staging.claim(session)
        except UploadError as exc:
            return JsonResponse({"error": str(exc)}, status=409)
        staged = _staged_files(staged_root)

    def abandon():
        if session is not None:
            staging.abandon(session)

    if source == "drop" and not staged:
        abandon()
        return JsonResponse({"error": "Drop this sample's read files to run the check."},
                            status=400)

    superseded = _supersede_in_flight(experiment, sample.source_name or sample.label,
                                      request.user, kind=KIND_CHECK)

    run = None
    try:
        run = BreseqRun.objects.create(
            experiment=experiment,
            created_by=request.user,
            kind=KIND_CHECK,
            sample=sample,
            sample_name=sample.source_name or sample.label,
            arguments=arguments,
            read_steps=read_steps,
            population_sample=population_sample,
            coverage_limit=coverage_limit,
            accessions=[plan.as_dict() for plan in plans],
            check_summary={"exported": exported, "polymorphic_skipped": polymorphic,
                           "reads_source": source},
            status=STATUS_QUEUED)
        store.ensure_dir(run.directory())
        with open(run.curated_gd_path(), "w") as handle:
            handle.write(gd_text)
        if source == "kept":
            names = runner.link_reads(store.sample_reads_dir(sample.pk), run.reads_dir())
        elif staged:
            names = _take_reads(staged, run, sorted(staged))
        else:
            names = sorted(sra.filenames_by_run(plans))
        run.read_files = names
        run.save(update_fields=["read_files"])
    except Exception as exc:
        logger.exception("could not prepare a breseq check for sample %s", sample.pk)
        if run is not None:
            run.delete()
        abandon()
        return JsonResponse({"error": "The check could not be prepared: %s" % exc},
                            status=500)

    if session is not None:
        staging.close(session)

    job = jobs_api.enqueue(
        tasks.run_breseq, run.pk,
        user=request.user,
        label="breseq check — %s" % sample.label,
        component=COMPONENT,
        experiment=experiment,
        cancellable=True)
    run.task_result_id = job.task_result_id
    run.save(update_fields=["task_result_id"])

    return JsonResponse({"run_id": run.pk, "superseded": superseded,
                         "runs": _run_rows(experiment, sample=sample, kind=KIND_CHECK)})
