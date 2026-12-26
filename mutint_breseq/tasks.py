"""Running breseq, and importing what it produced.

The second thing in the suite to move off the request path, and the first that had no choice:
coverage derivation was enqueued because 900 seconds is rude, and this is *hours*. It is the
shape of work a queue exists for at all.

**The argument is a primary key, not a model** -- `django.tasks` serializes arguments as JSON,
the same contract `mutint_import.tasks.build_coverage` states. And like that task this one
**re-raises** after recording the failure, rather than swallowing it: the row is what a person
reads and the queue's own record is what says a worker tried and could not, and the two failure
stories are different. A task that returned quietly on error would leave `db_worker` reporting
a clean run of a job that did nothing.

**Nothing runs inside a transaction here.** The breseq call is hours long and the ingest opens
its own per-sample transactions, so wrapping either would hold a connection open across the
whole run for no gain -- and `mutint_import.breseq_folder` already gives each sample its own,
which is what makes a failed one roll back on its own.
"""

import logging
import os
import shutil
import subprocess
import time

from django.conf import settings
from django.tasks import task
from django.utils import timezone

from mutint_common import store, tools
from mutint_common.read_step_registry import (
    ReadStepContext,
    ReadStepFailed,
    attach_read_steps,
    clean_selection,
    discard_read_steps,
    get_step,
    run_read_steps,
)
from mutint_common.tools import ToolMissing
from mutint_import import breseq_folder, import_lock, incoming, sra_fetch
from mutint_import.import_lock import ImportInProgress
from mutint_jobs import jobs, logs, processes
from mutint_sample import inputs

from mutint_breseq import evidence, mate_check, pairing, runner, storage
from mutint_breseq.models import (
    KIND_CHECK,
    STATUS_CANCELLED,
    STATUS_CHECKED,
    STATUS_FAILED,
    STATUS_IMPORTED,
    STATUS_RUNNING,
    BreseqRun,
)

logger = logging.getLogger("mutint_breseq.tasks")

# A whole genome at real coverage is hours. The default is generous rather than tuned: what it
# is protecting against is a run that will never finish -- a wedged subprocess holding a worker
# for ever -- not a slow one, and cutting an honest twelve-hour run off at ten would be the
# expensive kind of wrong.
DEFAULT_TIMEOUT_SECONDS = 12 * 60 * 60

# How long to wait for the import lock before giving up. A web import holds it for the length
# of a drop, so a collision is minutes at worst -- but a run that took four hours must not be
# thrown away because somebody was uploading when it finished, which is what `acquire()`
# raising straight through would do.
LOCK_WAIT_SECONDS = 30 * 60
LOCK_POLL_SECONDS = 5

# `breseq --dry-run` parses the options and stats a handful of paths. It gets a budget of its
# own rather than eating the run's twelve hours, because if it ever fails to return, failing in
# minutes is the useful answer and failing at the end of the day is not.
DRY_RUN_TIMEOUT_SECONDS = 5 * 60


