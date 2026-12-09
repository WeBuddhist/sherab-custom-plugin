"""
Delete the private files of recordings whose course is written, where they are still in S3.

Studio deletes them itself once the course is written; this catches the ones it couldn't (an S3 error at
that moment) and the ones finished before it did. The lesson clips the courses play, in the public bucket,
are never touched.

Usage:
    ./manage.py cms delete_finished_recording_files --dry-run
    ./manage.py cms delete_finished_recording_files
"""

from django.core.management.base import BaseCommand, CommandError

from course_from_recording import services
from course_from_recording.course import delete_working_files
from course_from_recording.models import RecordingJob


class Command(BaseCommand):
    help = "Delete the private files (recording, transcript, clips) of recordings whose course is written."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only list the folders that would be deleted.")

    def handle(self, *args, **options):
        jobs = [
            job
            for job in RecordingJob.objects.filter(status=RecordingJob.Status.COURSE_READY).order_by("created")
            # A job's list of files is cleared once they are deleted.
            if job.results or job.speaker_groups
        ]
        if not jobs:
            self.stdout.write("No finished recordings have files left.")
            return

        failed = 0
        for job in jobs:
            folder = job.folder or "(no folder)"
            if options["dry_run"]:
                self.stdout.write(f"Would delete {folder} ({job.course_id})")
                continue
            if not job.folder:
                self.stdout.write(self.style.WARNING(f"Skipped job {job.id}: it has no folder"))
                failed += 1
                continue
            deleted = delete_working_files(job)
            if deleted is None:
                self.stdout.write(self.style.ERROR(f"Could not delete {folder}; see the log"))
                failed += 1
            else:
                self.stdout.write(f"Deleted {deleted} files in {folder}")

        if options["dry_run"]:
            self.stdout.write(f"{len(jobs)} folders would be deleted (bucket {services.tool_settings()['BUCKET']}).")
            return
        if failed:
            raise CommandError(f"{failed} of {len(jobs)} folders could not be deleted.")
        self.stdout.write(self.style.SUCCESS(f"Deleted the files of {len(jobs)} finished recordings."))
