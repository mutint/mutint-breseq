"""The links on a breseq job's log page, registered through core's `job_link_registry`.

Read off the `BreseqRun` the job ran, by its `task_result_id`, so a run deleted since links
nowhere and a sample renamed since is linked under its new name.

- **An analysis** started on Run *breseq*, and made a sample: its result is that sample's
  Mutations page, once the run has imported it. A failed or cancelled run made nothing.
- **A curation check** started on the check launcher for one sample, and rewrote that
  sample's evidence: its result is the Evidence tab, on that sample.
"""

from django.urls import reverse

from mutint_common.job_link_registry import job_link


def breseq_job_links(job):
    from mutint_breseq.models import STATUS_CHECKED, STATUS_IMPORTED, BreseqRun
    from mutint_sample.mutation_matrix import sample_page_url

    run = (BreseqRun.objects.filter(task_result_id=job.task_result_id)
           .select_related("sample__population").first())
    if run is None:
        return {}
    experiment_id = run.experiment_id
    sample = run.sample

    if run.is_check:
        if sample is None:
            return {}
        query = "?experiment_id=%d&sample_id=%d" % (experiment_id, sample.pk)
        return {
            "origin": job_link("Check curation", reverse("breseq_check") + query),
            "result": (job_link("Evidence — %s" % sample.label,
                                reverse("breseq_evidence") + query)
                       if run.status == STATUS_CHECKED else None),
        }

    return {
        "origin": job_link("Run breseq",
                           "%s?experiment_id=%d" % (reverse("breseq"), experiment_id)),
        "result": (job_link("Mutations — %s" % sample.label, sample_page_url(sample))
                   if run.status == STATUS_IMPORTED and sample is not None else None),
    }
