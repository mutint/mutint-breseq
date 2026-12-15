"""A breseq job's log page links back to the page that started it and on to what it made."""

from django.test import TestCase

from mutint_breseq import tasks
from mutint_breseq.models import (KIND_CHECK, STATUS_CHECKED, STATUS_FAILED, STATUS_IMPORTED,
                                  BreseqRun)
from mutint_common.job_link_registry import links_for
from mutint_experiment.models import Experiment, Population
from mutint_jobs.models import Job
from mutint_sample.models import Sample


class JobLinksTestCase(TestCase):
    def setUp(self):
        self.experiment = Experiment.objects.create(name="e")
        population = Population.objects.create(experiment=self.experiment, name="Ara-1")
        self.sample = Sample.objects.create(population=population, time_point=500,
                                            is_clonal=True, name="A")
        # Through the registry, keyed the way every job records its task: so this also
        # asserts the plugin registered.
        self.job = Job(task_result_id="r1", task_path=tasks.run_breseq.module_path)

    def make_run(self, **fields):
        fields.setdefault("sample_name", "A")
        return BreseqRun.objects.create(experiment=self.experiment, task_result_id="r1",
                                        **fields)

    def test_an_imported_analysis_links_the_launcher_and_its_sample(self):
        self.make_run(status=STATUS_IMPORTED, sample=self.sample)
        links = links_for(self.job)
        self.assertEqual(links["origin"]["url"],
                         "/breseq/?experiment_id=%d" % self.experiment.pk)
        self.assertEqual(links["result"]["url"],
                         "/mutations/breseq?experiment_id=%d&sample_id=%d"
                         % (self.experiment.pk, self.sample.pk))

    def test_a_failed_analysis_made_nothing_to_link(self):
        self.make_run(status=STATUS_FAILED)
        links = links_for(self.job)
        self.assertEqual(links["origin"]["label"], "Run breseq")
        self.assertIsNone(links["result"])

    def test_a_check_links_its_launcher_and_the_sample_s_evidence(self):
        self.make_run(kind=KIND_CHECK, status=STATUS_CHECKED, sample=self.sample)
        links = links_for(self.job)
        query = "?experiment_id=%d&sample_id=%d" % (self.experiment.pk, self.sample.pk)
        self.assertEqual(links["origin"]["url"], "/breseq/check" + query)
        self.assertEqual(links["result"]["url"], "/breseq/evidence" + query)

    def test_a_run_deleted_since_links_nowhere(self):
        self.assertEqual(links_for(self.job), {"origin": None, "result": None})
