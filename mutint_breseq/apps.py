from django.apps import AppConfig


class BreseqConfig(AppConfig):
    name = 'mutint_breseq'

    def ready(self):
        from django.urls import re_path, include
        from mutint_common.about_registry import register_about_section
        from mutint_common.import_tab_registry import register_import_tab
        from mutint_common.plugin_registry import register_plugin_urlpatterns
        from mutint_common.read_step_registry import STAGE_TRANSFORM, register_read_step
        from mutint_common.curate_tab_registry import register_curate_tab
        from mutint_common.plugin_registry import (
            register_call_sets_changed_hook, register_sample_import_hook,
            register_sequence_rename_hook,
        )
        from mutint_common.sample_link_registry import register_sample_link
        from mutint_common.storage_registry import register_storage_kind
        from mutint_breseq import evidence, steps, storage, views

        # The log page of a run or a check links back to the page that started it and on
        # to what it made. See `job_links`.
        from mutint_common.job_link_registry import register_job_links
        from mutint_breseq import tasks
        from mutint_breseq.job_links import breseq_job_links
        register_job_links(self, tasks.run_breseq, breseq_job_links)
        from mutint_breseq.version import __version__

        register_plugin_urlpatterns([
            re_path(r'^breseq/', include('mutint_breseq.urls')),
        ])
        # A tab on the Import data page rather than a sidebar entry: running breseq is one
        # more way of getting a sample into an experiment, and it belongs beside the others.
        # The tab is this plugin's own page, which wears the same strip -- a type tab could
        # not carry the sample name and command line the launcher needs (see below). By
        # url_name: the registry skips a tab whose name will not reverse, so a half-installed
        # plugin cannot leave a dead tab.
        # `requires_reference`: breseq calls mutations *against* a reference, and the
        # launcher refuses without one. A tab naming an import type is hidden by the
        # registry asking whether that type can run; this one is a page of its own, so
        # it says for itself rather than showing and then refusing.
        # `first`: once there is a reference, running breseq on reads is the main way a sample
        # gets in, so it leads the strip. Reference Sequence, the other `first` tab, is gone by
        # then -- the two are never offered together.
        register_import_tab('run_breseq', 'Run breseq', url_name='breseq',
                            requires_reference=True, first=True)
        register_about_section(self, name='mutint-breseq', version=__version__,
                               template='about/sections/mutint_breseq.html')
        # fastp trimming, as a step on the reads through core's registry rather than a block
        # of the task: one mechanism for this plugin's step and any other component's -- a
        # FastQC report, say -- each drawn as a checkbox on the launcher. A `transform` step,
        # so every step that only looks at the reads sees them before fastp rewrites them.
        register_read_step(self, steps.TRIM, 'Trim reads (fastp)', steps.trim,
                           stage=STAGE_TRANSFORM, default=True,
                           available=steps.trim_available,
                           description=('Adapter trimming only, with quality filtering off. '
                                        'Files are trimmed as a pair when breseq would read '
                                        'them as one, and files of long reads are passed to '
                                        'breseq untrimmed.'))
        # The evidence breseq could not assign to a mutation, kept per sample from the same
        # parse core imports the mutations from, and the Curate tab that lists and resolves
        # it. The tab goes in Curate's own strip rather than the sidebar because resolving
        # evidence *is* curating: add the mutation it points at, or say why not.
        register_sample_import_hook(evidence.replace_from_import)
        register_call_sets_changed_hook(evidence.forget_deleted_runs)
        register_curate_tab('evidence', 'Evidence', url_name='breseq_evidence')
        # A rename replaces the contig names core's rows carry; the evidence rows carry the
        # same names, on both sides of a junction.
        register_sequence_rename_hook(evidence.rename_contigs)
        # The reads a run was analysed from, kept under the sample so a curation check can
        # analyse them again -- gigabytes per sample, which is why they are a kind somebody
        # can clear. See `storage.py` for why they live under the sample and not the run.
        register_storage_kind(self, key=storage.KIND, label='Kept read files',
                              measure=storage.measure_reads, clear=storage.clear_reads,
                              description=('The read files each sample was analysed from, '
                                           'kept so a curation check can re-run breseq on '
                                           'them. Clearing them means the next check fetches '
                                           'the reads again by SRA accession, or asks for '
                                           'the files to be dropped.'))
        # **Check curation** on a sample's page, for an editor of an experiment with a
        # reference: the launcher for a check of that sample.
        register_sample_link(self, 'check', views.check_sample_links)

        # Nothing else is registered, and each absence is a decision:
        #
        # **No rebuilder.** This plugin derives nothing from the mutations -- it *makes* them,
        # once, and hands them to mutint-core's importer, which asks for every registered
        # rebuild itself through `run_post_processing`. A `BreseqRun` row is a record of what
        # happened, and a record of the past does not go stale.
        #
        # **No export handler.** It adds no mutation type; what it produces is ordinary
        # samples, exported by core's `mut` like any other.
        #
        # **One storage kind, and it is the sample's, not the run's.** A run directory holds
        # reads and breseq's output only while the run is going: every ending deletes them.
        # What a successful run *keeps* -- its untrimmed reads, for a later check -- goes
        # under the sample, which is the kind registered above.
        #
        # **No import handler**, which is the one worth explaining because it looks like the
        # obvious way to build this. A FASTQ drop needs a sample name and a command line, and
        # `handle(experiment, staged_root, paths, user)` can carry neither -- so registering
        # would put a tab on the Import data page that cannot carry what the tab needs.
        # The upload machinery is still core's: see `mutint_import.staging`, which exists for
        # exactly this and was added with this plugin.
        #
        # **No example dataset.** One would have to ship read files and run breseq to
        # demonstrate anything, which is minutes of CPU inside `./mutint test`.