def _timeout():
    return getattr(settings, "MUTINT_BRESEQ_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)


def _cancelled(run, log=None):
    """Record that somebody stopped this, and throw the work away."""
    run.status = STATUS_CANCELLED
    run.error = ""
    run.finished_at = timezone.now()
    if log is not None:
        run.log = log
    run.save(update_fields=["status", "error", "finished_at", "log"])

    _discard_files(run)
    discard_read_steps(run.read_steps, run.producer_key())
    logger.info("breseq run %s cancelled", run.pk)


def _discard_files(run):
    """The reads, what the read steps wrote and breseq's output. Every ending calls this.

    A failure used to keep them, on the reasoning that a failed run is exactly when the reads
    matter. What was kept in practice was gigabytes per failed run that nobody looked at,
    because the log -- which survives on the row and under the job -- is what a person
    actually reads. A run that has to be re-done is re-launched from the reads it came from.
    """
    shutil.rmtree(run.reads_dir(), ignore_errors=True)
    shutil.rmtree(run.steps_dir(), ignore_errors=True)
    shutil.rmtree(run.output_dir(), ignore_errors=True)


def _fail(run, message, log=None):
    """Record why, discard the files, and hand the exception on.

    `log` is stored as given: callers pass `_tail`'s answer, already cut to size -- and the
    log is what survives a failure, not the directory.
    """
    run.status = STATUS_FAILED
    run.error = message
    run.finished_at = timezone.now()
    if log is not None:
        run.log = log
    run.save(update_fields=["status", "error", "finished_at", "log"])
    _discard_files(run)
    # Every step that kept something about these reads is told the run came to nothing, so a
    # QC report does not outlive the run it was made for with no sample to hang off.
    discard_read_steps(run.read_steps, run.producer_key())


def _tail(queue_id, run):
    """The end of this run's job log, cut to what the row will hold.

    `BreseqRun.log` stays, and stays the tail. The whole log is the file under
    `components/mutint_jobs/` and is read at `/jobs/<pk>/log`; this column is what the failure
    messages embed and what the run list folds open, and it outlives the `Job` row -- which
    `./mutint reap_jobs` may remove long before anybody deletes the run.

    This used to join fastp's account to breseq's by hand, in that order. Both tools append to
    one file now, so the order is simply the order they ran.
    """
    text, _truncated = logs.read_tail(queue_id)
    return run.truncated_log(text)


def _note(run, sentence, log):
    """Record something a person should read about a run that is going to succeed anyway."""
    run.notes = list(run.notes or []) + [sentence]
    run.save(update_fields=["notes"])
    logs.write(log, sentence)
    logger.info("breseq run %s: %s", run.pk, sentence)


def _split_mismatched_pairs(run, reads, paired, log, queue_id):
    """Unpair any two files that pair by name but are not mates. Returns the new read list.

    **Both tools truncate an unequal pair to the shorter and exit 0** -- measured; see
    `mate_check`. So a run that looks perfect can be missing half its reads, and the only
    warning is a line in the middle of a log nobody reads.

    What is done about it is to **rename one of the two files**, and that is the load-bearing
    part. fastp is told which files are mates by `build_fastp_argv`; breseq works it out for
    itself from the names. Unpairing for fastp alone would leave breseq pairing them anyway and
    truncating exactly as before, and `--no-paired-mapping` would fix that far too bluntly --
    it is per *run*, so a sample assembled from several lanes would lose the pairing on its good
    pairs too. Renaming the file on disk means both tools apply the one rule they already share
    and cannot reach different answers.

    Nothing is discarded: the pair becomes two single-end files and every read is analysed. A
    truncated download is still worth what is in it, which is why this does not refuse the run.
    """
    renamed = {}
    for read_set in pairing.read_file_sets(reads, paired=paired):
        if len(read_set.files) != 2:
            continue
        if not all(pairing.is_fastq(path) for path in read_set.files):
            # An aligned SAM under `--aligned-sam` is not a thing to count FASTQ records in.
            continue

        # Counting is a pass over the reads, so a person who changed their mind should not have
        # to wait it out. Every other slow step here polls too.
        jobs.check_cancelled(queue_id, "This run was cancelled while its read files were "
                                       "being checked.")

        first, second = read_set.files
        reason = mate_check.mismatch_reason(first, second)
        if reason is None:
            continue

        target = mate_check.unpaired_name(second)
        os.rename(second, target)
        renamed[second] = target
        _note(run,
              "%s and %s pair by name but %s, so they were analysed as two single-end files "
              "rather than as a pair -- %s was renamed to %s. Both breseq and fastp would "
              "otherwise have used only as many reads as the shorter file holds and said so "
              "nowhere. A truncated or interrupted download is the usual cause."
              % (os.path.basename(first), os.path.basename(second), reason,
                 os.path.basename(second), os.path.basename(target)),
              log)

    if not renamed:
        return reads

    reads = [renamed.get(path, path) for path in reads]

    # Asserted rather than assumed: the contract is that these files no longer pair, and the
    # rule that decides it is breseq's, not ours. Renaming *both* mates, for instance, would
    # leave two names differing at one `1`/`2` again and pair them straight back together.
    for read_set in pairing.read_file_sets(reads, paired=paired):
        if len(read_set.files) == 2 and any(path in renamed.values()
                                            for path in read_set.files):
            logger.warning("breseq run %s: %s still pairs after renaming",
                           run.pk, read_set.name)
    return reads


def _wait_for_import_lock(holder, task_result_id=None):
    """Hold the import lock, waiting rather than failing if somebody else has it.

    `import_lock.acquire()` refuses immediately by design -- the web path would rather answer
    409 than hold a request open for somebody else's drop. Out here the calculus is the
    opposite: nobody is waiting on this response, and what is at stake is hours of finished
    work that would otherwise be discarded over a few seconds of overlap.
    """
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        # Cancellable here too. A run whose breseq has finished may still wait half an hour
        # behind a web import, and half an hour is long enough that somebody may change their
        # mind -- a wait that cannot be given up on is the same dead end as a job that cannot
        # be stopped.
        jobs.check_cancelled(task_result_id, "This run was cancelled while it waited to be "
                                             "imported.")
        try:
            import_lock.acquire(holder=holder)
            return
        except ImportInProgress:
            if time.monotonic() >= deadline:
                raise
            time.sleep(LOCK_POLL_SECONDS)


def _tool_name(expired):
    """The command a `TimeoutExpired` from `run_tool` was about, by its basename."""
    command = getattr(expired, "cmd", None)
    if isinstance(command, (list, tuple)) and command:
        return os.path.basename(str(command[0]))
    return "A read step"


def _queue_id(context, run):
    """This task's own queue result id.

    `BreseqRun.task_result_id` is the usual answer and is what the row carries -- but the view
    writes it *after* `jobs.enqueue` returns, so a backend that runs the task inside `enqueue`
    executes the whole thing before that column is set. The `TaskContext` knows either way,
    which is the mechanism `mutint_import.tasks.build_coverage` uses for the same reason.

    Everything keyed by this id degrades the same way when there is none: cancellation cannot
    be asked for and the log is written nowhere, which is what a direct call outside any queue
    should do.
    """
    from_context = getattr(getattr(context, "task_result", None), "id", None)
    return str(from_context) if from_context else (run.task_result_id or "")


@task(takes_context=True)
def run_breseq(context, run_id):
    """Run breseq for one `BreseqRun`, then import its output folder.

    `takes_context` for the id above; a caller invoking this directly passes `None`.
    """
    run = BreseqRun.objects.filter(pk=run_id).select_related("experiment").first()
    if run is None:
        # Deleted between enqueue and execution. Not an error: there is nothing to run, and
        # the post_delete receiver has already taken the reads with it.
        logger.info("breseq run %s is gone; nothing to do", run_id)
        return None

    queue_id = _queue_id(context, run)

    # Asked before anything is done. A job cancelled while it sat on the queue is still handed
    # to a worker -- `jobs.request_cancel` deliberately never touches the queue row -- so this
    # is where that cancellation actually takes effect.
    if jobs.is_cancelled(queue_id):
        _cancelled(run)
        return None

    experiment = run.experiment
    if run.kind == KIND_CHECK:
        # A check is about one sample and one curated file, and either can have gone in the
        # hours between enqueue and execution. A sentence rather than a traceback.
        if run.sample_id is None:
            _fail(run, "The sample this check was for has been deleted.")
            raise RuntimeError("check %s has no sample" % run.pk)
        if not os.path.isfile(run.curated_gd_path()):
            _fail(run, "This check's curated GenomeDiff is no longer on disk. Launch it again.")
            raise RuntimeError("check %s has no curated.gd" % run.pk)
    apply_check = run.curated_gd_path() if run.kind == KIND_CHECK else None

    run.status = STATUS_RUNNING
    run.started_at = timezone.now()
    run.save(update_fields=["status", "started_at"])

    reference = store.experiment_reference_path(experiment.id, store.REFERENCE_GFF3)
    if not os.path.isfile(reference):
        # Checked again here and not only at launch: a reference can be replaced, or an
        # experiment created and emptied, in the hours between enqueue and execution.
        message = ("%s has no stored reference genome, so there is nothing to call "
                   "mutations against." % experiment.name)
        _fail(run, message)
        raise RuntimeError(message)

    # Which breseq reference option each contig is passed under. Resolved once, here, so the
    # dry run below validates the same command line the real run uses -- the reason there is
    # one argv builder at all. Files, where any are needed, go inside the run directory, which
    # `_discard_files` and the model's `post_delete` receiver already remove.
    references = runner.reference_arguments(
        experiment, os.path.join(run.directory(), "reference"), reference)

    try:
        breseq = runner.breseq_path()
    except ToolMissing as missing:
        # The likeliest failure of all, and the reason this task does not swallow errors: a
        # db_worker started outside ./mutint has no MUTINT_TOOLS_DIR, so it finds no breseq and
        # would otherwise fail every run with nothing saying why.
        _fail(run, str(missing))
        raise

    # One log for the whole run, opened once and written by the download, by fastp, by breseq
    # and by the lines below -- so `/jobs/<pk>/log` shows the run's account in the order it
    # happened, while it is still happening. Everything after this point is inside it.
    with logs.open_log(queue_id) as log:
        # Reads named by accession are fetched here, on the worker, and not at launch: a run
        # is gigabytes, and a request that downloaded it would be bounded by nothing. After
        # `breseq_path()` so a machine with no breseq fails in a second rather than after
        # twenty gigabytes, and before the dry run, which checks that its inputs exist. The
        # download is core's (`mutint_import.sra_fetch`); what is this plugin's is where the
        # files land -- `reads/`, beside whatever was dropped, so everything from here on
        # treats a fetched file and a dropped one alike. `downloaded` is what tells them apart
        # afterwards, for the record of what the sample was made from.
        downloaded = {}
        if run.accessions:
            try:
                downloaded = sra_fetch.download(
                    run.reads_dir(), run.accessions,
                    report=lambda message: logs.write(log, message),
                    is_cancelled=lambda: jobs.is_cancelled(queue_id))
            except processes.Cancelled:
                _cancelled(run, log=_tail(queue_id, run))
                return None
            except sra_fetch.FetchError as failed:
                _fail(run, str(failed), log=_tail(queue_id, run))
                raise

        if not os.path.isdir(run.reads_dir()):
            # Every ending discards the reads, so a run handed to a worker twice -- or one
            # re-queued by hand after it failed -- has nothing to run on. A sentence rather
            # than a traceback out of `listdir`.
            _fail(run, "This run's reads are no longer on disk. Launch it again.",
                  log=_tail(queue_id, run))
            raise RuntimeError("run %s has no reads directory" % run.pk)
        reads = sorted(
            os.path.join(run.reads_dir(), name) for name in os.listdir(run.reads_dir()))
        # One budget for the whole run. fastp is minutes against breseq's hours, so it is not
        # given a clock of its own; what it uses comes off what breseq is then allowed. It
        # starts after the download, deliberately: the budget guards a wedged tool, and a
        # stalled mirror is already guarded by the download's own read timeout.
        deadline = time.monotonic() + _timeout()

        # Asked before anything is trimmed, and asked again here having already been asked at
        # launch. Not redundant: `views._preflight` checks the box on the web host, and this
        # checks the machine that will actually do the work -- a `db_worker` started outside
        # `./mutint` has no MUTINT_TOOLS_DIR and finds none of breseq's toolchain. It is also
        # the check that catches breseq stopping for a missing bowtie2 **exiting 0**, which
        # `check_output` otherwise only notices after hours of not running.
        #
        # `reads` is still the untrimmed list here, which is what the dry run wants: the
        # trimmed copies do not exist yet, and breseq checks that its inputs do.
        argv = runner.build_argv(breseq, run.output_dir(), references, run.arguments, reads,
                                 processors=runner.default_processors(), dry_run=True,
                                 polymorphism=run.population_sample,
                                 coverage_limit=run.coverage_limit,
                                 apply_check=apply_check)
        try:
            returncode = processes.run_tool(
                argv, log, env=tools.tool_environment(),
                timeout=DRY_RUN_TIMEOUT_SECONDS,
                is_cancelled=lambda: jobs.is_cancelled(queue_id), what="breseq --dry-run")
        except processes.Cancelled:
            _cancelled(run, log=_tail(queue_id, run))
            return None
        except subprocess.TimeoutExpired:
            _fail(run, "breseq did not answer within %d seconds when asked to check this "
                       "command line." % DRY_RUN_TIMEOUT_SECONDS, log=_tail(queue_id, run))
            raise
        except OSError as exc:
            _fail(run, "breseq could not be started: %s" % exc, log=_tail(queue_id, run))
            raise

        if returncode != 0:
            output = _tail(queue_id, run)
            _fail(run, "breseq will not accept this command line:\n\n%s"
                       % (runner.refusal_from(output)
                          or "it exited %d without saying why." % returncode),
                  log=output)
            raise RuntimeError("breseq refused the command line for run %s" % run.pk)

        # **Before trimming, and outside the `if` below**: both tools truncate an unequal pair
        # and neither fails, so this is about the data rather than about fastp. The dry run
        # comes first because it is seconds and catches a bad command line before anything
        # reads gigabytes.
        paired = "--no-paired-mapping" not in runner.split_arguments(run.arguments)
        try:
            reads = _split_mismatched_pairs(run, reads, paired, log, queue_id)
        except jobs.JobCancelled:
            _cancelled(run, log=_tail(queue_id, run))
            return None

        # The read steps: whatever was ticked on the launch page, from this plugin (fastp
        # trimming) and from any other installed component (a FastQC report, say), run through
        # core's registry in its order -- every step that only looks at the reads, then every
        # step that rewrites them. After the mate check, so a pair it took apart reaches every
        # step as the two single-end files breseq will see.
        #
        # A name stored on the row whose component has since been uninstalled is dropped
        # rather than failing the run: there is nothing left that could run it.
        try:
            selected = clean_selection(run.read_steps)
        except ValueError:
            selected = clean_selection([name for name in run.read_steps
                                        if get_step(name) is not None])
        ctx = ReadStepContext(
            experiment=experiment, sample_name=run.sample_name, reads=reads, paired=paired,
            producer=run.producer_key(), work_dir=run.directory(), log=log,
            deadline=deadline, is_cancelled=lambda: jobs.is_cancelled(queue_id),
            display_name=mate_check.uploaded_name,
            note=lambda sentence: _note(run, sentence, log))
        try:
            reads = run_read_steps(selected, ctx)
        except processes.Cancelled:
            # Also what `run_read_steps` raises for a cancel that landed between two steps --
            # or after the last one, which would otherwise start an hours-long breseq that
            # nobody wants.
            _cancelled(run, log=_tail(queue_id, run))
            return None
        except subprocess.TimeoutExpired as expired:
            _fail(run, "%s did not finish within %d seconds."
                       % (_tool_name(expired), _timeout()), log=_tail(queue_id, run))
            raise
        except OSError as exc:
            _fail(run, "A read step could not be started: %s" % exc,
                  log=_tail(queue_id, run))
            raise
        except ReadStepFailed as failed:
            _fail(run, str(failed), log=_tail(queue_id, run))
            raise RuntimeError("a read step failed for run %s: %s" % (run.pk, failed))

        argv = runner.build_argv(breseq, run.output_dir(), references, run.arguments, reads,
                                 processors=runner.default_processors(),
                                 polymorphism=run.population_sample,
                                 coverage_limit=run.coverage_limit,
                                 apply_check=apply_check)
        logger.info("breseq run %s starting: %s", run.pk, " ".join(argv))

        try:
            returncode = processes.run_tool(
                argv, log, env=tools.tool_environment(),
                timeout=max(1, deadline - time.monotonic()),
                is_cancelled=lambda: jobs.is_cancelled(queue_id), what="breseq")
        except processes.Cancelled:
            # The process and its whole group are already gone by here; `run_tool` stops them
            # before it raises. Nothing is re-raised: a cancellation is not a failure, and
            # letting it out would record the job as FAILED on the queue and put a traceback
            # in front of somebody who got exactly what they asked for.
            _cancelled(run, log=_tail(queue_id, run))
            return None
        except subprocess.TimeoutExpired:
            _fail(run, "breseq did not finish within %d seconds." % _timeout(),
                  log=_tail(queue_id, run))
            raise
        except OSError as exc:
            _fail(run, "breseq could not be started: %s" % exc, log=_tail(queue_id, run))
            raise

    # The tools are done, so the file is complete and the row can take its tail.
    output = _tail(queue_id, run)
    run.log = output
    run.save(update_fields=["log"])

    if returncode != 0:
        _fail(run, "breseq exited %d. Its output is below." % returncode, log=output)
        raise RuntimeError("breseq exited %d for run %s" % (returncode, run.pk))

    # breseq can stop having printed an error and still exit 0 -- a missing bowtie2 does
    # exactly that -- so the returncode is not the test. What the output *is* decides.
    try:
        runner.check_output(run.output_dir(), check=run.kind == KIND_CHECK)
    except runner.BreseqUnusable as unusable:
        _fail(run, str(unusable), log=output)
        raise

    if run.kind == KIND_CHECK:
        return _finish_check(run, reads, paired, downloaded, output, queue_id)
    return _finish_analysis(run, experiment, reads, paired, downloaded, output, queue_id)


def _finish_analysis(run, experiment, reads, paired, downloaded, output, queue_id):
    """Import what breseq made as a sample, keep the reads, clean up."""
    holder = "mutint_breseq run %s" % run.pk
    try:
        _wait_for_import_lock(holder, queue_id)
    except jobs.JobCancelled:
        _cancelled(run, log=output)
        return None
    try:
        # The run directory holds exactly one sample folder, named for the sample, so
        # `find_sample_dirs` finds that one and takes its name from the basename -- which is
        # why nothing here passes a sample name. One rule about what a sample is called, and
        # it is mutint-core's.
        # `user=` so the coverage job core enqueues from inside that import is attributed to
        # whoever launched this run, and appears on their /jobs/ page rather than only in the
        # superuser-only unattributed list. It is the one thing this call contributes beyond
        # handing over a directory.
        with incoming.applying(incoming.Answers(keep_edits=run.keep_edits)):
            summary = breseq_folder.import_samples_into(experiment, run.directory(),
                                                        user=run.created_by)
    except Exception as exc:
        _fail(run, "breseq finished but its output could not be imported: %s" % exc,
              log=output)
        raise
    finally:
        import_lock.release()

    entry = (summary.get("files") or [{}])[0]
    if entry.get("error"):
        _fail(run, entry["error"], log=output)
        raise RuntimeError("import refused run %s: %s" % (run.pk, entry["error"]))

    sample = _imported_sample(experiment, run.sample_name)
    if run.population_sample:
        _mark_population_sample(sample)
    _apply_sample_details(sample, run.sample_details)
    _record_read_sources(sample, reads, paired, downloaded)
    # The sample exists now, so whatever a read step kept about these reads can say which
    # sample it belongs to.
    attach_read_steps(run.read_steps, run.producer_key(), sample)
    # The reads go under the sample for a later curation check; everything else worth
    # keeping -- data/'s four files and breseq's HTML report -- is already in the store under
    # the sample, put there by the importer above.
    _keep_reads(run, sample, paired)
    runner.cleanup_after_import(run.directory(), run.output_dir())

    run.status = STATUS_IMPORTED
    run.sample = sample
    run.finished_at = timezone.now()
    run.error = ""
    run.save(update_fields=["status", "sample", "finished_at", "error"])
    logger.info("breseq run %s imported %s mutations as sample %s",
                run.pk, entry.get("mutations"), getattr(sample, "pk", None))
    return entry.get("mutations")


def _finish_check(run, reads, paired, downloaded, output, queue_id):
    """Record what a check left as the sample's evidence, keep the reads, clean up.

    No import lock: nothing here creates a sample, a population or a mutation. The ingest
    replaces one sample's evidence rows in one transaction and copies breseq's report under
    the sample -- see `evidence.replace_from_check`.
    """
    from mutint_sample.models import Sample

    sample = Sample.objects.filter(pk=run.sample_id).first()
    if sample is None:
        _fail(run, "The sample this check was for was deleted while it ran.", log=output)
        raise RuntimeError("check %s lost its sample" % run.pk)

    try:
        summary = evidence.replace_from_check(
            sample, os.path.join(run.output_dir(), "data", "output.gd"),
            os.path.join(run.output_dir(), runner.REPORT_RELATIVE_PATH), run=run)
    except Exception as exc:
        _fail(run, "breseq finished but its check could not be recorded: %s" % exc,
              log=output)
        raise

    attach_read_steps(run.read_steps, run.producer_key(), sample)
    # A check run from the sample's own kept reads was handed hard links to them; one run
    # from a fresh drop or a download leaves its reads behind for the next check.
    if (run.check_summary or {}).get("reads_source") != "kept":
        _keep_reads(run, sample, paired)
    runner.cleanup_after_import(run.directory(), run.output_dir())

    run.status = STATUS_CHECKED
    run.finished_at = timezone.now()
    run.error = ""
    run.check_summary = dict(run.check_summary or {}, residual_mutations=summary.residual_mutations,
                             evidence=summary.evidence,
                             carried_dismissals=summary.carried_dismissals,
                             report_stored=summary.report_stored)
    run.save(update_fields=["status", "finished_at", "error", "check_summary"])
    logger.info("breseq check %s left %d residual mutation(s) and %d item(s) of evidence "
                "for sample %s", run.pk, summary.residual_mutations, summary.evidence,
                sample.pk)
    return summary.residual_mutations


def _keep_reads(run, sample, paired):
    """Move the run's untrimmed reads under the sample and say so on its row.

    What is moved is `reads/` as it stands -- after the mate check renamed anything it took
    apart, before any step rewrote a file -- so a later check gets what this run was given.
    """
    if sample is None:
        return
    names = runner.keep_reads(run.reads_dir(), store.sample_reads_dir(sample.pk))
    if names:
        storage.record_kept(sample, names, paired)


def _mark_population_sample(sample):
    """Record that this sample is a population rather than a clone.

    **Core's importer already has a rule for this and it is not enough on its own.**
    `gd_import` reads ` -p` out of the `.gd`'s `#=COMMAND` line, which is the right rule for a
    folder somebody analysed elsewhere and dropped on the Import data page -- but it writes
    `is_clonal` inside a `get_or_create(defaults=...)`, so **a run over a sample the experiment
    already holds never reaches it**. Re-running breseq with better options is exactly what
    this page is for, and the launcher says so. It also matches only the short spelling, and
    only where breseq wrote a `#=COMMAND` at all.

    So the checkbox is asserted here, where the run knows what was asked for.

    **It never writes True.** An unticked box is not a claim that the sample is a clone: the
    person may have typed `-p` into the arguments box themselves, in which case core's rule has
    already marked it and this must not undo that. Same reason the write is skipped when the
    sample is already mixed -- there is nothing to say.

    `sample` may be None, which `_imported_sample` documents as a real answer: the import
    happened and the row could not be found afterwards. There is nothing to mark and nothing
    to fail over.
    """
    if sample is None or not sample.is_clonal:
        return
    sample.is_clonal = False
    sample.save(update_fields=["is_clonal"])


def _apply_sample_details(sample, details):
    """Set the treatment, description and flags a `metadata.csv` row gave this run's sample.

    The row was read at launch and the sample exists only now, so the details rode on the
    run (`BreseqRun.sample_details`) and are applied here through core's own rule --
    `gd_import.apply_sample_details`, the function the Import data page's CSV goes through
    -- so a treatment given on this page and one given on that one land identically. Like
    `_mark_population_sample`, this reaches a sample the experiment already held: a re-run
    that carries a CSV updates what the CSV says.

    `sample` may be None, for the reason `_imported_sample` gives, and an empty `details` is a
    launch with no CSV; both are nothing to do.
    """
    if sample is None or not details:
        return
    from mutint_import.gd_import import apply_sample_details

    apply_sample_details(sample, details)


def _record_read_sources(sample, reads, paired, downloaded=None):
    """Tell core what this sample was made from: the reads, and which of them were mates.

    **A file fetched by accession is recorded as the run it came from**, one `KIND_SRA` entry
    per run in each group rather than one `KIND_READS` entry per file -- the shape
    `mutint_sample.inputs` promised the day the kind was reserved: the accession is what was
    given, and what it expanded to is the downloader's business. `downloaded` is
    `sra_fetch.download`'s `{filename: run_accession}`, and it is what tells a fetched file
    from a dropped one sitting beside it; nothing on disk says.

    **Replacing what the importer just wrote**, which for a folder this plugin built is the
    folder's own name or the `#=READSEQ` lines breseq put in the `.gd`. The reads this run was
    handed are the truer answer -- they are what a person uploaded, under the names they
    uploaded them with, rather than an artifact of this plugin's own plumbing.

    **And the only place the pairing is known.** `pairing.read_file_sets` is breseq's rule and
    lives here, so core's own folder import records read files ungrouped; a run launched
    through this page records the grouping the tools actually used, including a pair that
    `_split_mismatched_pairs` took apart because its mates disagreed. What is recorded is what
    happened, not what was asked for.

    **The names are the uploaded ones and the grouping is the real one**, which is why this
    takes the final read list rather than `run.read_files`. Those two differ in exactly one
    case and it is the case worth getting right: a pair `_split_mismatched_pairs` took apart
    was renamed on disk, so grouping the *uploaded* names would re-pair them by name and record
    a pairing that did not happen. `mate_check.uploaded_name` takes the marker back out, so a
    person is shown the file they dropped and the grouping says it stood alone.
    """
    if sample is None or not reads:
        return

    downloaded = downloaded or {}
    entries = []
    for group, read_set in enumerate(
            pairing.read_file_sets(list(reads), paired=paired), start=1):
        runs_seen = []
        for position, path in enumerate(read_set.files, start=1):
            name = os.path.basename(mate_check.uploaded_name(path))
            if name in downloaded:
                if downloaded[name] not in runs_seen:
                    runs_seen.append(downloaded[name])
                continue
            entries.append(inputs.Input(
                inputs.KIND_READS, mate_check.uploaded_name(path), group,
                position if len(read_set.files) == 2 else None))
        for accession in runs_seen:
            entries.append(inputs.Input(inputs.KIND_SRA, accession, group, None))
    inputs.record_inputs(sample, entries)


def _imported_sample(experiment, sample_name):
    """The Sample the import just wrote, or None.

    Looked up by `source_name`, which is what `gd_import` writes the folder's name into, and
    **not** by `name` -- that is the isolate label, defaults to "1", and would match dozens of
    samples in a real experiment. Scoped through the population to the experiment, because
    source names are only unique within one.

    Looked up rather than returned by the importer, which answers a summary rather than rows.
    None is a real answer and not a failure: the run imported, and what is missing is the link
    on the page -- a sample renamed by hand between the import and this line, say.
    """
    from mutint_sample.models import Sample

    return Sample.objects.filter(
        population__experiment=experiment,
        source_name=sample_name).order_by("-pk").first()
